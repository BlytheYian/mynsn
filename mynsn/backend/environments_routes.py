"""環境（Environment）持久化路由：建立／選擇環境、程式庫列表、版本歷程與 diff、
以及環境底下的執行歷史。實際送測試生成仍是呼叫既有的 ifl_client.create_job
（跟 routes.py 的 /api/generate 共用 build_job_payload），這裡只是多包一層
「記住這是哪個環境、哪個版本」的持久化，讓結果不再受 ifl_api 的 1 小時 TTL、
純記憶體 JobStore 限制。"""
from __future__ import annotations

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query

from . import auth, ifl_client, storage
from .routes import build_job_payload, build_result_summary
from .schemas import (
    CreateEnvironmentRequest,
    CreateRunRequest,
    DiffCurrentRequest,
    UpdateEnvironmentSourceRequest,
)

router = APIRouter(prefix="/api/environments")
runs_router = APIRouter(prefix="/api/runs")


def _require_environment(env_id: str, account_id: str) -> dict:
    env = storage.get_environment(env_id, account_id)
    if env is None:
        raise HTTPException(404, "找不到這個環境")
    return env


async def _reconcile_run(run: dict) -> dict:
    if run["result"] is not None or not run["ifl_job_id"]:
        return run
    try:
        status_info = await ifl_client.get_job(run["ifl_job_id"])
    except httpx.HTTPError:
        return run

    ifl_status = status_info.get("status")
    if ifl_status == "succeeded":
        try:
            raw = await ifl_client.get_job_result(run["ifl_job_id"])
        except httpx.HTTPError:
            return run
        storage.snapshot_run_result_by_ifl_job_id(run["ifl_job_id"], "succeeded", raw)
        return storage.get_run(run["id"]) or run
    if ifl_status in ("failed", "cancelled"):
        if ifl_status == "cancelled":
            progress = status_info.get("progress")
            if progress:
                storage.save_partial_progress(run["id"], progress)
        storage.update_run_status_by_ifl_job_id(run["ifl_job_id"], ifl_status)
        return storage.get_run(run["id"]) or run
    return run


@router.post("")
async def create_environment(
    req: CreateEnvironmentRequest,
    account: auth.CurrentAccount = Depends(auth.require_csrf),
) -> dict:
    if not req.name.strip():
        raise HTTPException(400, "請輸入環境名稱")
    env_id = storage.create_environment(
        owner_account_id=account.id,
        name=req.name.strip(),
        language=req.language,
        func_name=req.func_name,
        func_signature=req.func_signature,
        domain_context=req.domain_context,
        domain_types=req.domain_types,
        domain_bounds=req.domain_bounds,
        parsed_requirements=[item.model_dump() for item in req.parsed_requirements],
        source_code=req.source_code,
        test_type=req.test_type,
    )
    return {"env_id": env_id}


@router.get("")
async def list_environments(
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[dict]:
    return storage.list_environments(account.id)


@router.get("/{env_id}")
async def get_environment(
    env_id: str,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    return _require_environment(env_id, account.id)


@router.put("/{env_id}/source")
async def update_environment_source(
    env_id: str,
    req: UpdateEnvironmentSourceRequest,
    account: auth.CurrentAccount = Depends(auth.require_csrf),
) -> dict:
    _require_environment(env_id, account.id)
    version_id, is_new_version = storage.get_or_create_version(env_id, req.source_code)
    storage.update_environment_meta(
        env_id,
        func_name=req.func_name,
        func_signature=req.func_signature,
        domain_context=req.domain_context,
        domain_types=req.domain_types,
        domain_bounds=req.domain_bounds,
        parsed_requirements=[item.model_dump() for item in req.parsed_requirements],
    )
    return {"env_id": env_id, "version_id": version_id, "is_new_version": is_new_version}


@router.delete("/{env_id}")
async def delete_environment(
    env_id: str,
    account: auth.CurrentAccount = Depends(auth.require_csrf),
) -> dict:
    _require_environment(env_id, account.id)
    if any(run["status"] in ("queued", "running") for run in storage.list_runs(env_id)):
        raise HTTPException(409, "這個環境還有執行中的測試，請先停止後再刪除")
    storage.delete_environment(env_id)
    return {"ok": True}


@router.get("/{env_id}/versions")
async def list_versions(
    env_id: str,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[dict]:
    _require_environment(env_id, account.id)
    return storage.list_versions(env_id)


@router.get("/{env_id}/versions/{version_id}")
async def get_version(
    env_id: str,
    version_id: str,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    """單一版本的原始碼（版本歷程「回退到這個版本」用）。"""
    _require_environment(env_id, account.id)
    source = storage.get_env_version_source(env_id, version_id)
    if source is None:
        raise HTTPException(404, "找不到這個版本")
    return {"id": version_id, "source_code": source}


@router.get("/{env_id}/diff")
async def diff_versions(
    env_id: str,
    from_version: str = Query(..., alias="from"),
    to_version: str = Query(..., alias="to"),
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    _require_environment(env_id, account.id)
    return {"diff": storage.diff_versions(env_id, from_version, to_version)}


@router.post("/{env_id}/versions/{version_id}/diff-current")
async def diff_version_against_current(
    env_id: str,
    version_id: str,
    req: DiffCurrentRequest,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    """所選版本 → 編輯區目前的程式碼（含尚未儲存的修改）。唯讀比較，不寫入任何資料。"""
    _require_environment(env_id, account.id)
    diff = storage.diff_version_against_source(env_id, version_id, req.source_code)
    if diff is None:
        raise HTTPException(404, "找不到這個版本")
    return {"diff": diff}


@router.get("/{env_id}/requirement-versions")
async def list_requirement_versions(
    env_id: str,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[dict]:
    _require_environment(env_id, account.id)
    return storage.list_requirement_versions(env_id)


@router.get("/{env_id}/requirement-versions/{requirement_version_id}")
async def get_requirement_version(
    env_id: str,
    requirement_version_id: str,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    """單一需求快照的完整內容，附上這個快照實際被哪些程式碼版本的執行紀錄用過
    （見 storage.list_source_versions_for_requirement_version：透過 runs 表關聯，
    不是單純比對時間先後）。"""
    _require_environment(env_id, account.id)
    snapshot = storage.get_requirement_version(requirement_version_id, env_id)
    if snapshot is None:
        raise HTTPException(404, "找不到這個需求快照")
    return {
        "id": requirement_version_id,
        **snapshot,
        "used_in_versions": storage.list_source_versions_for_requirement_version(requirement_version_id),
    }


@router.post("/{env_id}/runs")
async def create_environment_run(
    env_id: str,
    req: CreateRunRequest,
    account: auth.CurrentAccount = Depends(auth.require_csrf),
) -> dict:
    env = _require_environment(env_id, account.id)
    if not env["func_name"]:
        raise HTTPException(400, "請先選擇要測試的函式")

    payload = build_job_payload(
        env["source_code"], env["func_name"], env["func_signature"], env["domain_context"],
        env["domain_types"], env["domain_bounds"], req.max_iterations, req.llm,
        req.loop_b_enabled,
    )
    try:
        job = await ifl_client.create_job(payload, req.llm.api_key)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, exc.response.text) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"無法連線到核心引擎 API：{exc}") from exc

    run_id = storage.create_run(
        env_id, env["current_version_id"], env["current_requirement_version_id"],
        job["job_id"], req.llm.provider, req.llm.model,
    )
    return {"run_id": run_id, "ifl_job_id": job["job_id"]}


@router.get("/{env_id}/runs")
async def list_environment_runs(
    env_id: str,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> list[dict]:
    _require_environment(env_id, account.id)
    runs = storage.list_runs(env_id)
    # 列表用的是精簡欄位（沒有完整 result），還在 running 的才需要對一次現況；
    # 用 get_run 重新查一次完整資料再校正，避免列表跟詳情兩邊各寫一套校正邏輯。
    for i, r in enumerate(runs):
        if r["status"] == "running":
            full = await _reconcile_run(storage.get_run(r["id"]))
            result = full["result"]
            raw_pct = (
                round(result.get("raw_coverage", result.get("final_coverage", 0.0)) * 100, 1)
                if result else None
            )
            feasible_pct = (
                round(result.get("feasible_coverage", result.get("final_coverage", 0.0)) * 100, 1)
                if result else None
            )
            runs[i] = {
                **r,
                "status": full["status"],
                "finished_at": full["finished_at"],
                "coverage_pct": raw_pct,
                "raw_coverage_pct": raw_pct,
                "feasible_coverage_pct": feasible_pct,
                # requirement_trace_pct 這裡先不補：剛好在這次列表請求裡才從
                # running 校正成完成的 run，result_json 要等下一次 list_runs()
                # 重新查詢才會 JOIN 到需求快照重算，不算常見路徑，值得的話下次
                # 整頁刷新就會自然補上，不用在這裡重複一份需求比對邏輯。
            }
    return runs


@runs_router.get("/{run_id}")
async def get_run(
    run_id: str,
    account: auth.CurrentAccount = Depends(auth.require_current_account),
) -> dict:
    """優先回傳存檔快照（不受 ifl_api TTL／重啟影響）；還沒存好時先跟 ifl_api
    對一次現況（見 _reconcile_run），真的還在跑才退回去即時代理目前進度。"""
    run = storage.get_owned_run(run_id, account.id)
    if run is None:
        raise HTTPException(404, "找不到這個執行紀錄")

    run = await _reconcile_run(run)
    if run["result"] is not None:
        response = build_result_summary(run["result"])
        response["run"] = {k: v for k, v in run.items() if k not in ("result", "partial_progress")}
        return response

    # 未完成的 Run 仍需回傳 Job ID，前端才能把「重播」切換成「查看生成測試」
    # 並重新接上核心 WebSocket。raw=None 明確表示目前尚無最終報告；取消時如果
    # 有存到中斷當下的進度（見 cancel_run），一併帶上讓報告頁能顯示。
    return {
        "summary": None,
        "raw": None,
        "partial_progress": run.get("partial_progress"),
        "run": {k: v for k, v in run.items() if k not in ("result", "partial_progress")},
    }


@runs_router.post("/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    account: auth.CurrentAccount = Depends(auth.require_csrf),
) -> dict:
    run = storage.get_owned_run(run_id, account.id)
    if run is None:
        raise HTTPException(404, "找不到測試紀錄")
    if run["status"] not in ("queued", "running"):
        return {"run_id": run_id, "status": run["status"]}

    if run["ifl_job_id"]:
        try:
            status_info = await ifl_client.cancel_job(run["ifl_job_id"])
        except httpx.HTTPStatusError as exc:
            # 8100 重啟後記憶體中的 Job 會消失；本地 Run 仍須結束。
            if exc.response.status_code != 404:
                raise HTTPException(exc.response.status_code, exc.response.text) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"無法停止測試：{exc}") from exc
        else:
            # 取消當下 ifl_api 回傳的是它記到的最後進度，不是完整結果——沒有
            # gap_coverage_map／test_suite 可以拼出完整報告，但至少能讓報告頁
            # 說出「中斷時跑到哪」，比什麼都沒有好。
            progress = status_info.get("progress")
            if progress:
                storage.save_partial_progress(run_id, progress)

    storage.update_run_status(run_id, "cancelled")
    return {"run_id": run_id, "status": "cancelled"}


@runs_router.delete("/{run_id}")
async def delete_run(
    run_id: str,
    account: auth.CurrentAccount = Depends(auth.require_csrf),
) -> dict:
    run = storage.get_owned_run(run_id, account.id)
    if run is None:
        raise HTTPException(404, "找不到測試紀錄")
    if run["status"] in ("queued", "running"):
        raise HTTPException(409, "請先停止執行中的測試")
    storage.delete_run(run_id)
    return {"run_id": run_id, "deleted": True}
