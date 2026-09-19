"""Single acceptance vocabulary for Loop B execution evidence."""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class EvidenceVerdict:
    accepted: bool
    evidence_type: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class EvidenceGate:
    @staticmethod
    def kills(original: tuple[str, str, str], mutant: tuple[str, str, str]) -> bool:
        return original != mutant

    @staticmethod
    def output_boundary(status: str, valid: bool) -> str:
        if not valid:
            return "outside_domain"
        return "accepted" if status == "return" else "oracle_exception"

    @staticmethod
    def evaluate_candidate(*, in_domain: bool, original: tuple[str, str, str],
                           replay: tuple[str, str, str], duplicate: bool,
                           mutant: tuple[str, str, str] | None = None,
                           adds_pair: bool = False, adds_state: bool = False,
                           output_different: bool = False,
                           mutant_sensitive: bool = False,
                           regression_assertion_valid: bool = False,
                           spec_oracle_killed: bool = False) -> EvidenceVerdict:
        if not in_domain:
            return EvidenceVerdict(False, "UNSUPPORTED", "input_outside_domain")
        if original[0] != "return":
            return EvidenceVerdict(False, "ORACLE_UNKNOWN", "original_execution_not_pass")
        if original != replay:
            return EvidenceVerdict(False, "UNSUPPORTED", "nondeterministic_replay")
        if duplicate:
            return EvidenceVerdict(False, "NO_NEW_EVIDENCE", "duplicate_candidate")
        if adds_pair:
            return EvidenceVerdict(True, "STRUCTURAL_GAIN", "new_independence_pair")
        if adds_state:
            return EvidenceVerdict(True, "STRUCTURAL_GAIN", "new_state_combination")
        if mutant is not None and original != mutant:
            if spec_oracle_killed:
                return EvidenceVerdict(True, "SPEC_ORACLE_KILLED", "mutant_oracle_failure")
            if regression_assertion_valid:
                return EvidenceVerdict(True, "REGRESSION_ORACLE_KILLED",
                                       "stable_original_snapshot_rejects_mutant")
            return EvidenceVerdict(False, "OUTPUT_DIFFERENT", "original_mutant_output_difference")
        if output_different:
            return EvidenceVerdict(False, "OUTPUT_DIFFERENT", "observable_output_difference")
        if mutant_sensitive:
            return EvidenceVerdict(False, "MUTANT_SENSITIVE", "predicate_xor_witness")
        return EvidenceVerdict(False, "NO_NEW_EVIDENCE", "valid_without_new_evidence")
