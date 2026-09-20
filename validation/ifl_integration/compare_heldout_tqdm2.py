"""Fixed-first comparison of IFL, random, and boundary suites on Tqdm-2."""
import json
import random
import sys
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "external" / "full_runs"
OUT = HERE / "artifacts" / "heldout_tqdm2"
SOURCE = "tqdm/std.py"
VARIANTS = ["zero", "normal", "over"]
SEEDS = [7, 19, 43]
BUDGET = 6


def config(root):
    return IFLConfig(
        _env_file=None, func_name="tqdm", func_signature="tqdm(variant)",
        domain_types={"variant": "str"}, domain_values={"variant": VARIANTS},
        runtime_module_name="tqdm.std", runtime_import_paths=[str(root)],
        runtime_scenario_builder="validation.ifl_integration.full_project_scenarios:tqdm_2",
        min_initial_random=2, max_iterations=1, llm_retry_delay=0,
    )


def execute(version, variant):
    root = ROOT / f"tqdm-2-{version}"
    subject = IFLOrchestrator(config(root), MockLLMBackend([]))
    _, module, log = subject._prepare(root / SOURCE)
    subject._run_test(module, {"variant": variant}, log)
    return subject.execution_log[-1]


def ifl_suite(seed):
    root = ROOT / "tqdm-2-fixed"
    random.seed(seed)
    result = IFLOrchestrator(config(root), MockLLMBackend([])).run(root / SOURCE)
    suite = [case["variant"] for case in result.test_suite if case.get("variant") in VARIANTS]
    return suite[:BUDGET], {"coverage": result.final_coverage, "failure_log": result.failure_log}


def suites(seed):
    ifl, metadata = ifl_suite(seed)
    rng = random.Random(seed)
    return {
        "ifl": (ifl, metadata),
        "random": ([rng.choice(VARIANTS) for _ in range(BUDGET)], {}),
        "boundary": ((VARIANTS * ((BUDGET + len(VARIANTS) - 1) // len(VARIANTS)))[:BUDGET], {}),
    }


def save(name, value):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def freeze():
    rows = []
    for seed in SEEDS:
        for method, (suite, metadata) in suites(seed).items():
            fixed = [{"variant": variant, "observation": execute("fixed", variant)} for variant in suite]
            assert all(row["observation"]["status"] == "return" for row in fixed), (method, seed, fixed)
            rows.append({"seed": seed, "method": method, "suite": suite, "fixed": fixed, "metadata": metadata})
    protocol = {
        "pair": "tqdm-2", "fixed_commit": "127af5caf19e7d29c346f5ca8a9c7ef3004b664b",
        "buggy_commit": "bef86db56654d271838b145ad77f7040a73a7b4d", "source": SOURCE,
        "seeds": SEEDS, "budget": BUDGET, "oracle": "fixed-version characterization of format_meter output",
        "methods": ["ifl", "random", "boundary"],
    }
    save("frozen.json", {"protocol": protocol, "runs": rows})
    print(json.dumps({"frozen_runs": len(rows)}))


def evaluate():
    frozen = json.loads((OUT / "frozen.json").read_text(encoding="utf-8"))
    scores = []
    for run in frozen["runs"]:
        witnesses = []
        for fixed in run["fixed"]:
            buggy = execute("buggy", fixed["variant"])
            if buggy["status"] != fixed["observation"]["status"] or buggy.get("value_repr") != fixed["observation"].get("value_repr"):
                witnesses.append(fixed["variant"])
        scores.append({"seed": run["seed"], "method": run["method"], "suite": run["suite"],
                       "detected": bool(witnesses), "witnesses": witnesses})
    summary = {method: {"detected": sum(s["detected"] for s in scores if s["method"] == method),
                        "runs": sum(s["method"] == method for s in scores)}
               for method in frozen["protocol"]["methods"]}
    report = {"protocol": frozen["protocol"], "scores": scores, "summary": summary,
              "limit": "one held-out pair; the IFL arm is bounded initial generation, not a full mutation-guided enhancement comparison"}
    save("report.json", report)
    lines = ["# Tqdm-2 held-out suite comparison", "", "Suites were generated and frozen on the fixed commit before the buggy commit was run.",
             "", "| Method | Detected runs | Total runs |", "| --- | --- | --- |"]
    for method, row in summary.items():
        lines.append(f"| {method} | {row['detected']} | {row['runs']} |")
    lines += ["", report["limit"]]
    (OUT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(summary))


if __name__ == "__main__":
    {"freeze": freeze, "evaluate": evaluate}[sys.argv[1]]()
