"""Multi-decision obligation inventory and gap selection."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from ifl_mcdc.layer2.gap_analyzer import GapAnalyzer
from ifl_mcdc.models.coverage_matrix import GapEntry, MCDCMatrix
from ifl_mcdc.models.decision_node import DecisionNode


@dataclass(frozen=True)
class Obligation:
    function_id: str
    decision_id: str
    condition_id: str
    obligation_id: str
    source_location: str
    direction: str
    kind: str = "mcdc_pair"


class MultiDecisionObligationPlanner:
    """Keep every decision visible and select the next feasible MC/DC gap."""

    def __init__(self, function_id: str, decisions: list[DecisionNode],
                 output_obligations: list[object] | None = None) -> None:
        self.decisions = list(decisions)
        self._analyzer = GapAnalyzer()
        self._unsupported: dict[str, str] = {}
        self.obligations: list[Obligation] = []
        for decision in decisions:
            for condition in decision.condition_set.conditions:
                for direction in ("F2T", "T2F"):
                    self.obligations.append(Obligation(
                        function_id=function_id,
                        decision_id=decision.node_id,
                        condition_id=condition.cond_id,
                        obligation_id=f"{condition.cond_id}_{direction}",
                        source_location=f"line:{decision.line_no}",
                        direction=direction,
                    ))
        for output in output_obligations or []:
            self.obligations.append(Obligation(
                function_id=function_id,
                decision_id="OUTPUT",
                condition_id=output.obligation_id,
                obligation_id=output.obligation_id,
                source_location=f"line:{output.line_no}",
                direction="boundary",
                kind="output",
            ))

    def mark_unsupported(self, condition_id: str, reason: str) -> None:
        self._unsupported[condition_id] = reason

    def next_gap(self, matrices: list[MCDCMatrix], excluded: set[str] | None = None
                 ) -> tuple[int, GapEntry] | None:
        excluded = excluded or set()
        choices: list[tuple[float, int, GapEntry]] = []
        for index, matrix in enumerate(matrices):
            for gap in self._analyzer.analyze(matrix):
                if gap.condition_id in excluded or gap.condition_id in self._unsupported:
                    continue
                choices.append((gap.estimated_difficulty, index, gap))
        if not choices:
            return None
        _, index, gap = min(choices, key=lambda item: (item[0], item[1], item[2].condition_id,
                                                        item[2].flip_direction))
        return index, gap

    def snapshot(self, matrices: list[MCDCMatrix]) -> list[dict[str, object]]:
        by_decision = {matrix.condition_set.decision_id: matrix for matrix in matrices}
        rows: list[dict[str, object]] = []
        for obligation in self.obligations:
            row = asdict(obligation)
            if obligation.kind == "output":
                row["status"] = "separate_frontier"
            elif obligation.condition_id in self._unsupported:
                row["status"] = "unsupported"
                row["reason"] = self._unsupported[obligation.condition_id]
            else:
                matrix = by_decision[obligation.decision_id]
                key = (obligation.condition_id, obligation.direction)
                row["status"] = (
                    "covered" if key in matrix._covered
                    else "infeasible" if key in matrix._infeasible
                    else "uncovered"
                )
            rows.append(row)
        return rows
