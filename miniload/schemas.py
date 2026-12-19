"""Pydantic v2 schemas for API requests and responses."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


LoadMode = Literal["open", "closed"]
RunStatus = Literal[
    "pending", "running", "stopping", "completed", "stopped", "failed", "incomplete"
]


class ThresholdSpec(BaseModel):
    p95_ms: float | None = Field(default=None, gt=0)
    p99_ms: float | None = Field(default=None, gt=0)
    error_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    min_rps: float | None = Field(default=None, ge=0.0)


class TestConfigCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    target_url: str = Field(min_length=1)
    method: str = Field(default="GET", pattern="^(GET|POST|PUT|DELETE|HEAD|PATCH)$")
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    mode: LoadMode = "open"
    rate_rps: float = Field(default=100.0, gt=0, le=100_000)
    virtual_users: int = Field(default=10, ge=1, le=50_000)
    duration_sec: int = Field(default=10, ge=1, le=3600)
    timeout_sec: float = Field(default=5.0, gt=0.05, le=120.0)
    follow_redirects: bool = False
    thresholds: ThresholdSpec = Field(default_factory=ThresholdSpec)


class TestConfigResponse(BaseModel):
    id: str
    name: str
    target_url: str
    method: str
    headers: dict[str, str]
    body: str | None
    mode: LoadMode
    rate_rps: float
    virtual_users: int
    duration_sec: int
    timeout_sec: float
    follow_redirects: bool
    thresholds: dict
    created_at: datetime


class StartRunRequest(BaseModel):
    idempotency_key: str | None = Field(default=None, max_length=200)
    rate_rps_override: float | None = Field(default=None, gt=0, le=100_000)
    virtual_users_override: int | None = Field(default=None, ge=1, le=50_000)
    duration_sec_override: int | None = Field(default=None, ge=1, le=3600)


class WorkerAssignmentView(BaseModel):
    worker_id: str
    assigned_rate_rps: float
    assigned_vus: int
    status: str
    last_heartbeat_at: datetime | None
    stop_acked_at: datetime | None
    finished_at: datetime | None


class RunResponse(BaseModel):
    id: str
    test_config_id: str
    idempotency_key: str | None
    status: str
    mode: str
    requested_rate_rps: float
    requested_vus: int
    duration_sec: int
    expected_workers: int
    incomplete: bool
    incomplete_reason: str | None
    verdict: str | None
    verdict_reasons: list[str]
    created_at: datetime
    started_at: datetime | None
    stop_requested_at: datetime | None
    finished_at: datetime | None
    deadline_at: datetime | None
    idempotent_replay: bool = False
    assignments: list[WorkerAssignmentView] = Field(default_factory=list)


class PerSecondPoint(BaseModel):
    epoch_sec: int
    requests: int
    ok_count: int
    errors: int
    error_rate: float
    bytes_received: int
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    workers_reporting: int


class RunResultsResponse(BaseModel):
    run_id: str
    status: str
    mode: str
    incomplete: bool
    incomplete_reason: str | None
    verdict: str | None
    verdict_reasons: list[str]
    duration_sec: int
    elapsed_sec: int
    requested_rate_rps: float
    achieved_rps: float
    total_requests: int
    ok_count: int
    http_error_count: int
    timeout_count: int
    connect_error_count: int
    other_error_count: int
    error_count: int
    error_rate: float
    bytes_received: int
    status_counts: dict[str, int]
    latency_min_ms: float | None
    latency_max_ms: float | None
    latency_mean_ms: float | None
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    expected_workers: int
    reporting_workers: int
    dead_workers: list[str]
    untrusted_samples: list[str]
    timeseries: list[PerSecondPoint]


class WorkerRegisterRequest(BaseModel):
    worker_id: str = Field(min_length=1, max_length=120)
    hostname: str = Field(default="unknown", max_length=255)
    capabilities: dict = Field(default_factory=dict)


class WorkerHeartbeatRequest(BaseModel):
    active_run_id: str | None = None


class WorkerCommand(BaseModel):
    command: Literal["IDLE", "START", "STOP"]
    run_id: str | None = None
    target_url: str | None = None
    pinned_ip: str | None = None
    method: str = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    mode: LoadMode = "open"
    assigned_rate_rps: float = 0.0
    assigned_vus: int = 0
    duration_sec: int = 10
    timeout_sec: float = 5.0
    follow_redirects: bool = False
    deadline_epoch_sec: float | None = None


class WorkerMetricBucketPayload(BaseModel):
    worker_id: str
    epoch_sec: int
    total_requests: int = Field(ge=0)
    ok_count: int = Field(ge=0)
    http_error_count: int = Field(ge=0)
    timeout_count: int = Field(ge=0)
    connect_error_count: int = Field(ge=0)
    other_error_count: int = Field(ge=0)
    bytes_received: int = Field(ge=0)
    status_counts: dict[str, int] = Field(default_factory=dict)
    latency_min_ms: float | None = None
    latency_max_ms: float | None = None
    latency_sum_ms: float = 0.0
    histogram_buckets: dict[str, int] = Field(default_factory=dict)
    scheduled_count: int = 0
    untrusted_samples: list[str] = Field(default_factory=list)


class WorkerFinishPayload(BaseModel):
    worker_id: str
    status: Literal["completed", "stopped", "dead"] = "completed"


class WorkerView(BaseModel):
    id: str
    hostname: str
    status: str
    last_heartbeat_at: datetime
    registered_at: datetime


class FindLimitRequest(BaseModel):
    test_config_id: str
    start_rps: float = Field(gt=0)
    step_rps: float = Field(gt=0)
    max_rps: float = Field(gt=0)
    step_duration_sec: int = Field(default=5, ge=1, le=300)


class StepResult(BaseModel):
    rate_rps: float
    run_id: str
    status: str
    verdict: str
    achieved_rps: float
    error_rate: float
    p95_ms: float | None
    p99_ms: float | None
    reasons: list[str]


class FindLimitResponse(BaseModel):
    test_config_id: str
    highest_passing_rps: float | None
    steps: list[StepResult]


class AnalysisReportResponse(BaseModel):
    id: str
    run_id: str
    provider: str
    summary: str
    likely_problem: str
    suggested_next_test: str
    verified: bool
    flagged_numbers: list[str]
    injection_detected: bool
    code_verdict: str
    created_at: datetime
