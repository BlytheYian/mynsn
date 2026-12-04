"""API 請求／回應的 Pydantic 資料模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# ── /v1/parse ────────────────────────────────────────────────────────────────


class ParseRequest(BaseModel):
    source_code: str
    language: Literal["python"] = "python"


class AtomicConditionOut(BaseModel):
    cond_id: str
    expression: str
    var_names: list[str]
    negated: bool


class ConditionSetOut(BaseModel):
    decision_id: str
    conditions: list[AtomicConditionOut]
    coupling_matrix: list[list[str | None]]
    k: int


class DecisionNodeOut(BaseModel):
    node_id: str
    node_type: str
    line_no: int
    expression_str: str
    source_context: str
    condition_set: ConditionSetOut


class ParseResponse(BaseModel):
    decision_nodes: list[DecisionNodeOut]


# ── /v1/jobs ─────────────────────────────────────────────────────────────────


class LLMSettings(BaseModel):
    """不含 api_key：金鑰改由 X-LLM-Api-Key header 傳遞，避免跟原始碼混在同一份
    JSON body／log 裡（見 routes.create_job）。"""

    provider: Literal["openai", "anthropic", "groq", "ollama"] = "openai"
    model: str = "gpt-4.1-mini"
    base_url: str = "http://localhost:11434"
    temperature: float = 0.9
    num_ctx: int = 8192


class JobCreateRequest(BaseModel):
    language: Literal["python"] = "python"
    source_code: str
    func_name: str
    func_signature: str
    domain_context: str = ""
    domain_types: dict[str, str] = Field(default_factory=dict)
    domain_bounds: dict[str, list[int]] = Field(default_factory=dict)
    domain_values: dict[str, list] = Field(default_factory=dict)
    runtime_module_name: str = ""
    runtime_import_paths: list[str] = Field(default_factory=list)
    runtime_reset_hook: str = ""
    runtime_factory: str = ""
    runtime_constructor_fields: list[str] = Field(default_factory=list)
    runtime_method: str = ""
    runtime_scenario_builder: str = ""
    loop_b_enabled: bool = False
    loop_b_strategy: Literal["boundary", "mutation_feedback_llm"] = "boundary"
    loop_b_guidance_mutants: int = 2
    loop_b_heldout_mutants: int = 2
    loop_b_candidate_budget: int = 8
    max_candidate_executions: int = 0
    max_accepted_tests: int = 0
    max_no_progress_attempts: int = 8
    per_test_timeout: float = 0.0
    loop_b_feedback_attempt_budget: int = Field(default=3, ge=1)
    loop_b_feedback_mode: Literal["none", "feedback_only", "execution_evidence"] = "execution_evidence"
    loop_b_feedback_max_tokens: int = Field(default=512, ge=1)
    random_seed: int = 42
    oracle_version: str = "unspecified"
    preceding_direction: Literal["sequential", "none", "structural"] = "sequential"
    min_initial_random: int = 6
    max_iterations: int = 50
    min_coverage: float = 1.0
    scenarios: list[str] = Field(default_factory=list)
    llm: LLMSettings = Field(default_factory=LLMSettings)


class JobProgress(BaseModel):
    iteration: int = 0
    max_iterations: int = 0
    test_case_count: int = 0
    latest_case: dict | None = None


JobStatusLiteral = Literal["queued", "running", "succeeded", "failed", "cancelled"]


class JobStatusResponse(BaseModel):
    job_id: str
    status: JobStatusLiteral
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    progress: JobProgress
    error: str | None = None


class JobResultResponse(BaseModel):
    job_id: str
    converged: bool
    final_coverage: float
    raw_coverage: float
    feasible_coverage: float
    test_suite: list[dict]
    iteration_count: int
    total_tokens: int
    infeasible_paths: list[str]
    loss_history: list[int]
    all_generated_cases: list[dict]
    gate_exhausted_paths: list[str]
    failure_log: list[str]
    iteration_details: list[dict]
    gap_coverage_map: dict
    decision_truth_tables: dict
    probe_records: list[dict]
    visualization_events: list[dict] = Field(default_factory=list)
    execution_log: list[dict] = Field(default_factory=list)
    loop_b_evidence: dict = Field(default_factory=dict)
    output_obligations: list[dict] = Field(default_factory=list)
    obligations: list[dict] = Field(default_factory=list)
    candidate_pool: list[dict] = Field(default_factory=list)
    accepted_suite: list[dict] = Field(default_factory=list)
    evidence_store: list[dict] = Field(default_factory=list)
    budget: dict = Field(default_factory=dict)
    mutant_manifest: dict = Field(default_factory=dict)
    independent_evaluation: dict = Field(default_factory=dict)
    enhanced_differential_suite: list[dict] = Field(default_factory=list)
    enhanced_oracle_suite: list[dict] = Field(default_factory=list)
    structural_evidence_view: list[dict] = Field(default_factory=list)
    oracle_assertions: list[dict] = Field(default_factory=list)
    heldout_mutation_evaluation: dict = Field(default_factory=dict)
    real_bug_replay_evaluation: dict | None = None
    architecture_version: str = "1.0"
    experiment_protocol_version: str = "1.0"
