"""Run the two deterministic Loop B v3 end-to-end synthetic fixtures."""
from __future__ import annotations

import argparse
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


class FixtureLLM(LLMBackend):
    model = "synthetic-fixture-llm-adapter"

    def __init__(self, values: list[int]) -> None:
        self.values = list(values)
        self.calls = 0
        self.last_usage = None

    def complete(self, prompt: str, max_tokens: int = 512) -> str:
        self.calls += 1
        value = self.values.pop(0)
        self.last_usage = {"prompt_tokens": len(prompt) // 4,
                           "completion_tokens": 10}
        return json.dumps({"candidates": [{"input": {"x": value}}]})


def _fixture(mutant_id: str) -> SurvivingMutantWorkItem:
    original = "def classify(x):\n    if x < 10:\n        return 'low'\n    return 'high'\n"
    mutant = "def classify(x):\n    if x <= 10:\n        return 'low'\n    return 'high'\n"
    return SurvivingMutantWorkItem(
        mutant_id, original, mutant, source_diff(original, mutant), "Lt_to_LtE",
        (2, 7, 2, 13), "classify", "D1", "C1",
        InputContract(types={"x": "int"}, bounds={"x": [0, 20]}),
    )


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, default=repr) + "\n",
                    encoding="utf-8")


def run(output: Path) -> None:
    if output.exists():
        raise SystemExit("SYNTHETIC_OUTPUT_ALREADY_EXISTS")
    output.mkdir(parents=True)
    baseline = [{"input": {"x": 9}, "oracle_type": "snapshot", "expected": "low"},
                {"input": {"x": 11}, "oracle_type": "snapshot", "expected": "high"}]
    cases = []
    attempt_rows = []
    prompt_rows = []
    for fixture_id, values in (("first_round_kill", [10]),
                               ("second_round_feedback_kill", [8, 10])):
        backend = FixtureLLM(values)
        item = _fixture(fixture_id)
        result = MutationFeedbackStrategy(
            backend, MutationFeedbackConfig(seed=17, no_progress_limit=3)
        ).run(item, [{"x": 9}, {"x": 11}])
        enhanced = baseline + result.accepted_tests
        cases.append({
            "fixture_id": fixture_id, "status": result.status,
            "stopping_reason": result.stopping_reason,
            "llm_adapter_calls": backend.calls,
            "attempts": len(result.attempts),
            "accepted_tests": len(result.accepted_tests),
            "baseline_suite_hash": suite_hash_with_oracle(baseline),
            "enhanced_suite_hash": suite_hash_with_oracle(enhanced),
            "suite_changed": suite_hash_with_oracle(baseline) != suite_hash_with_oracle(enhanced),
            "second_round_feedback_present": (
                len(result.prompt_records) > 1
                and "REACHED_NOT_INFECTED" in str(result.prompt_records[1]["prompt"])
            ),
        })
        attempt_rows.extend({"fixture_id": fixture_id, **row} for row in result.attempts)
        prompt_rows.extend({"fixture_id": fixture_id, **row} for row in result.prompt_records)
    gate_passed = (
        all(row["status"] == "KILLED" and row["suite_changed"] for row in cases)
        and cases[1]["llm_adapter_calls"] == 2
        and cases[1]["second_round_feedback_present"]
    )
    document = {
        "strategy": "mutation_feedback_llm", "study_type": "synthetic development",
        "uses_real_bug_feedback": False, "uses_heldout_feedback": False,
        "gate_passed": gate_passed, "fixtures": cases,
    }
    _write_json(output / "synthetic_end_to_end.json", document)
    with (output / "per_attempt.jsonl").open("w", encoding="utf-8") as stream:
        for row in attempt_rows:
            stream.write(json.dumps(row, ensure_ascii=False, default=repr) + "\n")
    with (output / "prompt_records.jsonl").open("w", encoding="utf-8") as stream:
        for row in prompt_rows:
            stream.write(json.dumps(row, ensure_ascii=False, default=repr) + "\n")
    checksums = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in sorted(output.iterdir()) if path.is_file()}
    _write_json(output / "result_checksums.sha256.json", checksums)
    if not gate_passed:
        raise SystemExit("SYNTHETIC_GATE_FAILED")
    print(json.dumps(document, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    run(parser.parse_args().output)


if __name__ == "__main__":
    main()
