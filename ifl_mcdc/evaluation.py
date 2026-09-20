"""Independent baseline-versus-enhanced held-out evaluation."""
from __future__ import annotations

import hashlib
import json
import platform
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass

from ifl_mcdc.layer2.mutation_loop import Mutant


def test_identity_payload(case: dict[str, object]) -> dict:
    return {"input": {k:v for k,v in case.items() if not k.startswith("__")},
            "oracle": case.get("__oracle"), "target_evidence": case.get("__target_evidence")}


def test_identity(case: dict[str, object]) -> str:
    payload = json.dumps(test_identity_payload(case), ensure_ascii=False, sort_keys=True, default=repr)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def suite_hash(suite: list[dict[str, object]]) -> str:
    payload = json.dumps([test_identity_payload(c) for c in suite], ensure_ascii=False, sort_keys=True, default=repr)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class FrozenSuiteSnapshot:
    name: str
    test_cases: tuple[dict[str, object], ...]
    source_hash: str
    suite_hash: str
    oracle_version: str
    environment: dict[str, str]
    heldout_manifest: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        row = asdict(self)
        row["test_cases"] = list(self.test_cases)
        return row


def freeze_suite(name: str, suite: list[dict[str, object]], *, source_hash: str,
                 oracle_version: str, heldout_manifest: dict[str, object]) -> FrozenSuiteSnapshot:
    public = tuple({key: value for key, value in case.items() if not key.startswith("__") or key in {"__oracle", "__target_evidence"}}
                   for case in suite)
    return FrozenSuiteSnapshot(
        name=name, test_cases=public, source_hash=source_hash,
        suite_hash=suite_hash(list(public)), oracle_version=oracle_version,
        environment={"python": sys.version.split()[0], "platform": platform.platform()},
        heldout_manifest=heldout_manifest,
    )


def _merge_suite(baseline: list[dict[str, object]],
                 accepted: list[dict[str, object]]) -> list[dict[str, object]]:
    merged = [dict(case) for case in baseline]
    seen = {test_identity(case) for case in merged}
    for case in accepted:
        key = test_identity(case)
        if key not in seen:
            merged.append(dict(case))
            seen.add(key)
    return merged


class DifferentialSuiteMerger:
    @staticmethod
    def merge(baseline: list[dict[str, object]],
              accepted: list[dict[str, object]]) -> list[dict[str, object]]:
        """V0 plus tests with stable observable Original/Mutant differences."""
        return _merge_suite(baseline, accepted)


class OracleConfirmedSuiteMerger:
    @staticmethod
    def merge(baseline: list[dict[str, object]],
              accepted: list[dict[str, object]]) -> list[dict[str, object]]:
        """V0 plus tests confirmed by regression or specification Oracles."""
        return _merge_suite(baseline, accepted)


class IndependentEvaluator:
    """Evaluate frozen suites on held-out mutants without generating candidates."""

    @staticmethod
    def compare(baseline: list[dict[str, object]], enhanced: list[dict[str, object]],
                heldout: list[Mutant], killed: Callable[[Mutant, dict[str, object], str], bool],
                metadata: dict[str, object] | None = None) -> dict[str, object]:
        metadata = metadata or {}
        source_hash = str(metadata.get("source_hash", ""))
        oracle_version = str(metadata.get("oracle_version", "unspecified"))
        heldout_manifest = dict(metadata.get("heldout_manifest", {}))
        baseline_snapshot = freeze_suite(
            "Frozen Baseline V0", baseline, source_hash=source_hash,
            oracle_version=oracle_version, heldout_manifest=heldout_manifest,
        )
        enhanced_snapshot = freeze_suite(
            "Frozen Enhanced V1", enhanced, source_hash=source_hash,
            oracle_version=oracle_version, heldout_manifest=heldout_manifest,
        )
        baseline_keys = {json.dumps(case, sort_keys=True, default=repr)
                         for case in baseline_snapshot.test_cases}
        enhanced_keys = {json.dumps(case, sort_keys=True, default=repr)
                         for case in enhanced_snapshot.test_cases}
        if not baseline_keys.issubset(enhanced_keys):
            raise ValueError("Enhanced Suite V1 must contain every Baseline V0 test")
        baseline_kills: list[str] = []
        enhanced_kills: list[str] = []
        rows: list[dict[str, object]] = []
        for mutant in heldout:
            killed_by_baseline = any(killed(mutant, case, "baseline") for case in baseline)
            killed_by_enhanced = any(killed(mutant, case, "enhanced") for case in enhanced)
            if killed_by_baseline:
                baseline_kills.append(mutant.mutant_id)
            if killed_by_enhanced:
                enhanced_kills.append(mutant.mutant_id)
            rows.append({"mutant_id": mutant.mutant_id,
                         "baseline_killed": killed_by_baseline,
                         "enhanced_killed": killed_by_enhanced})
        return {
            "baseline_heldout_kills": len(baseline_kills),
            "enhanced_heldout_kills": len(enhanced_kills),
            "incremental_heldout_kills": len(set(enhanced_kills) - set(baseline_kills)),
            "heldout_total": len(heldout),
            "baseline_suite_size": len(baseline),
            "enhanced_suite_size": len(enhanced),
            "baseline_suite_hash": suite_hash(baseline),
            "enhanced_suite_hash": suite_hash(enhanced),
            "frozen_baseline": baseline_snapshot.to_dict(),
            "frozen_enhanced": enhanced_snapshot.to_dict(),
            "enhanced_contains_baseline": True,
            "replay_status": "complete",
            "heldout": rows,
            **metadata,
        }
