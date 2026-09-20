"""Public IFL module entry point for Loop A plus Mutation Feedback Loop B v3.

The module is intentionally a facade: it reuses the frozen Loop A
orchestrator and the existing v3 strategy without changing either method.
It is suitable for deterministic Python functions whose arguments are fully
described by :class:`IFLConfig`'s input contract.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.evaluation import OracleConfirmedSuiteMerger, suite_hash
from ifl_mcdc.layer1.ast_parser import ASTParser
from ifl_mcdc.layer2.mutation_feedback import (
    MutationFeedbackConfig,
    MutationFeedbackStrategy,
    SurvivingMutantWorkItem,
    source_diff,
)
from ifl_mcdc.layer2.mutation_loop import Mutant, build_predicate_registry
from ifl_mcdc.layer2.mutant_registry import split_mutants
from ifl_mcdc.layer2.predicate_operators import InputContract
from ifl_mcdc.layer3.llm_sampler import LLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator, IFLResult


@dataclass
class MutationFeedbackModuleResult:
    """A serialisable result returned to MyNSN and the HTTP API."""

    loop_a: IFLResult
    enhanced_suite: list[dict[str, object]]
    loop_b_evidence: dict[str, object]

    def to_api_dict(self) -> dict[str, object]:
        row = dataclasses.asdict(self.loop_a)
        row["test_suite"] = self.enhanced_suite
        row["accepted_suite"] = self.enhanced_suite
        row["enhanced_oracle_suite"] = self.enhanced_suite
        row["loop_b_evidence"] = self.loop_b_evidence
        row["oracle_assertions"] = list(self.loop_b_evidence["oracle_assertions"])
        row["mutant_manifest"] = dict(self.loop_b_evidence["manifest"])
        row["architecture_version"] = "3.0"
        return row


class MutationFeedbackIFLModule:
    """Run strict MC/DC Loop A then bounded mutation-feedback Loop B v3.

    Held-out mutants are deliberately split but never provided to an LLM
    prompt or used to choose candidates. They are returned only as manifest
    metadata; independent evaluation remains a caller-owned operation.
    """

    def __init__(self, config: IFLConfig, backend: LLMBackend | None = None) -> None:
        self.config = config
        self.backend = backend or config.llm_backend

    def run(self, source_path: str | Path) -> MutationFeedbackModuleResult:
        source_path = Path(source_path)
        source = source_path.read_text(encoding="utf-8")
        loop_a_config = self.config.model_copy(update={"loop_b_enabled": False})
        loop_a = IFLOrchestrator(loop_a_config).run(source_path)
        baseline = [self._public(case) for case in loop_a.test_suite]
        contract = InputContract(
            types=dict(self.config.domain_types),
            values=dict(self.config.domain_values),
            bounds=dict(self.config.domain_bounds),
        )
        decisions = ASTParser().parse_file(str(source_path))
        requested = max(0, self.config.loop_b_guidance_mutants) + max(
            0, self.config.loop_b_heldout_mutants
        )
        mutants, predicate_inventory = build_predicate_registry(
            source, decisions, contract, requested, self.config.func_name
        )
        guidance, heldout, manifest = split_mutants(
            source, mutants, max(0, self.config.loop_b_guidance_mutants),
            max(0, self.config.loop_b_heldout_mutants), self.config.random_seed,
        )
        accepted: list[dict[str, object]] = []
        guidance_rows: list[dict[str, object]] = []
        attempts: list[dict[str, object]] = []
        prompts: list[dict[str, object]] = []
        budget_left = max(0, self.config.loop_b_candidate_budget)

        for mutant in guidance:
            baseline_killed = self._suite_kills(source, mutant, baseline)
            row: dict[str, object] = {
                "mutant_id": mutant.mutant_id,
                "operator": mutant.operator_id or mutant.operator,
                "mapping_status": mutant.mapping_status,
                "baseline_killed": baseline_killed,
                "accepted_test": None,
            }
            if baseline_killed:
                row["stop_reason"] = "BASELINE_ALREADY_KILLS_GUIDANCE_MUTANT"
                guidance_rows.append(row)
                continue
            if budget_left <= 0:
                row["stop_reason"] = "CANDIDATE_BUDGET_EXHAUSTED"
                guidance_rows.append(row)
                continue
            if mutant.mapping_status != "MAPPED":
                row["stop_reason"] = "UNMAPPED_MUTANT"
                guidance_rows.append(row)
                continue

            strategy = MutationFeedbackStrategy(
                self.backend,
                MutationFeedbackConfig(
                    per_mutant_attempt_budget=max(1, self.config.loop_b_feedback_attempt_budget),
                    candidate_budget=budget_left,
                    no_progress_limit=max(1, self.config.max_no_progress_attempts),
                    max_tokens=max(1, self.config.loop_b_feedback_max_tokens),
                    temperature=self.config.llm_temperature,
                    seed=self.config.random_seed,
                    feedback_mode=self.config.loop_b_feedback_mode,
                ),
            )
            result = strategy.run(self._work_item(source, mutant, contract), baseline + accepted)
            budget_left -= result.candidates_evaluated
            attempts.extend(result.attempts)
            prompts.extend(result.prompt_records)
            row["stop_reason"] = result.stopping_reason
            row["llm_calls"] = result.llm_calls
            row["candidates_evaluated"] = result.candidates_evaluated
            if result.accepted_tests:
                case = self._accepted_case(result.accepted_tests[0], mutant)
                accepted.append(case)
                row["accepted_test"] = self._public(case)
            guidance_rows.append(row)

        enhanced = OracleConfirmedSuiteMerger.merge(baseline, accepted)
        evidence: dict[str, object] = {
            "enabled": True,
            "strategy": "mutation_feedback_llm",
            "baseline_size": len(baseline),
            "enhanced_size": len(enhanced),
            "baseline_suite_hash": suite_hash(baseline),
            "enhanced_suite_hash": suite_hash(enhanced),
            "suite_changed": suite_hash(baseline) != suite_hash(enhanced),
            "predicate_inventory": predicate_inventory,
            "guidance": guidance_rows,
            "heldout_manifest_only": [mutant.mutant_id for mutant in heldout],
            "manifest": manifest.to_dict(),
            "attempts": attempts,
            "prompt_records": prompts,
            "oracle_assertions": [case["__oracle"] for case in accepted],
            "accepted_count": len(accepted),
            "budget": {
                "candidate_budget": self.config.loop_b_candidate_budget,
                "candidate_executions": self.config.loop_b_candidate_budget - budget_left,
                "remaining_candidate_budget": budget_left,
            },
            "eligibility_status": (
                "GUIDANCE_MUTANTS_AVAILABLE" if guidance else "LOOP_B_NOT_APPLICABLE"
            ),
        }
        return MutationFeedbackModuleResult(loop_a, enhanced, evidence)

    @staticmethod
    def _public(case: dict[str, object]) -> dict[str, object]:
        return {key: value for key, value in case.items() if not key.startswith("__")}

    def _suite_kills(self, source: str, mutant: Mutant,
                     suite: Iterable[dict[str, object]]) -> bool:
        from ifl_mcdc.layer2.mutation_feedback import execute_source

        for case in suite:
            original = execute_source(source, self.config.func_name, dict(case))
            mutated = execute_source(mutant.source, self.config.func_name, dict(case))
            if original[0] == "return" and original != mutated:
                return True
        return False

    def _work_item(self, source: str, mutant: Mutant,
                   contract: InputContract) -> SurvivingMutantWorkItem:
        return SurvivingMutantWorkItem(
            mutant_id=mutant.mutant_id,
            original_source=source,
            mutated_source=mutant.source,
            ast_diff=source_diff(source, mutant.source),
            operator=mutant.operator_id or mutant.operator,
            source_span=mutant.target_source_span,
            function_id=self.config.func_name,
            decision_id=mutant.mapped_decision_id,
            condition_id=mutant.mapped_condition_id,
            input_contract=contract,
        )

    @staticmethod
    def _accepted_case(oracle: dict[str, object], mutant: Mutant) -> dict[str, object]:
        case = dict(oracle["input"])
        case["__oracle"] = {
            "kind": str(oracle["oracle_type"]),
            "expected_status": str(oracle["expected_status"]),
            "expected_value_repr": str(oracle["expected_value_repr"]),
            "expected_exception_type": "",
        }
        case["__target_evidence"] = {
            "mutant_id": mutant.mutant_id,
            "operator_id": mutant.operator_id or mutant.operator,
            "decision_id": mutant.mapped_decision_id,
            "condition_id": mutant.mapped_condition_id,
        }
        return case
