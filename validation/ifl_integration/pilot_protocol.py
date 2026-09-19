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
    return records


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    dirty_count = len(git("status", "--porcelain").splitlines())
    smoke = smoke_test()
    screening = feasibility_records()
    manifest = {
        "protocol_version": "real-bug-pilot-v1",
        "architecture_version": "1.0",
        "status": "DRAFT_BLOCKED",
        "blocking_reasons": [
            "UNCOMMITTED_TOOL_WORKTREE",
            "NO_UNOBSERVED_ELIGIBLE_BUG_PAIRS_REGISTERED",
        ],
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
        "- Eligible unobserved pairs: 0", "",
        "No new pair was executed with Loop A or Loop B. Existing local pairs are excluded "
        "from the new pilot because their IFL results were already observed.", "",
        "The dependency environment is locked. The manifest can be frozen only after the tool "
        "state is committed and 3–5 screened unobserved pairs are registered.", "",
    ]
    (OUT / "readiness.md").write_text("\n".join(summary), encoding="utf-8")
    print(json.dumps({"status": manifest["status"], "smoke": smoke["passed"],
                      "eligible_pairs": 0}))


if __name__ == "__main__":
    main()
