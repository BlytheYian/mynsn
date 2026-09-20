"""非同步 Job 管理：背景執行 IFLOrchestrator，提供進度回報與取消。

Job 狀態存於行程記憶體（無持久化，符合核心 API 無狀態定位）。每個 job 在
ThreadPoolExecutor 的獨立執行緒中跑 orchestrator.run()（阻塞式：Z3 求解、
LLM 呼叫皆為同步呼叫），事件迴圈執行緒只負責建立 job、輪詢/推播進度。
"""
from __future__ import annotations

import asyncio
import dataclasses
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.exceptions import CancelledError as JobCancelledError
from ifl_mcdc.mutation_feedback_module import MutationFeedbackIFLModule
from ifl_mcdc.orchestrator import IFLOrchestrator

from .schemas import JobCreateRequest

_EXECUTOR = ThreadPoolExecutor(max_workers=4)
JOB_TTL_SECONDS = 3600.0

# JobCancelledError 就是 ifl_mcdc.exceptions.CancelledError（import as）——
# Loop A（_TrackedOrchestrator，這裡）跟 Loop B（mutation_feedback_module）
# 都拋這同一顆例外，下面 _execute() 的 except JobCancelledError 一次接住兩邊。


class _TrackedOrchestrator(IFLOrchestrator):
    """覆寫 _run_test／_on_iteration_start 以掛上進度回報與取消檢查，其餘流程完全繼承。

    進度事件裡的 iteration/max_iterations 一定要來自 _on_iteration_start（跟
    IFLOrchestrator 主迴圈 while iteration < max_iterations 用同一顆計數器），
    不能用 _run_test 被呼叫的次數當 iteration——後者是「總共跑了幾個測試案例」
    （含初始隨機測試、單輪內的 true/false 配對），次數本來就會遠超過
    max_iterations，兩個混在一起回報會出現「第 105 組（上限 40 組）」這種語意
    對不上的數字，只是額外用 test_case_count 這個獨立欄位提供。
    """

    def __init__(
        self,
        config: IFLConfig,
        on_progress: Callable[[dict[str, Any]], None],
        on_visualization_event: Callable[[dict[str, Any]], None],
        cancel_event: threading.Event,
    ) -> None:
        super().__init__(config)
        self._on_progress = on_progress
        self._publish_visualization_event = on_visualization_event
        self._cancel_event = cancel_event
        self._test_case_count = 0
        self._iteration = 0

    def _on_visualization_event(self, event: dict) -> None:
        self._publish_visualization_event(event)

    def _on_iteration_start(self, iteration: int) -> None:
        super()._on_iteration_start(iteration)
        self._iteration = iteration

    def _run_test(self, module: Any, test_case: dict[str, Any], log: Any) -> str:
        test_id = super()._run_test(module, test_case, log)
        self._test_case_count += 1
        self._on_progress({
            "iteration": self._iteration,
            "max_iterations": self.config.max_iterations,
            "test_case_count": self._test_case_count,
            "latest_case": {k: v for k, v in test_case.items() if not str(k).startswith("__")},
        })
        if self._cancel_event.is_set():
            raise JobCancelledError("job cancelled by client")
        return test_id


@dataclasses.dataclass
class Job:
    id: str
    status: str = "queued"
    created_at: float = dataclasses.field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    progress: dict[str, Any] = dataclasses.field(
        default_factory=lambda: {"iteration": 0, "max_iterations": 0, "test_case_count": 0, "latest_case": None}
    )
    result: dict[str, Any] | None = None
    error: str | None = None
    cancel_event: threading.Event = dataclasses.field(default_factory=threading.Event)
    subscribers: list[asyncio.Queue] = dataclasses.field(default_factory=list)
    visualization_events: list[dict[str, Any]] = dataclasses.field(default_factory=list)


class JobStore:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}

    def create(self) -> Job:
        job = Job(id=uuid.uuid4().hex)
        self._jobs[job.id] = job
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def list(self) -> list[Job]:
        return list(self._jobs.values())

    def purge_expired(self, ttl: float = JOB_TTL_SECONDS) -> None:
        now = time.time()
        expired = [
            jid for jid, j in self._jobs.items()
            if j.finished_at is not None and now - j.finished_at > ttl
        ]
        for jid in expired:
            del self._jobs[jid]


JOB_STORE = JobStore()


def _publish(job: Job, loop: asyncio.AbstractEventLoop, event: dict[str, Any]) -> None:
    """從背景執行緒安全地把事件送進每個訂閱者的 asyncio.Queue。"""
    for q in list(job.subscribers):
        loop.call_soon_threadsafe(q.put_nowait, event)


def _make_config(req: JobCreateRequest, api_key: str) -> IFLConfig:
    return IFLConfig(
        func_name=req.func_name,
        func_signature=req.func_signature,
        domain_context=req.domain_context,
        domain_types=req.domain_types,
        domain_bounds=req.domain_bounds,
        domain_values=req.domain_values,
        runtime_module_name=req.runtime_module_name,
        runtime_import_paths=req.runtime_import_paths,
        runtime_reset_hook=req.runtime_reset_hook,
        runtime_factory=req.runtime_factory,
        runtime_constructor_fields=req.runtime_constructor_fields,
        runtime_method=req.runtime_method,
        runtime_scenario_builder=req.runtime_scenario_builder,
        loop_b_enabled=req.loop_b_enabled,
        loop_b_strategy=req.loop_b_strategy,
        loop_b_guidance_mutants=req.loop_b_guidance_mutants,
        loop_b_heldout_mutants=req.loop_b_heldout_mutants,
        loop_b_candidate_budget=req.loop_b_candidate_budget,
        max_candidate_executions=req.max_candidate_executions,
        max_accepted_tests=req.max_accepted_tests,
        max_no_progress_attempts=req.max_no_progress_attempts,
        per_test_timeout=req.per_test_timeout,
        loop_b_feedback_attempt_budget=req.loop_b_feedback_attempt_budget,
        loop_b_feedback_mode=req.loop_b_feedback_mode,
        loop_b_feedback_max_tokens=req.loop_b_feedback_max_tokens,
        random_seed=req.random_seed,
        oracle_version=req.oracle_version,
        preceding_direction=req.preceding_direction,
        min_initial_random=req.min_initial_random,
        max_iterations=req.max_iterations,
        min_coverage=req.min_coverage,
        scenarios=req.scenarios,
        language=req.language,
        llm_provider=req.llm.provider,
        llm_model=req.llm.model,
        llm_api_key=api_key,
        llm_base_url=req.llm.base_url,
        llm_temperature=req.llm.temperature,
        llm_num_ctx=req.llm.num_ctx,
    )


def _execute(
    job: Job, req: JobCreateRequest, api_key: str, loop: asyncio.AbstractEventLoop
) -> None:
    job.status = "running"
    job.started_at = time.time()
    job.progress["max_iterations"] = req.max_iterations
    _publish(job, loop, {"type": "status", "status": "running"})

    tmp_path: str | None = None
    try:
        config = _make_config(req, api_key)
        with tempfile.NamedTemporaryFile(
            suffix=".py", mode="w", encoding="utf-8", delete=False
        ) as f:
            f.write(req.source_code)
            tmp_path = f.name

        def on_progress(info: dict[str, Any]) -> None:
            job.progress.update(info)
            _publish(job, loop, {"type": "progress", **info})

        def on_visualization_event(event: dict[str, Any]) -> None:
            stored = {**event, "sequence": len(job.visualization_events) + 1}
            job.visualization_events.append(stored)
            _publish(job, loop, {"type": "pipeline_event", "event": stored})

        if req.loop_b_enabled and req.loop_b_strategy == "mutation_feedback_llm":
            # The v3 module is a separate facade so Loop A and the v2
            # boundary strategy remain byte-for-byte independent. Loop A's
            # own pipeline events still stream normally (_EmittingOrchestrator
            # inside the module); Loop B adds its own mutant_*/mutation_*
            # events on top, for the dedicated Loop B progress page.
            result = MutationFeedbackIFLModule(
                config, on_visualization_event=on_visualization_event,
                cancel_event=job.cancel_event,
            ).run(tmp_path)
            on_visualization_event({
                "event_type": "run_completed",
                "layer": None,
                "stage": "completed",
                "payload": {
                    "iteration": result.loop_a.iteration_count,
                    "raw": result.loop_a.raw_coverage,
                    "feasible": result.loop_a.feasible_coverage,
                    "loop_b_baseline_size": result.loop_b_evidence.get("baseline_size"),
                    "loop_b_enhanced_size": result.loop_b_evidence.get("enhanced_size"),
                },
            })
            job.result = result.to_api_dict()
            job.result["visualization_events"] = list(job.visualization_events)
            job.progress.update({
                "iteration": job.progress["max_iterations"],
                "test_case_count": len(job.result["test_suite"]),
                "latest_case": None,
            })
        else:
            orchestrator = _TrackedOrchestrator(
                config, on_progress, on_visualization_event, job.cancel_event
            )
            result = orchestrator.run(tmp_path)
            on_visualization_event({
                "event_type": "run_completed",
                "layer": None,
                "stage": "completed",
                "payload": {
                    "iteration": result.iteration_count,
                    "raw": result.raw_coverage,
                    "feasible": result.feasible_coverage,
                },
            })
            job.result = dataclasses.asdict(result)
            job.result["visualization_events"] = list(job.visualization_events)
        job.status = "succeeded"
    except JobCancelledError:
        job.status = "cancelled"
        job.error = "cancelled by client"
    except Exception as exc:  # noqa: BLE001  # 任何引擎內部例外都要轉為 job 失敗狀態，不能讓 worker 執行緒吞掉
        job.status = "failed"
        job.error = f"{type(exc).__name__}: {exc}"
    finally:
        job.finished_at = time.time()
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)
        _publish(job, loop, {"type": "done", "status": job.status, "error": job.error})


async def submit_job(req: JobCreateRequest, api_key: str = "") -> Job:
    JOB_STORE.purge_expired()
    job = JOB_STORE.create()
    job.progress["max_iterations"] = req.max_iterations
    loop = asyncio.get_event_loop()
    loop.run_in_executor(_EXECUTOR, _execute, job, req, api_key, loop)
    return job


def cancel_job(job_id: str) -> Job | None:
    job = JOB_STORE.get(job_id)
    if job is None:
        return None
    if job.status in ("queued", "running"):
        job.cancel_event.set()
    return job
