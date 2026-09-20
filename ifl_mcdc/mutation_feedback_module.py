"""Public IFL module entry point for Loop A plus Mutation Feedback Loop B v3.

The module is intentionally a facade: it reuses the frozen Loop A
orchestrator and the existing v3 strategy without changing either method.
It is suitable for deterministic Python functions whose arguments are fully
described by :class:`IFLConfig`'s input contract.
"""
from __future__ import annotations

import dataclasses
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.evaluation import OracleConfirmedSuiteMerger, suite_hash
from ifl_mcdc.exceptions import CancelledError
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


class _EmittingOrchestrator(IFLOrchestrator):
    """IFLOrchestrator 的最小掛勾子類別，把 Loop A 的視覺化事件轉發出去。

    MutationFeedbackIFLModule 過去是直接 `IFLOrchestrator(...).run(...)`，
    base class 的 `_on_visualization_event` 預設不做事，所以 Loop B 開啟時，
    連 Loop A 那段（前端 Layer 1/2/3 管線動畫本來就看得到的部分）也完全沒有
    任何事件——不是只有 Loop B 沒接，是整個 job 從頭到尾都是黑箱。
    """

    def __init__(
        self,
        config: IFLConfig,
        on_visualization_event: Callable[[dict], None] | None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        super().__init__(config)
        self._emit_cb = on_visualization_event
        self._cancel_event = cancel_event

    def _on_visualization_event(self, event: dict) -> None:
        if self._emit_cb:
            self._emit_cb(event)

    def _run_test(self, module, test_case, log):  # type: ignore[override]
        test_id = super()._run_test(module, test_case, log)
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise CancelledError("job cancelled by client (loop a, inside loop b run)")
        return test_id


class MutationFeedbackIFLModule:
    """Run strict MC/DC Loop A then bounded mutation-feedback Loop B v3.

    Held-out mutants are deliberately split but never provided to an LLM
    prompt or used to choose candidates. They are returned only as manifest
    metadata; independent evaluation remains a caller-owned operation.
    """

    def __init__(
        self,
        config: IFLConfig,
        backend: LLMBackend | None = None,
        on_visualization_event: Callable[[dict], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self.config = config
        self.backend = backend or config.llm_backend
        self.on_visualization_event = on_visualization_event
        self.cancel_event = cancel_event

    def _check_cancelled(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise CancelledError("job cancelled by client (loop b)")

    def _emit(self, event_type: str, **payload: object) -> None:
        if self.on_visualization_event:
            self.on_visualization_event({
                "event_type": event_type, "layer": None, "stage": "mutation_feedback",
                "payload": payload,
            })

    def run(self, source_path: str | Path) -> MutationFeedbackModuleResult:
        source_path = Path(source_path)
        source = source_path.read_text(encoding="utf-8")
        loop_a_config = self.config.model_copy(update={"loop_b_enabled": False})
        loop_a = _EmittingOrchestrator(
            loop_a_config, self.on_visualization_event, self.cancel_event
        ).run(source_path)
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
        total_guidance = len(guidance)

        for index, mutant in enumerate(guidance, 1):
            self._check_cancelled()
            self._emit(
                "mutant_selected", mutant_id=mutant.mutant_id,
                operator=mutant.operator_id or mutant.operator,
                decision_id=mutant.mapped_decision_id, condition_id=mutant.mapped_condition_id,
                index=index, total=total_guidance,
            )
            baseline_killed = self._suite_kills(source, mutant, baseline)
            row: dict[str, object] = {
                "mutant_id": mutant.mutant_id,
                "operator": mutant.operator_id or mutant.operator,
                "mapping_status": mutant.mapping_status,
                # decision_id/condition_id 讓前端「測試報告」的缺口表格能直接
                # 用 condition_id 對回這個 mutant，判斷該條件是否被 Loop B
                # 補強過（不用另外去解析 visualization_events 反推）。
                "decision_id": mutant.mapped_decision_id,
                "condition_id": mutant.mapped_condition_id,
                "baseline_killed": baseline_killed,
                "accepted_test": None,
            }
            if baseline_killed:
                row["stop_reason"] = "BASELINE_ALREADY_KILLS_GUIDANCE_MUTANT"
                self._emit("mutant_skipped", mutant_id=mutant.mutant_id, reason=row["stop_reason"])
                guidance_rows.append(row)
                continue
            if budget_left <= 0:
                row["stop_reason"] = "CANDIDATE_BUDGET_EXHAUSTED"
                self._emit("mutant_skipped", mutant_id=mutant.mutant_id, reason=row["stop_reason"])
                guidance_rows.append(row)
                continue
            if mutant.mapping_status != "MAPPED":
                row["stop_reason"] = "UNMAPPED_MUTANT"
                self._emit("mutant_skipped", mutant_id=mutant.mutant_id, reason=row["stop_reason"])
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
                on_event=self.on_visualization_event,
                cancel_event=self.cancel_event,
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
            self._emit(
                "mutant_resolved", mutant_id=mutant.mutant_id, status=result.status,
                stopping_reason=result.stopping_reason, llm_calls=result.llm_calls,
                candidates_evaluated=result.candidates_evaluated,
            )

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
        from ifl_mcdc.layer2.mutation_feedback import execute_source, execute_source_traced

        for case in suite:
            case = dict(case)
            original, exec_lines = execute_source_traced(source, self.config.func_name, case)
            # 用既有測試套件檢查是否已經殺死這個 mutant 時，也一併發出
            # test_executed，讓 Loop B 頁面在「檢查基準套件」這段（還沒進到 LLM
            # 攻防之前）也看得到藍色掃描，不是只有候選案例評估階段才有。
            self._emit("test_executed", test_id=f"BL{uuid.uuid4().hex[:8]}",
                       mutant_id=mutant.mutant_id, inputs=case, executed_lines=exec_lines,
                       result=original[2] if original[0] == "return" else None)
            mutated = execute_source(mutant.source, self.config.func_name, case)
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
