"""Fixed-first comparison of IFL, random, and boundary suites on Luigi-32."""
import json
import random
import sys
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "external" / "full_runs"
OUT = HERE / "artifacts" / "heldout_luigi32"
SOURCE = "luigi/task.py"
VALUES = ["dict", "list"]
SEEDS = [7, 19, 43]
BUDGET = 6


def config(root):
    return IFLConfig(
        _env_file=None, func_name="Task", func_signature="Task(value_kind)",
        domain_types={"value_kind": "str"}, domain_values={"value_kind": VALUES},
        runtime_module_name="luigi.task", runtime_import_paths=[str(root)],
        runtime_scenario_builder="validation.ifl_integration.full_project_scenarios:luigi_32",
        min_initial_random=2, max_iterations=1, llm_retry_delay=0,
    )


def execute(version, value_kind):
    root = ROOT / f"luigi-32-{version}"
    subject = IFLOrchestrator(config(root), MockLLMBackend([]))
    _, module, log = subject._prepare(root / SOURCE)
    subject._run_test(module, {"value_kind": value_kind}, log)
    return subject.execution_log[-1]


def ifl_suite(seed):
    root = ROOT / "luigi-32-fixed"
    random.seed(seed)
    result = IFLOrchestrator(config(root), MockLLMBackend([])).run(root / SOURCE)
    suite = [case["value_kind"] for case in result.test_suite if case.get("value_kind") in VALUES]
    return suite[:BUDGET], {"coverage": result.final_coverage, "failure_log": result.failure_log}


def suites(seed):
    ifl, metadata = ifl_suite(seed)
    rng = random.Random(seed)
    return {
        "ifl": (ifl, metadata),
        "random": ([rng.choice(VALUES) for _ in range(BUDGET)], {}),
        "boundary": ((VALUES * (BUDGET // len(VALUES)))[:BUDGET], {}),
    }


def save(name, value):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def freeze():
    runs = []
    for seed in SEEDS:
        for method, (suite, metadata) in suites(seed).items():
            fixed = [{"value_kind": value, "observation": execute("fixed", value)} for value in suite]
            assert all(row["observation"]["status"] == "return" for row in fixed), (method, seed, fixed)
            runs.append({"seed": seed, "method": method, "suite": suite, "fixed": fixed, "metadata": metadata})
    protocol = {
        "pair": "luigi-32", "fixed_commit": "027ac3fbcf66d5d21554c9ac6da26eee5c2e0f3d",
        "buggy_commit": "7233a0cc3e34c7c14259b1fa046f66332914f410", "source": SOURCE,
        "seeds": SEEDS, "budget": BUDGET, "methods": ["ifl", "random", "boundary"],
        "oracle": "fixed-version characterization of Task construction with unhashable values",
    }
    save("frozen.json", {"protocol": protocol, "runs": runs})
    print(json.dumps({"frozen_runs": len(runs)}))


def evaluate():
    frozen = json.loads((OUT / "frozen.json").read_text(encoding="utf-8"))
    scores = []
    for run in frozen["runs"]:
        witnesses = []
        for fixed in run["fixed"]:
            buggy = execute("buggy", fixed["value_kind"])
            expected = fixed["observation"]
            if buggy["status"] != expected["status"] or buggy.get("value_repr") != expected.get("value_repr"):
                witnesses.append(fixed["value_kind"])
        scores.append({"seed": run["seed"], "method": run["method"], "suite": run["suite"],
                       "detected": bool(witnesses), "witnesses": witnesses})
    summary = {method: {"detected": sum(s["detected"] for s in scores if s["method"] == method),
                        "runs": sum(s["method"] == method for s in scores)}
               for method in frozen["protocol"]["methods"]}
    report = {"protocol": frozen["protocol"], "scores": scores, "summary": summary,
              "limit": "one held-out pair; the IFL arm is bounded initial generation, not a full mutation-guided enhancement comparison"}
    save("report.json", report)
    lines = ["# Luigi-32 held-out suite comparison", "", "Suites were generated and frozen on the fixed commit before the buggy commit was run.",
             "", "| Method | Detected runs | Total runs |", "| --- | --- | --- |"]
    for method, row in summary.items():
        lines.append(f"| {method} | {row['detected']} | {row['runs']} |")
    lines += ["", report["limit"]]
    (OUT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(summary))


if __name__ == "__main__":
    {"freeze": freeze, "evaluate": evaluate}[sys.argv[1]]()
