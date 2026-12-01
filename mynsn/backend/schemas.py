"""mynsn 對外的簡化請求／回應模型（給前端用，不是 ifl_api 的原始格式）。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class AnalyzeRequest(BaseModel):
    source_code: str


class FunctionInfo(BaseModel):
    name: str
    signature: str
    param_types: dict[str, str]
    free_vars: list[str] = []


class AnalyzeResponse(BaseModel):
    functions: list[FunctionInfo]
    decision_count: int
    condition_count: int
    warning: str | None = None


class LLMSettings(BaseModel):
    provider: Literal["openai", "anthropic", "groq", "ollama"] = "openai"
    model: str = "gpt-4.1-mini"
    base_url: str = "http://localhost:11434"
    api_key: str = ""


class GenerateRequest(BaseModel):
    source_code: str
    func_name: str
    func_signature: str
    domain_context: str = ""
    domain_types: dict[str, str] = Field(default_factory=dict)
    domain_bounds: dict[str, list[int]] = Field(default_factory=dict)
    max_iterations: int = 40
    llm: LLMSettings = Field(default_factory=LLMSettings)
    # Loop A 跑完後，自動接著用變異回饋（Loop B v3）強化測試套件——沒有讓使用者
    # 關掉的選項，就是依序執行的一部分；ifl_api 那邊會改走
    # MutationFeedbackIFLModule，見 IFL_MUTATION_FEEDBACK_MODULE.md。
    loop_b_enabled: bool = True


class ExtractRequest(BaseModel):
    source_code: str
    func_name: str


class ExtractResponse(BaseModel):
    source_code: str


class GenerateCodeRequest(BaseModel):
    description: str
    llm: LLMSettings = Field(default_factory=LLMSettings)


class GenerateCodeResponse(BaseModel):
    source_code: str


class TestConnectionRequest(BaseModel):
    provider: Literal["openai", "anthropic", "groq", "ollama"]
    api_key: str = ""
    base_url: str = "http://localhost:11434"


class TestConnectionResponse(BaseModel):
    ok: bool
    message: str


class SuggestParamsRequest(BaseModel):
    requirements: str
    parameter_names: list[str]
    llm: LLMSettings = Field(default_factory=LLMSettings)


class SuggestParamsResponse(BaseModel):
    domain_types: dict[str, str]
    domain_bounds: dict[str, list[int | float]]


class RequirementItem(BaseModel):
    id: str
    category: Literal["input", "behavior", "boundary"]
    statement: str
    source_quote: str
    parameters: list[str] = Field(default_factory=list)
    logic: dict | None = None


class ParseRequirementsRequest(BaseModel):
    requirements: str
    parameter_names: list[str]
    llm: LLMSettings = Field(default_factory=LLMSettings)


class ParseRequirementsResponse(BaseModel):
    requirements: list[RequirementItem]
    ambiguities: list[str] = Field(default_factory=list)


class CreateEnvironmentRequest(BaseModel):
    name: str
    source_code: str
    # 可以先存程式碼、之後再選測試函式：未選時為空字串（送測試生成時才要求一定要有）
    func_name: str = ""
    func_signature: str = ""
    domain_context: str = ""
    domain_types: dict[str, str] = Field(default_factory=dict)
    domain_bounds: dict[str, list[int]] = Field(default_factory=dict)
    parsed_requirements: list[RequirementItem] = Field(default_factory=list)
    language: str = "python"
    # 目前引擎只有 MC/DC 一種測試；先讓環境記住這個欄位，未來加新測試類型時
    # 才不用再補一次 schema migration。
    test_type: str = "mcdc"


class DiffCurrentRequest(BaseModel):
    """版本面板「與目前程式碼」比較：編輯區目前的內容（可能尚未儲存）。"""
    source_code: str


class UpdateEnvironmentSourceRequest(BaseModel):
    source_code: str
    func_name: str = ""
    func_signature: str = ""
    domain_context: str = ""
    domain_types: dict[str, str] = Field(default_factory=dict)
    domain_bounds: dict[str, list[int]] = Field(default_factory=dict)
    parsed_requirements: list[RequirementItem] = Field(default_factory=list)


class CreateRunRequest(BaseModel):
    max_iterations: int = 40
    llm: LLMSettings = Field(default_factory=LLMSettings)
    loop_b_enabled: bool = True


class ExplainGapRequest(BaseModel):
    source_code: str
    func_name: str
    condition_expr: str
    flip_direction: Literal["T2F", "F2T"]
    status: str
    llm: LLMSettings = Field(default_factory=LLMSettings)


class ExplainGapResponse(BaseModel):
    explanation: str
