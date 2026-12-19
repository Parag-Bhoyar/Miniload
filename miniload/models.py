"""SQLAlchemy 2.0 ORM models for MiniLoad.

Crucial constraint: We do NOT store one row per request. `metric_buckets` stores
one row per (run_id, worker_id, epoch_sec) containing counters and a sparse
mergeable histogram JSON payload.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class TestConfig(Base):
    __tablename__ = "test_configs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    target_url: Mapped[str] = mapped_column(Text, nullable=False)
    method: Mapped[str] = mapped_column(String(16), nullable=False, default="GET")
    headers: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)

    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="open")  # open | closed
    rate_rps: Mapped[float] = mapped_column(Float, nullable=False, default=100.0)
    virtual_users: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    duration_sec: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    timeout_sec: Mapped[float] = mapped_column(Float, nullable=False, default=5.0)
    follow_redirects: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    thresholds: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    runs: Mapped[list["TestRun"]] = relationship(back_populates="config")


class Worker(Base):
    __tablename__ = "workers"

    id: Mapped[str] = mapped_column(String(120), primary_key=True)
    hostname: Mapped[str] = mapped_column(String(255), nullable=False, default="unknown")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="alive")  # alive | dead
    capabilities: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class TestRun(Base):
    __tablename__ = "test_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    test_config_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_configs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    idempotency_key: Mapped[str | None] = mapped_column(
        String(200), nullable=True, unique=True, index=True
    )

    # pending | running | stopping | completed | stopped | failed | incomplete
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending", index=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    requested_rate_rps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    requested_vus: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duration_sec: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    timeout_sec: Mapped[float] = mapped_column(Float, nullable=False, default=5.0)
    pinned_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resolved_target_url: Mapped[str] = mapped_column(Text, nullable=False, default="")

    expected_workers: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    incomplete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    incomplete_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Strictly code-computed verdict: PASS | FAIL | INCOMPLETE | None
    verdict: Mapped[str | None] = mapped_column(String(24), nullable=True)
    verdict_reasons: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # Quarantined untrusted response text snippets from the target (for M4 demo)
    untrusted_samples: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    parent_step_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    controller_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stop_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    config: Mapped[TestConfig] = relationship(back_populates="runs")
    assignments: Mapped[list["RunAssignment"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    metric_buckets: Mapped[list["MetricBucket"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class RunAssignment(Base):
    __tablename__ = "run_assignments"
    __table_args__ = (UniqueConstraint("run_id", "worker_id", name="uq_assignment_run_worker"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    worker_id: Mapped[str] = mapped_column(
        String(120), ForeignKey("workers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    assigned_rate_rps: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    assigned_vus: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # assigned | running | completed | stopped | dead
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="assigned")
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stop_acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    run: Mapped[TestRun] = relationship(back_populates="assignments")


class MetricBucket(Base):
    """Per-second, per-worker aggregate bucket (never one row per request)."""

    __tablename__ = "metric_buckets"
    __table_args__ = (
        UniqueConstraint("run_id", "worker_id", "epoch_sec", name="uq_bucket_run_worker_sec"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    worker_id: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    epoch_sec: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)

    total_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ok_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    http_error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    timeout_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    connect_error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    other_error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    bytes_received: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    status_counts: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    latency_min_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    latency_max_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    latency_sum_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    histogram_buckets: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    # Number of scheduled requests in open mode that exceeded their slot / were omitted
    scheduled_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    run: Mapped[TestRun] = relationship(back_populates="metric_buckets")


class ControllerState(Base):
    """Singleton row tracking controller restart epochs."""

    __tablename__ = "controller_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class AnalysisReport(Base):
    __tablename__ = "analysis_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("test_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="local")
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    likely_problem: Mapped[str] = mapped_column(Text, nullable=False, default="")
    suggested_next_test: Mapped[str] = mapped_column(Text, nullable=False, default="")
    raw_output: Mapped[str] = mapped_column(Text, nullable=False, default="")

    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    flagged_numbers: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    injection_detected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    code_verdict: Mapped[str] = mapped_column(String(24), nullable=False, default="UNKNOWN")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
