"""End-to-end check for multi-decision Loop A, Loop B, and held-out replay."""
import json
import random
import tempfile
from pathlib import Path
from dataclasses import asdict

from ifl_api.schemas import JobResultResponse
from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator


def main() -> None:
    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / "subject.py"
        source.write_text(
            "def target(x, y):\n"
            "    if x > 0:\n        value = 1\n"
            "    else:\n        value = 0\n"
            "    if y > 0:\n        return value + 1\n"
            "    return value - 1\n",
            encoding="utf-8",
        )
        config = IFLConfig(
            _env_file=None, func_name="target", func_signature="target(x, y)",
            domain_types={"x": "int", "y": "int"},
            domain_bounds={"x": [-1, 1], "y": [-1, 1]},
            min_initial_random=6, max_iterations=8, llm_retry_delay=0,
            loop_b_enabled=True, loop_b_guidance_mutants=1,
            loop_b_heldout_mutants=1, loop_b_candidate_budget=4,
            max_candidate_executions=4, max_accepted_tests=2,
            max_no_progress_attempts=4, random_seed=23,
        )
        random.seed(config.random_seed)
        backend = MockLLMBackend([json.dumps({"x": 1, "y": 1})] * 24)
        result = IFLOrchestrator(config, backend).run(source)
        decision_ids = {row["decision_id"] for row in result.obligations
                        if row["kind"] == "mcdc_pair"}
        assert decision_ids == {"D1", "D2"}, decision_ids
        assert result.candidate_pool
        assert all(row["evidence_type"] == "STRUCTURAL_GAIN"
                   for row in result.evidence_store
                   if row["obligation_id"].startswith("D"))
        guidance = set(result.mutant_manifest["guidance_mutant_ids"])
        heldout = set(result.mutant_manifest["heldout_mutant_ids"])
        assert guidance.isdisjoint(heldout)
        candidate_targets = {row["target_gap"] for row in result.candidate_pool}
        assert candidate_targets.isdisjoint(heldout)
        assert result.independent_evaluation["baseline_suite_hash"]
        assert result.independent_evaluation["enhanced_suite_hash"]
        assert result.independent_evaluation["enhanced_contains_baseline"] is True
        baseline_cases = result.independent_evaluation["frozen_baseline"]["test_cases"]
        enhanced_cases = result.independent_evaluation["frozen_enhanced"]["test_cases"]
        assert all(case in enhanced_cases for case in baseline_cases)
        assert all(case in result.enhanced_differential_suite
                   for case in result.enhanced_oracle_suite)
        assert all(case not in result.enhanced_oracle_suite
                   for case in result.structural_evidence_view)
        mutation_evaluation = result.heldout_mutation_evaluation
        assert mutation_evaluation["status"] == "COMPLETED"
        assert mutation_evaluation["spec_oracle_killed"] is None
        assert mutation_evaluation["differential_killed"] == result.independent_evaluation[
            "differential_evaluation"]["enhanced_heldout_kills"]
        assert mutation_evaluation["regression_oracle_killed"] == result.independent_evaluation[
            "enhanced_heldout_kills"]
        assert result.real_bug_replay_evaluation["status"] == "AVAILABLE_AS_BATCH_REPORT"
        assert result.architecture_version == "1.0"
        assert result.experiment_protocol_version == "1.0"
        assert (result.independent_evaluation["frozen_enhanced"]["heldout_manifest"]
                == result.independent_evaluation["differential_evaluation"][
                    "frozen_enhanced"]["heldout_manifest"])
        evidence_types = {row["evidence_type"] for row in result.evidence_store}
        assert {"EXECUTION_TRACE", "BUDGET_CONSUMED"}.issubset(evidence_types)
        api_result = JobResultResponse(job_id="test", **asdict(result))
        assert api_result.mutant_manifest["source_hash"]


if __name__ == "__main__":
    main()
    print("Multi-decision orchestrator assertions passed: 20")
