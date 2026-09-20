"""Pinned-container validator and full non-evaluation canary integration test."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import validation.ifl_integration.real_bug_pilot_registry as registry
from validation.ifl_integration.real_bug_pilot import write_reports
from validation.ifl_integration.real_bug_pilot_adapters import ContainerAdapter
from validation.ifl_integration.real_bug_pilot_registry import PAIRS, PilotPair
from validation.ifl_integration.real_bug_pilot_runner import RealBugPilotRunner


IMAGE = "python@sha256:b53f496ca43e5af6994f8e316cf03af31050bf7944e0e4a308ad86c001cf028b"


def main() -> None:
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
        root = Path(directory)
        fixed = root / "canary-dummy-fixed"
        buggy = root / "canary-dummy-buggy"
        fixed.mkdir()
        buggy.mkdir()
        (fixed / "canary_target.py").write_text(
            "def target(content):\n    return 'empty' if content == '' else 'text'\n",
            encoding="utf-8")
        (buggy / "canary_target.py").write_text(
            "def target(content):\n    return 'buggy'\n", encoding="utf-8")
        pair = PilotPair(
            pair_id="canary-dummy", project="canary", image_digest=IMAGE,
            fixed_commit="canary", buggy_commit="canary", fixed_source_hash="canary",
            buggy_source_hash="canary", source="canary_target.py",
            target_module="canary_target", target_callable="target",
            input_schema={"content": "str"}, oracle_version="canary-regression-v1",
            reproduction_command="canary", dependency_lock_hash="pinned-python",
            input_validator="python-source-v1",
        )
        original_screening = registry.SCREENING
        registry.SCREENING = root
        PAIRS[pair.pair_id] = pair
        try:
            adapter = ContainerAdapter(pair)
            valid = adapter.validate_input({"content": "x = 1\n"})
            invalid = adapter.validate_input({"content": "def :\n"})
            assert valid.verdict == "VALID" and valid.exit_code == 0
            assert invalid.verdict == "DOMAIN_INVALID" and invalid.exit_code == 2

            manifest_path = root / "canary-manifest.json"
            manifest_path.write_text(json.dumps({
                "protocol_version": "canary-v1", "manifest_sha256": "canary",
                "tool_commit": "canary", "seeds": {"start": 0, "count": 1},
                "budget": {"max_candidate_executions": 12, "max_accepted_tests": 4,
                           "max_no_progress_attempts": 6, "per_test_timeout_seconds": 5},
            }), encoding="utf-8")
            runner = RealBugPilotRunner(manifest_path)
            runner.integrity_snapshot = object()  # Canary invokes the production run_pair path.
            row = runner.run_pair(pair.pair_id, 0)
            output = root / "reports"
            write_reports([row], output)
            assert row["replay_status"] == "COMPLETED", json.dumps(row, default=str)
            assert row["fixed_verdict"] == "PASS"
            assert (output / "per_seed.csv").is_file()
            assert (output / "report.json").is_file()
            assert (output / "report.md").is_file()
            print(json.dumps({
                "status": "PASS", "pair_id": pair.pair_id, "seed": 0,
                "validator_valid": valid.verdict,
                "validator_invalid": invalid.verdict,
                "fixed_verdict": row["fixed_verdict"],
                "buggy_verdict": row["buggy_verdict"],
                "paired_outcome": row["paired_outcome"],
                "reports": ["per_seed.csv", "report.json", "report.md"],
            }, indent=2))
        finally:
            PAIRS.pop(pair.pair_id, None)
            registry.SCREENING = original_screening


if __name__ == "__main__":
    main()
