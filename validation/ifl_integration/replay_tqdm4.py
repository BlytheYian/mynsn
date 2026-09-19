"""Replay the Tqdm-4 historical fix in isolated full-project worktrees."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "external" / "full_projects" / "full_runs"
OUT = HERE / "artifacts" / "tqdm4_replay"
SOURCE = "tqdm/_tqdm.py"
COMMITS = {
    "fixed": "964dee631d0ed30e2f799b42fc58ba5e73795a08",
    "buggy": "03b347646492131d889871939b40457d29147216",
}
PROGRAM = "from tqdm._tqdm import tqdm; print(tqdm.format_meter(0, None, 1.0, unit_scale=2))"


def run(version: str) -> dict:
    worktree = ROOT / f"tqdm-4-{version}"
    process = subprocess.run(
        [sys.executable, "-B", "-c", PROGRAM], cwd=worktree,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
    )
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=worktree, check=True,
        capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip()
    source = worktree / SOURCE
    return {
        "version": version,
        "commit": commit,
        "expected_commit": COMMITS[version],
        "commit_matches": commit == COMMITS[version],
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "exit_code": process.returncode,
        "stdout": process.stdout,
        "stderr": process.stderr,
        "passed": process.returncode == 0,
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    fixed, buggy = run("fixed"), run("buggy")
    report = {
        "case": "tqdm-4",
        "source": SOURCE,
        "input": {"n": 0, "total": None, "elapsed": 1.0, "unit_scale": 2},
        "oracle": "fixed version returns a formatted progress string",
        "fixed": fixed,
        "buggy": buggy,
        "discriminates": fixed["passed"] and not buggy["passed"]
        and fixed["commit_matches"] and buggy["commit_matches"],
        "scope": "retrospective full-project replay; the test input was derived from the known historical patch",
    }
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# Tqdm-4 full-project historical replay", "",
        "The fixed and buggy commits are executed in separate Git worktrees.", "",
        "| Version | Commit matches | Result |", "| --- | --- | --- |",
        f"| Fixed | {fixed['commit_matches']} | {'pass' if fixed['passed'] else 'fail'} |",
        f"| Buggy | {buggy['commit_matches']} | {'pass' if buggy['passed'] else 'fail'} |", "",
        "Input: `tqdm.format_meter(0, None, 1.0, unit_scale=2)`.",
        "The fixed version returns normally; the buggy version raises `TypeError` while scaling `None`.",
        "This is retrospective evidence from a known patch, not a sealed evaluation of test-generation effectiveness.", "",
    ]
    (OUT / "report.md").write_text("\n".join(lines), encoding="utf-8")
    assert report["discriminates"], report
    print(json.dumps({"discriminates": report["discriminates"]}))


if __name__ == "__main__":
    main()
