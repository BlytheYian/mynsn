"""Regression checks for multi-decision planning and fair held-out evaluation."""
from ifl_mcdc.evaluation import (
    DifferentialSuiteMerger,
    IndependentEvaluator,
    OracleConfirmedSuiteMerger,
)
from ifl_mcdc.layer1.ast_parser import ASTParser
from ifl_mcdc.layer2.evidence_gate import EvidenceGate
from ifl_mcdc.layer2.evidence_store import BudgetController, IndependencePairMatcher
from ifl_mcdc.layer2.candidate_planner import CandidatePlanner
from ifl_mcdc.layer2.mutant_registry import split_mutants
from ifl_mcdc.layer2.mutation_loop import build_mutants
from ifl_mcdc.layer2.obligation_planner import MultiDecisionObligationPlanner
from ifl_mcdc.models.coverage_matrix import MCDCMatrix
from ifl_mcdc.models.probe_record import ProbeLog, ProbeRecord


def main() -> None:
    source = """def target(x, y):
    if x > 0:
        x = 1
    if y > 0:
        return x + 1
    return x - 1
"""
    parser = ASTParser()
    decisions = parser.parse_source(source)
    matrices = [MCDCMatrix(item.condition_set) for item in decisions]
    planner = MultiDecisionObligationPlanner("target", decisions)
    assert len(planner.obligations) == 4
    planner.mark_unsupported(decisions[0].condition_set.conditions[0].cond_id, "test")
    matrices[1].mark_infeasible(decisions[1].condition_set.conditions[0].cond_id, "F2T")
    statuses = {row["obligation_id"]: row["status"] for row in planner.snapshot(matrices)}
    assert statuses["D1.c1_F2T"] == "unsupported"
    assert statuses["D2.c1_F2T"] == "infeasible"

    log = ProbeLog()
    values = {
        "A": ((False, False), (False, False)),
        "B": ((True, True), (False, False)),
        "C": ((False, False), (True, True)),
    }
    for test_id, ((x_value, x_decision), (y_value, y_decision)) in values.items():
        log.append(ProbeRecord(test_id, decisions[0].condition_set.conditions[0].cond_id,
                               x_value, x_decision))
        log.append(ProbeRecord(test_id, decisions[1].condition_set.conditions[0].cond_id,
                               y_value, y_decision))
    pairs = IndependencePairMatcher.find(matrices, log, lambda _: True)
    assert {item.decision_id for item in pairs} == {item.node_id for item in decisions}
    assert len(pairs) == 4

    mutants = build_mutants(source, 2)
    guidance, heldout, first = split_mutants(source, mutants, 1, 1, 17)
    _, _, second = split_mutants(source, mutants, 1, 1, 17)
    assert first == second
    assert {item.mutant_id for item in guidance}.isdisjoint(
        item.mutant_id for item in heldout
    )
    targeted = CandidatePlanner.mutation_targeted_cases({"x": 9}, {"x": 10})
    assert [case["x"] for case in targeted] == [10, 9, 11]

    pass_outcome = ("return", "1", "")
    fail_outcome = ("exception", "", "ValueError")
    verdict = EvidenceGate.evaluate_candidate(
        in_domain=True, original=pass_outcome, replay=pass_outcome,
        duplicate=False, mutant=fail_outcome, spec_oracle_killed=True,
    )
    assert verdict.accepted and verdict.evidence_type == "SPEC_ORACLE_KILLED"
    output_verdict = EvidenceGate.evaluate_candidate(
        in_domain=True, original=pass_outcome, replay=pass_outcome,
        duplicate=False, mutant=("return", "2", ""),
    )
    assert not output_verdict.accepted and output_verdict.evidence_type == "OUTPUT_DIFFERENT"
    regression_verdict = EvidenceGate.evaluate_candidate(
        in_domain=True, original=pass_outcome, replay=pass_outcome,
        duplicate=False, mutant=("return", "2", ""),
        regression_assertion_valid=True,
    )
    assert (regression_verdict.accepted
            and regression_verdict.evidence_type == "REGRESSION_ORACLE_KILLED")

    baseline = [{"x": 0}]
    output_different = [{"x": 1}]
    oracle_confirmed = [{"x": 2}]
    differential_suite = DifferentialSuiteMerger.merge(baseline, output_different)
    oracle_suite = OracleConfirmedSuiteMerger.merge(baseline, oracle_confirmed)
    assert {case["x"] for case in differential_suite} == {0, 1}
    assert {case["x"] for case in oracle_suite} == {0, 2}

    result = IndependentEvaluator.compare(
        [{"x": 0}], [{"x": 0}, {"x": 1}], heldout,
        lambda _mutant, case, _phase: case["x"] == 1,
    )
    assert result["baseline_heldout_kills"] == 0
    assert result["incremental_heldout_kills"] == len(heldout)
    assert result["enhanced_contains_baseline"] is True
    assert result["frozen_enhanced"]["test_cases"][:1] == [{"x": 0}]

    budget = BudgetController(2, 1, 2)
    assert budget.can_execute()
    budget.executed()
    budget.progress(False)
    budget.executed()
    budget.progress(False)
    assert not budget.can_execute() and budget.stop_reason == "candidate_budget_exhausted"


if __name__ == "__main__":
    main()
    print("Evidence-architecture assertions passed: 20")
