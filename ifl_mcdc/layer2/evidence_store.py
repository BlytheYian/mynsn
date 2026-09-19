"""Candidate, pair, and evidence records shared by Loop A and Loop B."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Callable

from ifl_mcdc.models.coverage_matrix import MCDCMatrix
from ifl_mcdc.models.probe_record import ProbeLog


def case_key(case: dict[str, object]) -> str:
    public = {key: value for key, value in case.items() if not key.startswith("__")}
    return json.dumps(public, ensure_ascii=False, sort_keys=True, default=repr)


@dataclass
class CandidateRecord:
    test_id: str
    case: dict[str, object]
    source: str
    target_gap: str = ""
    strategy: str = ""
    selection_reason: str = ""
    attempt: int = 0
    consumed_budget: int = 0
    outcome: str = "executed"


@dataclass
class EvidenceRecord:
    evidence_type: str
    test_ids: list[str]
    obligation_id: str = ""
    mutant_id: str = ""
    details: dict[str, object] = field(default_factory=dict)


class CandidatePool:
    def __init__(self) -> None:
        self._records: list[CandidateRecord] = []
        self._keys: set[str] = set()

    def add(self, record: CandidateRecord) -> bool:
        key = case_key(record.case)
        duplicate = key in self._keys
        self._records.append(record)
        self._keys.add(key)
        return not duplicate

    def contains(self, case: dict[str, object]) -> bool:
        return case_key(case) in self._keys

    def to_list(self) -> list[dict[str, object]]:
        return [asdict(record) for record in self._records]


class EvidenceStore:
    def __init__(self) -> None:
        self.records: list[EvidenceRecord] = []

    def add(self, evidence_type: str, test_ids: list[str], **kwargs: object) -> None:
        self.records.append(EvidenceRecord(evidence_type, test_ids, **kwargs))

    def to_list(self) -> list[dict[str, object]]:
        return [asdict(record) for record in self.records]


@dataclass(frozen=True)
class PairMatch:
    obligation_id: str
    decision_id: str
    condition_id: str
    direction: str
    test_ids: tuple[str, str]


class IndependencePairMatcher:
    """Find strict unique-cause pairs; missing short-circuit operands are unsupported."""

    @staticmethod
    def find(matrices: list[MCDCMatrix], log: ProbeLog,
             replay_ok: Callable[[str], bool] | None = None) -> list[PairMatch]:
        test_ids = list(dict.fromkeys(record.test_id for record in log.records))
        matches: list[PairMatch] = []
        seen: set[tuple[str, str]] = set()
        for matrix in matrices:
            conditions = matrix.condition_set.conditions
            for left_index, left_id in enumerate(test_ids):
                left = {row.cond_id: row for row in log.get_by_test(left_id)}
                for right_id in test_ids[left_index + 1:]:
                    right = {row.cond_id: row for row in log.get_by_test(right_id)}
                    if replay_ok and (not replay_ok(left_id) or not replay_ok(right_id)):
                        continue
                    if any(cond.cond_id not in left or cond.cond_id not in right for cond in conditions):
                        continue
                    first = conditions[0].cond_id
                    if left[first].decision == right[first].decision:
                        continue
                    changed = [cond for cond in conditions
                               if left[cond.cond_id].value != right[cond.cond_id].value]
                    if len(changed) != 1:
                        continue
                    condition = changed[0]
                    direction = "F2T" if not left[condition.cond_id].value else "T2F"
                    for flip in (direction, "T2F" if direction == "F2T" else "F2T"):
                        key = (condition.cond_id, flip)
                        if key in seen:
                            continue
                        seen.add(key)
                        matches.append(PairMatch(
                            obligation_id=f"{condition.cond_id}_{flip}",
                            decision_id=matrix.condition_set.decision_id,
                            condition_id=condition.cond_id,
                            direction=flip,
                            test_ids=(left_id, right_id),
                        ))
        return matches


@dataclass
class BudgetController:
    max_candidate_executions: int
    max_accepted_tests: int
    max_no_progress_attempts: int
    candidate_executions: int = 0
    accepted_tests: int = 0
    no_progress_attempts: int = 0
    stop_reason: str = ""

    def can_execute(self) -> bool:
        if self.max_candidate_executions and self.candidate_executions >= self.max_candidate_executions:
            self.stop_reason = "candidate_budget_exhausted"
            return False
        if self.max_accepted_tests and self.accepted_tests >= self.max_accepted_tests:
            self.stop_reason = "accepted_suite_budget_exhausted"
            return False
        if self.max_no_progress_attempts and self.no_progress_attempts >= self.max_no_progress_attempts:
            self.stop_reason = "no_progress"
            return False
        return True

    def executed(self) -> None:
        self.candidate_executions += 1

    def progress(self, accepted: bool) -> None:
        if accepted:
            self.accepted_tests += 1
            self.no_progress_attempts = 0
        else:
            self.no_progress_attempts += 1

    def snapshot(self) -> dict[str, object]:
        return asdict(self)
