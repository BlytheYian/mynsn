"""Protocol and leakage gates for the formal pilot runner."""
from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path

from validation.ifl_integration.real_bug_pilot_registry import PAIRS
from validation.ifl_integration.real_bug_pilot_runner import (
    FrozenSuite, GenerationPhaseContext, RealBugPilotRunner, ReplayPhaseContext,
    MethodNoValidBaseline, freeze_suite, validate_manifest,
    protected_source_fingerprint, unexpected_worktree_changes,
)
from validation.ifl_integration.real_bug_pilot_adapters import Observation
from validation.ifl_integration.real_bug_pilot import append_journal, write_abort


ROOT = Path(__file__).resolve().parents[2]
DRAFT = ROOT / "validation/ifl_integration/artifacts/real_bug_pilot_v1/pilot_manifest.draft.json"


def test_registry_has_only_new_pairs() -> None:
    assert set(PAIRS) == {"black-17", "youtube-dl-7", "httpie-3"}
    assert "tqdm-9" not in PAIRS


def test_draft_manifest_cannot_execute() -> None:
    manifest = json.loads(DRAFT.read_text(encoding="utf-8"))
    assert "MANIFEST_NOT_FROZEN" in validate_manifest(manifest, True)


def test_generation_context_has_no_buggy_handle() -> None:
    assert "buggy" not in GenerationPhaseContext.__dataclass_fields__
    assert "buggy_adapter" not in GenerationPhaseContext.__dataclass_fields__


def test_replay_requires_frozen_suite() -> None:
    pair = PAIRS["black-17"]
    from validation.ifl_integration.real_bug_pilot_adapters import ContainerAdapter
    try:
        ReplayPhaseContext(pair, ContainerAdapter(pair), ContainerAdapter(pair),
                           FrozenSuite((), (), ""))
    except ValueError:
        pass
    else:
        raise AssertionError("unfrozen suite was accepted")


def test_validate_protocol_does_not_run_methods() -> None:
    result = RealBugPilotRunner(DRAFT).validate_protocol()
    assert result["status"] == "PASS"


def test_black_contract_uses_historical_public_entrypoint() -> None:
    pair = PAIRS["black-17"]
    assert pair.target_callable == "format_str"
    assert pair.input_validator == "python-source-v1"
    assert pair.expected_exceptions == ()


def test_black_validator_uses_pinned_runtime_contract() -> None:
    from validation.ifl_integration.real_bug_pilot_adapters import ContainerAdapter
    adapter = ContainerAdapter(PAIRS["black-17"])
    trace = adapter.contract_trace()
    assert trace["target_callable"] == "black.format_str"
    assert trace["line_length"] == 88
    assert trace["expected_exceptions"] == []
    assert trace["validator_runtime_image"] == PAIRS["black-17"].image_digest


class FakeAdapter:
    def __init__(self, observation: Observation, valid: bool = True) -> None:
        self.observation = observation
        self.valid = valid

    def input_valid(self, _case: dict) -> bool:
        return self.valid

    def execute(self, _version: str, _case: dict) -> Observation:
        return self.observation


def test_no_valid_fixed_candidate_is_method_failure() -> None:
    pair = PAIRS["black-17"]
    context = GenerationPhaseContext(pair, FakeAdapter(
        Observation("exception", None, "SyntaxError", "", "", 1, 0.0), valid=False
    ), 0, {})
    try:
        freeze_suite(context, [{"content": "'"}])
    except MethodNoValidBaseline as exc:
        assert str(exc) == "METHOD_NO_VALID_BASELINE"
    else:
        raise AssertionError("method failure was accepted")


def test_expected_exception_requires_contract_allowlist() -> None:
    observation = Observation("exception", None, "ExpectedError", "", "", 1, 0.0)
    base = PAIRS["black-17"]
    denied = GenerationPhaseContext(base, FakeAdapter(observation), 0, {})
    try:
        freeze_suite(denied, [{"content": ""}])
    except RuntimeError as exc:
        assert str(exc) == "CONTRACT_ERROR:UNEXPECTED_FIXED_EXCEPTION:ExpectedError"
    else:
        raise AssertionError("unlisted exception was accepted")
    allowed_pair = replace(base, expected_exceptions=("ExpectedError",))
    accepted = freeze_suite(GenerationPhaseContext(allowed_pair, FakeAdapter(observation), 0, {}),
                            [{"content": ""}])
    assert accepted.assertions[0]["oracle_kind"] == "EXPECTED_EXCEPTION"


def test_journal_is_append_only() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "journal.jsonl"
        append_journal(path, {"event": "SEED_STARTED", "seed": 0})
        append_journal(path, {"event": "SEED_FINISHED", "seed": 0})
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        assert [row["event"] for row in rows] == ["SEED_STARTED", "SEED_FINISHED"]


def _temporary_repository() -> tuple[tempfile.TemporaryDirectory, Path]:
    temporary = tempfile.TemporaryDirectory()
    root = Path(temporary.name)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "pilot@example.invalid"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Pilot Test"], cwd=root, check=True)
    (root / "source.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "manifest.json").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=root, check=True)
    return temporary, root


def test_pre_existing_source_dirty_is_rejected() -> None:
    temporary, root = _temporary_repository()
    try:
        (root / "source.py").write_text("VALUE = 2\n", encoding="utf-8")
        assert "source.py" in unexpected_worktree_changes(root)
    finally:
        temporary.cleanup()


def test_pre_existing_manifest_dirty_is_rejected() -> None:
    temporary, root = _temporary_repository()
    try:
        (root / "manifest.json").write_text('{"changed": true}\n', encoding="utf-8")
        assert "manifest.json" in unexpected_worktree_changes(root)
    finally:
        temporary.cleanup()


def test_runner_journal_does_not_trigger_dirty() -> None:
    temporary, root = _temporary_repository()
    try:
        output = root / "run-output"
        output.mkdir()
        (output / "execution.journal.jsonl").write_text("test\n", encoding="utf-8")
        assert unexpected_worktree_changes(root, output) == []
    finally:
        temporary.cleanup()


def test_runner_reports_do_not_trigger_dirty() -> None:
    temporary, root = _temporary_repository()
    try:
        output = root / "run-output"
        output.mkdir()
        for name in ("per_seed.csv", "per_pair.json", "aggregate.json", "report.md", "abort.json"):
            (output / name).write_text("test\n", encoding="utf-8")
        assert unexpected_worktree_changes(root, output) == []
    finally:
        temporary.cleanup()


def test_protected_source_change_is_detected() -> None:
    temporary, root = _temporary_repository()
    try:
        before = protected_source_fingerprint(root)
        (root / "source.py").write_text("VALUE = 3\n", encoding="utf-8")
        assert protected_source_fingerprint(root) != before
    finally:
        temporary.cleanup()


def test_unknown_file_outside_output_is_rejected() -> None:
    temporary, root = _temporary_repository()
    try:
        output = root / "run-output"
        output.mkdir()
        (root / "unknown.tmp").write_text("unexpected\n", encoding="utf-8")
        assert "unknown.tmp" in unexpected_worktree_changes(root, output)
    finally:
        temporary.cleanup()


def test_batch_abort_writes_json_and_markdown() -> None:
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory)
        write_abort(output, "canary", 4, 3, RuntimeError("failure detail"))
        record = json.loads((output / "abort.json").read_text(encoding="utf-8"))
        assert record["completed_runs"] == 3
        assert record["error"] == "failure detail"
        assert "ABORTED_INFRASTRUCTURE" in (output / "report.md").read_text(encoding="utf-8")


def main() -> None:
    test_registry_has_only_new_pairs()
    test_draft_manifest_cannot_execute()
    test_generation_context_has_no_buggy_handle()
    test_replay_requires_frozen_suite()
    test_validate_protocol_does_not_run_methods()
    test_black_contract_uses_historical_public_entrypoint()
    test_black_validator_uses_pinned_runtime_contract()
    test_no_valid_fixed_candidate_is_method_failure()
    test_expected_exception_requires_contract_allowlist()
    test_journal_is_append_only()
    test_pre_existing_source_dirty_is_rejected()
    test_pre_existing_manifest_dirty_is_rejected()
    test_runner_journal_does_not_trigger_dirty()
    test_runner_reports_do_not_trigger_dirty()
    test_protected_source_change_is_detected()
    test_unknown_file_outside_output_is_rejected()
    test_batch_abort_writes_json_and_markdown()
    print("Real Bug Pilot runner assertions passed: 17")


if __name__ == "__main__":
    main()
