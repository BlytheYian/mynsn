"""Integration contract for the MyNSN-facing Loop B v3 facade."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import LLMBackend
from ifl_mcdc.mutation_feedback_module import MutationFeedbackIFLModule
from ifl_mcdc.orchestrator import IFLResult


SOURCE = """def classify(x):
    if x < 10:
        return 'low'
    return 'high'
"""


class BoundaryBackend(LLMBackend):
    model = "module-test-backend"

    def __init__(self) -> None:
        self.last_usage = None

    def complete(self, prompt: str, max_tokens: int = 512) -> str:
        self.last_usage = {"prompt_tokens": 1, "completion_tokens": 1}
        return json.dumps({"candidates": [{"input": {"x": 10}}]})


class _LoopAStub:
    def __init__(self, config: IFLConfig) -> None:
        self.config = config

    def run(self, path: str | Path) -> IFLResult:
        return IFLResult(
            converged=True, final_coverage=1.0,
            test_suite=[{"x": 9}, {"x": 11}], iteration_count=1,
            total_tokens=0, infeasible_paths=[], loss_history=[],
        )


def test_module_keeps_loop_a_and_adds_replayable_v3_oracle() -> None:
    import ifl_mcdc.mutation_feedback_module as module

    original = module.IFLOrchestrator
    module.IFLOrchestrator = _LoopAStub
    try:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "subject.py"
            path.write_text(SOURCE, encoding="utf-8")
            config = IFLConfig(
                func_name="classify", func_signature="classify(x)",
                domain_types={"x": "int"}, domain_bounds={"x": [0, 20]},
                loop_b_enabled=True, loop_b_strategy="mutation_feedback_llm",
                loop_b_guidance_mutants=1, loop_b_heldout_mutants=0,
                loop_b_candidate_budget=3, loop_b_feedback_attempt_budget=2,
                max_no_progress_attempts=2,
            )
            result = MutationFeedbackIFLModule(config, BoundaryBackend()).run(path)
    finally:
        module.IFLOrchestrator = original

    assert result.loop_b_evidence["strategy"] == "mutation_feedback_llm"
    assert result.loop_b_evidence["accepted_count"] == 1
    assert result.loop_b_evidence["suite_changed"] is True
    assert len(result.enhanced_suite) == 3
    accepted = result.enhanced_suite[-1]
    assert accepted["x"] == 10
    assert accepted["__oracle"]["expected_value_repr"] == "'high'"
    assert accepted["__target_evidence"]["mutant_id"] == "M1"


def main() -> None:
    test_module_keeps_loop_a_and_adds_replayable_v3_oracle()
    print("Mutation feedback module assertions passed: 1")


if __name__ == "__main__":
    main()
