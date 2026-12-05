"""mynsn 的簡化 API：把新手需要的操作濃縮成 analyze / generate / jobs 三組端點，
內部都是呼叫既有的 ifl_api，不重做核心邏輯。"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import time

import httpx
import websockets
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, RedirectResponse

from . import auth, codegen, github_client, gitlab_client, ifl_client, spec_oracle, storage, suggest
from .schemas import (
    AnalyzeRequest,
    AnalyzeResponse,
    ExplainGapRequest,
    ExplainGapResponse,
    ExtractRequest,
    ExtractResponse,
    FunctionInfo,
    GenerateCodeRequest,
    GenerateCodeResponse,
    GenerateRequest,
    LLMSettings,
    ParseRequirementsRequest,
    ParseRequirementsResponse,
    RequirementItem,
    SpecOracleRequest,
    SuggestParamsRequest,
    SuggestParamsResponse,
    TestConnectionRequest,
    TestConnectionResponse,
)

router = APIRouter(prefix="/api")

# 需要先在 GitHub 註冊一個 OAuth App，把 Client ID / Secret 填進這兩個環境變數。
# Authorization callback URL 必須跟 GITHUB_OAUTH_REDIRECT_URI 完全一致。
GITHUB_OAUTH_CLIENT_ID = os.environ.get("GITHUB_OAUTH_CLIENT_ID", "")
GITHUB_OAUTH_CLIENT_SECRET = os.environ.get("GITHUB_OAUTH_CLIENT_SECRET", "")
GITHUB_OAUTH_REDIRECT_URI = os.environ.get(
    "GITHUB_OAUTH_REDIRECT_URI", "http://127.0.0.1:8200/api/github/oauth/callback"
)
GITLAB_OAUTH_CLIENT_ID = os.environ.get("GITLAB_OAUTH_CLIENT_ID", "")
GITLAB_OAUTH_CLIENT_SECRET = os.environ.get("GITLAB_OAUTH_CLIENT_SECRET", "")
GITLAB_OAUTH_REDIRECT_URI = os.environ.get(
    "GITLAB_OAUTH_REDIRECT_URI", "http://127.0.0.1:8200/api/gitlab/oauth/callback"
)

# job_id → {"func_name": str}：ifl_api 的 job 清單不含函式名稱，這裡補存給「歷史紀錄」頁用。
# 純記憶體、跟 ifl_api 自己的 JobStore 一樣不做持久化。
_JOB_META: dict[str, dict[str, str]] = {}


@router.post("/analyze", response_model=AnalyzeResponse)
async def analyze(req: AnalyzeRequest) -> AnalyzeResponse:
    func_names = suggest.list_functions(req.source_code)
    if not func_names:
        # 區分「語法錯誤」與「真的沒有頂層函式」，否則一行打錯就會讓整份程式碼都「找不到函式」
        try:
            compile(req.source_code, "<source>", "exec", flags=0x400, dont_inherit=True)  # 0x400 = ast.PyCF_ONLY_AST
        except SyntaxError as err:
            where = f"第 {err.lineno} 行" if err.lineno else "程式碼中"
            snippet = (err.text or "").strip()
            detail = f"{where}有語法錯誤（{err.msg}）"
            if snippet:
                detail += f"：{snippet}"
            raise HTTPException(400, detail + "。請修正後再分析")
        raise HTTPException(400, "找不到任何頂層函式（def），請確認貼上的是完整的 Python 函式定義")

    functions: list[FunctionInfo] = []
    for name in func_names:
        param_types = suggest.infer_param_types(req.source_code, name)
        functions.append(
            FunctionInfo(
                name=name,
                signature=suggest.build_signature(name, param_types),
                param_types=param_types,
                free_vars=suggest.list_free_vars(req.source_code, name),
            )
        )

    decision_count = 0
    condition_count = 0
    warning = None
    # 每個函式各自的條件數：優先用引擎回報的判斷式行號對應到函式範圍；
    # 引擎連不上時改用同樣規則自己數
    per_function: dict[str, tuple[int, int]] = {}
    try:
        parsed = await ifl_client.parse_source(req.source_code)
        nodes = parsed.get("decision_nodes", [])
        decision_count = len(nodes)
        condition_count = sum(n["condition_set"]["k"] for n in nodes)
        ranges = suggest.function_line_ranges(req.source_code)
        for name, (start, end) in ranges.items():
            mine = [n for n in nodes if start <= n.get("line_no", 0) <= end]
            per_function[name] = (len(mine), sum(n["condition_set"]["k"] for n in mine))
    except httpx.HTTPError as exc:
        warning = f"無法連線到核心引擎 API（{ifl_client.IFL_API_BASE_URL}），已略過判斷式分析：{exc}"
        per_function = suggest.count_conditions_by_function(req.source_code)
    for fn in functions:
        fn.decision_count, fn.condition_count = per_function.get(fn.name, (0, 0))

    return AnalyzeResponse(
        functions=functions,
        decision_count=decision_count,
        condition_count=condition_count,
        warning=warning,
    )


@router.post("/extract-function", response_model=ExtractResponse)
async def extract_function(req: ExtractRequest) -> ExtractResponse:
    extracted = suggest.extract_function_source(req.source_code, req.func_name)
    if extracted is None:
        raise HTTPException(404, f"在程式碼中找不到函式 {req.func_name}")
    return ExtractResponse(source_code=extracted)


@router.post("/generate-code", response_model=GenerateCodeResponse)
async def generate_code(req: GenerateCodeRequest) -> GenerateCodeResponse:
    if not req.description.strip():
        raise HTTPException(400, "請輸入描述")
    if req.llm.provider != "ollama" and not req.llm.api_key:
        raise HTTPException(400, "請輸入 API 金鑰")
    try:
        code = await codegen.generate_from_description(
            req.description, req.llm.provider, req.llm.model, req.llm.api_key, req.llm.base_url
        )
    except SyntaxError as exc:
        raise HTTPException(502, f"AI 產生的程式碼有語法錯誤，請換個描述或重試：{exc}") from exc
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, f"呼叫 AI 失敗：{exc.response.text}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"無法連線到 AI 服務：{exc}") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return GenerateCodeResponse(source_code=code)


@router.post("/test-llm-connection", response_model=TestConnectionResponse)
async def test_llm_connection(req: TestConnectionRequest) -> TestConnectionResponse:
    if req.provider != "ollama" and not req.api_key:
        return TestConnectionResponse(ok=False, message="請先輸入 API 金鑰")
    ok, message, models = await codegen.test_connection(req.provider, req.api_key, req.base_url)
    return TestConnectionResponse(ok=ok, message=message, models=models)


@router.post("/suggest-params", response_model=SuggestParamsResponse)
async def suggest_params(req: SuggestParamsRequest) -> SuggestParamsResponse:
    requirements = req.requirements.strip()
    if not requirements:
        raise HTTPException(400, "請先用自然語言輸入需求規格")
    if not req.parameter_names:
        raise HTTPException(400, "沒有可分析的參數")
    if req.llm.provider != "ollama" and not req.llm.api_key:
        raise HTTPException(400, "請先在「設定」頁面填 API 金鑰")

    try:
        raw = await codegen.suggest_params_from_requirements(
            requirements,
            req.parameter_names,
            req.llm.provider,
            req.llm.model,
            req.llm.api_key,
            req.llm.base_url,
        )
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, f"呼叫 AI 失敗：{exc.response.text}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"無法連線到 AI 服務：{exc}") from exc
    except (ValueError, KeyError) as exc:
        raise HTTPException(502, f"AI 回傳的格式看不懂，請重試：{exc}") from exc

    ai_params = raw.get("params") if isinstance(raw, dict) else None
    domain_types: dict[str, str] = {}
    domain_bounds: dict[str, list[int | float]] = {}
    for name in req.parameter_names:
        info = ai_params.get(name) if isinstance(ai_params, dict) else None
        info = info if isinstance(info, dict) else {}
        typ = info.get("type")
        if typ in ("int", "bool", "float"):
            domain_types[name] = typ
        lo, hi = info.get("min"), info.get("max")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
            domain_bounds[name] = [lo, hi]

    return SuggestParamsResponse(
        domain_types=domain_types,
        domain_bounds=domain_bounds,
    )


@router.post("/parse-requirements", response_model=ParseRequirementsResponse)
async def parse_requirements(req: ParseRequirementsRequest) -> ParseRequirementsResponse:
    requirements = req.requirements.strip()
    if not requirements:
        raise HTTPException(400, "請先用自然語言輸入需求規格")
    if req.llm.provider != "ollama" and not req.llm.api_key:
        raise HTTPException(400, "請先在「設定」頁面填 API 金鑰")
    try:
        raw = await codegen.parse_requirements(
            requirements, req.parameter_names, req.llm.provider, req.llm.model,
            req.llm.api_key, req.llm.base_url,
        )
        raw_requirements = raw.get("requirements", []) if isinstance(raw, dict) else []
        normalized_requirements = []
        for item in raw_requirements:
            if not isinstance(item, dict):
                continue
            normalized = dict(item)
            logic = normalized.get("logic")
            if isinstance(logic, str) and logic.strip():
                normalized["logic"] = {"operator": "ATOM", "expression": logic.strip()}
            if normalized.get("category") != "behavior":
                normalized["expected"] = None
            elif isinstance(normalized.get("expected"), (list, dict)):
                normalized["expected"] = None
            normalized_requirements.append(normalized)
        # 檢查行為需求的條件式能不能執行（只允許已知參數與比較／邏輯運算），
        # 不能用的、或沒寫預期結果的，都列進「需要人工確認」
        normalized_requirements = spec_oracle.prepare_requirements(
            normalized_requirements, set(req.parameter_names)
        )
        parsed = [RequirementItem.model_validate(item) for item in normalized_requirements]
        ambiguities = raw.get("ambiguities", []) if isinstance(raw, dict) else []
        ambiguities = [x.strip() for x in ambiguities if isinstance(x, str) and x.strip()]
        for item in parsed:
            if item.category != "behavior":
                continue
            if item.logic_error:
                ambiguities.append(f"{item.id} 的條件式無法用來判斷結果：{item.logic_error}")
            elif item.expected is None:
                ambiguities.append(f"{item.id} 沒有寫明結果，無法用來判斷程式輸出是否符合需求")
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, f"呼叫 AI 失敗：{exc.response.text}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"無法連線到 AI 服務：{exc}") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(502, f"AI 回傳的需求格式看不懂，請重試：{exc}") from exc
    return ParseRequirementsResponse(requirements=parsed, ambiguities=ambiguities)


@router.post("/spec-oracle")
async def run_spec_oracle(
    req: SpecOracleRequest,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    """規格判斷：用需求的條件式算出每個測試案例應得的結果，跟程式實際輸出比對。
    存檔的執行紀錄在完成時就會算好（見 storage.snapshot_run_result_by_ifl_job_id），
    這裡給沒有存檔快照的執行用。沒有任何可用的行為需求時回傳 {"oracle": null}。"""
    raw = {"test_suite": req.test_suite, "gap_coverage_map": req.gap_coverage_map}
    requirements = [item.model_dump() for item in req.requirements]
    oracle = await asyncio.to_thread(
        spec_oracle.evaluate_run, req.source_code, req.func_name, requirements, raw
    )
    return {"oracle": oracle}


@router.post("/explain-gap", response_model=ExplainGapResponse)
async def explain_gap(req: ExplainGapRequest) -> ExplainGapResponse:
    if req.llm.provider != "ollama" and not req.llm.api_key:
        raise HTTPException(400, "請先在「設定」頁面填 API 金鑰")
    try:
        text = await codegen.explain_gap(
            req.source_code,
            req.func_name,
            req.condition_expr,
            req.flip_direction,
            req.status,
            req.llm.provider,
            req.llm.model,
            req.llm.api_key,
            req.llm.base_url,
        )
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, f"呼叫 AI 失敗：{exc.response.text}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"無法連線到 AI 服務：{exc}") from exc
    return ExplainGapResponse(explanation=text.strip())


def build_job_payload(
    source_code: str,
    func_name: str,
    func_signature: str,
    domain_context: str,
    domain_types: dict[str, str],
    domain_bounds: dict[str, list[int]],
    max_iterations: int,
    llm: LLMSettings,
    loop_b_enabled: bool = False,
) -> dict:
    """組出 ifl_api /v1/jobs 要的 payload——`/generate`（不記環境）跟
    `environments_routes.py` 的 `/api/environments/{id}/runs`（記環境＋執行歷程）
    共用同一套組法，不要各自維護一份容易兜不齊。

    MC/DC 是針對單一函式算覆蓋率，一定要先切出目標函式本身再送進引擎——
    如果整份多函式檔案原封不動丟進去，引擎解析出的決策節點會涵蓋「所有」函式，
    但測試執行時只呼叫目標函式，其他函式的條件永遠測不到，覆蓋率會被拉低甚至
    卡到迭代上限也無法收斂。找不到就退回原始碼（例如使用者一開始就只貼了單一函式）。
    """
    extracted = suggest.extract_function_source(source_code, func_name)
    source_for_engine = extracted if extracted is not None else source_code

    return {
        "language": "python",
        "source_code": source_for_engine,
        "func_name": func_name,
        "func_signature": func_signature,
        "domain_context": domain_context,
        "domain_types": domain_types,
        "domain_bounds": domain_bounds,
        "preceding_direction": "structural",  # 依程式結構算每個判斷式的抵達路徑（巢狀、else、提早 return 都適用）
        "min_initial_random": 6,
        "max_iterations": max_iterations,
        "min_coverage": 1.0,
        "scenarios": [],
        "loop_b_enabled": loop_b_enabled,
        "loop_b_strategy": "mutation_feedback_llm" if loop_b_enabled else "boundary",
        "llm": {
            "provider": llm.provider,
            "model": llm.model,
            "base_url": llm.base_url,
            "temperature": 0.9,
            "num_ctx": 8192,
        },
    }


@router.post("/generate")
async def generate(req: GenerateRequest) -> dict:
    payload = build_job_payload(
        req.source_code, req.func_name, req.func_signature, req.domain_context,
        req.domain_types, req.domain_bounds, req.max_iterations, req.llm,
        req.loop_b_enabled,
    )
    try:
        job = await ifl_client.create_job(payload, req.llm.api_key)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, exc.response.text) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"無法連線到核心引擎 API：{exc}") from exc

    _JOB_META[job["job_id"]] = {"func_name": req.func_name}
    return job


@router.get("/jobs")
async def job_list(
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[dict]:
    try:
        jobs = await ifl_client.list_jobs()
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"無法連線到核心引擎 API：{exc}") from exc

    owned_ids = storage.list_owned_ifl_job_ids(account.id)
    jobs = [job for job in jobs if job.get("job_id") in owned_ids]
    for job in jobs:
        job["func_name"] = _JOB_META.get(job["job_id"], {}).get("func_name", "")
    jobs.sort(key=lambda j: j.get("created_at", ""), reverse=True)
    return jobs


@router.get("/jobs/{job_id}")
async def job_status(
    job_id: str,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    if not storage.owns_ifl_job(job_id, account.id):
        raise HTTPException(404, "找不到測試工作")
    try:
        return await ifl_client.get_job(job_id)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, exc.response.text) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"無法連線到核心引擎 API：{exc}") from exc


@router.get("/jobs/{job_id}/result")
async def job_result(
    job_id: str,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    if not storage.owns_ifl_job(job_id, account.id):
        raise HTTPException(404, "找不到測試工作")
    try:
        raw = await ifl_client.get_job_result(job_id)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, exc.response.text) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"無法連線到核心引擎 API：{exc}") from exc

    # 如果這個 job 是某個「環境」底下送出的 run，順便把結果整包存進 mynsn 自己
    # 的 sqlite（ifl_api 的 JobStore 是純記憶體＋1 小時 TTL，過了就沒了）。
    # 已經存過的話 snapshot_run_result_by_ifl_job_id 內部會直接跳過，這裡不用先判斷。
    storage.snapshot_run_result_by_ifl_job_id(job_id, "succeeded", raw)

    return build_result_summary(raw)


def build_result_summary(raw: dict) -> dict:
    """把 ifl_api 的原始 job 結果包成前端要的 {summary, raw} 形狀——
    `/api/jobs/{id}/result`（即時代理）跟 `/api/runs/{id}`（讀存檔快照）都要用同一套算法。
    """
    total = len(raw.get("test_suite", []))
    raw_coverage_pct = round(raw.get("raw_coverage", raw.get("final_coverage", 0.0)) * 100, 1)
    feasible_coverage_pct = round(
        raw.get("feasible_coverage", raw.get("final_coverage", 0.0)) * 100, 1
    )
    converged = bool(raw.get("converged", False))
    headline = (
        f"已產生 {total} 組測試資料，可行 MC/DC {feasible_coverage_pct}%，Raw MC/DC {raw_coverage_pct}%"
        if converged
        else f"已產生 {total} 組測試資料，Raw MC/DC {raw_coverage_pct}%（在迭代上限內尚未完全達標）"
    )
    summary = {
        "converged": converged,
        "coverage_pct": raw_coverage_pct,
        "raw_coverage_pct": raw_coverage_pct,
        "feasible_coverage_pct": feasible_coverage_pct,
        "test_case_count": total,
        "iteration_count": raw.get("iteration_count", 0),
        "headline": headline,
    }
    return {"summary": summary, "raw": raw}


@router.delete("/jobs/{job_id}")
async def job_cancel(
    job_id: str,
    account: auth.CurrentAccount = Depends(auth.require_csrf),
) -> dict:
    if not storage.owns_ifl_job(job_id, account.id):
        raise HTTPException(404, "找不到測試工作")
    try:
        return await ifl_client.cancel_job(job_id)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, exc.response.text) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"無法連線到核心引擎 API：{exc}") from exc


# ── GitHub 匯入 ──────────────────────────────────────────────────────────────


async def _github_token(account: auth.CurrentAccount, identity_id: str | None = None) -> str:
    credential = storage.get_oauth_credential(account.id, "github", identity_id)
    if credential is None:
        raise HTTPException(401, "尚未連接 GitHub")
    access_token = auth.decrypt_provider_token(credential["access_token_encrypted"])
    expires_at = credential.get("access_token_expires_at")
    if not expires_at or expires_at > int(time.time()) + 60:
        return access_token
    encrypted_refresh = credential.get("refresh_token_encrypted")
    if not encrypted_refresh:
        raise HTTPException(401, "GitHub 授權已過期，請重新登入")
    refresh_token = auth.decrypt_provider_token(encrypted_refresh)
    try:
        token_data = await github_client.refresh_access_token(
            GITHUB_OAUTH_CLIENT_ID, GITHUB_OAUTH_CLIENT_SECRET, refresh_token
        )
    except Exception as exc:  # noqa: BLE001
        raise _map_github_error(exc) from exc
    if "access_token" not in token_data:
        raise HTTPException(401, "GitHub 授權更新失敗，請重新登入")
    now = int(time.time())
    storage.save_oauth_credential(
        credential["identity_id"],
        auth.encrypt_provider_token(token_data["access_token"]),
        auth.encrypt_provider_token(token_data["refresh_token"])
        if token_data.get("refresh_token") else encrypted_refresh,
        now + int(token_data["expires_in"]) if token_data.get("expires_in") else None,
        now + int(token_data["refresh_token_expires_in"])
        if token_data.get("refresh_token_expires_in") else credential.get("refresh_token_expires_at"),
    )
    return token_data["access_token"]


async def _gitlab_token(account: auth.CurrentAccount, identity_id: str | None = None) -> str:
    credential = storage.get_oauth_credential(account.id, "gitlab", identity_id)
    if credential is None:
        raise HTTPException(401, "尚未連接指定的 GitLab 帳號")
    access_token = auth.decrypt_provider_token(credential["access_token_encrypted"])
    expires_at = credential.get("access_token_expires_at")
    if not expires_at or expires_at > int(time.time()) + 60:
        return access_token
    encrypted_refresh = credential.get("refresh_token_encrypted")
    if not encrypted_refresh:
        raise HTTPException(401, "GitLab 授權已過期，請重新連結")
    try:
        token_data = await gitlab_client.refresh_access_token(
            GITLAB_OAUTH_CLIENT_ID,
            GITLAB_OAUTH_CLIENT_SECRET,
            auth.decrypt_provider_token(encrypted_refresh),
            GITLAB_OAUTH_REDIRECT_URI,
        )
    except Exception as exc:  # noqa: BLE001
        raise _map_gitlab_error(exc) from exc
    if "access_token" not in token_data:
        raise HTTPException(401, "GitLab 授權更新失敗，請重新連結")
    now = int(time.time())
    storage.save_oauth_credential(
        credential["identity_id"],
        auth.encrypt_provider_token(token_data["access_token"]),
        auth.encrypt_provider_token(token_data["refresh_token"])
        if token_data.get("refresh_token") else encrypted_refresh,
        now + int(token_data["expires_in"]) if token_data.get("expires_in") else None,
        None,
    )
    return token_data["access_token"]


def _map_github_error(exc: Exception) -> HTTPException:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 401:
            return HTTPException(401, "GitHub token 無效或已過期")
        if status == 403:
            return HTTPException(403, "GitHub 拒絕存取（可能是 token 權限不足或超過速率限制）")
        if status == 404:
            return HTTPException(404, "找不到指定的 repo／分支／檔案")
        return HTTPException(status, f"GitHub API 錯誤：{exc.response.text}")
    return HTTPException(502, f"無法連線到 GitHub：{exc}")


def _map_gitlab_error(exc: Exception) -> HTTPException:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 401:
            return HTTPException(401, "GitLab token 無效或已過期")
        if status == 403:
            return HTTPException(403, "GitLab 拒絕存取，請確認授權範圍")
        if status == 404:
            return HTTPException(404, "找不到指定的 project、分支或檔案")
        return HTTPException(status, f"GitLab API 錯誤：{exc.response.text}")
    return HTTPException(502, f"無法連線到 GitLab：{exc}")


# state 只用來防 CSRF，記憶體存放、有 TTL；伺服器重啟或多個 worker 就會失效，
# 對這種單人本機工具來說是可接受的取捨。
_OAUTH_STATES: dict[str, dict] = {}
_STATE_TTL_SECONDS = 600.0


def _new_oauth_state(provider: str, mode: str, account_id: str | None) -> str:
    now = time.time()
    for s, record in list(_OAUTH_STATES.items()):
        if now - record["created_at"] > _STATE_TTL_SECONDS:
            del _OAUTH_STATES[s]
    state = secrets.token_urlsafe(24)
    _OAUTH_STATES[state] = {
        "provider": provider,
        "mode": mode,
        "account_id": account_id,
        "created_at": now,
    }
    return state


def _consume_oauth_state(state: str) -> dict | None:
    return _OAUTH_STATES.pop(state, None)


def _oauth_popup_result(payload: dict) -> HTMLResponse:
    """回一個小頁面：把結果用 postMessage 傳回開啟它的視窗（主頁面），然後自動關閉自己。
    這個頁面只在彈出視窗裡短暫出現，使用者幾乎看不到。"""
    return HTMLResponse(f"""<!DOCTYPE html>
<html><body style="font-family:system-ui;color:#64748b;padding:24px;">
登入處理完成，這個視窗會自動關閉…
<script>
  if (window.opener) {{
    window.opener.postMessage({json.dumps(payload)}, window.location.origin);
  }}
  window.close();
</script>
</body></html>""")


def _oauth_config(provider: str) -> tuple[str, str, str]:
    if provider == "github":
        return GITHUB_OAUTH_CLIENT_ID, GITHUB_OAUTH_CLIENT_SECRET, GITHUB_OAUTH_REDIRECT_URI
    return GITLAB_OAUTH_CLIENT_ID, GITLAB_OAUTH_CLIENT_SECRET, GITLAB_OAUTH_REDIRECT_URI


def _oauth_start(provider: str, mode: str, request: Request) -> HTMLResponse:
    client_id, client_secret, redirect_uri = _oauth_config(provider)
    label = "GitHub" if provider == "github" else "GitLab"
    if not client_id or not client_secret:
        return _oauth_popup_result({
            "type": "oauth-error", "provider": provider,
            "error": f"伺服器尚未設定 {label} OAuth Client ID／Secret",
        })
    session_result = auth.get_session_from_request(request)
    if mode == "login" and session_result is not None:
        return _oauth_popup_result({
            "type": "oauth-error", "provider": provider,
            "error": "目前已登入；若要新增平台帳號，請使用新增帳號",
        })
    if mode == "link" and session_result is None:
        return _oauth_popup_result({
            "type": "oauth-error", "provider": provider,
            "error": "登入狀態已過期，請重新登入後再新增帳號",
        })
    account_id = session_result[1]["account_id"] if session_result else None
    state = _new_oauth_state(provider, mode, account_id)
    if provider == "github":
        url = github_client.build_authorize_url(client_id, redirect_uri, state, select_account=mode == "link")
    else:
        url = gitlab_client.build_authorize_url(client_id, redirect_uri, state)
    response = RedirectResponse(url)
    response.set_cookie(
        "mynsn_oauth_state",
        state,
        max_age=int(_STATE_TTL_SECONDS),
        path=auth.COOKIE_PATH,
        secure=auth.COOKIE_SECURE,
        httponly=True,
        samesite="lax",
    )
    return response


@router.get("/github/oauth/login")
async def github_oauth_login(request: Request) -> HTMLResponse:
    return _oauth_start("github", "login", request)


@router.get("/github/oauth/link")
async def github_oauth_link(request: Request) -> HTMLResponse:
    return _oauth_start("github", "link", request)


@router.get("/gitlab/oauth/login")
async def gitlab_oauth_login(request: Request) -> HTMLResponse:
    return _oauth_start("gitlab", "login", request)


@router.get("/gitlab/oauth/link")
async def gitlab_oauth_link(request: Request) -> HTMLResponse:
    return _oauth_start("gitlab", "link", request)


async def _oauth_callback(
    provider: str, request: Request, code: str, state: str, error: str
) -> HTMLResponse:
    label = "GitHub" if provider == "github" else "GitLab"
    if error:
        return _oauth_popup_result({
            "type": "oauth-error", "provider": provider,
            "error": f"{label} 拒絕授權：{error}",
        })
    state_cookie = request.cookies.get("mynsn_oauth_state", "")
    state_record = _consume_oauth_state(state) if state else None
    if (
        not state or not state_cookie or not secrets.compare_digest(state, state_cookie)
        or state_record is None or state_record["provider"] != provider
    ):
        return _oauth_popup_result({
            "type": "oauth-error", "provider": provider,
            "error": "驗證失敗，請重新操作",
        })
    if not code:
        return _oauth_popup_result({
            "type": "oauth-error", "provider": provider,
            "error": f"{label} 沒有回傳授權碼",
        })

    try:
        client_id, client_secret, redirect_uri = _oauth_config(provider)
        client = github_client if provider == "github" else gitlab_client
        token_data = await client.exchange_code_for_token(
            client_id, client_secret, code, redirect_uri
        )
        if "access_token" not in token_data:
            raise ValueError(token_data.get("error_description") or token_data.get("error") or "未知錯誤")
        token = token_data["access_token"]
        user = await client.get_authenticated_user(token)
        account, identity_id = storage.upsert_oauth_account(
            provider, user["id"], user["login"], user.get("avatar_url"),
            state_record["account_id"] if state_record["mode"] == "link" else None,
        )
        now = int(time.time())
        storage.save_oauth_credential(
            identity_id,
            auth.encrypt_provider_token(token),
            auth.encrypt_provider_token(token_data["refresh_token"])
            if token_data.get("refresh_token") else None,
            now + int(token_data["expires_in"]) if token_data.get("expires_in") else None,
            now + int(token_data["refresh_token_expires_in"])
            if token_data.get("refresh_token_expires_in") else None,
        )
        session_token = None
        if state_record["mode"] == "login":
            session_token, _ = auth.create_session(account["id"])
    except Exception as exc:  # noqa: BLE001
        return _oauth_popup_result({
            "type": "oauth-error", "provider": provider, "error": str(exc),
        })

    response = _oauth_popup_result({
        "type": "oauth-success", "provider": provider, "mode": state_record["mode"],
    })
    if session_token:
        auth.set_session_cookie(response, session_token)
    response.delete_cookie("mynsn_oauth_state", path=auth.COOKIE_PATH)
    return response


@router.get("/github/oauth/callback")
async def github_oauth_callback(
    request: Request, code: str = "", state: str = "", error: str = ""
) -> HTMLResponse:
    return await _oauth_callback("github", request, code, state, error)


@router.get("/gitlab/oauth/callback")
async def gitlab_oauth_callback(
    request: Request, code: str = "", state: str = "", error: str = ""
) -> HTMLResponse:
    return await _oauth_callback("gitlab", request, code, state, error)


@router.get("/auth/session")
async def auth_session(request: Request) -> dict:
    result = auth.get_session_from_request(request)
    if result is None:
        return {"authenticated": False}
    _, session = result
    csrf_token = auth.rotate_csrf(session["id"])
    return {
        "authenticated": True,
        "csrf_token": csrf_token,
        "account": {
            "id": session["account_id"],
            "display_name": session["display_name"],
            "avatar_url": session["avatar_url"],
            "providers": session["providers"],
        },
    }


@router.post("/auth/logout")
async def auth_logout(
    request: Request,
    account: auth.CurrentAccount = Depends(auth.require_csrf),
) -> HTMLResponse:
    response = HTMLResponse(content="", status_code=204)
    auth.delete_session_from_request(request)
    auth.clear_session_cookie(response)
    return response


@router.delete("/auth/identities/{identity_id}", status_code=204)
async def unlink_oauth_identity(
    identity_id: str,
    account: auth.CurrentAccount = Depends(auth.require_csrf),
) -> None:
    try:
        storage.delete_oauth_identity(account.id, identity_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/github/repos")
async def github_repos(
    identity_id: str | None = None,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[dict]:
    token = await _github_token(account, identity_id)
    try:
        return await github_client.list_repos(token)
    except Exception as exc:  # noqa: BLE001
        raise _map_github_error(exc) from exc


@router.get("/github/repos-paged")
async def github_repos_paged(
    page: int = 1,
    per_page: int = 30,
    identity_id: str | None = None,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    page = max(1, page)
    per_page = max(1, min(per_page, 30))
    token = await _github_token(account, identity_id)
    try:
        items, has_more = await github_client.list_repos_page(token, page, per_page)
        return {"items": items, "page": page, "has_more": has_more, "total": None}
    except Exception as exc:  # noqa: BLE001
        raise _map_github_error(exc) from exc


@router.get("/github/repos/{owner}/{repo}/branches")
async def github_branches(
    owner: str,
    repo: str,
    identity_id: str | None = None,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[str]:
    token = await _github_token(account, identity_id)
    try:
        return await github_client.list_branches(token, owner, repo)
    except Exception as exc:  # noqa: BLE001
        raise _map_github_error(exc) from exc


@router.get("/github/repos/{owner}/{repo}/files")
async def github_files(
    owner: str,
    repo: str,
    branch: str,
    identity_id: str | None = None,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[str]:
    token = await _github_token(account, identity_id)
    try:
        return await github_client.list_python_files(token, owner, repo, branch)
    except Exception as exc:  # noqa: BLE001
        raise _map_github_error(exc) from exc


@router.get("/github/repos/{owner}/{repo}/content")
async def github_content(
    owner: str,
    repo: str,
    path: str,
    branch: str,
    identity_id: str | None = None,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    token = await _github_token(account, identity_id)
    try:
        content = await github_client.get_file_content(token, owner, repo, path, branch)
    except Exception as exc:  # noqa: BLE001
        raise _map_github_error(exc) from exc
    return {"path": path, "content": content}


@router.get("/gitlab/projects")
async def gitlab_projects(
    identity_id: str | None = None,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[dict]:
    token = await _gitlab_token(account, identity_id)
    try:
        return await gitlab_client.list_projects(token)
    except Exception as exc:  # noqa: BLE001
        raise _map_gitlab_error(exc) from exc


@router.get("/gitlab/projects-paged")
async def gitlab_projects_paged(
    page: int = 1,
    per_page: int = 30,
    identity_id: str | None = None,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    page = max(1, page)
    per_page = max(1, min(per_page, 30))
    token = await _gitlab_token(account, identity_id)
    try:
        items, has_more, total = await gitlab_client.list_projects_page(token, page, per_page)
        return {"items": items, "page": page, "has_more": has_more, "total": total}
    except Exception as exc:  # noqa: BLE001
        raise _map_gitlab_error(exc) from exc


@router.get("/gitlab/projects/{project_id}/branches")
async def gitlab_branches(
    project_id: str,
    identity_id: str | None = None,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[str]:
    token = await _gitlab_token(account, identity_id)
    try:
        return await gitlab_client.list_branches(token, project_id)
    except Exception as exc:  # noqa: BLE001
        raise _map_gitlab_error(exc) from exc


@router.get("/gitlab/projects/{project_id}/files")
async def gitlab_files(
    project_id: str,
    branch: str,
    identity_id: str | None = None,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[str]:
    token = await _gitlab_token(account, identity_id)
    try:
        return await gitlab_client.list_python_files(token, project_id, branch)
    except Exception as exc:  # noqa: BLE001
        raise _map_gitlab_error(exc) from exc


@router.get("/gitlab/projects/{project_id}/content")
async def gitlab_content(
    project_id: str,
    path: str,
    branch: str,
    identity_id: str | None = None,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    token = await _gitlab_token(account, identity_id)
    try:
        content = await gitlab_client.get_file_content(token, project_id, path, branch)
    except Exception as exc:  # noqa: BLE001
        raise _map_gitlab_error(exc) from exc
    return {"path": path, "content": content}


@router.websocket("/jobs/{job_id}/stream")
async def job_stream(ws: WebSocket, job_id: str) -> None:
    """把前端的 WebSocket 連線接到 ifl_api 既有的 /v1/jobs/{id}/stream，單純轉發事件。"""
    session = auth.get_session_from_token(ws.cookies.get(auth.SESSION_COOKIE_NAME, ""))
    if session is None or not storage.owns_ifl_job(job_id, session["account_id"]):
        await ws.close(code=4401)
        return
    await ws.accept()
    upstream_url = f"{ifl_client.IFL_API_WS_BASE_URL}/v1/jobs/{job_id}/stream"
    try:
        async with websockets.connect(upstream_url) as upstream:
            async for raw in upstream:
                await ws.send_text(raw if isinstance(raw, str) else raw.decode())
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if event.get("type") == "done":
                    # 結果快照的另一個掛勾點：這裡是唯一「不論成功／失敗／取消都一定
                    # 會經過」的地方（前端只有成功時才會另外呼叫 GET .../result），
                    # 所以失敗／取消的 run 狀態要在這裡更新，不然會永遠卡在 running。
                    status = event.get("status") or "failed"
                    if status == "succeeded":
                        try:
                            result = await ifl_client.get_job_result(job_id)
                            storage.snapshot_run_result_by_ifl_job_id(job_id, "succeeded", result)
                        except httpx.HTTPError:
                            pass
                    else:
                        storage.update_run_status_by_ifl_job_id(job_id, status)
                    break
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001  # 任何上游連線問題都要讓前端知道，而不是無聲卡住
        try:
            await ws.send_json({"type": "error", "detail": str(exc)})
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            await ws.close()
        except RuntimeError:
            pass
