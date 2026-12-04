"""MuTAP-style, bounded mutation-feedback strategy for Loop B v3.

This module is deliberately independent from Loop A and Loop B v2.  It turns
one supported guidance survivor into prompts, executes proposed inputs against
the original and mutant, and delegates acceptance to the existing EvidenceGate.
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import json
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Callable, Iterable

from ifl_mcdc.exceptions import CancelledError
from ifl_mcdc.layer2.evidence_gate import EvidenceGate
from ifl_mcdc.layer2.predicate_operators import InputContract
from ifl_mcdc.layer3.llm_sampler import LLMBackend

Outcome = tuple[str, str, str]
Executor = Callable[[str, str, dict[str, object]], Outcome]


@dataclass
class SurvivingMutantWorkItem:
    mutant_id: str
    original_source: str
    mutated_source: str
    ast_diff: str
    operator: str
    source_span: tuple[int, int, int, int]
    function_id: str
    decision_id: str
    condition_id: str
    input_contract: InputContract
    baseline_killing_tests: list[dict[str, object]] = field(default_factory=list)
    baseline_status: str = "SURVIVED"
    attempt_count: int = 0
    previous_evidence: list[dict[str, object]] = field(default_factory=list)
    stopping_reason: str | None = None
    valid: bool = True
    equivalent_status: str = "NOT_KNOWN_EQUIVALENT"
    supported: bool = True

    def eligible(self) -> bool:
        return (
            self.valid
            and self.supported
            and self.baseline_status == "SURVIVED"
            and self.equivalent_status != "EQUIVALENT"
        )


@dataclass(frozen=True)
class MutationFeedbackConfig:
    strategy: str = "mutation_feedback_llm"
    per_mutant_attempt_budget: int = 3
    candidate_budget: int = 8
    no_progress_limit: int = 2
    max_tokens: int = 512
    temperature: float = 0.0
    seed: int = 0
    feedback_mode: str = "execution_evidence"  # none, feedback_only, execution_evidence


@dataclass
class MutationFeedbackResult:
    mutant_id: str
    status: str
    stopping_reason: str
    attempts: list[dict[str, object]]
    prompt_records: list[dict[str, object]]
    accepted_tests: list[dict[str, object]]
    llm_calls: int
    candidates_evaluated: int
    token_usage: dict[str, int]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class MutationGapAnalyzer:
    """Classify the strongest evidence currently available.

    Reach/infect/propagate are intentionally labelled partial: the current
    runtime observes predicate values and outputs, not a complete RIPR trace.
    """

    @staticmethod
    def classify(event: dict[str, object]) -> str:
        if event.get("accepted_to_suite"):
            return "MUTANT_KILLED"
        if event.get("duplicate"):
            return "DUPLICATE"
        if event.get("domain_verdict") != "VALID":
            return "INVALID_INPUT"
        if event.get("original_execution_status") != "return":
            return "ORIGINAL_FAILED"
        if not event.get("reached"):
            return "NOT_REACHED"
        if not event.get("infected"):
            return "REACHED_NOT_INFECTED"
        if not event.get("output_different"):
            return "INFECTED_NOT_PROPAGATED"
        if not event.get("assertion_created"):
            return "OUTPUT_DIFFERENT_NO_ASSERTION"
        return "UNKNOWN"


def source_diff(original: str, mutated: str) -> str:
    return "".join(difflib.unified_diff(
        original.splitlines(True), mutated.splitlines(True),
        fromfile="original.py", tofile="mutant.py",
    ))


def execute_source(source: str, function_id: str,
                   case: dict[str, object]) -> Outcome:
    namespace: dict[str, object] = {}
    try:
        exec(compile(source, "<mutation-feedback>", "exec"), namespace)  # noqa: S102
        value = namespace[function_id](**case)  # type: ignore[operator]
        if type(value) not in (bool, int, float, str, type(None)):
            return "unsupported", type(value).__name__, repr(value)
        return "return", type(value).__name__, repr(value)
    except Exception as exc:  # execution evidence
        return "exception", type(exc).__name__, repr(exc)


def execute_source_traced(source: str, function_id: str,
                          case: dict[str, object]) -> tuple[Outcome, list[int]]:
    """跟 execute_source 做同一件事，但額外用 Layer 1 的 _LineProbeInjector 插入
    行探針，回傳這次呼叫實際執行過的原始碼行號。

    只給 Loop B 專屬頁面「即時看到現在跑到哪一行」用（跟 Loop A 的
    test_executed 事件是同一套視覺化語言），刻意不動 execute_source 本身、
    也不當作 MutationFeedbackStrategy.executor 的替代品——判定殺傷力的邏輯
    要保持跟原本一模一樣、可被測試 mock，這裡是額外多跑一次的度量，只服務
    視覺化，不能反過來影響評估結果。
    """
    import ifl_mcdc.layer1.probe_injector as pi
    from ifl_mcdc.layer1.probe_injector import _LineProbeInjector
    from ifl_mcdc.models.probe_record import ProbeLog

    log = ProbeLog()
    test_id = f"LB{uuid.uuid4().hex[:8]}"
    prev_log = pi._GLOBAL_LOG
    pi._GLOBAL_LOG = log
    setattr(pi._CURRENT_TEST_ID, "value", test_id)
    try:
        tree = _LineProbeInjector().instrument(ast.parse(source))
        instrumented = ast.unparse(tree)
        namespace: dict[str, object] = {"_ifl_record_line": pi._ifl_record_line}
        try:
            exec(compile(instrumented, "<mutation-feedback-traced>", "exec"), namespace)  # noqa: S102
            value = namespace[function_id](**case)  # type: ignore[operator]
            if type(value) not in (bool, int, float, str, type(None)):
                outcome: Outcome = ("unsupported", type(value).__name__, repr(value))
            else:
                outcome = ("return", type(value).__name__, repr(value))
        except Exception as exc:  # noqa: BLE001  # 度量用途，任何例外都只當成一種執行結果記錄
            outcome = ("exception", type(exc).__name__, repr(exc))
        return outcome, log.get_lines_by_test(test_id)
    finally:
        pi._GLOBAL_LOG = prev_log


_PROBED_SOURCE_CACHE: dict[str, str | None] = {}


def _probed_source(source: str) -> str | None:
    """跟 Loop A 同一套插樁（行探針＋逐條件探針），同一份原始碼只插一次。失敗時回傳 None。"""
    if source not in _PROBED_SOURCE_CACHE:
        from ifl_mcdc.layer1.ast_parser import ASTParser
        from ifl_mcdc.layer1.probe_injector import ProbeInjector
        try:
            _PROBED_SOURCE_CACHE[source] = ProbeInjector(ASTParser().parse_source(source)).inject(source)
        except Exception:  # noqa: BLE001  # 只服務視覺化，插不了就退回只記行號
            _PROBED_SOURCE_CACHE[source] = None
    return _PROBED_SOURCE_CACHE[source]


def execute_source_probed(source: str, function_id: str, case: dict[str, object]
                          ) -> tuple[Outcome, list[int], list[dict[str, object]]]:
    """跟 execute_source_traced 一樣只服務視覺化，另外回傳這次實際求值的條件與真假值
    （跟 Loop A 的 test_executed.conditions 同格式）。判斷式寫成多行時行號只記到 if
    那一行，前端要靠這份條件清單才知道經過哪些條件。

    插樁會把每個原子條件拆開各自求值，結果不能拿來判定殺傷力——呼叫端判定時一律用
    execute_source（未插樁）的結果。
    """
    import ifl_mcdc.layer1.probe_injector as pi
    from ifl_mcdc.models.probe_record import ProbeLog

    instrumented = _probed_source(source)
    if instrumented is None:
        outcome, lines = execute_source_traced(source, function_id, case)
        return outcome, lines, []
    log = ProbeLog()
    test_id = f"LB{uuid.uuid4().hex[:8]}"
    prev_log = pi._GLOBAL_LOG
    pi._GLOBAL_LOG = log
    setattr(pi._CURRENT_TEST_ID, "value", test_id)
    try:
        namespace: dict[str, object] = {
            "_ifl_record_line": pi._ifl_record_line,
            "_ifl_probe": pi._ifl_probe,
            "_ifl_record_decision": pi._ifl_record_decision,
            "_ifl_probe_ifexp": pi._ifl_probe_ifexp,
        }
        try:
            exec(compile(instrumented, "<mutation-feedback-probed>", "exec"), namespace)  # noqa: S102
            value = namespace[function_id](**case)  # type: ignore[operator]
            if type(value) not in (bool, int, float, str, type(None)):
                outcome: Outcome = ("unsupported", type(value).__name__, repr(value))
            else:
                outcome = ("return", type(value).__name__, repr(value))
        except Exception as exc:  # noqa: BLE001
            outcome = ("exception", type(exc).__name__, repr(exc))
        conditions = list({
            r.cond_id: {"condition_id": r.cond_id, "value": bool(r.value), "decision": bool(r.decision)}
            for r in log.get_by_test(test_id)
        }.values())
        return outcome, log.get_lines_by_test(test_id), conditions
    finally:
        pi._GLOBAL_LOG = prev_log


def _predicate_value(source: str, expression: str,
                     case: dict[str, object]) -> bool | None:
    try:
        tree = ast.parse(source)
        globals_ns: dict[str, object] = {}
        exec(compile(tree, "<predicate-context>", "exec"), globals_ns)  # noqa: S102
        return bool(eval(expression, globals_ns, dict(case)))  # noqa: S307
    except Exception:
        return None


class MutationFeedbackPromptBuilder:
    SCHEMA = {
        "type": "object",
        "required": ["candidates"],
        "properties": {
            "candidates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["input"],
                    "properties": {"input": {"type": "object"}},
                },
            }
        },
    }

    @classmethod
    def build(cls, item: SurvivingMutantWorkItem,
              baseline_tests: list[dict[str, object]], attempt: int,
              mode: str) -> str:
        previous_inputs = [row.get("canonical_input") for row in item.previous_evidence]
        evidence: list[dict[str, object]] = []
        if mode == "execution_evidence":
            evidence = [{
                "input": row.get("canonical_input"),
                "gap": row.get("gap_classification"),
                "domain": row.get("domain_verdict"),
                "original": row.get("original_outcome"),
                "mutant": row.get("mutant_outcome"),
                "reached": row.get("reached"),
                "infected": row.get("infected"),
                "output_different": row.get("output_different"),
                "rejection_reason": row.get("rejection_reason"),
            } for row in item.previous_evidence]
        elif mode == "feedback_only":
            evidence = [{"input": row.get("canonical_input"),
                         "gap": row.get("gap_classification")}
                        for row in item.previous_evidence]
        task = (
            "Generate non-duplicate inputs that make the original pass and distinguish it "
            "from this mutant. Use the evidence to correct prior attempts."
            if attempt > 1 else
            "Generate non-duplicate inputs that distinguish the original from this mutant."
        )
        payload = {
            "strategy": "mutation_feedback_llm",
            "attempt": attempt,
            "task": task,
            "mutant": {
                "id": item.mutant_id,
                "operator": item.operator,
                "source_span": item.source_span,
                "function_id": item.function_id,
                "decision_id": item.decision_id,
                "condition_id": item.condition_id,
                "ast_diff": item.ast_diff,
                "original_source": item.original_source,
                "mutated_source": item.mutated_source,
            },
            "input_contract": asdict(item.input_contract),
            "baseline_tests": baseline_tests,
            "previous_attempted_inputs": previous_inputs,
            "previous_execution_evidence": evidence,
            "response_schema": cls.SCHEMA,
        }
        return (
            "Return JSON only. Do not include markdown. Do not repeat an earlier input.\n"
            + json.dumps(payload, ensure_ascii=False, sort_keys=True, default=repr)
        )


def _parse_response(raw: str) -> tuple[list[dict[str, object]], str | None]:
    text = raw.strip()
    if text.startswith("```"):
        text = text.removeprefix("```json").removeprefix("```")
        text = text.removesuffix("```").strip()
    try:
        data = json.loads(text)
    except (TypeError, json.JSONDecodeError) as exc:
        return [], f"INVALID_JSON:{exc}"
    if not isinstance(data, dict) or not isinstance(data.get("candidates"), list):
        return [], "SCHEMA_INVALID:candidates"
    result: list[dict[str, object]] = []
    for row in data["candidates"]:
        if not isinstance(row, dict) or not isinstance(row.get("input"), dict):
            return [], "SCHEMA_INVALID:input"
        result.append(dict(row["input"]))
    return result, None


def _case_hash(case: dict[str, object]) -> str:
    body = json.dumps(case, sort_keys=True, separators=(",", ":"), default=repr)
    return hashlib.sha256(body.encode()).hexdigest()


class MutationFeedbackStrategy:
    def __init__(self, backend: LLMBackend,
                 config: MutationFeedbackConfig | None = None,
                 executor: Executor = execute_source,
                 on_event: Callable[[dict[str, object]], None] | None = None,
                 cancel_event: threading.Event | None = None) -> None:
        self.backend = backend
        self.config = config or MutationFeedbackConfig()
        self.executor = executor
        # 前端 Loop B 專用頁面用來即時顯示「目前這個 mutant 第幾次嘗試、每個候選
        # 案例的診斷分類」——沒有這個掛鉤，整段 LLM 攻防（可能好幾次重試）在
        # 前端完全看不到任何進度，跟 Loop A 當初 llm_attempt 事件要解決的問題一樣。
        self.on_event = on_event
        # 單一 mutant 可能要跑好幾次 LLM 攻防才會停，取消請求要能在「這一個
        # mutant 跑到一半」時就生效，不能只在 mutant 跟 mutant 之間才檢查。
        self.cancel_event = cancel_event

    def _emit(self, event_type: str, mutant_id: str, **payload: object) -> None:
        if self.on_event:
            self.on_event({
                "event_type": event_type, "layer": None, "stage": "mutation_feedback",
                "payload": {"mutant_id": mutant_id, **payload},
            })

    def run(self, item: SurvivingMutantWorkItem,
            baseline_tests: Iterable[dict[str, object]]) -> MutationFeedbackResult:
        if not item.eligible():
            reason = "UNSUPPORTED_OR_INELIGIBLE"
            item.stopping_reason = reason
            return MutationFeedbackResult(item.mutant_id, "NOT_APPLICABLE", reason,
                                          [], [], [], 0, 0, {})
        baseline = [dict(case) for case in baseline_tests]
        seen_inputs = {_case_hash(case) for case in baseline}
        attempts: list[dict[str, object]] = []
        prompts: list[dict[str, object]] = []
        accepted: list[dict[str, object]] = []
        totals = {"prompt_tokens": 0, "completion_tokens": 0}
        candidate_count = no_progress = llm_calls = 0
        stop = "PER_MUTANT_ATTEMPT_BUDGET_EXHAUSTED"

        for attempt_no in range(1, self.config.per_mutant_attempt_budget + 1):
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise CancelledError("job cancelled by client (loop b, mid-mutant)")
            if candidate_count >= self.config.candidate_budget:
                stop = "CANDIDATE_BUDGET_EXHAUSTED"
                break
            prompt = MutationFeedbackPromptBuilder.build(
                item, baseline, attempt_no, self.config.feedback_mode
            )
            started = time.monotonic()
            self.backend.last_usage = None
            self._emit("mutation_llm_attempt", item.mutant_id, attempt=attempt_no,
                       max_attempts=self.config.per_mutant_attempt_budget, status="calling")
            try:
                llm_calls += 1
                raw = self.backend.complete(prompt, max_tokens=self.config.max_tokens)
            except Exception as exc:
                prompts.append({
                    "mutant_id": item.mutant_id, "attempt": attempt_no,
                    "prompt": prompt, "raw_response": None,
                    "parsed_candidates": [], "model": getattr(self.backend, "model", type(self.backend).__name__),
                    "temperature": self.config.temperature, "seed": self.config.seed,
                    "config": asdict(self.config), "token_usage": None,
                    "elapsed_seconds": time.monotonic() - started, "error": str(exc),
                })
                self._emit("mutation_llm_attempt", item.mutant_id, attempt=attempt_no,
                           max_attempts=self.config.per_mutant_attempt_budget,
                           status="error", error=str(exc)[:160])
                stop = "LLM_UNAVAILABLE"
                break
            usage = dict(self.backend.last_usage or {})
            for key in totals:
                totals[key] += int(usage.get(key, 0))
            candidates, parse_error = _parse_response(raw)
            self._emit("mutation_llm_attempt", item.mutant_id, attempt=attempt_no,
                       max_attempts=self.config.per_mutant_attempt_budget,
                       status="parse_error" if parse_error else "parsed",
                       candidate_count=len(candidates), error=parse_error)
            prompts.append({
                "mutant_id": item.mutant_id, "attempt": attempt_no,
                "prompt": prompt, "raw_response": raw,
                "parsed_candidates": candidates,
                "model": getattr(self.backend, "model", type(self.backend).__name__),
                "temperature": self.config.temperature, "seed": self.config.seed,
                "config": asdict(self.config), "token_usage": usage,
                "elapsed_seconds": time.monotonic() - started, "error": parse_error,
            })
            item.attempt_count = attempt_no
            attempt_progress = False
            if parse_error:
                event = self._empty_event(item, attempt_no, parse_error)
                event["gap_classification"] = "UNKNOWN"
                attempts.append(event)
                item.previous_evidence.append(event)
            for candidate in candidates:
                if candidate_count >= self.config.candidate_budget:
                    stop = "CANDIDATE_BUDGET_EXHAUSTED"
                    break
                candidate_count += 1
                event = self._evaluate(item, candidate, attempt_no, seen_inputs)
                attempts.append(event)
                item.previous_evidence.append(event)
                self._emit(
                    "mutation_candidate_evaluated", item.mutant_id,
                    attempt=attempt_no, candidate_id=event.get("candidate_id"),
                    gap_classification=event.get("gap_classification"),
                    accepted_to_suite=event.get("accepted_to_suite"),
                    rejection_reason=event.get("rejection_reason"),
                    # 前端候選案例評估結果列表要顯示這次 LLM 實際生成的輸入值，
                    # 不然只看得到分類結果／有沒有被採用，看不出這組案例長什麼樣。
                    canonical_input=event.get("canonical_input"),
                )
                if event["accepted_to_suite"]:
                    accepted.append(dict(event["test_oracle"]))
                    stop = "MUTANT_KILLED"
                    attempt_progress = True
                    break
            if accepted:
                break
            if attempt_progress:
                no_progress = 0
            else:
                no_progress += 1
            if no_progress >= self.config.no_progress_limit:
                stop = "REPEATED_NO_PROGRESS"
                break
        item.stopping_reason = stop
        return MutationFeedbackResult(
            item.mutant_id, "KILLED" if accepted else "NOT_KILLED", stop,
            attempts, prompts, accepted, llm_calls, candidate_count, totals,
        )

    @staticmethod
    def _empty_event(item: SurvivingMutantWorkItem, attempt: int,
                     reason: str) -> dict[str, object]:
        return {
            "strategy": "mutation_feedback_llm", "mutant_id": item.mutant_id,
            "attempt": attempt, "candidate_id": None, "canonical_input": None,
            "schema_valid": False, "domain_verdict": "NOT_EVALUATED",
            "duplicate": False, "original_execution_status": "NOT_EVALUATED",
            "reached": False, "infected": False, "output_different": False,
            "assertion_created": False, "original_oracle_verdict": "NOT_EVALUATED",
            "mutant_oracle_verdict": "NOT_EVALUATED", "evidence_gate_verdict": "NOT_EVALUATED",
            "accepted_to_suite": False, "rejection_reason": reason,
            "rip_evidence_level": "PARTIAL_RIP_EVIDENCE", "test_oracle": None,
        }

    def _evaluate(self, item: SurvivingMutantWorkItem,
                  candidate: dict[str, object], attempt: int,
                  seen_inputs: set[str]) -> dict[str, object]:
        event = self._empty_event(item, attempt, "")
        event.update({"schema_valid": True, "canonical_input": candidate,
                      "candidate_id": _case_hash(candidate)[:16]})
        in_domain = item.input_contract.valid(candidate)
        event["domain_verdict"] = "VALID" if in_domain else "DOMAIN_INVALID"
        if not in_domain:
            event["rejection_reason"] = "input_outside_domain"
            event["gap_classification"] = MutationGapAnalyzer.classify(event)
            return event
        key = _case_hash(candidate)
        duplicate = key in seen_inputs
        event["duplicate"] = duplicate
        if duplicate:
            event["rejection_reason"] = "duplicate_candidate"
            event["gap_classification"] = MutationGapAnalyzer.classify(event)
            return event
        seen_inputs.add(key)
        original = self.executor(item.original_source, item.function_id, candidate)
        # 額外多跑一次帶行追蹤的版本，只為了讓 Loop B 專屬頁面也能像 Loop A 一樣
        # 即時顯示「現在這個候選案例跑到原始碼哪一行」——跟上面判定殺傷力用的
        # original 完全獨立，不影響評估結果。
        _, exec_lines, exec_conds = execute_source_probed(item.original_source, item.function_id, candidate)
        self._emit("test_executed", item.mutant_id, test_id=f"C{event['candidate_id']}",
                   inputs=candidate, executed_lines=exec_lines, conditions=exec_conds,
                   result=original[2] if original[0] == "return" else None)
        event["original_outcome"] = original
        event["original_execution_status"] = original[0]
        if original[0] != "return":
            event["rejection_reason"] = "original_execution_not_pass"
            event["gap_classification"] = MutationGapAnalyzer.classify(event)
            return event
        mutant = self.executor(item.mutated_source, item.function_id, candidate)
        replay = self.executor(item.original_source, item.function_id, candidate)
        original_predicate = _predicate_value(
            item.original_source, _original_expression(item), candidate
        )
        mutated_predicate = _predicate_value(
            item.original_source, _mutated_expression(item), candidate
        )
        reached = original_predicate is not None and mutated_predicate is not None
        infected = reached and original_predicate != mutated_predicate
        different = original != mutant
        assertion_valid = replay == original and different
        oracle = {
            "input": candidate,
            "oracle_type": "original_output_snapshot",
            "expected_status": original[0], "expected_type": original[1],
            "expected_value_repr": original[2], "target_mutant_id": item.mutant_id,
        } if assertion_valid else None
        verdict = EvidenceGate.evaluate_candidate(
            in_domain=True, original=original, replay=replay, duplicate=False,
            mutant=mutant, output_different=different, mutant_sensitive=infected,
            regression_assertion_valid=assertion_valid,
        )
        event.update({
            "mutant_outcome": mutant, "replay_outcome": replay,
            "reached": reached, "infected": infected,
            "output_different": different, "assertion_created": assertion_valid,
            "original_oracle_verdict": "PASS" if replay == original else "FAIL",
            "mutant_oracle_verdict": "FAIL" if assertion_valid else "PASS",
            "evidence_gate_verdict": verdict.evidence_type,
            "accepted_to_suite": verdict.accepted,
            "rejection_reason": "" if verdict.accepted else verdict.reason,
            "test_oracle": oracle,
        })
        event["gap_classification"] = MutationGapAnalyzer.classify(event)
        return event


def _expressions_from_diff(item: SurvivingMutantWorkItem) -> tuple[str, str]:
    """Recover the changed predicate from the two sources for partial RIP evidence."""
    def predicates(source: str) -> list[str]:
        return [ast.unparse(node) for node in ast.walk(ast.parse(source))
                if isinstance(node, (ast.Compare, ast.Call))]
    left, right = predicates(item.original_source), predicates(item.mutated_source)
    for original, mutated in zip(left, right):
        if original != mutated:
            return original, mutated
    return "", ""


def _original_expression(item: SurvivingMutantWorkItem) -> str:
    return _expressions_from_diff(item)[0]


def _mutated_expression(item: SurvivingMutantWorkItem) -> str:
    return _expressions_from_diff(item)[1]


def suite_hash_with_oracle(tests: Iterable[dict[str, object]]) -> str:
    canonical = json.dumps(list(tests), sort_keys=True, separators=(",", ":"), default=repr)
    return hashlib.sha256(canonical.encode()).hexdigest()
