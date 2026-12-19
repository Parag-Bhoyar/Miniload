"""Initial MiniLoad schema with per-second aggregate buckets.

Revision ID: 0001_initial_schema
Revises: None
Create Date: 2026-12-19 00:00:00
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "test_configs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("target_url", sa.Text(), nullable=False),
        sa.Column("method", sa.String(length=16), nullable=False, server_default="GET"),
        sa.Column("headers", sa.JSON(), nullable=False),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("mode", sa.String(length=16), nullable=False, server_default="open"),
        sa.Column("rate_rps", sa.Float(), nullable=False, server_default="100"),
        sa.Column("virtual_users", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("duration_sec", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("timeout_sec", sa.Float(), nullable=False, server_default="5"),
        sa.Column("follow_redirects", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("thresholds", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "workers",
        sa.Column("id", sa.String(length=120), primary_key=True),
        sa.Column("hostname", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="alive"),
        sa.Column("capabilities", sa.JSON(), nullable=False),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "controller_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("epoch", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "test_runs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "test_config_id",
            sa.String(length=36),
            sa.ForeignKey("test_configs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=200), nullable=True, unique=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="pending"),
        sa.Column("mode", sa.String(length=16), nullable=False, server_default="open"),
        sa.Column("requested_rate_rps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("requested_vus", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duration_sec", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("timeout_sec", sa.Float(), nullable=False, server_default="5"),
        sa.Column("pinned_ip", sa.String(length=64), nullable=True),
        sa.Column("resolved_target_url", sa.Text(), nullable=False, server_default=""),
        sa.Column("expected_workers", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("incomplete", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("incomplete_reason", sa.Text(), nullable=True),
        sa.Column("verdict", sa.String(length=24), nullable=True),
        sa.Column("verdict_reasons", sa.JSON(), nullable=False),
        sa.Column("untrusted_samples", sa.JSON(), nullable=False),
        sa.Column("parent_step_run_id", sa.String(length=36), nullable=True),
        sa.Column("controller_epoch", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stop_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_test_runs_test_config_id", "test_runs", ["test_config_id"])
    op.create_index("ix_test_runs_idempotency_key", "test_runs", ["idempotency_key"], unique=True)
    op.create_index("ix_test_runs_status", "test_runs", ["status"])
    op.create_index("ix_test_runs_parent_step_run_id", "test_runs", ["parent_step_run_id"])

    op.create_table(
        "run_assignments",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "run_id",
            sa.String(length=36),
            sa.ForeignKey("test_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "worker_id",
            sa.String(length=120),
            sa.ForeignKey("workers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("assigned_rate_rps", sa.Float(), nullable=False, server_default="0"),
        sa.Column("assigned_vus", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="assigned"),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stop_acked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("run_id", "worker_id", name="uq_assignment_run_worker"),
    )
    op.create_index("ix_run_assignments_run_id", "run_assignments", ["run_id"])
    op.create_index("ix_run_assignments_worker_id", "run_assignments", ["worker_id"])

    op.create_table(
        "metric_buckets",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "run_id",
            sa.String(length=36),
            sa.ForeignKey("test_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("worker_id", sa.String(length=120), nullable=False),
        sa.Column("epoch_sec", sa.BigInteger(), nullable=False),
        sa.Column("total_requests", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ok_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("http_error_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("timeout_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("connect_error_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("other_error_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("bytes_received", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("status_counts", sa.JSON(), nullable=False),
        sa.Column("latency_min_ms", sa.Float(), nullable=True),
        sa.Column("latency_max_ms", sa.Float(), nullable=True),
        sa.Column("latency_sum_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("histogram_buckets", sa.JSON(), nullable=False),
        sa.Column("scheduled_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("run_id", "worker_id", "epoch_sec", name="uq_bucket_run_worker_sec"),
    )
    op.create_index("ix_metric_buckets_run_id", "metric_buckets", ["run_id"])
    op.create_index("ix_metric_buckets_worker_id", "metric_buckets", ["worker_id"])
    op.create_index("ix_metric_buckets_epoch_sec", "metric_buckets", ["epoch_sec"])

    op.create_table(
        "analysis_reports",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "run_id",
            sa.String(length=36),
            sa.ForeignKey("test_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("likely_problem", sa.Text(), nullable=False),
        sa.Column("suggested_next_test", sa.Text(), nullable=False),
        sa.Column("raw_output", sa.Text(), nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("flagged_numbers", sa.JSON(), nullable=False),
        sa.Column("injection_detected", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("code_verdict", sa.String(length=24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_analysis_reports_run_id", "analysis_reports", ["run_id"])


def downgrade() -> None:
    op.drop_table("analysis_reports")
    op.drop_table("metric_buckets")
    op.drop_table("run_assignments")
    op.drop_table("test_runs")
    op.drop_table("controller_state")
    op.drop_table("workers")
    op.drop_table("test_configs")
