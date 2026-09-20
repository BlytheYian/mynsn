"""Telemetry invariance and frozen-pilot preservation checks."""
from __future__ import annotations

import hashlib
import json
import random
import tempfile
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.evaluation import suite_hash
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator


ROOT = Path(__file__).resolve().parents[2]


def _run(source: Path, telemetry: Path | None) -> tuple[list[dict[str, object]], dict, object]:
    config = IFLConfig(
        _env_file=None, func_name="target", domain_types={"x": "int"},
        domain_bounds={"x": [-1, 1]}, loop_b_enabled=True,
        loop_b_guidance_mutants=1, loop_b_heldout_mutants=0,
        loop_b_candidate_budget=3, max_candidate_executions=3,
        max_accepted_tests=1, max_no_progress_attempts=3,
        llm_retry_delay=0, random_seed=7,
        loop_b_telemetry_path=str(telemetry) if telemetry else "",
        loop_b_telemetry_pair_id="telemetry-canary", loop_b_telemetry_seed=7,
    )
    orchestrator = IFLOrchestrator(config, MockLLMBackend([]))
    decisions, module, log = orchestrator._prepare(source)
    suite = [{"x": -1, "__source": "baseline"}]
    random.seed(91)
    evidence = orchestrator._run_loop_b(source, module, log, decisions, suite, [])
    return suite, evidence, random.getstate()


def test_telemetry_is_observational() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        source = root / "subject.py"
        source.write_text(
            "def target(x):\n    if x > 0:\n        return 'positive'\n    return 'nonpositive'\n",
            encoding="utf-8",
        )
        disabled_suite, disabled_evidence, disabled_rng = _run(source, None)
        events = root / "candidate_events.jsonl"
        enabled_suite, enabled_evidence, enabled_rng = _run(source, events)
        assert suite_hash(disabled_suite) == suite_hash(enabled_suite)
        assert disabled_rng == enabled_rng
        assert disabled_evidence["budget"] == enabled_evidence["budget"]
        assert disabled_evidence["accepted_count"] == enabled_evidence["accepted_count"]
        rows = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
        generated = [row for row in rows if row["event"] == "candidate_generated"]
        assert [row["candidate_id"] for row in generated] == ["M1:1", "M1:2", "M1:3"]
        evaluated = [row for row in rows if row["event"] == "candidate_evaluated"]
        assert evaluated[0]["infected"] is True
        assert evaluated[0]["original_oracle_verdict"] == "PASS"
        assert evaluated[0]["mutant_oracle_verdict"] == "FAIL"
        assert evaluated[0]["accepted_to_suite"] is True
        required = {
            "pair_id", "seed", "candidate_id", "candidate_hash", "target_mutant_id",
            "target_decision_id", "strategy", "canonical_input", "generated",
            "domain_verdict", "fixed_execution_status", "duplicate_input",
            "duplicate_test_oracle", "reached", "infected", "output_different",
            "assertion_created", "original_oracle_verdict", "mutant_oracle_verdict",
            "evidence_gate_verdict", "accepted_to_suite", "rejection_reason",
            "suite_delta", "budget_consumed",
        }
        assert required <= set(evaluated[0])


def test_pilot_v1_3_artifacts_are_unchanged() -> None:
    base = ROOT / "validation/ifl_integration/artifacts/real_bug_pilot_v1_3"
    checksum_file = base / "analysis/raw_results.sha256"
    for line in checksum_file.read_text(encoding="utf-8").splitlines():
        expected, relative = line.split("  ", 1)
        actual = hashlib.sha256((base / relative).read_bytes()).hexdigest()
        assert actual == expected, relative


def main() -> None:
    test_telemetry_is_observational()
    test_pilot_v1_3_artifacts_are_unchanged()
    print("Loop B v2 telemetry assertions passed: RNG, order, hash, budget, fields, pilot archive")


if __name__ == "__main__":
    main()
