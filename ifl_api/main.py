"""IFL-MCDC 核心引擎 API 進入點。

啟動方式：
    uvicorn ifl_api.main:app --reload --port 8100
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .routes import router

try:
    from .branch_routes import router as branch_router
except ModuleNotFoundError as exc:
    if exc.name != "ifl_branch":
        raise
    branch_router = None

app = FastAPI(title="IFL-MCDC Core API", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)
if branch_router is not None:
    app.include_router(branch_router)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}
