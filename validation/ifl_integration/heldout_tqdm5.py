"""Two-phase, fixed-first replay of an unused full BugsInPy pair."""
import hashlib
import json
import sys
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "external" / "full_runs"
OUT = HERE / "artifacts" / "heldout_tqdm5"
SOURCE = "tqdm/_tqdm.py"
CASES = [{"mode": "enabled"}, {"mode": "disabled"}]


def execute(version, case):
    root = ROOT / f"tqdm-5-{version}"
    config = IFLConfig(_env_file=None, func_name="tqdm", runtime_module_name="tqdm._tqdm",
                       runtime_import_paths=[str(root)],
                       runtime_scenario_builder="validation.ifl_integration.full_project_scenarios:tqdm_5",
                       llm_retry_delay=0)
    subject = IFLOrchestrator(config, MockLLMBackend([]))
    _, module, log = subject._prepare(root / SOURCE)
    subject._run_test(module, case, log)
    return subject.execution_log[-1]


def save(name, value):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def freeze():
    source = ROOT / "tqdm-5-fixed" / SOURCE
    rows = [{"input": case, "fixed": execute("fixed", case)} for case in CASES]
    assert all(row["fixed"]["status"] == "return" for row in rows), rows
    protocol = {"pair": "tqdm-5", "fixed_commit": "4f340697af69b71850aad496387c9c5aa1904136",
                "buggy_commit": "19b08ab34fdbfa0275bc5cb2430436c724c7e759", "source": SOURCE,
                "suite": CASES, "fixed_source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "oracle": "bool(tqdm(total=1)) must be true with disable=False and disable=True"}
    save("frozen.json", {"protocol": protocol, "rows": rows})
    print("fixed suite frozen")


def evaluate():
    frozen = json.loads((OUT / "frozen.json").read_text(encoding="utf-8"))
    rows = []
    for case in frozen["protocol"]["suite"]:
        rows.append({"input": case, "fixed": execute("fixed", case), "buggy": execute("buggy", case)})
    detected = [row["input"] for row in rows if row["fixed"]["status"] == "return" and row["buggy"]["status"] == "exception"]
    report = {"protocol": frozen["protocol"], "rows": rows, "detected_inputs": detected,
              "detected": bool(detected), "limit": "one preselected benchmark pair; runtime evidence, not a comparative effectiveness estimate"}
    save("report.json", report)
    lines = ["# Tqdm-5 fixed-first replay", "", "Suite was executed and frozen on the fixed commit before this buggy execution.",
             "", "| Input | Fixed | Buggy |", "| --- | --- | --- |"]
    for row in rows:
        lines.append(f"| {row['input']['mode']} | {row['fixed']['status']} | {row['buggy']['status']} |")
    lines += ["", f"Detected: {report['detected']}. The pair is one preselected benchmark case, so it does not establish a rate or superiority claim."]
    (OUT / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert report["detected"], report
    print(json.dumps({"detected": report["detected"], "inputs": detected}))


if __name__ == "__main__":
    {"freeze": freeze, "evaluate": evaluate}[sys.argv[1]]()
