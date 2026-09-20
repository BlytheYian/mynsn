"""Regression check: Loop B accepts only a guidance-mutant-killing test."""
import random
import tempfile
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer2.candidate_planner import CandidatePlanner
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator


def main():
    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / "subject.py"
        source.write_text(
            "def target(x):\n"
            "    if x > 0:\n"
            "        return 'positive'\n"
            "    return 'nonpositive'\n",
            encoding="utf-8",
        )
        config = IFLConfig(
            _env_file=None, func_name="target", domain_types={"x": "int"},
            domain_bounds={"x": [-1, 1]}, loop_b_enabled=True,
            loop_b_guidance_mutants=1, loop_b_heldout_mutants=0,
            loop_b_candidate_budget=12, llm_retry_delay=0,
        )
        subject = IFLOrchestrator(config, MockLLMBackend([]))
        decisions, module, log = subject._prepare(source)
        random.seed(7)
        suite = [{"x": -1, "__source": "baseline"}]
        evidence = subject._run_loop_b(source, module, log, decisions[0], suite, [])
        assert evidence["accepted_count"] == 1, evidence
        assert suite[-1]["x"] == 0
        assert evidence["evidence_counts"]["REGRESSION_ORACLE_KILLED"] == 1
        assert evidence["evidence_counts"]["OUTPUT_DIFFERENT"] == 1
        assert evidence["fault_revelation_count"] == 1
        assert evidence["oracle_assertions"][0]["oracle_kind"] == "original_output_snapshot"
        assert evidence["manifest"]["guidance_mutant_ids"] == ["M1"]
        assert evidence["independent_evaluation"]["baseline_suite_size"] == 1
        assert evidence["budget"]["candidate_executions"] == 1
        assert CandidatePlanner.guidance_candidates(
            suite, {"x": 0}, 0, lambda: {"x": 1}
        ) == []

        result = IFLOrchestrator(config, MockLLMBackend([])).run(source)
        heldout = result.heldout_mutation_evaluation
        assert heldout["status"] == "NOT_EVALUATED"
        assert heldout["reason"] == "NO_VALID_HELDOUT_FAULT_SET"
        assert heldout["total_valid_mutants"] is None
        assert heldout["baseline_killed"] is None


if __name__ == "__main__":
    main()
    print("Loop B assertions passed: 14")
