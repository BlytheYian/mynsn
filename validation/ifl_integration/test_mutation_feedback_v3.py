"""Contract tests for the independent Loop B v3 mutation-feedback strategy."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ifl_mcdc.layer2.mutation_feedback import (
    MutationFeedbackConfig,
    MutationFeedbackStrategy,
    SurvivingMutantWorkItem,
    source_diff,
    suite_hash_with_oracle,
)
from ifl_mcdc.layer2.predicate_operators import InputContract
from ifl_mcdc.layer3.llm_sampler import LLMBackend

ROOT = Path(__file__).resolve().parents[2]
ORIGINAL = "def classify(x):\n    if x < 10:\n        return 'low'\n    return 'high'\n"
MUTANT = "def classify(x):\n    if x <= 10:\n        return 'low'\n    return 'high'\n"
BASELINE = [{"x": 9}, {"x": 11}]


class RecordingBackend(LLMBackend):
    model = "recording-llm"

    def __init__(self, responses: list[object]) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []
        self.last_usage = None

    def complete(self, prompt: str, max_tokens: int = 512) -> str:
        self.prompts.append(prompt)
        if not self.responses:
            raise RuntimeError("backend unavailable")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        self.last_usage = {"prompt_tokens": 11, "completion_tokens": 7}
        return str(response)


def _response(x: int) -> str:
    return json.dumps({"candidates": [{"input": {"x": x}}]})


def _item() -> SurvivingMutantWorkItem:
    return SurvivingMutantWorkItem(
        mutant_id="M-boundary", original_source=ORIGINAL, mutated_source=MUTANT,
        ast_diff=source_diff(ORIGINAL, MUTANT), operator="Lt_to_LtE",
        source_span=(2, 7, 2, 13), function_id="classify",
        decision_id="D1", condition_id="C1",
        input_contract=InputContract(types={"x": "int"}, bounds={"x": [0, 20]}),
    )


def test_first_round_kills_mutant() -> None:
    backend = RecordingBackend([_response(10)])
    result = MutationFeedbackStrategy(backend).run(_item(), BASELINE)
    assert result.status == "KILLED"
    assert result.stopping_reason == "MUTANT_KILLED"
    assert result.attempts[0]["evidence_gate_verdict"] == "REGRESSION_ORACLE_KILLED"
    assert result.attempts[0]["rip_evidence_level"] == "PARTIAL_RIP_EVIDENCE"
    assert len(backend.prompts) == 1


def test_second_round_uses_feedback_and_kills() -> None:
    backend = RecordingBackend([_response(8), _response(10)])
    result = MutationFeedbackStrategy(backend).run(_item(), BASELINE)
    assert result.status == "KILLED"
    assert result.llm_calls == 2
    assert result.attempts[0]["gap_classification"] == "REACHED_NOT_INFECTED"
    assert result.attempts[1]["gap_classification"] == "MUTANT_KILLED"
    assert '"x": 8' in backend.prompts[1]
    assert "REACHED_NOT_INFECTED" in backend.prompts[1]


def test_original_failure_is_rejected() -> None:
    source = "def classify(x):\n    raise ValueError('bad')\n"
    item = _item()
    item.original_source = source
    result = MutationFeedbackStrategy(RecordingBackend([_response(10)])).run(item, [])
    assert result.status == "NOT_KILLED"
    assert result.attempts[0]["gap_classification"] == "ORIGINAL_FAILED"
    assert not result.attempts[0]["accepted_to_suite"]


def test_output_difference_without_assertion_is_not_accepted() -> None:
    calls = 0

    def unstable(source: str, function: str, case: dict[str, object]):
        nonlocal calls
        calls += 1
        if source == MUTANT:
            return "return", "str", "'mutant'"
        return ("return", "str", "'first'") if calls == 1 else ("return", "str", "'changed'")

    result = MutationFeedbackStrategy(RecordingBackend([_response(10)]), executor=unstable).run(_item(), [])
    event = result.attempts[0]
    assert event["output_different"] is True
    assert event["assertion_created"] is False
    assert event["evidence_gate_verdict"] == "UNSUPPORTED"
    assert event["accepted_to_suite"] is False


def test_duplicate_candidate_has_no_suite_increment() -> None:
    result = MutationFeedbackStrategy(RecordingBackend([_response(9)])).run(_item(), BASELINE)
    assert result.accepted_tests == []
    assert result.attempts[0]["gap_classification"] == "DUPLICATE"


def test_budget_stops_iteration() -> None:
    config = MutationFeedbackConfig(per_mutant_attempt_budget=5, candidate_budget=1,
                                    no_progress_limit=5)
    result = MutationFeedbackStrategy(RecordingBackend([_response(8), _response(10)]), config).run(
        _item(), BASELINE
    )
    assert result.candidates_evaluated == 1
    assert result.stopping_reason == "CANDIDATE_BUDGET_EXHAUSTED"


def test_heldout_data_never_enters_prompt() -> None:
    item = _item()
    item.previous_evidence.append({"canonical_input": {"x": 8},
                                   "gap_classification": "REACHED_NOT_INFECTED"})
    backend = RecordingBackend([_response(10)])
    MutationFeedbackStrategy(backend).run(item, BASELINE)
    prompt = backend.prompts[0].lower()
    assert "heldout" not in prompt and "held-out" not in prompt
    assert "buggy" not in prompt and "historical" not in prompt


def test_llm_unavailable_fails_clearly_without_fallback() -> None:
    result = MutationFeedbackStrategy(
        RecordingBackend([RuntimeError("offline")])
    ).run(_item(), BASELINE)
    assert result.stopping_reason == "LLM_UNAVAILABLE"
    assert result.candidates_evaluated == 0
    assert result.prompt_records[0]["error"] == "offline"


def test_only_supported_baseline_survivors_enter_queue() -> None:
    item = _item()
    assert item.eligible()
    item.baseline_status = "KILLED"
    assert not item.eligible()
    item.baseline_status = "SURVIVED"
    item.equivalent_status = "EQUIVALENT"
    assert not item.eligible()
    item.equivalent_status = "NOT_KNOWN_EQUIVALENT"
    item.supported = False
    assert not item.eligible()


def test_isolated_development_executor_enforces_timeout() -> None:
    from validation.ifl_integration.mutation_feedback_development import _bounded_outcome

    normal = "def classify(x):\n    return x + 1\n"
    looping = "def classify(x):\n    while True:\n        pass\n"
    assert _bounded_outcome(normal, "classify", {"x": 1}, 5) == ("return", "int", "2")
    assert _bounded_outcome(looping, "classify", {"x": 1}, 1)[0] == "timeout"


def test_isolated_development_executor_preserves_unicode_source() -> None:
    from validation.ifl_integration.mutation_feedback_development import _bounded_outcome

    source = "def classify(x):\n    '''中文測試契約'''\n    return x + 1\n"
    assert _bounded_outcome(source, "classify", {"x": 1}, 5) == ("return", "int", "2")


def test_prompt_response_and_replay_are_traceable() -> None:
    result = MutationFeedbackStrategy(RecordingBackend([_response(10)])).run(_item(), BASELINE)
    record, event = result.prompt_records[0], result.attempts[0]
    assert record["prompt"] and record["raw_response"] and record["parsed_candidates"]
    assert record["model"] == "recording-llm"
    assert record["token_usage"] == {"prompt_tokens": 11, "completion_tokens": 7}
    assert event["original_outcome"] == event["replay_outcome"]


def test_suite_hash_includes_oracle_and_v2_pilot_artifacts_are_unchanged() -> None:
    left = [{"input": {"x": 10}, "oracle_type": "return", "expected_value_repr": "'high'"}]
    right = [{"input": {"x": 10}, "oracle_type": "return", "expected_value_repr": "'low'"}]
    assert suite_hash_with_oracle(left) != suite_hash_with_oracle(right)

    v2 = ROOT / "validation/ifl_integration/artifacts/loop_b_v2_retrospective_rebuild/results"
    checksums = json.loads((v2 / "result_checksums.sha256.json").read_text(encoding="utf-8"))
    for relative, expected in checksums.items():
        assert hashlib.sha256((v2 / relative).read_bytes()).hexdigest() == expected

    pilot = ROOT / "validation/ifl_integration/artifacts/real_bug_pilot_v1_3"
    for line in (pilot / "analysis/raw_results.sha256").read_text(encoding="utf-8").splitlines():
        expected, relative = line.split("  ", 1)
        assert hashlib.sha256((pilot / relative).read_bytes()).hexdigest() == expected


def main() -> None:
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"Loop B v3 contract assertions passed: {len(tests)}")


if __name__ == "__main__":
    main()
