"""Pre-register and verify the frozen real-bug pilot without running IFL on new pairs."""
from __future__ import annotations

import csv
import hashlib
import json
import platform
import subprocess
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OUT = HERE / "artifacts" / "real_bug_pilot_v1"
STATE_REPORT = HERE / "artifacts" / "state_contracts" / "report.json"
STATE_CSV = HERE / "artifacts" / "state_contracts" / "per_seed.csv"
DEPENDENCY_LOCK = HERE / "pilot-requirements.lock"
DEVELOPMENT_PAIRS = ("tqdm-3", "tqdm-6", "tqdm-9")
PREVIOUSLY_OBSERVED = (
    "tqdm-1", "tqdm-2", "tqdm-4", "tqdm-5", "tqdm-7", "tqdm-8",
    "luigi-18", "luigi-19", "tornado-11", "tornado-13",
)
NEW_SCREENING_CANDIDATES = (
    {"pair_id": "black-17", "python": "3.8.3", "target": "black.decode_bytes",
     "input_contract": "bytes/string empty-input boundary", "status": "FEASIBLE", "reason": None,
     "reproduction": "python -m unittest -q tests.test_black.BlackTestCase.test_empty",
     "fixed_result": "PASS", "buggy_result": "FAIL_INDEX_ERROR_3_OF_3", "ast_decisions": 2,
     "runtime": "ifl-pilot-black17@sha256:8f9896d710c8cfd75e33066f6dae2b335e1f45f852e9f0d884d08f3ddb44d8c9",
     "fixed_commit": "7fc6ce990669464f5172b63fafa3724f5f308be3", "buggy_commit": "bbc09a4f013f2a584f143f3f5e3f76f6082367d4",
     "fixed_source_sha256": "2E42D3BE17B5ADF9BD3AFD2447AEF1631C70CDE3CCD17E0CBC037768517AC585", "buggy_source_sha256": "83E7A61F48DB2022518FD414B7F77EF76BDB730AA65BE80226308BAB55D6D0A6",
     "network_disabled": True, "fault_category": "exception boundary", "oracle_type": "historical regression"},
    {"pair_id": "youtube-dl-7", "python": "3.7.0", "target": "youtube_dl.utils.js_to_json",
     "input_contract": "string", "status": "FEASIBLE", "reason": None,
     "reproduction": "python -m unittest -q test.test_utils.TestUtil.test_js_to_json_realworld",
     "fixed_result": "PASS", "buggy_result": "FAIL_ASSERTION_3_OF_3", "ast_decisions": 3,
     "runtime": "python@sha256:b53f496ca43e5af6994f8e316cf03af31050bf7944e0e4a308ad86c001cf028b",
     "fixed_commit": "d01949dc89feb2441f251e42e8a6bfa4711b9715", "buggy_commit": "63a64948342ebfe46db8c258765e698a04a61904",
     "fixed_source_sha256": "CDB079E8BABB54076E4115351B691E16920A69BA119438E29A2AADBFC40AEA48", "buggy_source_sha256": "D59133ED817A9AC4C74D1A5FAB25C1F879298F2ED0CB32880718D30DA5E96362",
     "network_disabled": True, "fault_category": "data conversion wrong output", "oracle_type": "historical regression"},
    {"pair_id": "ansible-8", "python": "3.6.9", "target": "ShellModule.join_path",
     "input_contract": "string sequence", "status": "STATIC_REJECT", "reason": "NO_FIXED_DECISION_OBLIGATIONS",
     "fixed_result": "PASS", "buggy_result": "FAIL_ASSERTION_3_OF_3", "ast_decisions": 0,
     "network_disabled": True},
    {"pair_id": "httpie-3", "python": "3.7.3", "target": "Session.update_headers",
     "input_contract": "mapping with optional header value", "status": "FEASIBLE", "reason": None,
     "reproduction": "Session('/tmp/x').update_headers({'X-Test': None})",
     "fixed_result": "PASS", "buggy_result": "FAIL_ATTRIBUTE_ERROR_3_OF_3", "ast_decisions": 3,
     "runtime": "ifl-pilot-httpie3@sha256:ce2ef35cc78fe39e014f2cb2295031fbc93ae90f52b8a87f9ca6652b9ff34a3e",
     "fixed_commit": "589887939507ff26d36ec74bd2c045819cfa3d56", "buggy_commit": "8c33e5e3d31d3cd6476c4d9bc963a4c529f883d2",
     "fixed_source_sha256": "9104351EC45F8FD146B6454EFEB6EAAFEF17D8824D2F0DF6A2B12CE60E674F30", "buggy_source_sha256": "0B169AEDD0049A2AE9F3D47FD9122517DAB7F1822A548536924CBE487F76EBB8",
     "network_disabled": True, "fault_category": "optional value exception", "oracle_type": "historical regression"},
    {"pair_id": "tornado-9", "python": "3.7", "target": "tornado.httputil.url_concat",
     "input_contract": "URL string and optional mapping", "status": "EXCLUDED_OBSERVED",
     "reason": "PREVIOUSLY_OBSERVED_BY_IFL_VALIDATION", "ifl_results_seen": True},
    {"pair_id": "ansible-9", "python": "3.6.9", "target": "Rhsm.attach",
     "input_contract": "mapping/optional quantity", "status": "STATIC_REJECT",
     "reason": "EXTERNAL_COMMAND_AND_COMPLEX_OBJECT_STATE"},
    {"pair_id": "fastapi-6", "python": "3.8.3", "target": "request_body_to_args",
     "input_contract": "async FormData/model fields", "status": "STATIC_REJECT",
     "reason": "ASYNC_FRAMEWORK_AND_COMPLEX_OBJECT_INPUT_UNSUPPORTED"},
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True,
        text=True, encoding="utf-8",
    ).stdout.strip()


def smoke_test() -> dict[str, object]:
    report = json.loads(STATE_REPORT.read_text(encoding="utf-8"))
    rows = list(csv.DictReader(STATE_CSV.open(encoding="utf-8")))
    tqdm9 = next(item for item in report["real_bug_replay_evaluation"]
                 if item["bug_pair_id"] == "tqdm-9")
    checks = {
        "fixed_first": report["protocol"]["fixed_first"] is True,
        "no_buggy_generation_feedback": (
            report["protocol"]["buggy_feedback_used_for_generation"] is False
        ),
        "thirty_paired_rows": sum(row["bug_pair_id"] == "tqdm-9" for row in rows) == 30,
        "loop_a_26": tqdm9["loop_a_successes"] == 26,
        "regression_v1_28": tqdm9["regression_v1_successes"] == 28,
        "rescued_2": tqdm9["paired_analysis"]["rescued_seeds"] == 2,
        "regressed_0": tqdm9["paired_analysis"]["regressed_seeds"] == 0,
        "csv_json_markdown_pipeline": (
            STATE_REPORT.exists() and STATE_CSV.exists()
            and (STATE_REPORT.parent / "report.md").exists()
        ),
    }
    return {"development_pair": "tqdm-9", "passed": all(checks.values()),
            "checks": checks}


def feasibility_records() -> list[dict[str, object]]:
    runs = HERE.parent / "external" / "full_projects" / "full_runs"
    records = []
    for pair_id in (*DEVELOPMENT_PAIRS, *PREVIOUSLY_OBSERVED):
        fixed = runs / f"{pair_id}-fixed"
        buggy = runs / f"{pair_id}-buggy"
        exists = fixed.is_dir() and buggy.is_dir()
        development = pair_id in DEVELOPMENT_PAIRS
        records.append({
            "pair_id": pair_id,
            "screening_stage": "pre_method_feasibility",
            "fixed_checkout_available": fixed.is_dir(),
            "buggy_checkout_available": buggy.is_dir(),
            "eligible_for_new_pilot": False,
            "exclusion_reason": (
                "DEVELOPMENT_SMOKE_PAIR" if development
                else "PREVIOUSLY_OBSERVED_BY_IFL_VALIDATION"
            ) if exists else "MISSING_FIXED_OR_BUGGY_CHECKOUT",
            "ifl_results_seen": True,
        })
    for candidate in NEW_SCREENING_CANDIDATES:
        records.append({
            "pair_id": candidate["pair_id"],
            "screening_stage": "pre_method_feasibility",
            "target": candidate["target"],
            "input_contract": candidate["input_contract"],
            "required_python": candidate["python"],
            "eligible_for_new_pilot": candidate["status"] == "FEASIBLE",
            "screening_status": candidate["status"],
            "exclusion_reason": candidate["reason"],
            "reproduction_command": candidate.get("reproduction"),
            "fixed_result": candidate.get("fixed_result"),
            "buggy_result": candidate.get("buggy_result"),
            "runtime": candidate.get("runtime"),
            "ifl_results_seen": candidate.get("ifl_results_seen", False),
            "loop_a_executed_during_screening": False,
            "loop_b_executed_during_screening": False,
            "fixed_commit": candidate.get("fixed_commit"),
            "buggy_commit": candidate.get("buggy_commit"),
            "fixed_source_sha256": candidate.get("fixed_source_sha256"),
            "buggy_source_sha256": candidate.get("buggy_source_sha256"),
            "ast_decisions": candidate.get("ast_decisions"),
            "network_disabled": candidate.get("network_disabled"),
            "fault_category": candidate.get("fault_category"),
            "oracle_type": candidate.get("oracle_type"),
        })
    return records


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    dirty_count = len(git("status", "--porcelain").splitlines())
    smoke = smoke_test()
    screening = feasibility_records()
    eligible = [record for record in screening if record.get("eligible_for_new_pilot")]
    manifest = {
        "protocol_version": "real-bug-pilot-v1",
        "architecture_version": "1.0",
        "status": "DRAFT_BLOCKED",
        "blocking_reasons": ["UNCOMMITTED_TOOL_WORKTREE", "FINAL_FREEZE_NOT_CREATED"],
        "tool_commit": git("rev-parse", "HEAD"),
        "tool_worktree_dirty": dirty_count > 0,
        "tool_worktree_change_count": dirty_count,
        "environment": {"os": platform.platform(), "python": platform.python_version(),
                        "dependency_lock_hash": sha256(DEPENDENCY_LOCK),
                        "pyproject_hash": sha256(ROOT / "pyproject.toml")},
        "seeds": {"start": 0, "count": 30},
        "budget": {"max_candidate_executions": 100, "max_accepted_tests": 10,
                   "max_no_progress_attempts": 20, "per_test_timeout_seconds": 5},
        "methods": ["loop_a_baseline", "regression_v1"],
        "success_definition": {"fixed_verdict": "PASS", "buggy_verdict": "FAIL"},
        "fixed_first": {"buggy_feedback_allowed": False},
        "frozen_components": [
            "evidence_gate", "oracle_definition", "candidate_planner", "budgets",
            "seeds", "timeout", "evaluation_program", "report_schema",
        ],
        "smoke_test": smoke,
        "bug_pairs": [],
    }
    (OUT / "pilot_manifest.draft.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (OUT / "feasibility_screening.json").write_text(
        json.dumps(screening, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    summary = [
        "# Real Bug Pilot v1 readiness", "", f"- Status: `{manifest['status']}`",
        f"- Tqdm-9 smoke test: `{'PASS' if smoke['passed'] else 'FAIL'}`",
        f"- Tool commit: `{manifest['tool_commit']}`",
        f"- Dirty worktree changes: {dirty_count}",
        f"- Eligible unobserved pairs: {len(eligible)}", "",
        "- Eligible pairs: " + ", ".join(record["pair_id"] for record in eligible),
        "- Rejected/excluded: ansible-8, ansible-9, fastapi-6, tornado-9", "",
        "No new pair was executed with Loop A or Loop B. Existing local pairs are excluded "
        "from the new pilot because their IFL results were already observed.", "",
        "The dependency environment is locked. The manifest can be frozen only after the tool "
        "state is committed in a final freeze commit and its manifest checksum is recorded.", "",
    ]
    (OUT / "readiness.md").write_text("\n".join(summary), encoding="utf-8")
    print(json.dumps({"status": manifest["status"], "smoke": smoke["passed"],
                      "eligible_pairs": len(eligible)}))


if __name__ == "__main__":
    main()
