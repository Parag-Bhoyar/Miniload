"""Run lifecycle state machine, load splitting, worker reaper, and restart recovery.

Key invariant: A run is NEVER left stuck in `running` or `stopping`.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from miniload.config import Settings
from miniload.controller.aggregator import aggregate_run_results
from miniload.controller.thresholds import evaluate_thresholds
from miniload.models import ControllerState, RunAssignment, TestConfig, TestRun, Worker


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def split_load(
    mode: str,
    total_rate_rps: float,
    total_vus: int,
    worker_ids: list[str],
) -> list[tuple[str, float, int]]:
    """Split load evenly across workers for open or closed mode."""
    k = len(worker_ids)
    if k == 0:
        raise ValueError("No alive workers available to run the test.")

    result: list[tuple[str, float, int]] = []
    if mode == "closed":
        base, rem = divmod(total_vus, k)
        for i, wid in enumerate(worker_ids):
            vus = base + (1 if i < rem else 0)
            result.append((wid, 0.0, max(1, vus) if total_vus >= k else vus))
    else:
        per_worker = total_rate_rps / k
        for wid in worker_ids:
            result.append((wid, round(per_worker, 4), 0))
    return result


def get_alive_workers(db: Session, settings: Settings, now: datetime | None = None) -> list[Worker]:
    ts = now or utcnow()
    cutoff = ts - timedelta(seconds=settings.worker_stale_sec)
    workers = db.scalars(select(Worker).order_by(Worker.id.asc())).all()
    alive: list[Worker] = []
    for w in workers:
        hb = _as_utc(w.last_heartbeat_at)
        if hb is not None and hb >= cutoff:
            if w.status != "alive":
                w.status = "alive"
            alive.append(w)
        else:
            if w.status != "dead":
                w.status = "dead"
    return alive


def finalize_run(db: Session, run: TestRun, final_status: str, now: datetime | None = None) -> None:
    """Finalize a run and compute its deterministic code-owned verdict."""
    ts = now or utcnow()
    run.status = final_status
    if run.finished_at is None:
        run.finished_at = ts

    cfg = db.get(TestConfig, run.test_config_id)
    results = aggregate_run_results(db, run)
    verdict = evaluate_thresholds(
        thresholds=cfg.thresholds if cfg else {},
        p95_ms=results.p95_ms,
        p99_ms=results.p99_ms,
        error_rate=results.error_rate,
        achieved_rps=results.achieved_rps,
        total_requests=results.total_requests,
        incomplete=bool(run.incomplete),
        incomplete_reason=run.incomplete_reason,
    )
    run.verdict = verdict.verdict
    run.verdict_reasons = verdict.reasons


def reconcile_runs(
    db: Session,
    settings: Settings,
    now: datetime | None = None,
) -> dict[str, int]:
    """Reap dead workers and finalize expired/completed/stopping runs.

    Called periodically by the controller background loop AND synchronously on
    controller startup (restart recovery) and in tests.
    """
    ts = now or utcnow()
    stale_cutoff = ts - timedelta(seconds=settings.worker_stale_sec)
    stats = {"workers_marked_dead": 0, "runs_finalized": 0, "runs_marked_incomplete": 0}

    # 1. Refresh worker liveness
    workers = db.scalars(select(Worker)).all()
    for w in workers:
        hb = _as_utc(w.last_heartbeat_at)
        if w.status == "alive" and (hb is None or hb < stale_cutoff):
            w.status = "dead"
            stats["workers_marked_dead"] += 1

    # 2. Check all active runs (never leave stuck in running/stopping/pending)
    active_runs = db.scalars(
        select(TestRun).where(TestRun.status.in_(("pending", "running", "stopping")))
    ).all()

    for run in active_runs:
        assignments = db.scalars(
            select(RunAssignment).where(RunAssignment.run_id == run.id)
        ).all()

        # Mark stale active assignments dead and flag run incomplete
        newly_dead: list[str] = []
        for a in assignments:
            if a.status in ("assigned", "running"):
                hb = _as_utc(a.last_heartbeat_at) or _as_utc(run.started_at) or _as_utc(run.created_at)
                if hb is not None and hb < stale_cutoff:
                    a.status = "dead"
                    a.finished_at = ts
                    newly_dead.append(a.worker_id)

        if newly_dead:
            dead_msg = f"Worker(s) died during run: {', '.join(sorted(newly_dead))}."
            if not run.incomplete:
                run.incomplete = True
                run.incomplete_reason = dead_msg
                stats["runs_marked_incomplete"] += 1
            elif dead_msg not in (run.incomplete_reason or ""):
                run.incomplete_reason = f"{run.incomplete_reason} {dead_msg}".strip()

        if run.status == "stopping":
            stop_req = _as_utc(run.stop_requested_at) or ts
            stop_deadline = stop_req + timedelta(seconds=settings.stop_timeout_sec)
            all_done = all(a.status in ("stopped", "completed", "dead") for a in assignments)
            if all_done or ts >= stop_deadline:
                if not all_done:
                    for a in assignments:
                        if a.status in ("assigned", "running"):
                            a.status = "stopped"
                            a.finished_at = ts
                finalize_run(db, run, "stopped", now=ts)
                stats["runs_finalized"] += 1
            continue

        # Handle pending / running
        if not assignments:
            run.incomplete = True
            run.incomplete_reason = "No worker assignments existed for run."
            finalize_run(db, run, "failed", now=ts)
            stats["runs_finalized"] += 1
            continue

        all_terminal = all(a.status in ("completed", "stopped", "dead") for a in assignments)
        deadline = _as_utc(run.deadline_at)
        past_deadline = deadline is not None and ts >= (deadline + timedelta(seconds=settings.run_grace_sec))

        if all_terminal or past_deadline:
            if past_deadline and not all_terminal:
                missing: list[str] = []
                for a in assignments:
                    if a.status in ("assigned", "running"):
                        a.status = "dead"
                        a.finished_at = ts
                        missing.append(a.worker_id)
                if missing:
                    run.incomplete = True
                    msg = f"Run exceeded deadline; worker(s) did not finish: {', '.join(sorted(missing))}."
                    run.incomplete_reason = (
                        f"{run.incomplete_reason} {msg}".strip() if run.incomplete_reason else msg
                    )
                    stats["runs_marked_incomplete"] += 1

            final_status = "incomplete" if run.incomplete else "completed"
            finalize_run(db, run, final_status, now=ts)
            stats["runs_finalized"] += 1

    db.commit()
    return stats


def on_controller_startup(db: Session, settings: Settings) -> int:
    """Increment controller epoch and recover any in-flight runs from PostgreSQL."""
    state = db.get(ControllerState, 1)
    if state is None:
        state = ControllerState(id=1, epoch=1, started_at=utcnow())
        db.add(state)
    else:
        state.epoch += 1
        state.started_at = utcnow()
    db.commit()

    # Immediately reconcile runs that may have finished or lost workers while down
    reconcile_runs(db, settings)
    return state.epoch
