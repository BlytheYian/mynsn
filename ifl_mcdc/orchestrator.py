"""
IFL 主控迴圈：協調三層模組，執行完整的 IFL 迭代回饋迴圈。

參考 SDD 第 6 章。
"""
from __future__ import annotations

import inspect
import json
import random
import sys
import time
import types
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.evaluation import (
    DifferentialSuiteMerger,
    IndependentEvaluator,
    OracleConfirmedSuiteMerger,
)
from ifl_mcdc.exceptions import LLMSamplingError, Z3TimeoutError, Z3UNSATError
from ifl_mcdc.layer1.ast_parser import ASTParser
from ifl_mcdc.layer1.coverage_engine import MCDCCoverageEngine
from ifl_mcdc.layer1.probe_injector import ProbeInjector
from ifl_mcdc.layer1.runtime_adapter import RuntimeAdapter
from ifl_mcdc.layer2.gap_analyzer import GapAnalyzer
from ifl_mcdc.layer2.smt_synthesizer import SMTConstraintSynthesizer
from ifl_mcdc.layer2.mutation_loop import Mutant, build_mutants, build_predicate_registry
from ifl_mcdc.layer2.predicate_operators import InputContract
from ifl_mcdc.layer2.candidate_planner import CandidatePlanner
from ifl_mcdc.layer2.candidate_telemetry import (
    CandidateTelemetry,
    candidate_hash,
    canonical_input,
)
from ifl_mcdc.layer2.evidence_gate import EvidenceGate
from ifl_mcdc.layer2.evidence_store import (
    BudgetController,
    CandidatePool,
    CandidateRecord,
    EvidenceStore,
    IndependencePairMatcher,
    case_key,
)
from ifl_mcdc.layer2.mutant_registry import split_mutants
from ifl_mcdc.layer2.obligation_planner import MultiDecisionObligationPlanner
from ifl_mcdc.layer3.acceptance_gate import AcceptanceGate
from ifl_mcdc.layer3.domain_validator import DomainValidator
from ifl_mcdc.layer3.llm_sampler import LLMBackend, LLMSampler
from ifl_mcdc.layer3.prompt_builder import PromptConstructor
from ifl_mcdc.models.decision_node import DecisionNode
from ifl_mcdc.models.probe_record import ProbeLog
from ifl_mcdc.models.validation import DomainRule


@dataclass
class IFLResult:
    """IFL 主迴圈的執行結果。"""

    converged: bool                       # True = 有效覆蓋率 100%（compute_effective_loss == 0，不計 infeasible）
    final_coverage: float                 # 有效覆蓋率（已覆蓋可行對 / 可行對總數，排除 infeasible）
    raw_coverage: float                   # 原始覆蓋率（已覆蓋 / 全部 2k，包含 infeasible）
    feasible_coverage: float              # 可行覆蓋率（排除 Z3 已證明 infeasible）
    test_suite: list[dict[str, object]]   # 通過 AcceptanceGate 的案例
    iteration_count: int
    total_tokens: int                     # LLM API 消耗的估算 token 數
    infeasible_paths: list[str]           # 被 Z3 正式證明為結構性不可行的條件 ID（SMT_FAIL）
    loss_history: list[int]              # 每次迭代後的損失值（2k - covered）
    all_generated_cases: list[dict[str, object]] = field(default_factory=list)
    gate_exhausted_paths: list[str] = field(default_factory=list)
    # 理論上可達但本次 LLM 窮盡嘗試後放棄的條件 ID（GATE_EXHAUSTED）
    # 不代表真正不可行，僅表示本次實驗中未能生成有效配對
    # Gate 不論通過與否，所有已生成的案例（含隨機初始、LLM True 側、Z3 補集 False 側）
    # 供多樣性分析使用；不影響覆蓋率計算與 test_suite
    failure_log: list[str] = field(default_factory=list)
    # 每次 LLMSamplingError 或 SMT UNSAT/Timeout 的原因字串，供失敗率統計使用
    iteration_details: list[dict] = field(default_factory=list)
    # 🌟 [新增] 每次迭代的詳細日誌：生成結果、Gate 判決、拒絕原因
    gap_coverage_map: dict[str, dict] = field(default_factory=dict)
    # 以缺口為主軸的覆蓋狀態：{"{cond_id}_{flip}" -> {status, condition_expr, test_case, ...}}
    decision_truth_tables: dict = field(default_factory=dict)
    # 各決策節點的靜態 2^k 真值表：{node_id: {line_no, expression, conditions, rows}}
    probe_records: list[dict] = field(default_factory=list)
    # 所有測試案例的探針紀錄（含隨機初始）：[{test_id, cond_id, value, decision}, ...]
    execution_log: list[dict] = field(default_factory=list)
    loop_b_evidence: dict = field(default_factory=dict)
    output_obligations: list[dict] = field(default_factory=list)
    obligations: list[dict] = field(default_factory=list)
    candidate_pool: list[dict] = field(default_factory=list)
    accepted_suite: list[dict] = field(default_factory=list)
    evidence_store: list[dict] = field(default_factory=list)
    budget: dict = field(default_factory=dict)
    mutant_manifest: dict = field(default_factory=dict)
    independent_evaluation: dict = field(default_factory=dict)
    enhanced_differential_suite: list[dict[str, object]] = field(default_factory=list)
    enhanced_oracle_suite: list[dict[str, object]] = field(default_factory=list)
    structural_evidence_view: list[dict[str, object]] = field(default_factory=list)
    oracle_assertions: list[dict[str, object]] = field(default_factory=list)
    heldout_mutation_evaluation: dict[str, object] = field(default_factory=dict)
    real_bug_replay_evaluation: dict[str, object] | None = None
    architecture_version: str = "1.0"
    experiment_protocol_version: str = "1.0"


class IFLOrchestrator:
    """IFL 主控迴圈：協調 Layer1/2/3，驅動迭代直至收斂或預算耗盡。"""

    def __init__(
        self,
        config: IFLConfig,
        backend: LLMBackend | None = None,
    ) -> None:
        self.config = config
        self.parser = ASTParser()
        self.engine = MCDCCoverageEngine()
        self.analyzer = GapAnalyzer()
        self.smt = SMTConstraintSynthesizer(domain_bounds=config.domain_bounds)
        self.prompt = PromptConstructor()
        actual_backend = backend if backend is not None else config.llm_backend
        self.sampler = LLMSampler(actual_backend, config.domain_validator, config.llm_retry_delay)
        self.gate = AcceptanceGate(self.engine)
        self.runtime = RuntimeAdapter(config.runtime_module_name, config.runtime_import_paths,
                                      config.runtime_reset_hook)
        self.execution_log: list[dict] = []
        self._infeasible: set[str] = set()           # 結構性不可行（SMT UNSAT）
        self._gate_exhausted: set[str] = set()       # 實用性放棄（GATE_EXHAUSTED，理論上可達）
        self._gap_map: dict[str, dict] = {}          # 缺口覆蓋狀態（供 gap_coverage_map 輸出）
        self._comp_failures: dict[str, int] = {}     # 補集連續失敗計數
        self._temp_skipped: set[str] = set()         # 暫時跳過（comp_failures>=3），等其他 gap 完成後回來重試
        self._skip_retry_count: dict[str, int] = {}  # 每個 gap 被解除 temp_skip 並重試的次數
        self._MAX_SKIP_RETRIES = 2                   # 重試超過此次數 → 升級為 gate_exhausted
        self._gate_failures: dict[str, int] = {}  # Gate 連續拒絕計數（兩側均拒）
        self._solution_history: dict[str, list[dict]] = {}  # gap → 已找到的 true 側解
        self._reachability_patches: list[dict] = []
        # 決策可達性修正紀錄：{"gap", "iteration", "patched_fields"}
        # 每筆代表 LLM 生成的非目標欄位遮蔽了目標條件的獨立效果，事後用 SMT 值補正

    def _on_visualization_event(self, event: dict) -> None:
        """執行期視覺化掛鉤；同步核心預設不處理，API 子類別負責串流。"""

    def _emit_visualization_event(self, event_type: str, layer: int | None, stage: str, **payload) -> None:
        self._on_visualization_event({
            "event_type": event_type,
            "layer": layer,
            "stage": stage,
            "payload": payload,
        })

    def _emit_gap_retry(self, iteration: int, gap, reason: str) -> None:
        """回報「這個 gap 這次沒能推進」的視覺化事件。

        這些分支（Z3 UNSAT/Timeout、gate 模式升級耗盡等）都會直接 continue
        回主迴圈重選 gap，中間完全不會產生 candidate_generated 之類的事件，
        沒有這個事件的話前端會誤以為 Layer 2 卡住而非正在嘗試別的模式/縮小解空間。
        """
        self._emit_visualization_event(
            "smt_retry", 2, "gap_analysis", iteration=iteration,
            obligation_id=f"{gap.condition_id}_{gap.flip_direction}", reason=reason,
        )

    def _llm_attempt_hook(self, iteration: int, obligation_id: str, **extra):
        """建構 LLMSampler.sample() 的 on_attempt 回呼，轉發成 llm_attempt 視覺化事件。

        單次 sample() 呼叫（含內部重試退避）可能耗時數十秒，且完全不會產生
        任何其他視覺化事件——沒有這層轉發，前端會在這段期間看起來像是卡住。
        """
        def _hook(info: dict) -> None:
            self._emit_visualization_event(
                "llm_attempt", 3, "test_generation", iteration=iteration,
                obligation_id=obligation_id, **extra, **info,
            )
        return _hook

    def run(self, source_path: str | Path) -> IFLResult:
        """執行 IFL 主流程。

        步驟：
          1. Layer 1 解析原始碼
          2. 探針注入 & 動態載入
          3. 執行 3 個隨機初始測試案例
          4. 建立初始 MCDCMatrix
          5. IFL 迭代迴圈（直至收斂或預算耗盡）
          6. 組裝並回傳 IFLResult

        Args:
            source_path: 目標 Python 原始碼路徑。

        Returns:
            IFLResult 含覆蓋率、測試套件、損失歷程等資訊。

        Raises:
            ValueError: 原始碼中找不到任何決策節點。
        """
        # ── 步驟 1+2：解析 & 探針注入（語言相關，由 _prepare 封裝可被子類別覆寫）──
        self._emit_visualization_event("run_started", 1, "structure")
        decision_nodes, runtime, log = self._prepare(source_path)
        if not decision_nodes:
            raise ValueError(f"在 {source_path} 中找不到任何決策節點")
        # structural 模式：執行前依程式結構算好每個決策的抵達路徑（哪些前置決策要成立／不成立）
        self._structural_paths: dict[str, tuple[list[DecisionNode], list[DecisionNode]]] = {}
        if self.config.preceding_direction == "structural":
            from ifl_mcdc.layer1.path_constraints import structural_paths
            try:
                self._structural_paths = structural_paths(
                    Path(source_path).read_text(encoding="utf-8"), decision_nodes
                )
            except (OSError, SyntaxError, ValueError):
                self._structural_paths = {}  # 算不出來就不限制路徑

        _conditions = [c for node in decision_nodes for c in node.condition_set.conditions]
        self._emit_visualization_event(
            "obligations_created", 1, "structure",
            obligations=[
                {"id": f"{c.cond_id}_{flip}", "condition_id": c.cond_id,
                 "expression": c.expression, "direction": flip, "status": "pending"}
                for c in _conditions for flip in ("T2F", "F2T")
            ],
        )

        # 保留 decision_nodes[0] 供初始隨機測試生成使用（_generate_random_test 主要靠 domain_types）
        obligation_planner = MultiDecisionObligationPlanner(
            self.config.func_name, decision_nodes, self.parser.output_obligations
        )
        dn = decision_nodes[0]

        # ── 步驟 3：初始隨機測試 ──
        test_suite: list[dict[str, object]] = []
        all_generated: list[dict[str, object]] = []
        failure_log: list[str] = []
        
        # 🌟 [關鍵改進] 強制至少生成一個 True 和一個 False 結果
        # 這是 MC/DC 配對的前置條件
        covered_true = False
        covered_false = False
        attempts = 0
        # Keep the initial random phase within the configured test budget.
        # The default remains six, preserving the existing production flow.
        max_attempts = max(1, self.config.min_initial_random)
        # 就湊到 True/False 兩側；真的一路撞到上限，多半代表函式本身有系統性問題
        # （例如呼叫時缺參數），不是單純運氣不好，調低上限讓這種情況更快浮現出來。
        
        # Phase 1: 不斷嘗試直到覆蓋 True 和 False 兩側
        while attempts < max_attempts and (not covered_true or not covered_false):
            test_case = self._generate_random_test(
                dn, self.config.domain_types, self.config.domain_bounds, self.config.domain_values
            )
            test_id = self._run_test(runtime, test_case, log)
            entry = {**test_case, "__test_id": test_id, "__source": "random"}
            test_suite.append(entry)
            all_generated.append(entry)
            
            # 檢查此測試是否覆蓋了 True 或 False 側
            test_recs = log.get_by_test(test_id)
            for rec in test_recs:
                if rec.decision is not None:  # decision 表示整體決策結果
                    if rec.decision:
                        covered_true = True
                    else:
                        covered_false = True
            
            attempts += 1
        
        # Phase 2: 如果仍未成功，增加到至少 6 個測試
        min_initial = max(1, self.config.min_initial_random)
        while attempts < max_attempts and len(test_suite) < min_initial:
            test_case = self._generate_random_test(
                dn, self.config.domain_types, self.config.domain_bounds, self.config.domain_values
            )
            test_id = self._run_test(runtime, test_case, log)
            entry = {**test_case, "__test_id": test_id, "__source": "random"}
            test_suite.append(entry)
            all_generated.append(entry)
            attempts += 1
        
        # 🌟 [改進] 診斷初始測試覆蓋情況 - 現在強制顯示（重點信息）
        print(f"\n【初始隨機測試】")
        print(f"  生成數量: {len(test_suite)} 個 (嘗試 {attempts})")
        print(f"  True 側: {'OK' if covered_true else 'NO'}")
        print(f"  False 側: {'OK' if covered_false else 'NO'}")
        if not (covered_true and covered_false):
            print(f"  WARNING: 無法生成 True/False 配對，覆蓋率可能為 0%")
            print(f"      建議: 函式邏輯可能過於受限，嘗試了 {attempts} 次")
        print()
        
        # Phase 3: 應急措施 - 如果仍未成功生成 False，嘗試手動構造
        if not covered_false and len(test_suite) >= min_initial:
            print(f"【應急措施】嘗試強制投放一個 False 側測試...")
            # 嘗試用全 False 的布林值
            emergency_test = {}
            seen: set[str] = set()
            for cond in dn.condition_set.conditions:
                for var_name in cond.var_names:
                    if var_name in seen:
                        continue
                    seen.add(var_name)
                    var_type = self.config.domain_types.get(var_name, "int")
                    if var_type == "bool":
                        emergency_test[var_name] = False  # 全設 False
                    else:
                        bounds = (self.config.domain_bounds or {}).get(var_name, [0, 130])
                        emergency_test[var_name] = bounds[0]  # 最小值
            
            test_id = self._run_test(runtime, emergency_test, log)
            entry = {**emergency_test, "__test_id": test_id, "__source": "emergency"}
            test_suite.append(entry)
            all_generated.append(entry)
            
            # 檢查是否成功
            test_recs = log.get_by_test(test_id)
            for rec in test_recs:
                if rec.decision is not None and not rec.decision:
                    covered_false = True
                    print(f"  OK 應急措施成功！取得 False 側結果")
                    break

        # ── 步驟 4：增量建立初始矩陣，同步記錄每個 pair 首次被哪個案例覆蓋 ──
        from ifl_mcdc.models.coverage_matrix import MCDCMatrix
        matrices = [MCDCMatrix(condition_set=dn_i.condition_set) for dn_i in decision_nodes]
        _covered_by: dict[str, str] = {}   # "{cond_id}_{flip}" → test_id

        for _entry in test_suite:
            _tid = _entry.get("__test_id")
            if not _tid:
                continue
            for _mat in matrices:
                _before = set(_mat._covered)
                self.engine._update_one(_mat, log, _tid)
                for (_cid, _flip) in (_mat._covered - _before):
                    _key = f"{_cid}_{_flip}"
                    if _key not in _covered_by:
                        _covered_by[_key] = _tid

        # 配對當下就記錄佐證：迴圈裡 Gate 只拿新案例跟「目標」決策節點的矩陣比，
        # 其他決策節點會漏掉側面覆蓋。每輪結束時把這輪新跑的案例拿去跟所有矩陣配對，
        # 這時 log 裡只有到目前為止跑過的案例，記下的佐證就是當下真正成立的那一對
        # （舊做法是最後拿完整 log 從頭重播，會配到之後才跑出來的案例，佐證跟時間對不上）。
        _matched_ids: set[str] = {r.test_id for r in log.records}

        def _match_new_tests() -> None:
            for _tid in dict.fromkeys(r.test_id for r in log.records):
                if _tid in _matched_ids:
                    continue
                _matched_ids.add(_tid)
                for _mat in matrices:
                    self.engine._update_one(_mat, log, _tid)

        def _total_loss() -> int:
            return sum(m.compute_effective_loss() for m in matrices)

        def _total_coverage() -> float:
            # 分母：結構性不可行排除，gate_exhausted 仍計入（它們是「可達但未覆蓋」）
            # gate_exhausted 雖已被 mark_infeasible（供迴圈控制），
            # 但報告時應視為未覆蓋的可行條件，每個條件貢獻 T2F + F2T = 2 配對
            structural_feasible = sum(m.feasible_count for m in matrices)
            gate_pairs = len(self._gate_exhausted) * 2
            total_feasible = structural_feasible + gate_pairs
            if total_feasible == 0:
                return 1.0
            covered_feasible = sum(len(m._covered - m._infeasible) for m in matrices)
            # gate_exhausted 不在 covered（mark_infeasible 已從 covered 排除），
            # 故分子不需調整——它們就是分母中「未覆蓋」的部分
            return covered_feasible / total_feasible

        def _raw_coverage() -> float:
            total_obligations = sum(2 * m.k for m in matrices)
            if total_obligations == 0:
                return 1.0
            return sum(len(m._covered) for m in matrices) / total_obligations

        # ── 步驟 4.5：Z3 預算結構性不可行（確保 infeasible_paths 固定不浮動）──
        self._precompute_structural_infeasible(decision_nodes, matrices)

        loss_history: list[int] = [_total_loss()]
        # 初始隨機案例與 Z3 預掃描已經形成的證據也要即時反映；否則完全由
        # 初始案例覆蓋的函式會直接結束，前端永遠收不到一次 coverage 更新。
        for _matrix in matrices:
            for _cid, _flip in sorted(_matrix._covered):
                # test_id：這個方向的佐證案例（F2T＝條件為 True 那筆、T2F＝False 那筆），
                # 前端用它知道是哪一對案例促成覆蓋，不用自己猜
                self._emit_visualization_event(
                    "obligation_resolved", 2, "validation", iteration=0,
                    obligation_id=f"{_cid}_{_flip}", status="covered",
                    test_id=_matrix._evidence.get((_cid, _flip)),
                )
            for _cid, _flip in sorted(_matrix._infeasible - _matrix._covered):
                self._emit_visualization_event(
                    "obligation_resolved", 2, "validation", iteration=0,
                    obligation_id=f"{_cid}_{_flip}", status="infeasible",
                )
        self._emit_visualization_event(
            "coverage_updated", 2, "validation", iteration=0,
            raw=_raw_coverage(), feasible=_total_coverage(),
        )

        # ── 步驟 5：IFL 迭代迴圈 ──
        iteration = 0
        error_history: list[str] = []  # 🌟 [新增] 用於回傳給 LLM 的前幾輪錯誤訊息
        iteration_details: list[dict] = []  # 🌟 [新增] 保存所有迭代的詳細日誌

        while _total_loss() > 0 and iteration < self.config.max_iterations:
            iteration += 1
            self._on_iteration_start(iteration)

            # 取難度最低的非不可行缺口（跨所有決策節點比較）
            best_gap = None
            best_dn = dn
            best_matrix = matrices[0]
            best_preceding: list[DecisionNode] = []

            # 第一趟：只選不在 _infeasible 且不在 _temp_skipped 的 gap
            planned = obligation_planner.next_gap(
                matrices, self._infeasible | self._temp_skipped
            )
            if planned is not None:
                dn_idx, best_gap = planned
                best_dn = decision_nodes[dn_idx]
                best_matrix = matrices[dn_idx]
                best_preceding = decision_nodes[:dn_idx]

            # 第二趟：若所有剩餘 gap 都暫時跳過，回頭重試一個（給新的機會）
            if best_gap is None and self._temp_skipped:
                planned = obligation_planner.next_gap(matrices, self._infeasible)
                if planned is not None:
                    dn_idx, best_gap = planned
                    best_dn = decision_nodes[dn_idx]
                    best_matrix = matrices[dn_idx]
                    best_preceding = decision_nodes[:dn_idx]
                if best_gap is not None:
                    # 解除暫停，重設各失敗計數，給它新的嘗試機會
                    self._temp_skipped.discard(best_gap.condition_id)
                    self._comp_failures.pop(best_gap.condition_id, None)
                    # gate_failures 已在 GATE_TEMP_SKIP 時重設為 0，此處無需再清
                    failure_log.append(
                        f"RETRY:{best_gap.condition_id}"
                        f"(skip_cnt={self._skip_retry_count.get(best_gap.condition_id, 0)})"
                    )

            if best_gap is None:
                break  # 所有剩餘缺口均結構性不可行

            gap = best_gap
            dn = best_dn
            target_matrix = best_matrix
            _covered_before_iteration = {
                (cid, flip) for matrix in matrices for cid, flip in matrix._covered
            }
            self._emit_visualization_event(
                "gap_selected", 2, "gap_analysis", iteration=iteration,
                obligation_id=f"{gap.condition_id}_{gap.flip_direction}",
                condition_id=gap.condition_id, direction=gap.flip_direction,
            )

            # 步驟 2：Z3 合成約束 Φ_gap（含前置路徑約束，確保函數可達目標決策節點）
            # none 模式：模式漸進（mode escalation）以處理多層巢狀 if
            #   mode 0 (failures < 3):  D1=True（外層 gate）
            #   mode 1 (3 <= failures < 6): D1=True, D2=True（進入 D2 的 True 分支）
            #   mode 2 (failures >= 6):    D1=True, D2=False（進入 D2 的 else 分支）
            #   failures >= 9: 三種模式均窮盡 → 標記不可行
            _gf = self._gate_failures.get(gap.condition_id, 0)
            _in_none = self.config.preceding_direction == "none"
            _structural = self.config.preceding_direction == "structural"
            _has_inner = _in_none and len(best_preceding) > 1

            # none 模式要輪流試三種路徑組合，所以失敗 9 次才放；structural 路徑已經是對的，
            # 連續失敗 3 次就先換別的缺口，不讓單一缺口吃光所有輪數
            if (_in_none and _gf >= 9) or (_structural and _gf >= 3):
                _retry_cnt = self._skip_retry_count.get(gap.condition_id, 0)
                if _retry_cnt >= self._MAX_SKIP_RETRIES:
                    # 重試上限已到 → 正式 GATE_EXHAUST（永久放棄）
                    self._gate_exhausted.add(gap.condition_id)
                    self._infeasible.add(gap.condition_id)
                    target_matrix.mark_infeasible(gap.condition_id, gap.flip_direction)
                    target_matrix.mark_infeasible(gap.condition_id, "T2F" if gap.flip_direction == "F2T" else "F2T")
                    failure_log.append(f"GATE_EXHAUSTED:{gap.condition_id}")
                    self._gap_map[f"{gap.condition_id}_T2F"] = {"status": "gate_exhausted", "condition_id": gap.condition_id, "flip_direction": "T2F"}
                    self._gap_map[f"{gap.condition_id}_F2T"] = {"status": "gate_exhausted", "condition_id": gap.condition_id, "flip_direction": "F2T"}
                    self._emit_gap_retry(iteration, gap, "GATE_EXHAUSTED")
                else:
                    # 先放著，讓其他缺口優先，之後再回來重試
                    self._skip_retry_count[gap.condition_id] = _retry_cnt + 1
                    self._gate_failures[gap.condition_id] = 0  # 重設，給重試新的開始
                    self._temp_skipped.add(gap.condition_id)
                    failure_log.append(
                        f"GATE_TEMP_SKIP:{gap.condition_id}"
                        f"({_retry_cnt + 1}/{self._MAX_SKIP_RETRIES})"
                    )
                    self._emit_gap_retry(iteration, gap, "GATE_TEMP_SKIP")
                loss_history.append(_total_loss())
                continue

            _cmode = 0
            if _has_inner:
                if _gf >= 6:
                    _cmode = 2
                elif _gf >= 3:
                    _cmode = 1

            _positive: list[DecisionNode] | None = None
            _negative: list[DecisionNode] | None = None
            if _in_none and best_preceding:
                if _cmode == 0:
                    _positive = [decision_nodes[0]]
                elif _cmode == 1:
                    _positive = [decision_nodes[0], best_preceding[1]]
                elif _cmode == 2:
                    _positive = [decision_nodes[0]]
                    _negative = [best_preceding[1]]
            if _structural:
                _pos_nodes, _neg_nodes = self._structural_paths.get(dn.node_id, ([], []))
                _positive = list(_pos_nodes) or None
                _negative = list(_neg_nodes) or None

            try:
                smt_result = self.smt.synthesize(
                    dn, gap, self.config.domain_types,
                    excluded_solutions=self._solution_history.get(gap.condition_id),
                    positive_constraints=_positive,
                    negative_constraints=_negative,
                )
            except Z3UNSATError as _smt_exc:
                if gap.condition_id in self._infeasible:
                    loss_history.append(_total_loss())
                    continue
                # 預算說可解 → UNSAT 由路徑約束造成（none 模式）或解空間耗盡
                if _in_none or _structural:
                    # none 模式：路徑約束問題，清空 solution_history 避免 excluded_solutions 累積阻擋
                    self._solution_history.pop(gap.condition_id, None)
                    self._gate_failures[gap.condition_id] = (
                        self._gate_failures.get(gap.condition_id, 0) + 3
                    )
                    failure_log.append(f"PATH_UNSAT:{gap.condition_id}")
                    self._emit_gap_retry(iteration, gap, "PATH_UNSAT")
                else:
                    # sequential 模式：可能是 excluded_solutions 耗盡，清空後 temp_skip 重試
                    self._solution_history.pop(gap.condition_id, None)
                    self._temp_skipped.add(gap.condition_id)
                    failure_log.append(f"SMT_UNSAT_SKIPPED:{gap.condition_id}")
                    self._emit_gap_retry(iteration, gap, "SMT_UNSAT_SKIPPED")
                loss_history.append(_total_loss())
                continue
            except Z3TimeoutError as _smt_exc:
                # 超時不代表真的不可行：清空 solution history，暫時跳過重試
                self._solution_history.pop(gap.condition_id, None)
                self._temp_skipped.add(gap.condition_id)
                failure_log.append(f"SMT_TIMEOUT_SKIPPED:{gap.condition_id}")
                self._emit_gap_retry(iteration, gap, "SMT_TIMEOUT_SKIPPED")
                loss_history.append(_total_loss())
                continue
            except (TypeError, NotImplementedError) as _smt_exc:
                # The runtime may execute a real Python construct that the
                # bounded int/bool SMT converter cannot model.  Preserve the
                # random/runtime evidence and report this gap instead of
                # aborting the whole IFL job.
                self._solution_history.pop(gap.condition_id, None)
                self._temp_skipped.add(gap.condition_id)
                obligation_planner.mark_unsupported(
                    gap.condition_id, f"SMT_UNSUPPORTED:{type(_smt_exc).__name__}"
                )
                failure_log.append(f"SMT_UNSUPPORTED_SKIPPED:{gap.condition_id}:{type(_smt_exc).__name__}")
                loss_history.append(_total_loss())
                continue

            if not smt_result.satisfiable:
                if gap.condition_id in self._infeasible:
                    loss_history.append(_total_loss())
                    continue
                # 預算說可解 → UNSAT 同 Z3UNSATError 邏輯
                if _in_none or _structural:
                    self._solution_history.pop(gap.condition_id, None)
                    self._gate_failures[gap.condition_id] = (
                        self._gate_failures.get(gap.condition_id, 0) + 3
                    )
                    failure_log.append(f"PATH_UNSAT:{gap.condition_id}")
                    self._emit_gap_retry(iteration, gap, "PATH_UNSAT")
                else:
                    self._solution_history.pop(gap.condition_id, None)
                    self._temp_skipped.add(gap.condition_id)
                    failure_log.append(f"SMT_UNSAT_SKIPPED:{gap.condition_id}")
                    self._emit_gap_retry(iteration, gap, "SMT_UNSAT_SKIPPED")
                loss_history.append(_total_loss())
                continue

            # 步驟 2.5：目標條件自己的變數需要驗證，主提示詞的機制不足以保證：
            # (a) 耦合多變數（同一原子條件用到 2 個以上變數，例如 ALIM 查表：
            #     Down_Separation 的合法範圍依 Alt_Layer_Value 而定）——各自獨立
            #     給範圍表達不出依賴關係，會讓 LLM 湊出「各自合法、搭配起來
            #     不合法」的組合。
            # (b) 單一布林變數——DomainValidator 只檢查「是不是合法布林值」，
            #     True/False 都會通過，等於沒檢查「這次 gap 需要的到底是哪個」；
            #     不像整數還有範圍提示可依循，LLM 忽略提示、選錯值完全沒人攔。
            #     單一整數變數則維持現狀不動：主提示詞的 bound_specs 範圍提示
            #     目前運作良好，多加一次驗證呼叫只是不必要的開銷。
            # 兩種情況都先用 _resolve_coupled_group 解好，再從主提示詞排除。
            _target_cond = next(
                (c for c in dn.condition_set.conditions if c.cond_id == gap.condition_id),
                None,
            )
            _target_group_vars = (
                list(dict.fromkeys(_target_cond.var_names)) if _target_cond else []
            )
            _preresolved: dict[str, object] = {}
            if len(_target_group_vars) >= 2 or (
                len(_target_group_vars) == 1
                and self.config.domain_types.get(_target_group_vars[0]) == "bool"
            ):
                _preresolved = self._resolve_coupled_group(
                    dn, gap, _target_group_vars, smt_result, _positive, _negative, iteration,
                )

            # 步驟 3：將 Ω 轉化為自然語言提示，呼叫 LLM 產生測試案例
            # LLMSampler 內部處理 JSON 解析失敗與 DomainValidator 驗證（最多重試 MAX_RETRIES 次）
            scenarios = self.config.scenarios
            scenario_hint = scenarios[iteration % len(scenarios)] if scenarios else ""
            _prompt_bound_specs = [
                bs for bs in (smt_result.bound_specs or []) if bs.var_name not in _preresolved
            ]
            p_prompt = self.prompt.build(
                dn,
                gap,
                _prompt_bound_specs,
                self.config.func_signature,
                self.config.domain_context,
                clinical_profile=self.config.clinical_profile,
                scenario_hint=scenario_hint,
                domain_types=self.config.domain_types,
                domain_bounds=self.config.domain_bounds,
                error_history=error_history or None,
                smt_example=smt_result.model_python,
                preceding_nodes=best_preceding if self.config.preceding_direction == "sequential" else None,
                path_requirements=(
                    [(n, True) for n in (_positive or [])] + [(n, False) for n in (_negative or [])]
                ) if _structural else None,
                language=getattr(self.config, "language", "python"),
                preresolved=_preresolved or None,
            )
            # 步驟 4：LLM 生成 True 側 + Z3 直接合成 False 側（保證 MC/DC 配對有效）
            log_size_before_tests = len(log.records)
            iter_detail = {
                "iteration": iteration,
                "gap": gap.condition_id,
                "generated_cases": [],
                "gate_results": [],
            }
            try:
                new_case, _ = self.sampler.sample(
                    p_prompt, fallback_values=smt_result.model_python,
                    on_attempt=self._llm_attempt_hook(iteration, f"{gap.condition_id}_{gap.flip_direction}"),
                )

                # 耦合變數已事先解好、從主提示詞排除，這裡直接套用決定值
                # （LLM 不會輸出這些欄位，用 update 也能覆蓋掉萬一它還是輸出的舊值）
                if _preresolved:
                    new_case.update(_preresolved)

                # LLM 可能只輸出目標節點的變數，先用 SMT 模型值補全缺失變數，
                # 確保 positive_constraints（如 D1=True）所需變數值正確，
                # 剩餘缺少的變數再由 _fill_missing_params 以隨機值補全。
                if smt_result.model_python:
                    for _var, _val in smt_result.model_python.items():
                        if _var not in new_case:
                            new_case[_var] = _val

                # 補全 domain_types 中缺少的函數參數（LLM 可能只輸出部分欄位）
                new_case = self._fill_missing_params(
                    new_case, self.config.domain_types, self.config.domain_bounds, self.config.domain_values
                )

                # 路徑可達性檢查：sequential 模式——前置節點應為 False，若 LLM 輸出為 True 則覆蓋
                if self.config.preceding_direction == "sequential" and best_preceding and smt_result.model_python:
                    for _pn in best_preceding:
                        try:
                            if bool(eval(_pn.expression_str, {"__builtins__": {}}, dict(new_case))):  # noqa: S307
                                path_vars = {v for _c in _pn.condition_set.conditions for v in _c.var_names}
                                new_case = dict(new_case)
                                for _var in path_vars:
                                    if _var in smt_result.model_python:
                                        new_case[_var] = smt_result.model_python[_var]
                        except Exception:
                            pass

                # 正向路徑修正：none 模式——positive_constraints（如 D1, D2）應為 True，
                # 若 LLM 輸出讓它為 False，強制用 SMT 值覆蓋，確保測試能到達目標節點
                if _positive and smt_result.model_python:
                    for _pn in _positive:
                        try:
                            if not bool(eval(_pn.expression_str, {"__builtins__": {}}, dict(new_case))):  # noqa: S307
                                path_vars = {v for _c in _pn.condition_set.conditions for v in _c.var_names}
                                new_case = dict(new_case)
                                for _var in path_vars:
                                    if _var in smt_result.model_python:
                                        new_case[_var] = smt_result.model_python[_var]
                        except Exception:
                            pass

                # 負向路徑修正：none 模式 mode=2——negative_constraints（如 D2）應為 False，
                # 若 LLM 輸出讓它為 True，強制用 SMT 值覆蓋（確保進入 else 分支）
                if _negative and smt_result.model_python:
                    for _pn in _negative:
                        try:
                            if bool(eval(_pn.expression_str, {"__builtins__": {}}, dict(new_case))):  # noqa: S307
                                path_vars = {v for _c in _pn.condition_set.conditions for v in _c.var_names}
                                new_case = dict(new_case)
                                for _var in path_vars:
                                    if _var in smt_result.model_python:
                                        new_case[_var] = smt_result.model_python[_var]
                        except Exception:
                            pass

                # 🌟 決策可達性檢查：LLM 填的非目標欄位可能無意間遮蔽（mask）
                # 目標條件的獨立效果（例如 AND 鏈裡某個必要欄位被設成 False），
                # 導致這組配對執行後決策根本不是預期值，白測一次。
                # 只在驗證失敗時才介入。先在一份「試跑副本」上用 Z3 解逐欄位補到剛好
                # 可達為止，藉此找出「最少需要修正的欄位集合」（順序即後續逐一修補的順序）。
                # 修補時「逐一」進行，不整批丟給 LLM：每補一個欄位就馬上驗證可達性，
                # 可達就停；不可達才繼續下一個欄位——此時前面已定案的欄位當作固定上下文，
                # 讓後面的欄位有機會跟它搭配一致（欄位彼此有數值關聯時尤其重要，例如
                # tcas_sir_copy 的 Own_Tracked_Alt/Other_Tracked_Alt，各自獨立在合法區間
                # 內選值不保證兩者搭配後仍可達）。整組逐一試過仍不可達時，放棄目前累積的
                # 部分 LLM 值，整組欄位改用 Z3 原始解覆蓋——因為 Z3 那組解是互相搭配好、
                # 保證可達的一組值，若只保留其中幾個欄位混用 LLM 的值，Z3 解不再保證有效。
                # 其餘未被判定為遮蔽的欄位（含 LLM 選的 OR 群組組合）維持原樣，保留多樣性。
                if smt_result.model_python:
                    try:
                        _reachable = bool(
                            eval(dn.expression_str, {"__builtins__": {}}, dict(new_case))  # noqa: S307
                        )
                    except Exception:
                        _reachable = False
                    if not _reachable:
                        # 試跑：只是為了找出最少需要修正的欄位集合與順序，不影響 new_case
                        _dry_case = dict(new_case)
                        _masked_vars: list[str] = []
                        for _cond in dn.condition_set.conditions:
                            if _cond.cond_id == gap.condition_id:
                                continue
                            for _var in _cond.var_names:
                                if (_var in smt_result.model_python
                                        and _dry_case.get(_var) != smt_result.model_python[_var]):
                                    _dry_case[_var] = smt_result.model_python[_var]
                                    _masked_vars.append(_var)
                                    try:
                                        if bool(eval(dn.expression_str, {"__builtins__": {}}, dict(_dry_case))):  # noqa: S307
                                            break
                                    except Exception:
                                        pass
                            else:
                                continue
                            break

                        _patched_fields: list[str] = []
                        _patch_methods: list[str] = []
                        _llm_attempts = 0
                        if _masked_vars:
                            _candidate = dict(new_case)
                            _orig_validator = self.sampler.validator
                            _became_reachable = False
                            # 案例裡「非遮蔽」欄位的目前實際值——這些不會再變動，
                            # 每次條件式重新求解都要一併釘死，否則 Z3 會把它們當自由
                            # 變數重新配置，算出的區間只保證「配合 Z3 自己選的其他欄位
                            # 值」才成立，不保證配合這個案例實際已固定的其他欄位值。
                            _context_fixed: dict[str, object] = {
                                k: v for k, v in new_case.items()
                                if k in self.config.domain_types and k not in _masked_vars
                            }
                            _fixed_so_far: dict[str, object] = {}
                            for _var in _masked_vars:
                                # 條件式重新求解：把「非遮蔽欄位的實際值」+「前面已定案的
                                # 遮蔽欄位＝實際選定的值」都釘死，只留目前這個欄位自由，
                                # 這樣算出來的區間才是配合整個案例現況、保證可達的真實範圍
                                # ——數值上互相耦合的欄位（例如 tcas_sir_copy 的
                                # Own_Tracked_Alt/Other_Tracked_Alt）才有機會湊出一致的組合。
                                _step_result = smt_result
                                try:
                                    _cond_result = self.smt.synthesize(
                                        dn, gap, self.config.domain_types,
                                        excluded_solutions=self._solution_history.get(gap.condition_id),
                                        positive_constraints=_positive,
                                        negative_constraints=_negative,
                                        fixed_values={**_context_fixed, **_fixed_so_far},
                                    )
                                    if _cond_result.satisfiable:
                                        _step_result = _cond_result
                                except (Z3UNSATError, Z3TimeoutError):
                                    pass  # 條件式求解失敗：退回原始邊際區間，仍可嘗試

                                _bound_by_var = {
                                    bs.var_name: bs for bs in (_step_result.bound_specs or [])
                                }
                                _exact_value = (_step_result.model_python or {}).get(
                                    _var, smt_result.model_python[_var]
                                )

                                if self.config.domain_types.get(_var) == "bool":
                                    _req = bool(_exact_value)
                                    _required_bools = {_var: _req}
                                    _patch_rules = [DomainRule(
                                        field=_var, description=f"{_var} must be {_req}",
                                        validator=lambda v, req=_req: isinstance(v, bool) and v == req,
                                    )]
                                else:
                                    _bs = _bound_by_var.get(_var)
                                    if _bs is not None and _bs.interval is not None:
                                        _lo, _hi = _bs.interval
                                    elif _var in self.config.domain_bounds:
                                        _lo, _hi = self.config.domain_bounds[_var]
                                    else:
                                        _lo, _hi = (0, 9999999)
                                    _required_bools = {}
                                    _patch_rules = [DomainRule(
                                        field=_var, description=f"{_var} in [{_lo},{_hi}]",
                                        validator=lambda v, lo=_lo, hi=_hi: (
                                            isinstance(v, (int, float)) and not isinstance(v, bool)
                                            and lo <= v <= hi
                                        ),
                                    )]

                                _patch_prompt = self.prompt.build_mask_patch(
                                    _candidate, [_var], self.config.domain_types,
                                    _required_bools, _bound_by_var,
                                    self.config.func_signature, self.config.domain_context,
                                )
                                self._emit_visualization_event(
                                    "mask_patch_progress", 2, "mask_patch", iteration=iteration,
                                    obligation_id=f"{gap.condition_id}_{gap.flip_direction}",
                                    variable=_var, index=len(_patched_fields) + 1, total=len(_masked_vars),
                                )
                                _repair_before = len(self.sampler.repair_log)
                                self.sampler.validator = DomainValidator(_patch_rules)
                                try:
                                    _partial, _ = self.sampler.sample(
                                        _patch_prompt, fallback_values={_var: _exact_value},
                                        on_attempt=self._llm_attempt_hook(
                                            iteration, f"{gap.condition_id}_{gap.flip_direction}", variable=_var,
                                        ),
                                    )
                                    _llm_attempts += 1
                                    _used_fallback = len(self.sampler.repair_log) > _repair_before
                                    if _var in _partial:
                                        _candidate[_var] = _partial[_var]
                                    _patched_fields.append(_var)
                                    _patch_methods.append("z3_fallback" if _used_fallback else "llm")
                                except LLMSamplingError:
                                    # 這個欄位 LLM 完全生不出合法值：直接用條件式 Z3 精確值頂上
                                    _candidate[_var] = _exact_value
                                    _patched_fields.append(_var)
                                    _patch_methods.append("z3_hard_fallback")
                                finally:
                                    self.sampler.validator = _orig_validator

                                _fixed_so_far[_var] = _candidate[_var]

                                try:
                                    _became_reachable = bool(
                                        eval(dn.expression_str, {"__builtins__": {}}, dict(_candidate))  # noqa: S307
                                    )
                                except Exception:
                                    _became_reachable = False
                                if _became_reachable:
                                    new_case = _candidate
                                    break
                            else:
                                _became_reachable = False

                            if not _became_reachable:
                                # 保底：整組逐一試過仍不可達，放棄部分 LLM 值，
                                # 整組欄位改用 Z3 原始解覆蓋，保證流程能收斂
                                for _var in _masked_vars:
                                    new_case[_var] = smt_result.model_python[_var]
                                _patched_fields = list(_masked_vars)
                                _patch_methods = ["z3_hard_fallback"] * len(_masked_vars)

                        if _patched_fields:
                            self._reachability_patches.append({
                                "gap": gap.condition_id,
                                "iteration": iteration,
                                "patched_fields": _patched_fields,
                                "methods": _patch_methods,
                                "llm_attempts": _llm_attempts,
                            })
                            failure_log.append(
                                f"MASK_PATCHED:{gap.condition_id}:"
                                + ",".join(f"{f}={m}" for f, m in zip(_patched_fields, _patch_methods))
                            )

                iter_detail["generated_cases"].append({
                    "type": "llm_true",
                    "values": new_case,
                })
                self._emit_visualization_event(
                    "candidate_generated", 3, "test_generation", iteration=iteration,
                    test_id=f"candidate-{iteration}", inputs={
                        k: v for k, v in new_case.items() if not str(k).startswith("__")
                    }, status="候選",
                )

                # 記錄此次 true 側解（以 model_python 為錨點，因為它是 SMT 的合法解）
                # 下次同一 gap 的 synthesize 會排除此錨點的鄰域，確保多樣性
                anchor = smt_result.model_python or {}
                self._solution_history.setdefault(gap.condition_id, []).append(anchor)

                # Z3 合成 False 側：固定非目標條件的變數值 → 保證 _others_ok 成立
                comp_test = self.smt.synthesize_complement(
                    dn, gap, self.config.domain_types, new_case
                )

                if comp_test is None and smt_result.model_python:
                    # LLM True 側可能讓 OR 結構中的遮罩條件阻擋目標條件獨立翻轉
                    # 只覆蓋「與目標條件有 OR 耦合的其他條件」所使用的變數，保留 LLM 其餘輸出
                    try:
                        coupled = dn.condition_set.get_coupled(gap.condition_id)
                        mask_vars: set[str] = set()
                        for coupled_cond, coupling_type in coupled:
                            if coupling_type == "OR":
                                mask_vars.update(coupled_cond.var_names)
                        if mask_vars:
                            merged = dict(new_case)
                            for var in mask_vars:
                                if var in smt_result.model_python:
                                    merged[var] = smt_result.model_python[var]
                            comp_test = self.smt.synthesize_complement(
                                dn, gap, self.config.domain_types, merged
                            )
                            if comp_test is not None:
                                new_case = merged  # 部分覆蓋後的版本：LLM 主體 + SMT 解遮罩
                    except Exception:
                        pass

                if comp_test is None:
                    # 補集找不到：LLM True 側選擇不佳，條件理論上仍可達
                    cnt = self._comp_failures.get(gap.condition_id, 0) + 1
                    self._comp_failures[gap.condition_id] = cnt
                    if cnt >= 3:
                        # 暫時跳過此 gap，待其他 gap 完成後回來重試（不加入 _infeasible）
                        self._temp_skipped.add(gap.condition_id)
                        failure_log.append(f"COMP_SKIPPED:{gap.condition_id}")
                    # 仍執行 True 側（加入 log 備用，但不強制配對）
                    true_id = self._run_test(runtime, new_case, log)
                    loss_before_true = target_matrix.compute_loss()
                    true_accepted = self.gate.evaluate(target_matrix, log, true_id)
                    loss_after_true = target_matrix.compute_loss()
                    iter_detail["gate_results"].append({
                        "side": "true",
                        "test_id": true_id,
                        "case": new_case,
                        "accepted": true_accepted,
                        "loss_before": loss_before_true,
                        "loss_after": loss_after_true,
                        "reason": "coverage_improved" if true_accepted else f"no_coverage_gain（loss {loss_before_true} → {loss_after_true}）",
                    })
                    llm_entry = {**new_case, "__test_id": true_id, "__source": "llm"}
                    all_generated.append(llm_entry)
                    if true_accepted:
                        test_suite.append(llm_entry)
                        _gkey = f"{gap.condition_id}_{gap.flip_direction}"
                        if _gkey not in self._gap_map:
                            self._gap_map[_gkey] = {"status": "covered", "condition_id": gap.condition_id, "flip_direction": gap.flip_direction, "test_id": true_id, "test_case": {k: v for k, v in new_case.items() if not k.startswith("__")}}
                else:
                    # 補集可行：重設失敗計數，執行兩側後 Gate 驗證
                    self._comp_failures[gap.condition_id] = 0
                    iter_detail["generated_cases"].append({
                        "type": "smt_complement",
                        "values": comp_test,
                    })

                    true_id = self._run_test(runtime, new_case, log)
                    loss_before_true = target_matrix.compute_loss()
                    true_accepted = self.gate.evaluate(target_matrix, log, true_id)
                    loss_after_true = target_matrix.compute_loss()

                    false_id = self._run_test(runtime, comp_test, log)
                    loss_before_false = target_matrix.compute_loss()
                    false_accepted = self.gate.evaluate(target_matrix, log, false_id)
                    loss_after_false = target_matrix.compute_loss()
                    
                    iter_detail["gate_results"].append({
                        "side": "true",
                        "test_id": true_id,
                        "case": new_case,
                        "accepted": true_accepted,
                        "loss_before": loss_before_true,
                        "loss_after": loss_after_true,
                        "reason": "coverage_improved" if true_accepted else f"no_coverage_gain（loss {loss_before_true} → {loss_after_true}）",
                    })
                    iter_detail["gate_results"].append({
                        "side": "false",
                        "test_id": false_id,
                        "case": comp_test,
                        "accepted": false_accepted,
                        "loss_before": loss_before_false,
                        "loss_after": loss_after_false,
                        "reason": "coverage_improved" if false_accepted else f"no_coverage_gain（loss {loss_before_false} → {loss_after_false}）",
                    })
                    
                    llm_entry = {**new_case, "__test_id": true_id, "__source": "llm"}
                    comp_entry = {**comp_test, "__test_id": false_id, "__source": "smt_comp"}
                    # 不論 Gate 結果，all_generated 均記錄（供多樣性分析用）
                    all_generated.append(llm_entry)
                    all_generated.append(comp_entry)

                    # 注意：此處 Gate 已側執行完了，上面的 evaluate() 一併修改了矩陣
                    if true_accepted:
                        test_suite.append(llm_entry)
                        _gkey = f"{gap.condition_id}_{gap.flip_direction}"
                        if _gkey not in self._gap_map:
                            self._gap_map[_gkey] = {"status": "covered", "condition_id": gap.condition_id, "flip_direction": gap.flip_direction, "test_id": true_id, "test_case": {k: v for k, v in new_case.items() if not k.startswith("__")}}
                    if false_accepted:
                        test_suite.append(comp_entry)
                        _comp_flip = "F2T" if gap.flip_direction == "T2F" else "T2F"
                        _ckey = f"{gap.condition_id}_{_comp_flip}"
                        if _ckey not in self._gap_map:
                            self._gap_map[_ckey] = {"status": "covered", "condition_id": gap.condition_id, "flip_direction": _comp_flip, "test_id": false_id, "test_case": {k: v for k, v in comp_test.items() if not k.startswith("__")}}

                # 🌟 [新增] 收集此輪測試產生的錯誤訊息，供下輪 Prompt 使用
                new_error_msgs = []
                for record in log.records[log_size_before_tests:]:
                    if record.error_msg:
                        new_error_msgs.append(record.error_msg)
                # 檢查 LLM 輸出是否超出 SMT bound_specs 可行範圍，違反者反饋給下輪
                if smt_result.bound_specs:
                    for _bs in smt_result.bound_specs:
                        if _bs.interval is None:
                            continue
                        _val = new_case.get(_bs.var_name)
                        if _val is None:
                            continue
                        _lo, _hi = _bs.interval
                        try:
                            if not (_lo <= float(_val) <= _hi):
                                new_error_msgs.append(
                                    f"{_bs.var_name} 值為 {_val}，超出可行範圍 [{int(_lo)}, {int(_hi)}]，請修正"
                                )
                        except (TypeError, ValueError):
                            pass
                # 取最近 5 筆錯誤（避免 prompt 過長），更新 error_history
                error_history = new_error_msgs[-5:] if new_error_msgs else []
                # Gate 失敗計數：本輪兩側均被拒則遞增，任一側通過則重設
                _gate_accepted = any(r.get("accepted") for r in iter_detail.get("gate_results", []))
                if _gate_accepted:
                    self._gate_failures[gap.condition_id] = 0
                else:
                    self._gate_failures[gap.condition_id] = self._gate_failures.get(gap.condition_id, 0) + 1
                # 🌟 [新增] 記錄此次迭代的詳細日誌
                iteration_details.append(iter_detail)
            except LLMSamplingError as _llm_exc:
                failure_log.append(f"LLM_FAIL:{str(_llm_exc)[:80]}")
                # 清空錯誤史以記錄 LLM 層錯誤
                error_history = []
                # 🌟 [新增] 記錄此次迭代的詳細日誌（即使失敗）
                iter_detail["error"] = str(_llm_exc)[:200]
                iteration_details.append(iter_detail)

            _match_new_tests()
            loss_history.append(_total_loss())
            _covered_after_iteration = {
                (cid, flip) for matrix in matrices for cid, flip in matrix._covered
            }
            _evidence_now = {key: tid for matrix in matrices for key, tid in matrix._evidence.items()}
            for _cid, _flip in sorted(_covered_after_iteration - _covered_before_iteration):
                self._emit_visualization_event(
                    "obligation_resolved", 2, "validation", iteration=iteration,
                    obligation_id=f"{_cid}_{_flip}", status="covered",
                    test_id=_evidence_now.get((_cid, _flip)),
                )
            self._emit_visualization_event(
                "coverage_updated", 2, "validation", iteration=iteration,
                raw=_raw_coverage(), feasible=_total_coverage(),
            )

        # ── 步驟 5.5：每個缺口的真實佐證（原本是重播 all_generated，現在迴圈中配對當下就記錄，見 _match_new_tests）──
        # 從空矩陣重新播放全部案例（含隨機初始、LLM True 側、Z3 補集 False 側，
        # 也包含被 Gate 否決的案例——覆蓋率矩陣看的是「探針有沒有跑到」，跟
        # Gate 有沒有接受無關）。MCDCCoverageEngine._check_pair 在真正判定一組
        # 獨立對有效的當下，會把「條件值=True 的那筆」跟「條件值=False 的
        # 那筆」測試 id 一併寫進 matrix._evidence——這裡直接讀出來就是實際
        # 參與驗證的那組配對，不用另外重新猜測或重新驗證一次。
        #
        # 🐛 BUG 修復歷程：
        #   v1（舊版）用同一顆 _tid 同時當兩個方向的佐證，導致兩個方向顯示
        #       同一筆互相矛盾的案例；且只在 test_suite 裡找，被 Gate 拒絕
        #       的案例即使是真正造成覆蓋的那筆也顯示不出來。
        #   v2（前一版）改成各自獨立找「條件值方向對」的案例，但沒驗證兩筆
        #       案例真的構成有效配對，可能兩筆案例根本沒到達目標決策節點、
        #       決策也沒有不同，顯示出來的佐證是誤導的。
        #   v3（本版）：不在 orchestrator 這層另外重新實作一次配對驗證，而是
        #       讓 _check_pair 在它本來就會做的驗證通過時，直接記錄下真正
        #       用到的兩筆測試 id，orchestrator 只需要讀取這個記錄。
        # 不再重播：迴圈中途 continue 掉的輪次可能還有沒配對過的案例，補配對一次後，
        # 直接用迴圈裡的矩陣（佐證在配對成立的當下就記好了）
        _match_new_tests()
        _replay_mats = matrices

        def _resolve_case(test_id: str | None) -> dict | None:
            if test_id is None:
                return None
            entry = next(
                (e for e in all_generated if e.get("__test_id") == test_id), None
            )
            return {k: v for k, v in entry.items() if not k.startswith("__")} if entry else None

        # ── 步驟 6：組裝結果 ──
        total_tokens = sum(
            cast(int, e.get("total_tokens", 0))
            for e in self.sampler.token_log
        )

        # ── 以矩陣地面真相修正 gap_map ──
        # _gap_map 只記錄「主動瞄準」的缺口；隨機初始測試或附帶覆蓋不在其中，
        # 需對照地面真相補正，否則 UI 顯示錯誤狀態。這裡改用 _replay_mats
        # （重播全部 all_generated 得到的完整結果）而不是 matrices（main 迴圈
        # 用的那份）——matrices 每次迭代只有 target_matrix 那個決策節點會被
        # 拿去跟新測試配對比較，其餘決策節點的矩陣可能漏掉「側面覆蓋」
        # （追其他缺口時生成的測試，剛好也順便覆蓋了這個節點），_replay_mats
        # 才是把 log 裡所有案例對所有決策節點都重新比對過的完整地面真相。
        for dn_i, mat_i in zip(decision_nodes, _replay_mats):
            for _cond in dn_i.condition_set.conditions:
                _cid = _cond.cond_id
                for _flip in ("T2F", "F2T"):
                    _key = f"{_cid}_{_flip}"
                    _in_covered    = (_cid, _flip) in mat_i._covered
                    existing_status = self._gap_map.get(_key, {}).get("status")
                    if _in_covered and existing_status != "covered":
                        # 隱性覆蓋（隨機初始或其他缺口附帶覆蓋）：直接讀
                        # _check_pair 記錄下來的真實佐證測試 id。
                        _covering_tid = mat_i._evidence.get((_cid, _flip))
                        _rep_case = _resolve_case(_covering_tid)
                        self._gap_map[_key] = {
                            "status": "covered",
                            "condition_id": _cid,
                            "flip_direction": _flip,
                            "implicit": True,
                            "test_id": _covering_tid,
                            "test_case": _rep_case,
                        }
                    elif _in_covered and mat_i._evidence.get((_cid, _flip)):
                        # 主動瞄準的缺口：原本記的是 Gate 接受當下的那筆，不一定是配對裡
                        # 這個方向該有的那筆（T2F 可能記成條件為 True 的案例）。統一改用
                        # 配對成立當下記下的佐證，報告跟即時事件看到的會是同一筆
                        _covering_tid = mat_i._evidence[(_cid, _flip)]
                        self._gap_map[_key]["test_id"] = _covering_tid
                        self._gap_map[_key]["test_case"] = _resolve_case(_covering_tid)

        # 補全 condition_expr 並填入剩餘真正未覆蓋缺口
        _cond_expr = {c.cond_id: c.expression for dn_i in decision_nodes for c in dn_i.condition_set.conditions}
        for _cid, _expr in _cond_expr.items():
            for _flip in ("T2F", "F2T"):
                _key = f"{_cid}_{_flip}"
                if _key not in self._gap_map:
                    self._gap_map[_key] = {"status": "uncovered", "condition_id": _cid, "flip_direction": _flip}
                self._gap_map[_key]["condition_expr"] = _expr

        # Freeze Loop A from replayable independence-pair evidence only.
        observations = {row["test_id"]: row for row in self.execution_log
                        if row.get("test_id")}
        generated_by_id = {entry.get("__test_id"): entry for entry in all_generated
                           if entry.get("__test_id")}

        def _observation(row: dict[str, object]) -> tuple[str, str, str]:
            return (str(row.get("status", "")), str(row.get("value_repr", "")),
                    str(row.get("exception_type", "")))

        preliminary_pairs = IndependencePairMatcher.find(
            matrices, log, lambda test_id: observations.get(test_id, {}).get("status") == "return"
        )
        replay_ok: set[str] = set()
        for test_id in {item for pair in preliminary_pairs for item in pair.test_ids}:
            entry = generated_by_id.get(test_id)
            expected = observations.get(test_id)
            if entry is None or expected is None:
                continue
            public = {key: value for key, value in entry.items() if not key.startswith("__")}
            replay_id = self._run_test(runtime, public, log)
            replay_row = self.execution_log[-1]
            replay_row["loop_a_role"] = "deterministic_replay"
            replay_row["replays_test_id"] = test_id
            if _observation(expected) == _observation(replay_row):
                replay_ok.add(test_id)

        pair_matches = [pair for pair in preliminary_pairs
                        if all(test_id in replay_ok for test_id in pair.test_ids)]
        paired_conditions = {pair.condition_id for pair in pair_matches}
        observed_tests = list(dict.fromkeys(record.test_id for record in log.records))
        for decision in decision_nodes:
            first_id = decision.condition_set.conditions[0].cond_id
            record_maps = [{record.cond_id: record for record in log.get_by_test(test_id)}
                           for test_id in observed_tests]
            for condition in decision.condition_set.conditions:
                short_circuited = any(first_id in records and condition.cond_id not in records
                                      for records in record_maps)
                if short_circuited and condition.cond_id not in paired_conditions:
                    obligation_planner.mark_unsupported(
                        condition.cond_id, "SHORT_CIRCUIT_NO_STRICT_PAIR"
                    )
        accepted_ids = {test_id for pair in pair_matches for test_id in pair.test_ids}
        baseline_v0 = [entry for entry in all_generated if entry.get("__test_id") in accepted_ids]
        test_suite[:] = baseline_v0

        candidate_pool = CandidatePool()
        for attempt, entry in enumerate(all_generated, start=1):
            test_id = str(entry.get("__test_id", ""))
            public = {key: value for key, value in entry.items() if not key.startswith("__")}
            candidate_pool.add(CandidateRecord(
                test_id=test_id, case=public, source=str(entry.get("__source", "unknown")),
                target_gap=str(entry.get("__target_gap", "")),
                strategy=str(entry.get("__source", "unknown")), attempt=attempt,
                consumed_budget=attempt,
                outcome=str(observations.get(test_id, {}).get("status", "unknown")),
            ))
        evidence_store = EvidenceStore()
        for pair in pair_matches:
            evidence_store.add("STRUCTURAL_GAIN", list(pair.test_ids),
                               obligation_id=pair.obligation_id,
                               details={"decision_id": pair.decision_id,
                                        "condition_id": pair.condition_id,
                                        "direction": pair.direction,
                                        "subtype": "ADDS_MCDC_PAIR"})
        for record in candidate_pool.to_list():
            if record["test_id"] and record["test_id"] not in accepted_ids:
                evidence_store.add(
                    "PAIR_INCOMPLETE", [str(record["test_id"])],
                    obligation_id=str(record.get("target_gap", "")),
                    details={"reason": "candidate_did_not_complete_replayable_pair",
                             "strategy": record.get("strategy", "")},
                )

        loop_a_candidate_count = len(candidate_pool.to_list())
        loop_a_accepted_count = len(baseline_v0)
        loop_b_evidence = self._run_loop_b(
            source_path, runtime, log, decision_nodes, test_suite, all_generated,
            candidate_pool, evidence_store,
        ) if self.config.loop_b_enabled else {
            "enabled": False, "budget": {}, "manifest": {},
            "independent_evaluation": {},
        }
        budget_summary = dict(loop_b_evidence.get("budget", {}))
        budget_summary.update({
            "loop_a_candidate_executions": loop_a_candidate_count,
            "loop_a_accepted_tests": loop_a_accepted_count,
            "total_candidate_executions": len(candidate_pool.to_list()),
            "total_accepted_tests": len(test_suite),
            "random_seed": self.config.random_seed,
        })
        stop_mapping = {
            "SMT_UNSUPPORTED": "UNSUPPORTED",
            "SMT_UNSAT": "INFEASIBLE",
            "PATH_UNSAT": "INFEASIBLE",
            "COMP_SKIPPED": "NO_PROGRESS",
            "GATE_EXHAUSTED": "NO_PROGRESS",
            "SMT_TIMEOUT": "TIMEOUT",
            "LLM_FAIL": "NO_PROGRESS",
        }
        for failure in failure_log:
            category = next((value for prefix, value in stop_mapping.items()
                             if failure.startswith(prefix)), "NO_PROGRESS")
            evidence_store.add(category, [], details={"phase": "loop_a", "message": failure})
        if iteration >= self.config.max_iterations and _total_loss() > 0:
            evidence_store.add("BUDGET_EXHAUSTED", [],
                               details={"phase": "loop_a", "budget": "max_iterations"})
        for row in self.execution_log:
            evidence_store.add(
                "EXECUTION_TRACE", [str(row.get("test_id", ""))],
                details={**row,
                         "oracle_verdict": "PASS" if row.get("status") == "return" else "UNKNOWN"},
            )
        evidence_store.add("BUDGET_CONSUMED", [], details=budget_summary)

        # ── 建構各決策節點的靜態 2^k 真值表 ──
        # 從 ProbeLog 收集每個 test case 的條件真假值（以 decision_id+combo 為 key）
        _tested: dict[str, dict[tuple, str]] = {}   # node_id → {combo_tuple: test_id}
        for _tc_entry in test_suite:
            _tid = _tc_entry.get("__test_id", "")
            if not _tid:
                continue
            _recs = log.get_by_test(_tid)
            _rec_map = {r.cond_id: r for r in _recs}
            for _dn_i in decision_nodes:
                _conds_i = _dn_i.condition_set.conditions
                _combo_t = tuple(
                    _rec_map[c.cond_id].value if c.cond_id in _rec_map else None
                    for c in _conds_i
                )
                if None in _combo_t:
                    continue
                _node_tested = _tested.setdefault(_dn_i.node_id, {})
                if _combo_t not in _node_tested:
                    _node_tested[_combo_t] = _tid

        _decision_truth_tables: dict[str, dict] = {}
        for _dn_i in decision_nodes:
            _conds_i = _dn_i.condition_set.conditions
            _k = len(_conds_i)
            _node_tested = _tested.get(_dn_i.node_id, {})
            _rows = []
            for _mask in range(1 << _k):
                _combo = tuple(bool(_mask >> _i & 1) for _i in range(_k))
                _dec   = self._eval_decision(_dn_i.expression_str, _conds_i, _combo)
                _tid   = _node_tested.get(_combo)
                _rows.append({
                    "combo":          list(_combo),
                    "decision":       _dec,
                    "covered":        _tid is not None,
                    "covering_test":  _tid,
                })
            _decision_truth_tables[_dn_i.node_id] = {
                "line_no":    _dn_i.line_no,
                "expression": _dn_i.expression_str,
                "conditions": [{"cond_id": c.cond_id, "expression": c.expression}
                               for c in _conds_i],
                "rows":       _rows,
            }

        independent_evaluation = dict(loop_b_evidence.get("independent_evaluation", {}))
        heldout_total = int(independent_evaluation.get("heldout_total", 0))
        if heldout_total > 0 and independent_evaluation.get("replay_status") == "complete":
            heldout_evaluation: dict[str, object] = {
                "status": "COMPLETED",
                "reason": None,
                "fault_set_id": loop_b_evidence.get("manifest", {}).get("manifest_id"),
                "baseline_killed": int(independent_evaluation["baseline_heldout_kills"]),
                "differential_killed": int(independent_evaluation[
                    "differential_evaluation"]["enhanced_heldout_kills"]),
                "regression_oracle_killed": int(
                    independent_evaluation["enhanced_heldout_kills"]
                ),
                "spec_oracle_killed": None,
                "total_valid_mutants": heldout_total,
                "incremental_regression_killed": int(
                    independent_evaluation["oracle_confirmed_improvement"]
                ),
            }
        else:
            heldout_evaluation = {
                "status": "NOT_EVALUATED",
                "reason": "NO_VALID_HELDOUT_FAULT_SET",
                "fault_set_id": None,
                "baseline_killed": None,
                "differential_killed": None,
                "regression_oracle_killed": None,
                "spec_oracle_killed": None,
                "total_valid_mutants": None,
                "incremental_regression_killed": None,
            }

        return IFLResult(
            converged=_total_loss() == 0 and not self._gate_exhausted,
            final_coverage=_total_coverage(),
            raw_coverage=_raw_coverage(),
            feasible_coverage=_total_coverage(),
            test_suite=test_suite,
            iteration_count=iteration,
            total_tokens=total_tokens,
            infeasible_paths=list(self._infeasible - self._gate_exhausted),
            loss_history=loss_history,
            all_generated_cases=all_generated,
            gate_exhausted_paths=list(self._gate_exhausted),
            failure_log=failure_log,
            iteration_details=iteration_details,
            gap_coverage_map=self._gap_map,
            decision_truth_tables=_decision_truth_tables,
            probe_records=[
                {
                    "test_id": r.test_id,
                    "cond_id": r.cond_id,
                    "value": r.value,
                    "decision": r.decision,
                }
                for r in log.records
            ],
            execution_log=self.execution_log,
            loop_b_evidence=loop_b_evidence,
            output_obligations=[item.to_dict() for item in self.parser.output_obligations],
            obligations=obligation_planner.snapshot(matrices),
            candidate_pool=candidate_pool.to_list(),
            accepted_suite=[dict(item) for item in test_suite],
            evidence_store=evidence_store.to_list(),
            budget=budget_summary,
            mutant_manifest=dict(loop_b_evidence.get("manifest", {})),
            independent_evaluation=independent_evaluation,
            enhanced_differential_suite=list(loop_b_evidence.get("differential_suite", test_suite)),
            enhanced_oracle_suite=list(loop_b_evidence.get("oracle_suite", test_suite)),
            structural_evidence_view=list(loop_b_evidence.get("structural_evidence_view", [])),
            oracle_assertions=list(loop_b_evidence.get("oracle_assertions", [])),
            heldout_mutation_evaluation=heldout_evaluation,
            real_bug_replay_evaluation={
                "status": "AVAILABLE_AS_BATCH_REPORT",
                "report_id": "state-contracts",
                "bug_pair_ids": ["tqdm-3", "tqdm-6", "tqdm-9"],
                "report_path": "validation/ifl_integration/artifacts/state_contracts/report.json",
            },
            architecture_version="1.0",
            experiment_protocol_version="1.0",
        )

    def _run_loop_b(
        self,
        source_path: str | Path,
        original_module: types.ModuleType,
        log: ProbeLog,
        decisions: list[DecisionNode] | DecisionNode,
        test_suite: list[dict[str, object]],
        all_generated: list[dict[str, object]],
        candidate_pool: CandidatePool | None = None,
        evidence_store: EvidenceStore | None = None,
    ) -> dict:
        """Use guidance mutants to accept compensation tests, then score held-out mutants."""
        if isinstance(decisions, DecisionNode):
            decisions = [decisions]
        candidate_pool = candidate_pool or CandidatePool()
        evidence_store = evidence_store or EvidenceStore()
        source = Path(source_path).read_text(encoding="utf-8")
        guidance_count = max(0, self.config.loop_b_guidance_mutants)
        heldout_count = max(0, self.config.loop_b_heldout_mutants)
        # Use the bounded predicate registry when AST decisions are available.  The
        # legacy numeric builder remains the fallback for callers that do not have
        # decision metadata yet.
        contract = InputContract(
            types=dict(self.config.domain_types),
            values=dict(self.config.domain_values),
            bounds=dict(self.config.domain_bounds),
        )
        function_name = self.config.func_name or ""
        mutants, predicate_inventory = build_predicate_registry(
            source, decisions, contract, guidance_count + heldout_count, function_name
        )
        if not mutants and not predicate_inventory:
            mutants = build_mutants(source, guidance_count + heldout_count)
            predicate_inventory = []
        guidance, heldout, manifest = split_mutants(
            source, mutants, guidance_count, heldout_count, self.config.random_seed
        )
        baseline = [dict(entry) for entry in test_suite]
        differential_accepted: list[dict[str, object]] = []
        oracle_accepted: list[dict[str, object]] = []
        structural_evidence: list[dict[str, object]] = []
        oracle_assertions: list[dict[str, object]] = []
        accepted_case_keys = {case_key(entry) for entry in baseline}
        budget = BudgetController(
            max_candidate_executions=max(0, self.config.max_candidate_executions),
            max_accepted_tests=max(0, self.config.max_accepted_tests),
            max_no_progress_attempts=max(0, self.config.max_no_progress_attempts),
        )
        execution_start = len(self.execution_log)
        evidence: dict = {
            "enabled": True,
            "baseline_size": len(baseline),
            "registry": [self._mutant_summary(
                mutant, "guidance" if mutant.mutant_id in manifest.guidance_mutant_ids else "heldout"
            ) for mutant in mutants],
            "predicate_inventory": predicate_inventory,
            "eligibility_status": (
                "GUIDANCE_MUTANTS_AVAILABLE" if mutants else "LOOP_B_NOT_APPLICABLE"
            ),
            "manifest": manifest.to_dict(),
            "guidance": [],
            "output_frontier": [],
            "heldout": [],
            "accepted_count": 0,
        }
        telemetry = CandidateTelemetry(
            self.config.loop_b_telemetry_path,
            self.config.loop_b_telemetry_pair_id,
            self.config.loop_b_telemetry_seed,
        )

        def public_case(entry: dict[str, object]) -> dict[str, object]:
            return {key: value for key, value in entry.items() if not key.startswith("__")}

        def outcome(module: types.ModuleType, case: dict[str, object], role: str) -> tuple[str, str, str]:
            started = time.monotonic()
            self._run_test(module, case, log)
            row = self.execution_log[-1]
            row["loop_b_role"] = role
            elapsed = time.monotonic() - started
            row["elapsed_seconds"] = elapsed
            if self.config.per_test_timeout and elapsed > self.config.per_test_timeout:
                row["soft_timeout"] = True
                return ("timeout", "", "Timeout")
            return (str(row["status"]), str(row.get("value_repr", "")), str(row.get("exception_type", "")))

        def differs(mutant_module: types.ModuleType, case: dict[str, object], role: str) -> bool:
            original = outcome(original_module, case, f"{role}:original")
            mutant = outcome(mutant_module, case, f"{role}:mutant")
            return original[0] == "return" and EvidenceGate.kills(original, mutant)

        def predicate_sensitive(mutant: Mutant, case: dict[str, object]) -> bool:
            if not mutant.original_expression or not mutant.mutated_expression:
                return False
            try:
                original_predicate = bool(eval(mutant.original_expression,
                                               {"__builtins__": {}}, dict(case)))  # noqa: S307
                mutated_predicate = bool(eval(mutant.mutated_expression,
                                              {"__builtins__": {}}, dict(case)))  # noqa: S307
                return original_predicate != mutated_predicate
            except Exception:
                return False

        for mutant in guidance:
            mutant_module = self.runtime.load(source_path, mutant.source)
            baseline_killed = any(differs(mutant_module, public_case(entry), mutant.mutant_id)
                                  for entry in baseline)
            row = {**self._mutant_summary(mutant, "guidance"), "baseline_killed": baseline_killed,
                   "accepted_test": None}
            if baseline_killed:
                telemetry.append({
                    "event": "target_skipped", "candidate_id": None,
                    "candidate_hash": None, "target_mutant_id": mutant.mutant_id,
                    "target_decision_id": None, "strategy": None,
                    "canonical_input": None, "generated": False,
                    "domain_verdict": "NOT_EVALUATED",
                    "fixed_execution_status": "NOT_EVALUATED",
                    "duplicate_input": None, "duplicate_test_oracle": None,
                    "reached": None, "infected": None, "output_different": None,
                    "assertion_created": None,
                    "original_oracle_verdict": "NOT_EVALUATED",
                    "mutant_oracle_verdict": "NOT_EVALUATED",
                    "evidence_gate_verdict": "NOT_EVALUATED",
                    "accepted_to_suite": False,
                    "rejection_reason": "BASELINE_ALREADY_KILLS_GUIDANCE_MUTANT",
                    "suite_delta": 0, "budget_consumed": budget.candidate_executions,
                })
            if not baseline_killed:
                mapped = [item for item in decisions if item.node_id == mutant.mapped_decision_id]
                if mutant.mapping_status != "MAPPED" or not mapped:
                    row["stop_reason"] = "UNMAPPED_MUTANT"
                    row["mapping_status"] = mutant.mapping_status
                    evidence["eligibility_status"] = "UNMAPPED_MUTANT"
                    evidence["guidance"].append(row)
                    continue
                target_decision = mapped[0]
                cases = CandidatePlanner.typed_candidates(
                    baseline, mutant, contract, max(0, self.config.loop_b_candidate_budget)
                )
                if not cases:
                    cases = CandidatePlanner.guidance_candidates(
                        baseline, mutant.boundary_case,
                        max(0, self.config.loop_b_candidate_budget),
                        lambda: self._generate_random_test(
                            target_decision, self.config.domain_types,
                            self.config.domain_bounds, self.config.domain_values
                        ),
                    )
                candidate_ids: list[str] = []
                for planned_attempt, (planned_case, planned_strategy) in enumerate(cases, start=1):
                    candidate_id = f"{mutant.mutant_id}:{planned_attempt}"
                    candidate_ids.append(candidate_id)
                    telemetry.append({
                        "event": "candidate_generated", "candidate_id": candidate_id,
                        "candidate_hash": candidate_hash(planned_case),
                        "target_mutant_id": mutant.mutant_id,
                        "target_decision_id": target_decision.node_id,
                        "strategy": planned_strategy,
                        "canonical_input": canonical_input(planned_case),
                        "generated": True, "domain_verdict": "PENDING",
                        "fixed_execution_status": "PENDING",
                        "duplicate_input": None, "duplicate_test_oracle": None,
                        "reached": None, "infected": None, "output_different": None,
                        "assertion_created": None,
                        "original_oracle_verdict": "PENDING",
                        "mutant_oracle_verdict": "PENDING",
                        "evidence_gate_verdict": "PENDING",
                        "accepted_to_suite": False, "rejection_reason": "PENDING",
                        "suite_delta": 0, "budget_consumed": budget.candidate_executions,
                    })
                for attempt, (case, strategy) in enumerate(cases, start=1):
                    if not budget.can_execute():
                        row["stop_reason"] = budget.stop_reason
                        telemetry.append({
                            "event": "candidate_evaluated", "candidate_id": candidate_ids[attempt - 1],
                            "candidate_hash": candidate_hash(case),
                            "target_mutant_id": mutant.mutant_id,
                            "target_decision_id": target_decision.node_id,
                            "strategy": strategy, "canonical_input": canonical_input(case),
                            "generated": True, "domain_verdict": "NOT_EVALUATED",
                            "fixed_execution_status": "NOT_EVALUATED",
                            "duplicate_input": None, "duplicate_test_oracle": None,
                            "reached": False, "infected": False,
                            "output_different": False, "assertion_created": False,
                            "original_oracle_verdict": "NOT_EVALUATED",
                            "mutant_oracle_verdict": "NOT_EVALUATED",
                            "evidence_gate_verdict": "NOT_EVALUATED",
                            "accepted_to_suite": False,
                            "rejection_reason": budget.stop_reason or "BUDGET_EXHAUSTED",
                            "suite_delta": 0, "budget_consumed": budget.candidate_executions,
                        })
                        break
                    budget.executed()
                    duplicate = case_key(case) in accepted_case_keys
                    valid = self.config.domain_validator.validate(json.dumps(case)).passed
                    original = outcome(original_module, case, f"{mutant.mutant_id}:original") if valid else ("", "", "")
                    original_id = str(self.execution_log[-1]["test_id"]) if valid else ""
                    replay = outcome(original_module, case, f"{mutant.mutant_id}:replay") if valid else ("", "", "")
                    mutant_result = outcome(mutant_module, case, f"{mutant.mutant_id}:mutant") if valid else None
                    infected = valid and predicate_sensitive(mutant, case)
                    regression_assertion_valid = bool(
                        mutant_result is not None and original == replay
                        and original[0] == "return"
                        and original != mutant_result
                    )
                    differential_verdict = EvidenceGate.evaluate_candidate(
                        in_domain=valid, original=original, replay=replay,
                        duplicate=duplicate, mutant=mutant_result,
                        mutant_sensitive=infected,
                    )
                    verdict = differential_verdict
                    if differential_verdict.evidence_type == "OUTPUT_DIFFERENT":
                        evidence_store.add(
                            "OUTPUT_DIFFERENT", [original_id] if original_id else [],
                            mutant_id=mutant.mutant_id,
                            details={"accepted": False,
                                     "reason": differential_verdict.reason,
                                     "strategy": strategy,
                                     "reach": mutant_result is not None,
                                     "infect": infected,
                                     "propagate": True,
                                     "original_observation": original,
                                     "mutant_observation": mutant_result},
                        )
                        if regression_assertion_valid:
                            verdict = EvidenceGate.evaluate_candidate(
                                in_domain=valid, original=original, replay=replay,
                                duplicate=duplicate, mutant=mutant_result,
                                mutant_sensitive=infected,
                                regression_assertion_valid=True,
                            )
                    accepted_to_suite = verdict.evidence_type in {
                        "REGRESSION_ORACLE_KILLED", "SPEC_ORACLE_KILLED",
                    }
                    telemetry.append({
                        "event": "candidate_evaluated",
                        "candidate_id": candidate_ids[attempt - 1],
                        "candidate_hash": candidate_hash(case),
                        "target_mutant_id": mutant.mutant_id,
                        "target_decision_id": target_decision.node_id,
                        "strategy": strategy, "canonical_input": canonical_input(case),
                        "generated": True,
                        "domain_verdict": "VALID" if valid else "DOMAIN_INVALID",
                        "fixed_execution_status": original[0] if valid else "NOT_EXECUTED",
                        "duplicate_input": duplicate,
                        "duplicate_test_oracle": duplicate,
                        "reached": mutant_result is not None,
                        "infected": infected,
                        "output_different": bool(mutant_result is not None and original != mutant_result),
                        "assertion_created": regression_assertion_valid,
                        "original_oracle_verdict": (
                            "PASS" if regression_assertion_valid else
                            "FAIL" if valid and original[0] != "return" else "NOT_CONFIRMED"
                        ),
                        "mutant_oracle_verdict": (
                            "FAIL" if regression_assertion_valid else
                            "PASS" if mutant_result is not None else "NOT_EVALUATED"
                        ),
                        "evidence_gate_verdict": verdict.evidence_type,
                        "accepted_to_suite": accepted_to_suite,
                        "rejection_reason": "" if accepted_to_suite else verdict.reason,
                        "suite_delta": 1 if accepted_to_suite else 0,
                        "budget_consumed": budget.candidate_executions,
                    })
                    candidate_pool.add(CandidateRecord(
                        test_id=original_id, case=dict(case), source="loop_b",
                        target_gap=mutant.mutant_id, strategy=strategy,
                        selection_reason="surviving_guidance_mutant",
                        attempt=attempt, consumed_budget=budget.candidate_executions,
                        outcome=verdict.evidence_type,
                    ))
                    if infected:
                        evidence_store.add(
                            "MUTANT_SENSITIVE", [original_id], mutant_id=mutant.mutant_id,
                            details={"strategy": strategy,
                                     "original_predicate": mutant.original_expression,
                                     "mutated_predicate": mutant.mutated_expression,
                                     "xor_witness": dict(case)},
                        )
                    budget.progress(verdict.accepted)
                    if verdict.evidence_type != differential_verdict.evidence_type:
                        evidence_store.add(
                            verdict.evidence_type, [original_id] if original_id else [],
                            mutant_id=mutant.mutant_id,
                            details={"accepted": verdict.accepted, "reason": verdict.reason,
                                     "strategy": strategy, "assertion_replay": "PASS"},
                        )
                    elif verdict.evidence_type != "OUTPUT_DIFFERENT":
                        evidence_store.add(verdict.evidence_type,
                                           [original_id] if original_id else [],
                                           mutant_id=mutant.mutant_id,
                                           details={"accepted": verdict.accepted,
                                                    "reason": verdict.reason,
                                                    "strategy": strategy,
                                                    "reach": mutant_result is not None,
                                                    "infect": infected,
                                                    "propagate": mutant_result is not None and original != mutant_result,
                                                    "original_observation": original,
                                                    "mutant_observation": mutant_result})
                    if differential_verdict.evidence_type == "OUTPUT_DIFFERENT":
                        test_id = original_id
                        accepted = {**case, "__test_id": test_id, "__source": "loop_b_killing",
                                    "__guidance_mutant": mutant.mutant_id,
                                    "__oracle": {
                                        "kind": "original_output_snapshot",
                                        "expected_status": original[0],
                                        "expected_value_repr": original[1],
                                        "expected_exception_type": original[2],
                                    },
                                    "__target_evidence": {
                                        "mutant_id": mutant.mutant_id,
                                        "operator_id": mutant.operator_id or mutant.operator,
                                        "decision_id": mutant.mapped_decision_id,
                                        "condition_id": mutant.mapped_condition_id,
                                    }}
                        differential_accepted.append(accepted)
                    if verdict.evidence_type in {
                        "REGRESSION_ORACLE_KILLED", "SPEC_ORACLE_KILLED",
                    }:
                        oracle_accepted.append(accepted)
                        all_generated.append(accepted)
                        accepted_case_keys.add(case_key(case))
                        row["accepted_test"] = case
                        row["acceptance_strategy"] = strategy
                        evidence["accepted_count"] += 1
                        if verdict.evidence_type == "REGRESSION_ORACLE_KILLED":
                            assertion = {
                                "mutant_id": mutant.mutant_id,
                                "test_case": dict(case),
                                "oracle_kind": "original_output_snapshot",
                                "expected_status": original[0],
                                "expected_value_repr": original[1],
                                "expected_exception_type": original[2],
                                "original_replay": "PASS",
                                "mutant_replay": "FAIL",
                            }
                            oracle_assertions.append(assertion)
                            row["regression_assertion"] = assertion
                        break
            evidence["guidance"].append(row)

        if guidance and all(item.get("baseline_killed") for item in evidence["guidance"]):
            evidence["eligibility_status"] = "NO_COMPENSATION_NEEDED"

        for obligation in self.parser.output_obligations:
            required = obligation.test_case
            covered = any(all(public_case(entry).get(key) == value for key, value in required.items())
                          for entry in test_suite)
            row = {**obligation.to_dict(), "case_present_before": covered, "accepted_test": None}
            if not covered and budget.can_execute():
                template = public_case(baseline[0]) if baseline else {}
                case = {**template, **required}
                budget.executed()
                duplicate = case_key(case) in accepted_case_keys
                valid = self.config.domain_validator.validate(json.dumps(case)).passed
                original = outcome(original_module, case, f"{obligation.obligation_id}:original") if valid else ("", "", "")
                original_id = str(self.execution_log[-1]["test_id"]) if valid else ""
                replay = outcome(original_module, case, f"{obligation.obligation_id}:replay") if valid else ("", "", "")
                verdict = EvidenceGate.evaluate_candidate(
                    in_domain=valid, original=original, replay=replay,
                    duplicate=duplicate, adds_state=valid and not duplicate,
                )
                candidate_pool.add(CandidateRecord(
                    test_id=original_id, case=case, source="loop_b",
                    target_gap=obligation.obligation_id, strategy="boundary",
                    selection_reason="output_frontier", attempt=1,
                    consumed_budget=budget.candidate_executions,
                    outcome=verdict.evidence_type,
                ))
                budget.progress(verdict.accepted)
                evidence_store.add(verdict.evidence_type, [original_id] if original_id else [],
                                   obligation_id=obligation.obligation_id,
                                   details={"accepted": verdict.accepted, "reason": verdict.reason})
                if verdict.accepted:
                    accepted = {**case, "__test_id": original_id,
                                "__source": "loop_b_output_boundary",
                                "__output_obligation": obligation.obligation_id}
                    structural_evidence.append(accepted)
                    row["accepted_test"] = case
                else:
                    row["skipped"] = verdict.evidence_type
                    row["reason"] = verdict.reason
            elif not covered:
                row["skipped"] = budget.stop_reason
            evidence["output_frontier"].append(row)

        # Generation is complete here. Held-out mutants are loaded only by the independent evaluator.
        differential_suite = DifferentialSuiteMerger.merge(baseline, differential_accepted)
        oracle_suite = OracleConfirmedSuiteMerger.merge(baseline, oracle_accepted)
        test_suite[:] = oracle_suite
        heldout_modules: dict[str, types.ModuleType] = {}

        def heldout_killed(mutant: Mutant, entry: dict[str, object], phase: str) -> bool:
            module = heldout_modules.get(mutant.mutant_id)
            if module is None:
                module = self.runtime.load(source_path, mutant.source)
                heldout_modules[mutant.mutant_id] = module
            return differs(module, public_case(entry), f"heldout:{phase}:{mutant.mutant_id}")

        evaluation_metadata = {"source_hash": manifest.source_hash,
                               "oracle_version": self.config.oracle_version,
                               "mutant_manifest_version": manifest.tool_version,
                               "heldout_manifest": manifest.to_dict()}
        differential_evaluation = IndependentEvaluator.compare(
            baseline, differential_suite, heldout, heldout_killed,
            metadata={**evaluation_metadata, "suite_version": "v1-differential"},
        )
        independent = IndependentEvaluator.compare(
            baseline, oracle_suite, heldout, heldout_killed,
            metadata={"source_hash": manifest.source_hash,
                      **evaluation_metadata, "suite_version": "v1-oracle-confirmed"},
        )
        independent["differential_evaluation"] = differential_evaluation
        independent["oracle_confirmed_improvement"] = independent["incremental_heldout_kills"]
        independent["differential_improvement"] = differential_evaluation[
            "incremental_heldout_kills"
        ]
        evidence["heldout"] = independent["heldout"]

        evidence["enhanced_size"] = len(test_suite)
        evidence["heldout_killed"] = independent["enhanced_heldout_kills"]
        evidence["heldout_total"] = len(heldout)
        evidence["budget"] = budget.snapshot()
        evidence["budget"]["total_loop_b_executions"] = len(self.execution_log) - execution_start
        evidence["independent_evaluation"] = independent
        evidence["differential_suite"] = differential_suite
        evidence["oracle_suite"] = oracle_suite
        evidence["structural_evidence_view"] = structural_evidence
        evidence["oracle_assertions"] = oracle_assertions
        evidence["evidence_counts"] = {
            evidence_type: sum(record.evidence_type == evidence_type
                               for record in evidence_store.records)
            for evidence_type in ("MUTANT_SENSITIVE", "STRUCTURAL_GAIN", "OUTPUT_DIFFERENT",
                                  "REGRESSION_ORACLE_KILLED", "SPEC_ORACLE_KILLED",
                                  "NO_NEW_EVIDENCE", "UNSUPPORTED", "ORACLE_UNKNOWN")
        }
        evidence["fault_revelation_count"] = (
            evidence["evidence_counts"]["REGRESSION_ORACLE_KILLED"]
            + evidence["evidence_counts"]["SPEC_ORACLE_KILLED"]
        )
        denominator = max(1, budget.candidate_executions)
        mutant_denominator = max(1, len(guidance))
        evidence["metrics"] = {
            "output_difference_rate": evidence["evidence_counts"]["OUTPUT_DIFFERENT"] / denominator,
            "regression_oracle_mutation_score": (
                evidence["evidence_counts"]["REGRESSION_ORACLE_KILLED"] / mutant_denominator
            ),
            "specification_oracle_mutation_score": (
                evidence["evidence_counts"]["SPEC_ORACLE_KILLED"] / mutant_denominator
            ),
        }
        return evidence

    @staticmethod
    def _mutant_summary(mutant: Mutant, split: str) -> dict[str, object]:
        return {"mutant_id": mutant.mutant_id, "split": split,
                "operator": mutant.operator, "line_no": mutant.line_no,
                "boundary_case": mutant.boundary_case,
                "original_expression": mutant.original_expression,
                "mutated_expression": mutant.mutated_expression,
                "operator_id": mutant.operator_id,
                "function_id": mutant.function_id,
                "target_ast_node_type": mutant.target_ast_node_type,
                "target_source_span": mutant.target_source_span,
                "mapped_decision_id": mutant.mapped_decision_id,
                "mapped_condition_id": mutant.mapped_condition_id,
                "mapping_status": mutant.mapping_status,
                "mapping_reason": mutant.mapping_reason}

    def _precompute_structural_infeasible(
        self,
        decision_nodes: list[DecisionNode],
        matrices: list,
    ) -> None:
        """IFL 迴圈開始前，用 Z3 掃描所有條件，預先標記結構性不可行的配對。

        確保 infeasible_paths 在每次 run 中固定（不受 LLM 探索順序影響）。
        只標記 Z3 能直接證明 UNSAT 的條件；Timeout 不視為結構性不可行。
        """
        from ifl_mcdc.models.coverage_matrix import GapEntry
        from ifl_mcdc.exceptions import Z3UNSATError, Z3TimeoutError

        marked: set[str] = set()

        for dn, matrix in zip(decision_nodes, matrices):
            for cond in dn.condition_set.conditions:
                cid = cond.cond_id
                if cid in marked:
                    continue
                for flip in ("T2F", "F2T"):
                    try:
                        gap = GapEntry(
                            condition_id=cid, flip_direction=flip,
                            missing_pair_type=flip, estimated_difficulty=1.0,
                        )
                        result = self.smt.synthesize(
                            dn, gap, self.config.domain_types
                        )
                        if not result.satisfiable:
                            # Z3 直接回傳 UNSAT → 結構性不可行
                            self._infeasible.add(cid)
                            matrix.mark_infeasible(cid, "T2F")
                            matrix.mark_infeasible(cid, "F2T")
                            marked.add(cid)
                            self._gap_map[f"{cid}_T2F"] = {"status": "infeasible", "condition_id": cid, "flip_direction": "T2F", "proof": "Z3_UNSAT"}
                            self._gap_map[f"{cid}_F2T"] = {"status": "infeasible", "condition_id": cid, "flip_direction": "F2T", "proof": "Z3_UNSAT"}
                            break
                        # satisfiable → 可行，不標記
                    except Z3UNSATError:
                        self._infeasible.add(cid)
                        matrix.mark_infeasible(cid, "T2F")
                        matrix.mark_infeasible(cid, "F2T")
                        marked.add(cid)
                        self._gap_map[f"{cid}_T2F"] = {"status": "infeasible", "condition_id": cid, "flip_direction": "T2F", "proof": "Z3_UNSAT"}
                        self._gap_map[f"{cid}_F2T"] = {"status": "infeasible", "condition_id": cid, "flip_direction": "F2T", "proof": "Z3_UNSAT"}
                        break
                    except Z3TimeoutError:
                        # Timeout 不視為結構性不可行，跳過（讓 IFL 迴圈決定）
                        break
                    except Exception:
                        break

    def _prepare(
        self, source_path: str | Path
    ) -> tuple[list[DecisionNode], object, ProbeLog]:
        """解析原始碼並建立執行期環境。

        回傳 (decision_nodes, runtime, log)。
        Python 預設實作使用 AST 解析 + 動態載入；C 版本由子類別覆寫。
        """
        decision_nodes = self.parser.parse_file(str(source_path))
        source = Path(source_path).read_text(encoding="utf-8")
        conditions = [c for node in decision_nodes for c in node.condition_set.conditions]
        # col_offset/end_col_offset 讓前端能把插樁標記直接疊在條件表達式的原始碼
        # 位置上（而不是固定貼右側）；ast 節點本身就有這兩個屬性，只是先前沒有
        # 往下傳。UTF-8 多位元組字元下 col_offset 是位元組偏移量而非字元數，但
        # 決策條件的來源文字幾乎都是 ASCII（變數名／運算子／數字），這裡不特別
        # 處理這個邊界情況。
        condition_spans = {
            c.cond_id: (
                getattr(c.ast_node, "lineno", None) or node.line_no,
                getattr(c.ast_node, "col_offset", None),
                getattr(c.ast_node, "end_col_offset", None),
            )
            for node in decision_nodes for c in node.condition_set.conditions
        }
        self._emit_visualization_event(
            "instrumentation_started", 1, "instrumentation", total=len(conditions)
        )
        instrumented_count = 0

        def on_condition_instrumented(condition) -> None:
            nonlocal instrumented_count
            instrumented_count += 1
            _line_no, _col_offset, _col_end = condition_spans[condition.cond_id]
            self._emit_visualization_event(
                "condition_instrumented", 1, "instrumentation",
                condition_id=condition.cond_id,
                expression=condition.expression,
                line_no=_line_no,
                col_offset=_col_offset,
                col_end=_col_end,
                index=instrumented_count,
                total=len(conditions),
            )

        injector = ProbeInjector(decision_nodes, on_condition_instrumented)
        instrumented_source = injector.inject(source)
        self._emit_visualization_event(
            "instrumentation_completed", 1, "instrumentation_done", total=len(conditions)
        )
        log = ProbeLog()
        import ifl_mcdc.layer1.probe_injector as pi
        pi._GLOBAL_LOG = log
        bindings = {
            "_ifl_probe": pi._ifl_probe,
            "_ifl_record_decision": pi._ifl_record_decision,
            "_ifl_probe_ifexp": pi._ifl_probe_ifexp,
        }
        runtime = self.runtime.load(source_path, instrumented_source, bindings)
        self._inject_probes(runtime, log)
        return decision_nodes, runtime, log

    def _on_iteration_start(self, iteration: int) -> None:
        """IFL 迭代迴圈每跑一輪（iteration < max_iterations）就呼叫一次，預設不做事。
        給子類別（例如 API 層要回報進度）掛勾用——這個 iteration 才是真正跟
        max_iterations 同一把尺量出來的數字；_run_test 每次呼叫不能拿來當作
        「第幾輪」，因為初始隨機測試、單輪內的 true/false 配對測試都會呼叫
        好幾次 _run_test，次數遠比 max_iterations 多。"""

    def _run_test(
        self,
        module: types.ModuleType,
        test_case: dict[str, object],
        log: ProbeLog,
    ) -> str:
        """執行單一測試案例，記錄探針，回傳 test_id。"""
        import ifl_mcdc.layer1.probe_injector as pi

        test_id = f"T{uuid.uuid4().hex[:8]}"
        setattr(pi._CURRENT_TEST_ID, "value", test_id)
        self.runtime.reset(module)
        try:
            scenario = self.runtime.build_scenario(self.config.runtime_scenario_builder, module, test_case)
            constructor_fields = set(self.config.runtime_constructor_fields)
            if scenario:
                func = scenario["callable"]
                call_args = list(scenario.get("args", []))
                call_kwargs = dict(scenario.get("kwargs", {}))
            elif self.config.runtime_factory:
                factory = self.runtime.resolve(module, self.config.runtime_factory)
                constructor_kwargs = {k: v for k, v in test_case.items() if k in constructor_fields}
                instance = factory(**constructor_kwargs)
                func = getattr(instance, self.config.runtime_method) if self.config.runtime_method else instance
                if not callable(func):
                    raise TypeError(f"runtime method {self.config.runtime_method!r} is not callable")
                call_args = []
                call_kwargs = {}
            else:
                func = self.runtime.resolve(module, self.config.func_name)
                call_args = []
                call_kwargs = {}
            # test_case 可能含函式簽名沒有宣告的自由變數（例如條件式引用的模組層級
            # 常數，如 THRESHOLD）。這種名字不能當關鍵字參數傳給函式——簽名沒有
            # 這個參數，多傳了 Python 會直接拋 TypeError，函式本體（跟裡面的探針）
            # 就永遠不會被執行到。
            # 但這種自由變數本身仍應該是「這次測試真正要套用的值」，不能就這樣
            # 丟掉、放任它解析回原始碼寫死的值——不然引擎（domain_bounds／SMT／
            # LLM）幫它決定的候選值全部失效，永遠只會測到同一個寫死的常數。
            # 做法：把它直接覆寫成模組屬性，讓函式內部透過一般作用域規則解析到
            # 的就是這次測試選定的值。
            if not scenario:
                sig_params = inspect.signature(func).parameters
                for k, v in test_case.items():
                    if k not in constructor_fields and k in sig_params:
                        call_kwargs[k] = v
                    elif hasattr(module, k):
                        setattr(module, k, v)
            value = func(*call_args, **call_kwargs)
            if scenario and scenario.get("oracle"):
                scenario["oracle"](value)
            self.execution_log.append({"test_id": test_id, "status": "return",
                                       "value_type": type(value).__name__, "value_repr": repr(value)})
        except Exception as _exc:  # noqa: BLE001  # 使用者函式可能拋出任意例外
            self.execution_log.append({"test_id": test_id, "status": "exception",
                                       "exception_type": type(_exc).__name__,
                                       "exception_message": str(_exc)})
        finally:
            if 'scenario' in locals() and scenario and scenario.get("cleanup"):
                scenario["cleanup"]()
            self.runtime.reset(module)
        _last_exec = self.execution_log[-1]
        self._emit_visualization_event(
            "test_executed", 2, "execution",
            test_id=test_id,
            inputs={k: v for k, v in test_case.items() if not str(k).startswith("__")},
            executed_lines=log.get_lines_by_test(test_id),
            # 這個測試實際求值的條件與真假值（依求值順序）。executed_lines 只有行號，
            # 判斷式寫成多行時只會記到 if 那一行，前端無法從行號知道經過哪些條件
            conditions=list({
                r.cond_id: {"condition_id": r.cond_id, "value": bool(r.value), "decision": bool(r.decision)}
                for r in log.get_by_test(test_id)
            }.values()),
            result=_last_exec.get("value_repr"),
            error=(f"{_last_exec['exception_type']}: {_last_exec['exception_message']}"
                   if _last_exec.get("status") == "exception" else None),
        )
        return test_id

    @staticmethod
    def _load_from_string(source: str, module_name: str) -> types.ModuleType:
        """動態編譯並載入儀表板化模組。"""
        mod = types.ModuleType(module_name)
        exec(compile(source, module_name, "exec"), mod.__dict__)  # noqa: S102
        sys.modules[module_name] = mod
        return mod

    @staticmethod
    def _inject_probes(module: types.ModuleType, log: ProbeLog) -> None:
        """將探針函式注入儀表板化模組，並指向給定的 ProbeLog。"""
        import ifl_mcdc.layer1.probe_injector as pi

        pi._GLOBAL_LOG = log
        setattr(module, "_ifl_probe", pi._ifl_probe)
        setattr(module, "_ifl_record_decision", pi._ifl_record_decision)
        setattr(module, "_ifl_probe_ifexp", pi._ifl_probe_ifexp)
        setattr(module, "_ifl_record_line", pi._ifl_record_line)

    @staticmethod
    def _random_bool(var_name: str, domain_bounds: dict[str, list[int]] | None) -> bool:
        """依 domain_bounds 決定布林變數的隨機值：[1,1] 固定 True、[0,0] 固定 False，
        其餘（含未設定）不受限制、自由隨機。"""
        bounds = (domain_bounds or {}).get(var_name)
        if bounds == [1, 1]:
            return True
        if bounds == [0, 0]:
            return False
        return random.choice([True, False])

    @classmethod
    def _generate_random_test(
        cls,
        dn: DecisionNode,
        domain_types: dict[str, str],
        domain_bounds: dict[str, list[int]] | None = None,
        domain_values: dict[str, list[object]] | None = None,
    ) -> dict[str, object]:
        """為決策節點的所有變數生成隨機值。

        int → randint(lo, hi)，邊界來自 domain_bounds；若無設定則 [0, 130]。
        bool → choice([True, False])，但 domain_bounds 為 [1,1]/[0,0] 時固定該值。

        使用 domain_types（含函數所有參數）而非僅目標決策節點的條件，
        確保多參數函數（如 TCAS）呼叫時不因缺少必要參數而在 Python 層拋出 TypeError。
        """
        test: dict[str, object] = {}
        seen: set[str] = set()
        # 先生成目標決策節點的條件變數（維持原有邏輯）
        for cond in dn.condition_set.conditions:
            for var_name in cond.var_names:
                if var_name in seen:
                    continue
                seen.add(var_name)
                test[var_name] = cls._random_value(var_name, domain_types, domain_bounds, domain_values)
        # 補充生成 domain_types 中其餘的函數參數（避免呼叫時缺少必要參數）
        for var_name, var_type in domain_types.items():
            if var_name in seen:
                continue
            seen.add(var_name)
            test[var_name] = cls._random_value(var_name, domain_types, domain_bounds, domain_values)
        return test

    @classmethod
    def _random_value(cls, var_name: str, domain_types: dict[str, str],
                      domain_bounds: dict[str, list[int]] | None,
                      domain_values: dict[str, list[object]] | None) -> object:
        values = (domain_values or {}).get(var_name)
        if values:
            return random.choice(values)
        if domain_types.get(var_name, "int") == "bool":
            return cls._random_bool(var_name, domain_bounds)
        bounds = (domain_bounds or {}).get(var_name, [0, 130])
        return random.randint(bounds[0], bounds[1])

    _SMALL_DOMAIN_WIDTH = 20
    # 耦合變數群組裡，域寬度 <= 這個門檻的變數視為「可窮舉」，改用依賴關係表格
    # 一次問完；否則走逐一問＋條件式重算（跟遮蔽修補同一套技術）。

    def _resolve_coupled_group(
        self,
        dn: DecisionNode,
        gap,
        group_vars: list[str],
        smt_result,
        positive: list[DecisionNode] | None,
        negative: list[DecisionNode] | None,
        iteration: int,
    ) -> dict[str, object]:
        """解決「同一條件用到 2 個以上變數」的耦合群組，回傳這些變數的決定值。

        問題背景：這些變數各自的邊際範圍（bound_specs）分開看都合法，但搭配
        起來不保證滿足真正的約束（例如 ALIM 查表：Down_Separation 的合法範圍
        其實依賴 Alt_Layer_Value 選了哪個值，各自獨立給範圍會讓 LLM 湊出「各自
        合法、搭配起來不合法」的組合）。

        群組裡若有變數域寬度小（可窮舉，例如 0~3），就把每個可能值對應的另一
        變數合法區間都用 Z3 算好，攤成「若 X 在 A~B 則 Y 需要在 C~D」的條件式
        表格一次問完；否則（例如兩邊都是大範圍連續整數）退回逐一問＋條件式
        重算，確保最終回傳的值彼此搭配、真正可達。失敗時一律退回 Z3 精確解，
        保證正確性。
        """
        domain_types = self.config.domain_types
        domain_bounds = self.config.domain_bounds
        fallback = {
            v: smt_result.model_python[v]
            for v in group_vars if smt_result.model_python and v in smt_result.model_python
        }
        if len(fallback) < len(group_vars):
            return fallback  # SMT 沒能給出完整解，沒有安全的窮舉/逐一問基礎，直接用能有的部分

        enum_var = None
        for v in group_vars:
            if domain_types.get(v) == "bool":
                continue
            bounds = domain_bounds.get(v)
            if bounds and (bounds[1] - bounds[0]) <= self._SMALL_DOMAIN_WIDTH:
                enum_var = v
                break
        other_vars = [v for v in group_vars if v != enum_var]

        if enum_var is not None and len(other_vars) == 1 and domain_types.get(other_vars[0]) != "bool":
            range_var = other_vars[0]
            lo_e, hi_e = domain_bounds[enum_var]
            zones: list[tuple[float, float, tuple[float, float]]] = []
            for v in range(int(lo_e), int(hi_e) + 1):
                try:
                    cond_result = self.smt.synthesize(
                        dn, gap, domain_types,
                        positive_constraints=positive, negative_constraints=negative,
                        fixed_values={enum_var: v},
                    )
                except (Z3UNSATError, Z3TimeoutError):
                    continue
                if not cond_result.satisfiable:
                    continue
                bs = next((b for b in (cond_result.bound_specs or []) if b.var_name == range_var), None)
                if bs is not None and bs.interval is not None:
                    zones.append((v, v, bs.interval))
            if zones:
                prompt = self.prompt.build_dependency_table(
                    enum_var, range_var, zones, domain_types,
                    self.config.func_signature, self.config.domain_context,
                )
                lo_e_i, hi_e_i = int(lo_e), int(hi_e)
                rules = [
                    DomainRule(
                        field=enum_var, description=f"{enum_var} in [{lo_e_i},{hi_e_i}]",
                        validator=lambda v, lo=lo_e_i, hi=hi_e_i: (
                            isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi
                        ),
                    ),
                    DomainRule(
                        field=range_var, description=f"{range_var} numeric",
                        validator=lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
                    ),
                ]
                orig_validator = self.sampler.validator
                self.sampler.validator = DomainValidator(rules)
                try:
                    partial, _ = self.sampler.sample(
                        prompt, fallback_values=fallback,
                        on_attempt=self._llm_attempt_hook(
                            iteration, f"{gap.condition_id}_{gap.flip_direction}",
                            variable=f"{enum_var}+{range_var}",
                        ),
                    )
                    chosen_e = partial.get(enum_var)
                    chosen_r = partial.get(range_var)
                    zone = next(
                        (z for z in zones if chosen_e is not None and z[0] <= chosen_e <= z[1]), None
                    )
                    if (zone is not None and chosen_r is not None
                            and zone[2][0] <= chosen_r <= zone[2][1]):
                        return {enum_var: chosen_e, range_var: chosen_r}
                except LLMSamplingError:
                    pass
                finally:
                    self.sampler.validator = orig_validator
            return fallback  # 窮舉表沒湊出合法組合，退回 Z3 精確解保證正確

        # 沒有可窮舉的變數（例如兩邊都是大範圍連續整數）：逐一問＋條件式重算
        candidate: dict[str, object] = {}
        fixed_so_far: dict[str, object] = {}
        for _idx, v in enumerate(group_vars):
            step_result = smt_result
            if fixed_so_far:
                try:
                    cond_result = self.smt.synthesize(
                        dn, gap, domain_types,
                        positive_constraints=positive, negative_constraints=negative,
                        fixed_values=fixed_so_far,
                    )
                    if cond_result.satisfiable:
                        step_result = cond_result
                except (Z3UNSATError, Z3TimeoutError):
                    pass
            bound_by_var = {b.var_name: b for b in (step_result.bound_specs or [])}
            exact_value = (step_result.model_python or {}).get(v, fallback.get(v))

            # 布林變數只有一個正確值可言，沒有範圍、沒有多樣性好挑——問 LLM
            # 只會得到「剛好答對」（白問）或「答錯退回 Z3」（也是白問）兩種
            # 結果，兩種都不需要真的問，直接省下這次 API 呼叫。
            if domain_types.get(v) == "bool":
                val = bool(exact_value)
                candidate[v] = val
                fixed_so_far[v] = val
                continue

            bs = bound_by_var.get(v)
            if bs is not None and bs.interval is not None:
                lo, hi = bs.interval
            else:
                lo, hi = domain_bounds.get(v, (0, 9999999))
            merged_context = {**candidate, **fixed_so_far}
            rules = [DomainRule(
                field=v, description=f"{v} in [{lo},{hi}]",
                validator=lambda val, lo=lo, hi=hi: (
                    isinstance(val, (int, float)) and not isinstance(val, bool) and lo <= val <= hi
                ),
            )]
            prompt = self.prompt.build_mask_patch(
                merged_context, [v], domain_types, {}, bound_by_var,
                self.config.func_signature, self.config.domain_context,
            )
            self._emit_visualization_event(
                "mask_patch_progress", 2, "mask_patch", iteration=iteration,
                obligation_id=f"{gap.condition_id}_{gap.flip_direction}",
                variable=v, index=_idx + 1, total=len(group_vars),
            )
            orig_validator = self.sampler.validator
            self.sampler.validator = DomainValidator(rules)
            try:
                partial, _ = self.sampler.sample(
                    prompt, fallback_values={v: exact_value},
                    on_attempt=self._llm_attempt_hook(
                        iteration, f"{gap.condition_id}_{gap.flip_direction}", variable=v,
                    ),
                )
                val = partial.get(v, exact_value)
            except LLMSamplingError:
                val = exact_value
            finally:
                self.sampler.validator = orig_validator
            candidate[v] = val
            fixed_so_far[v] = val
        return candidate

    @staticmethod
    def _fill_missing_params(
        case: dict[str, object],
        domain_types: dict[str, str],
        domain_bounds: dict[str, list[int]] | None,
        domain_values: dict[str, list[object]] | None = None,
    ) -> dict[str, object]:
        """補全 LLM 輸出中缺少的函數參數。

        LLM 可能只輸出目標決策節點的條件變數（如 D1 只輸出 HC 和 TOTRV），
        缺少其他必要參數會導致函數呼叫時 TypeError，探針完全未執行。
        缺少的變數以域內隨機合法值補全，讓函數可以正常呼叫並執行探針。
        """
        result = dict(case)
        for var_name, var_type in (domain_types or {}).items():
            if var_name in result:
                continue
            result[var_name] = IFLOrchestrator._random_value(
                var_name, domain_types, domain_bounds, domain_values
            )
        return result

    @staticmethod
    def _eval_decision(expr: str, conditions: list, combo: tuple) -> bool | None:
        """以抽象 T/F 值代入條件，靜態求值決策表達式。

        依條件表達式長度由長到短替換（避免短字串誤匹配），
        再用受限 eval 計算布林結果。
        """
        text = expr
        for cond, val in sorted(zip(conditions, combo),
                                 key=lambda x: len(x[0].expression), reverse=True):
            text = text.replace(cond.expression, "True" if val else "False")
        try:
            return bool(eval(text, {"__builtins__": {}}, {}))  # noqa: S307
        except Exception:
            return None

