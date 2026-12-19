"""FastAPI Controller API for MiniLoad.

Public REST endpoints (require `X-API-Key` header):
- GET    /health                        (unauthenticated liveness check)
- POST   /tests                         Create test config
- GET    /tests                         List test configs
- GET    /tests/{id}                    Get test config
- POST   /tests/{id}/runs               Start a run (idempotent via Idempotency-Key)
- GET    /runs                          List runs
- GET    /runs/{id}                     Get run status & assignments
- POST   /runs/{id}/stop                Stop run (all traffic ends within 3s)
- GET    /runs/{id}/results             Merged results + per-second timeseries
- POST   /runs/{id}/analyze             Run grounded LLM report analyst
- GET    /runs/{id}/analysis            List analysis reports for a run
- GET    /workers                       List registered workers and health
- POST   /limits/find                   Step load runner ("Find my limit")

Internal worker endpoints:
- POST   /internal/workers/register
- POST   /internal/workers/{worker_id}/heartbeat
- POST   /internal/runs/{run_id}/metrics
- POST   /internal/runs/{run_id}/finish
- POST   /internal/runs/{run_id}/ack-stop
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from datetime import timedelta

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from miniload.analyst.service import generate_and_store_analysis
from miniload.config import Settings, get_settings
from miniload.controller.aggregator import aggregate_run_results
from miniload.controller.lifecycle import (
    finalize_run,
    get_alive_workers,
    on_controller_startup,
    reconcile_runs,
    split_load,
    utcnow,
)
from miniload.controller.step_runner import find_my_limit
from miniload.db import get_db, get_session_factory, init_db
from miniload.models import (
    AnalysisReport,
    ControllerState,
    MetricBucket,
    RunAssignment,
    TestConfig,
    TestRun,
    Worker,
)
from miniload.safety import SafetyError, validate_url, verify_ownership_token
from miniload.schemas import (
    AnalysisReportResponse,
    FindLimitRequest,
    FindLimitResponse,
    RunResponse,
    RunResultsResponse,
    StartRunRequest,
    StepResult,
    TestConfigCreate,
    TestConfigResponse,
    WorkerAssignmentView,
    WorkerCommand,
    WorkerFinishPayload,
    WorkerHeartbeatRequest,
    WorkerMetricBucketPayload,
    WorkerRegisterRequest,
    WorkerView,
)

logger = logging.getLogger("miniload.controller")


def _require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    settings: Settings = Depends(get_settings),
) -> str:
    valid_keys = settings.api_key_set
    if not valid_keys:
        raise HTTPException(status_code=500, detail="Server has no API keys configured.")
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header.")
    for k in valid_keys:
        if hmac.compare_digest(x_api_key, k):
            return x_api_key
    raise HTTPException(status_code=401, detail="Invalid API key.")


def _to_config_response(cfg: TestConfig) -> TestConfigResponse:
    return TestConfigResponse(
        id=cfg.id,
        name=cfg.name,
        target_url=cfg.target_url,
        method=cfg.method,
        headers=dict(cfg.headers or {}),
        body=cfg.body,
        mode=cfg.mode,  # type: ignore[arg-type]
        rate_rps=cfg.rate_rps,
        virtual_users=cfg.virtual_users,
        duration_sec=cfg.duration_sec,
        timeout_sec=cfg.timeout_sec,
        follow_redirects=cfg.follow_redirects,
        thresholds=dict(cfg.thresholds or {}),
        created_at=cfg.created_at,
    )


def _to_run_response(db: Session, run: TestRun, idempotent_replay: bool = False) -> RunResponse:
    assignments = db.scalars(
        select(RunAssignment)
        .where(RunAssignment.run_id == run.id)
        .order_by(RunAssignment.worker_id.asc())
    ).all()
    return RunResponse(
        id=run.id,
        test_config_id=run.test_config_id,
        idempotency_key=run.idempotency_key,
        status=run.status,
        mode=run.mode,
        requested_rate_rps=run.requested_rate_rps,
        requested_vus=run.requested_vus,
        duration_sec=run.duration_sec,
        expected_workers=run.expected_workers,
        incomplete=bool(run.incomplete),
        incomplete_reason=run.incomplete_reason,
        verdict=run.verdict,
        verdict_reasons=list(run.verdict_reasons or []),
        created_at=run.created_at,
        started_at=run.started_at,
        stop_requested_at=run.stop_requested_at,
        finished_at=run.finished_at,
        deadline_at=run.deadline_at,
        idempotent_replay=idempotent_replay,
        assignments=[
            WorkerAssignmentView(
                worker_id=a.worker_id,
                assigned_rate_rps=a.assigned_rate_rps,
                assigned_vus=a.assigned_vus,
                status=a.status,
                last_heartbeat_at=a.last_heartbeat_at,
                stop_acked_at=a.stop_acked_at,
                finished_at=a.finished_at,
            )
            for a in assignments
        ],
    )


def _to_analysis_response(r: AnalysisReport) -> AnalysisReportResponse:
    return AnalysisReportResponse(
        id=r.id,
        run_id=r.run_id,
        provider=r.provider,
        summary=r.summary,
        likely_problem=r.likely_problem,
        suggested_next_test=r.suggested_next_test,
        verified=bool(r.verified),
        flagged_numbers=list(r.flagged_numbers or []),
        injection_detected=bool(r.injection_detected),
        code_verdict=r.code_verdict,
        created_at=r.created_at,
    )


async def _create_and_start_run(
    *,
    db: Session,
    cfg: TestConfig,
    settings: Settings,
    idempotency_key: str | None = None,
    rate_rps_override: float | None = None,
    vus_override: int | None = None,
    duration_override: int | None = None,
) -> tuple[TestRun, bool]:
    # 1. Check idempotency key FIRST before doing side effects
    if idempotency_key:
        existing = db.scalar(
            select(TestRun).where(TestRun.idempotency_key == idempotency_key)
        )
        if existing is not None:
            return existing, True

    # 2. Enforce target safety (allowlist, private/metadata IP block, DNS pin, ownership token)
    try:
        validated = validate_url(cfg.target_url, allowed_hosts=settings.allowed_host_list)
        await verify_ownership_token(validated, settings=settings)
    except SafetyError as exc:
        raise HTTPException(status_code=400, detail=f"Target safety check failed: {exc}") from exc

    # 3. Select alive workers and split load
    alive = get_alive_workers(db, settings)
    if not alive:
        raise HTTPException(
            status_code=503,
            detail="No alive workers available. Start worker containers and wait for registration.",
        )

    rate_rps = float(rate_rps_override if rate_rps_override is not None else cfg.rate_rps)
    vus = int(vus_override if vus_override is not None else cfg.virtual_users)
    duration_sec = int(duration_override if duration_override is not None else cfg.duration_sec)
    shards = split_load(cfg.mode, rate_rps, vus, [w.id for w in alive])

    state = db.get(ControllerState, 1)
    epoch = state.epoch if state else 1
    now = utcnow()

    run = TestRun(
        test_config_id=cfg.id,
        idempotency_key=idempotency_key,
        status="running",
        mode=cfg.mode,
        requested_rate_rps=rate_rps if cfg.mode == "open" else 0.0,
        requested_vus=vus if cfg.mode == "closed" else 0,
        duration_sec=duration_sec,
        timeout_sec=cfg.timeout_sec,
        pinned_ip=validated.pinned_ip,
        resolved_target_url=validated.original_url,
        expected_workers=len(shards),
        controller_epoch=epoch,
        started_at=now,
        deadline_at=now + timedelta(seconds=duration_sec),
    )
    db.add(run)

    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        if idempotency_key:
            existing = db.scalar(
                select(TestRun).where(TestRun.idempotency_key == idempotency_key)
            )
            if existing is not None:
                return existing, True
        raise HTTPException(status_code=409, detail="Duplicate run conflict.")

    for wid, assigned_rate, assigned_vus in shards:
        db.add(
            RunAssignment(
                run_id=run.id,
                worker_id=wid,
                assigned_rate_rps=assigned_rate,
                assigned_vus=assigned_vus,
                status="assigned",
                last_heartbeat_at=now,
            )
        )

    db.commit()
    db.refresh(run)
    return run, False


def create_app(
    *,
    session_factory=None,
    settings_override: Settings | None = None,
    enable_reaper: bool = True,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        sf = session_factory or get_session_factory()
        cfg = settings_override or get_settings()
        # Ensure schema exists for local SQLite dev/tests (PostgreSQL runs Alembic first)
        if cfg.database_url.startswith("sqlite"):
            init_db(sf.kw["bind"])
        with sf() as db:
            epoch = on_controller_startup(db, cfg)
            logger.info("Controller started (epoch=%d)", epoch)

        stop_evt = asyncio.Event()
        reaper_task: asyncio.Task[None] | None = None

        async def reaper_loop() -> None:
            while not stop_evt.is_set():
                try:
                    with sf() as db:
                        reconcile_runs(db, cfg)
                except Exception as exc:
                    logger.exception("Reaper loop error: %s", exc)
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=cfg.reaper_interval_sec)
                except asyncio.TimeoutError:
                    pass

        if enable_reaper:
            reaper_task = asyncio.create_task(reaper_loop())

        yield

        stop_evt.set()
        if reaper_task:
            reaper_task.cancel()
            try:
                await reaper_task
            except asyncio.CancelledError:
                pass

    app = FastAPI(title="MiniLoad Controller API", version="0.1.0", lifespan=lifespan)

    if session_factory is not None:
        def _override_db():
            s = session_factory()
            try:
                yield s
            finally:
                s.close()
        app.dependency_overrides[get_db] = _override_db

    if settings_override is not None:
        app.dependency_overrides[get_settings] = lambda: settings_override

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "service": "miniload-controller"}

    # ---- Test Configurations ----

    @app.post("/tests", response_model=TestConfigResponse, status_code=status.HTTP_201_CREATED)
    def create_test_config(
        payload: TestConfigCreate,
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
    ) -> TestConfigResponse:
        cfg = TestConfig(
            name=payload.name,
            target_url=payload.target_url,
            method=payload.method,
            headers=payload.headers,
            body=payload.body,
            mode=payload.mode,
            rate_rps=payload.rate_rps,
            virtual_users=payload.virtual_users,
            duration_sec=payload.duration_sec,
            timeout_sec=payload.timeout_sec,
            follow_redirects=payload.follow_redirects,
            thresholds=payload.thresholds.model_dump(exclude_none=True),
        )
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
        return _to_config_response(cfg)

    @app.get("/tests", response_model=list[TestConfigResponse])
    def list_test_configs(
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
    ) -> list[TestConfigResponse]:
        rows = db.scalars(select(TestConfig).order_by(TestConfig.created_at.desc())).all()
        return [_to_config_response(r) for r in rows]

    @app.get("/tests/{test_id}", response_model=TestConfigResponse)
    def get_test_config(
        test_id: str,
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
    ) -> TestConfigResponse:
        cfg = db.get(TestConfig, test_id)
        if not cfg:
            raise HTTPException(status_code=404, detail="Test config not found.")
        return _to_config_response(cfg)

    # ---- Runs ----

    @app.post("/tests/{test_id}/runs", response_model=RunResponse)
    async def start_run(
        test_id: str,
        body: StartRunRequest = Body(default_factory=StartRunRequest),
        idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
        settings: Settings = Depends(get_settings),
    ) -> RunResponse:
        cfg = db.get(TestConfig, test_id)
        if not cfg:
            raise HTTPException(status_code=404, detail="Test config not found.")
        key = idempotency_key_header or body.idempotency_key
        run, replay = await _create_and_start_run(
            db=db,
            cfg=cfg,
            settings=settings,
            idempotency_key=key,
            rate_rps_override=body.rate_rps_override,
            vus_override=body.virtual_users_override,
            duration_override=body.duration_sec_override,
        )
        return _to_run_response(db, run, idempotent_replay=replay)

    @app.get("/runs", response_model=list[RunResponse])
    def list_runs(
        limit: int = Query(default=50, ge=1, le=200),
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
    ) -> list[RunResponse]:
        runs = db.scalars(select(TestRun).order_by(TestRun.created_at.desc()).limit(limit)).all()
        return [_to_run_response(db, r) for r in runs]

    @app.get("/runs/{run_id}", response_model=RunResponse)
    def get_run(
        run_id: str,
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
    ) -> RunResponse:
        run = db.get(TestRun, run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found.")
        return _to_run_response(db, run)

    @app.post("/runs/{run_id}/stop", response_model=RunResponse)
    def stop_run(
        run_id: str,
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
    ) -> RunResponse:
        run = db.get(TestRun, run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found.")
        if run.status in ("completed", "stopped", "failed", "incomplete"):
            return _to_run_response(db, run)

        run.status = "stopping"
        if run.stop_requested_at is None:
            run.stop_requested_at = utcnow()
        assignments = db.scalars(
            select(RunAssignment).where(RunAssignment.run_id == run.id)
        ).all()
        if all(a.status in ("completed", "stopped", "dead") for a in assignments):
            finalize_run(db, run, "stopped")
        db.commit()
        db.refresh(run)
        return _to_run_response(db, run)

    @app.get("/runs/{run_id}/results", response_model=RunResultsResponse)
    def get_run_results(
        run_id: str,
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
    ) -> RunResultsResponse:
        run = db.get(TestRun, run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found.")
        return aggregate_run_results(db, run)

    # ---- Milestone 3: Find My Limit ----

    @app.post("/limits/find", response_model=FindLimitResponse)
    async def find_limit_endpoint(
        req: FindLimitRequest,
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
        settings: Settings = Depends(get_settings),
    ) -> FindLimitResponse:
        cfg = db.get(TestConfig, req.test_config_id)
        if not cfg:
            raise HTTPException(status_code=404, detail="Test config not found.")

        async def _execute_step(rate_rps: float, dur_sec: int) -> StepResult:
            run, _ = await _create_and_start_run(
                db=db,
                cfg=cfg,
                settings=settings,
                rate_rps_override=rate_rps,
                duration_override=dur_sec,
            )
            max_wait = dur_sec + settings.timeout_sec + settings.worker_stale_sec + 5.0
            waited = 0.0
            while waited < max_wait:
                db.expire_all()
                cur = db.get(TestRun, run.id)
                if cur and cur.status in ("completed", "stopped", "failed", "incomplete"):
                    res = aggregate_run_results(db, cur)
                    return StepResult(
                        rate_rps=rate_rps,
                        run_id=cur.id,
                        status=cur.status,
                        verdict=cur.verdict or "FAIL",
                        achieved_rps=res.achieved_rps,
                        error_rate=res.error_rate,
                        p95_ms=res.p95_ms,
                        p99_ms=res.p99_ms,
                        reasons=list(cur.verdict_reasons or []),
                    )
                await asyncio.sleep(0.5)
                waited += 0.5
            reconcile_runs(db, settings)
            db.expire_all()
            cur = db.get(TestRun, run.id)
            assert cur is not None
            res = aggregate_run_results(db, cur)
            return StepResult(
                rate_rps=rate_rps,
                run_id=cur.id,
                status=cur.status,
                verdict=cur.verdict or "INCOMPLETE",
                achieved_rps=res.achieved_rps,
                error_rate=res.error_rate,
                p95_ms=res.p95_ms,
                p99_ms=res.p99_ms,
                reasons=list(cur.verdict_reasons or []),
            )

        return await find_my_limit(
            test_config_id=req.test_config_id,
            start_rps=req.start_rps,
            step_rps=req.step_rps,
            max_rps=req.max_rps,
            step_duration_sec=req.step_duration_sec,
            run_step=_execute_step,
        )

    # ---- Milestone 4: AI Report Analyst ----

    @app.post("/runs/{run_id}/analyze", response_model=AnalysisReportResponse)
    async def analyze_run(
        run_id: str,
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
        settings: Settings = Depends(get_settings),
    ) -> AnalysisReportResponse:
        run = db.get(TestRun, run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found.")
        report = await generate_and_store_analysis(db, run, settings)
        return _to_analysis_response(report)

    @app.get("/runs/{run_id}/analysis", response_model=list[AnalysisReportResponse])
    def list_analysis(
        run_id: str,
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
    ) -> list[AnalysisReportResponse]:
        rows = db.scalars(
            select(AnalysisReport)
            .where(AnalysisReport.run_id == run_id)
            .order_by(AnalysisReport.created_at.desc())
        ).all()
        return [_to_analysis_response(r) for r in rows]

    # ---- Workers ----

    @app.get("/workers", response_model=list[WorkerView])
    def list_workers(
        _: str = Depends(_require_api_key),
        db: Session = Depends(get_db),
    ) -> list[WorkerView]:
        rows = db.scalars(select(Worker).order_by(Worker.id.asc())).all()
        return [
            WorkerView(
                id=w.id,
                hostname=w.hostname,
                status=w.status,
                last_heartbeat_at=w.last_heartbeat_at,
                registered_at=w.registered_at,
            )
            for w in rows
        ]

    # ---- Internal Worker Control Plane ----

    @app.post("/internal/workers/register")
    def worker_register(
        payload: WorkerRegisterRequest,
        db: Session = Depends(get_db),
    ) -> dict:
        now = utcnow()
        w = db.get(Worker, payload.worker_id)
        if w is None:
            w = Worker(
                id=payload.worker_id,
                hostname=payload.hostname,
                status="alive",
                capabilities=payload.capabilities,
                last_heartbeat_at=now,
                registered_at=now,
            )
            db.add(w)
        else:
            w.hostname = payload.hostname
            w.status = "alive"
            w.capabilities = payload.capabilities
            w.last_heartbeat_at = now
        db.commit()
        return {"registered": True, "worker_id": payload.worker_id}

    @app.post("/internal/workers/{worker_id}/heartbeat", response_model=WorkerCommand)
    def worker_heartbeat(
        worker_id: str,
        payload: WorkerHeartbeatRequest = WorkerHeartbeatRequest(),
        db: Session = Depends(get_db),
    ) -> WorkerCommand:
        w = db.get(Worker, worker_id)
        if w is None:
            raise HTTPException(status_code=404, detail="Worker not registered.")

        now = utcnow()
        w.last_heartbeat_at = now
        w.status = "alive"

        # If worker is currently executing a run, check if controller asked to STOP
        if payload.active_run_id:
            assignment = db.scalar(
                select(RunAssignment).where(
                    RunAssignment.run_id == payload.active_run_id,
                    RunAssignment.worker_id == worker_id,
                )
            )
            if assignment:
                assignment.last_heartbeat_at = now
                if assignment.status == "assigned":
                    assignment.status = "running"
                    assignment.started_at = assignment.started_at or now
            run = db.get(TestRun, payload.active_run_id)
            db.commit()
            if run and run.status == "stopping":
                return WorkerCommand(command="STOP", run_id=run.id)
            return WorkerCommand(command="IDLE")

        # Otherwise look for an assigned job for this worker on a running run
        pending_assignment = db.scalar(
            select(RunAssignment)
            .join(TestRun, TestRun.id == RunAssignment.run_id)
            .where(
                RunAssignment.worker_id == worker_id,
                RunAssignment.status == "assigned",
                TestRun.status == "running",
            )
            .order_by(TestRun.started_at.asc())
        )
        if pending_assignment is not None:
            run = db.get(TestRun, pending_assignment.run_id)
            cfg = db.get(TestConfig, run.test_config_id) if run else None
            if run and cfg:
                pending_assignment.status = "running"
                pending_assignment.started_at = now
                pending_assignment.last_heartbeat_at = now
                db.commit()
                return WorkerCommand(
                    command="START",
                    run_id=run.id,
                    target_url=run.resolved_target_url or cfg.target_url,
                    pinned_ip=run.pinned_ip,
                    method=cfg.method,
                    headers=dict(cfg.headers or {}),
                    body=cfg.body,
                    mode=run.mode,  # type: ignore[arg-type]
                    assigned_rate_rps=pending_assignment.assigned_rate_rps,
                    assigned_vus=pending_assignment.assigned_vus,
                    duration_sec=run.duration_sec,
                    timeout_sec=run.timeout_sec,
                    follow_redirects=cfg.follow_redirects,
                    deadline_epoch_sec=run.deadline_at.timestamp() if run.deadline_at else None,
                )

        db.commit()
        return WorkerCommand(command="IDLE")

    @app.post("/internal/runs/{run_id}/metrics")
    def ingest_metrics(
        run_id: str,
        payload: WorkerMetricBucketPayload,
        db: Session = Depends(get_db),
    ) -> dict:
        run = db.get(TestRun, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found.")

        now = utcnow()
        assignment = db.scalar(
            select(RunAssignment).where(
                RunAssignment.run_id == run_id,
                RunAssignment.worker_id == payload.worker_id,
            )
        )
        if assignment:
            assignment.last_heartbeat_at = now

        # Upsert per-(run_id, worker_id, epoch_sec) bucket (idempotent retries)
        bucket = db.scalar(
            select(MetricBucket).where(
                MetricBucket.run_id == run_id,
                MetricBucket.worker_id == payload.worker_id,
                MetricBucket.epoch_sec == payload.epoch_sec,
            )
        )
        if bucket is None:
            bucket = MetricBucket(
                run_id=run_id,
                worker_id=payload.worker_id,
                epoch_sec=payload.epoch_sec,
                total_requests=payload.total_requests,
                ok_count=payload.ok_count,
                http_error_count=payload.http_error_count,
                timeout_count=payload.timeout_count,
                connect_error_count=payload.connect_error_count,
                other_error_count=payload.other_error_count,
                bytes_received=payload.bytes_received,
                status_counts=payload.status_counts,
                latency_min_ms=payload.latency_min_ms,
                latency_max_ms=payload.latency_max_ms,
                latency_sum_ms=payload.latency_sum_ms,
                histogram_buckets=payload.histogram_buckets,
                scheduled_count=payload.scheduled_count,
            )
            db.add(bucket)
        else:
            bucket.total_requests = payload.total_requests
            bucket.ok_count = payload.ok_count
            bucket.http_error_count = payload.http_error_count
            bucket.timeout_count = payload.timeout_count
            bucket.connect_error_count = payload.connect_error_count
            bucket.other_error_count = payload.other_error_count
            bucket.bytes_received = payload.bytes_received
            bucket.status_counts = payload.status_counts
            bucket.latency_min_ms = payload.latency_min_ms
            bucket.latency_max_ms = payload.latency_max_ms
            bucket.latency_sum_ms = payload.latency_sum_ms
            bucket.histogram_buckets = payload.histogram_buckets
            bucket.scheduled_count = payload.scheduled_count

        if payload.untrusted_samples:
            existing_samples = list(run.untrusted_samples or [])
            for s in payload.untrusted_samples:
                cleaned = str(s)[:300].strip()
                if cleaned and cleaned not in existing_samples and len(existing_samples) < 10:
                    existing_samples.append(cleaned)
            run.untrusted_samples = existing_samples

        db.commit()
        return {"accepted": True}

    @app.post("/internal/runs/{run_id}/finish")
    def worker_finish(
        run_id: str,
        payload: WorkerFinishPayload,
        db: Session = Depends(get_db),
    ) -> dict:
        run = db.get(TestRun, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found.")

        now = utcnow()
        assignment = db.scalar(
            select(RunAssignment).where(
                RunAssignment.run_id == run_id,
                RunAssignment.worker_id == payload.worker_id,
            )
        )
        if assignment:
            assignment.status = payload.status
            assignment.finished_at = now
            assignment.last_heartbeat_at = now
            if payload.status == "dead":
                run.incomplete = True
                msg = f"Worker {payload.worker_id} failed during run."
                run.incomplete_reason = (
                    f"{run.incomplete_reason} {msg}".strip() if run.incomplete_reason else msg
                )

        assignments = db.scalars(
            select(RunAssignment).where(RunAssignment.run_id == run_id)
        ).all()
        if run.status in ("running", "stopping") and all(
            a.status in ("completed", "stopped", "dead") for a in assignments
        ):
            if run.status == "stopping":
                finalize_run(db, run, "stopped", now=now)
            elif run.incomplete:
                finalize_run(db, run, "incomplete", now=now)
            else:
                finalize_run(db, run, "completed", now=now)

        db.commit()
        return {"ok": True, "run_status": run.status}

    @app.post("/internal/runs/{run_id}/ack-stop")
    def worker_ack_stop(
        run_id: str,
        payload: WorkerFinishPayload,
        db: Session = Depends(get_db),
    ) -> dict:
        run = db.get(TestRun, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found.")

        now = utcnow()
        assignment = db.scalar(
            select(RunAssignment).where(
                RunAssignment.run_id == run_id,
                RunAssignment.worker_id == payload.worker_id,
            )
        )
        if assignment:
            assignment.status = "stopped"
            assignment.stop_acked_at = now
            assignment.finished_at = now
            assignment.last_heartbeat_at = now

        assignments = db.scalars(
            select(RunAssignment).where(RunAssignment.run_id == run_id)
        ).all()
        if run.status in ("running", "stopping") and all(
            a.status in ("completed", "stopped", "dead") for a in assignments
        ):
            finalize_run(db, run, "stopped", now=now)

        db.commit()
        return {"ok": True, "run_status": run.status}

    return app


app = create_app()
