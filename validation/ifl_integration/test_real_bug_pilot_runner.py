"""Protocol and leakage gates for the formal pilot runner."""
from __future__ import annotations

import json
from pathlib import Path

from validation.ifl_integration.real_bug_pilot_registry import PAIRS
from validation.ifl_integration.real_bug_pilot_runner import (
    FrozenSuite, GenerationPhaseContext, RealBugPilotRunner, ReplayPhaseContext,
    validate_manifest,
)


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


def main() -> None:
    test_registry_has_only_new_pairs()
    test_draft_manifest_cannot_execute()
    test_generation_context_has_no_buggy_handle()
    test_replay_requires_frozen_suite()
    test_validate_protocol_does_not_run_methods()
    print("Real Bug Pilot runner assertions passed: 5")


if __name__ == "__main__":
    main()
