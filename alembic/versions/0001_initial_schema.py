"""Initial schema foundation for SQLBench-OpenEnv.

Safe for both fresh databases (PostgreSQL / SQLite) and existing legacy SQLite
databases created before Alembic was adopted: never drops existing tables or
deletes existing rows. Creates missing tables and adds only missing columns.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-24 00:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_names(inspector) -> set[str]:
    return set(inspector.get_table_names())


def _column_names(inspector, table_name: str) -> set[str]:
    return {col["name"] for col in inspector.get_columns(table_name)}


def _add_column_if_missing(inspector, table_name: str, column: sa.Column) -> None:
    if column.name not in _column_names(inspector, table_name):
        with op.batch_alter_table(table_name) as batch_op:
            batch_op.add_column(column)


def _create_index_if_missing(
    inspector,
    index_name: str,
    table_name: str,
    columns: list[str],
    unique: bool = False,
) -> None:
    existing = {idx["name"] for idx in inspector.get_indexes(table_name)}
    if index_name not in existing:
        op.create_index(index_name, table_name, columns, unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = _table_names(inspector)

    # 1. users
    if "users" not in tables:
        op.create_table(
            "users",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("email", sa.String(length=254), nullable=False),
            sa.Column("username", sa.String(length=64), nullable=False),
            sa.Column("hashed_password", sa.String(length=255), nullable=False),
            sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("last_login", sa.DateTime(timezone=True), nullable=True),
            sa.Column("api_calls_today", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_api_call_date", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_users_id", "users", ["id"])
        op.create_index("ix_users_email", "users", ["email"], unique=True)
        op.create_index("ix_users_username", "users", ["username"], unique=True)
        op.create_index("ix_users_is_admin", "users", ["is_admin"])
        op.create_index("ix_users_is_active", "users", ["is_active"])
    else:
        _add_column_if_missing(
            inspector,
            "users",
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )

    # 2. benchmark_summaries
    if "benchmark_summaries" not in tables:
        op.create_table(
            "benchmark_summaries",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("run_id", sa.String(length=64), nullable=False),
            sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("models_config", sa.Text(), nullable=True),
            sa.Column("tasks_config", sa.Text(), nullable=True),
            sa.Column("settings", sa.Text(), nullable=True),
            sa.Column("total_tasks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("completed_tasks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("average_score", sa.Float(), nullable=False, server_default="0"),
            sa.Column("total_duration", sa.Float(), nullable=False, server_default="0"),
            sa.Column("error_summary", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_benchmark_summaries_id", "benchmark_summaries", ["id"])
        op.create_index("ix_benchmark_summaries_run_id", "benchmark_summaries", ["run_id"], unique=True)
        op.create_index("ix_benchmark_summaries_owner_user_id", "benchmark_summaries", ["owner_user_id"])
        op.create_index("ix_benchmark_summaries_started_at", "benchmark_summaries", ["started_at"])
        op.create_index("ix_benchmark_summaries_completed_at", "benchmark_summaries", ["completed_at"])
        op.create_index("ix_benchmark_summaries_status", "benchmark_summaries", ["status"])
        op.create_index("ix_benchmark_summaries_created_at", "benchmark_summaries", ["created_at"])
    else:
        _add_column_if_missing(inspector, "benchmark_summaries", sa.Column("owner_user_id", sa.Integer(), nullable=True))
        _add_column_if_missing(inspector, "benchmark_summaries", sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
        _create_index_if_missing(inspector, "ix_benchmark_summaries_owner_user_id", "benchmark_summaries", ["owner_user_id"])

    # 3. benchmark_runs
    if "benchmark_runs" not in tables:
        op.create_table(
            "benchmark_runs",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("run_id", sa.String(length=64), sa.ForeignKey("benchmark_summaries.run_id", ondelete="CASCADE"), nullable=False),
            sa.Column("model_name", sa.String(length=255), nullable=False),
            sa.Column("model_id", sa.String(length=255), nullable=False),
            sa.Column("task_id", sa.String(length=128), nullable=False),
            sa.Column("task_difficulty", sa.String(length=32), nullable=False),
            sa.Column("trial_index", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("episode_score", sa.Float(), nullable=False, server_default="0"),
            sa.Column("total_reward", sa.Float(), nullable=False, server_default="0"),
            sa.Column("steps_taken", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("solved", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("duration_seconds", sa.Float(), nullable=False, server_default="0"),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("error_category", sa.String(length=64), nullable=True),
            sa.Column("api_errors", sa.Text(), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="completed"),
            sa.Column("extra_data", sa.Text(), nullable=True),
        )
        op.create_index("ix_benchmark_runs_id", "benchmark_runs", ["id"])
        op.create_index("ix_benchmark_runs_run_id", "benchmark_runs", ["run_id"])
        op.create_index("ix_benchmark_runs_model_name", "benchmark_runs", ["model_name"])
        op.create_index("ix_benchmark_runs_model_id", "benchmark_runs", ["model_id"])
        op.create_index("ix_benchmark_runs_task_id", "benchmark_runs", ["task_id"])
        op.create_index("ix_benchmark_runs_task_difficulty", "benchmark_runs", ["task_difficulty"])
        op.create_index("ix_benchmark_runs_episode_score", "benchmark_runs", ["episode_score"])
        op.create_index("ix_benchmark_runs_solved", "benchmark_runs", ["solved"])
        op.create_index("ix_benchmark_runs_created_at", "benchmark_runs", ["created_at"])
        op.create_index("ix_benchmark_runs_error_category", "benchmark_runs", ["error_category"])
        op.create_index("ix_benchmark_runs_status", "benchmark_runs", ["status"])
        op.create_index("idx_benchmark_runs_run_model_task", "benchmark_runs", ["run_id", "model_id", "task_id"])
    else:
        for col in (
            sa.Column("trial_index", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        ):
            _add_column_if_missing(inspector, "benchmark_runs", col)
        _create_index_if_missing(inspector, "idx_benchmark_runs_run_model_task", "benchmark_runs", ["run_id", "model_id", "task_id"])

    # 4. model_performance
    if "model_performance" not in tables:
        op.create_table(
            "model_performance",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("run_id", sa.String(length=64), sa.ForeignKey("benchmark_summaries.run_id", ondelete="CASCADE"), nullable=False),
            sa.Column("model_name", sa.String(length=255), nullable=False),
            sa.Column("model_id", sa.String(length=255), nullable=False),
            sa.Column("average_score", sa.Float(), nullable=False, server_default="0"),
            sa.Column("tasks_solved", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tasks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("completed_tasks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("solve_rate", sa.Float(), nullable=False, server_default="0"),
            sa.Column("avg_duration", sa.Float(), nullable=False, server_default="0"),
            sa.Column("total_duration", sa.Float(), nullable=False, server_default="0"),
            sa.Column("easy_avg", sa.Float(), nullable=True),
            sa.Column("medium_avg", sa.Float(), nullable=True),
            sa.Column("hard_avg", sa.Float(), nullable=True),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("estimated_cost_usd", sa.Float(), nullable=False, server_default="0"),
            sa.Column("error_categories", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("run_id", "model_name", name="uq_model_performance_run_model"),
        )
        op.create_index("ix_model_performance_id", "model_performance", ["id"])
        op.create_index("ix_model_performance_run_id", "model_performance", ["run_id"])
        op.create_index("ix_model_performance_model_name", "model_performance", ["model_name"])
        op.create_index("ix_model_performance_model_id", "model_performance", ["model_id"])
        op.create_index("ix_model_performance_average_score", "model_performance", ["average_score"])
        op.create_index("ix_model_performance_created_at", "model_performance", ["created_at"])
        op.create_index("idx_run_model", "model_performance", ["run_id", "model_name"], unique=True)
    else:
        for col in (
            sa.Column("completed_tasks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("estimated_cost_usd", sa.Float(), nullable=False, server_default="0"),
        ):
            _add_column_if_missing(inspector, "model_performance", col)

    # 5. leaderboard_view
    if "leaderboard_view" not in tables:
        op.create_table(
            "leaderboard_view",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("model_name", sa.String(length=255), nullable=False),
            sa.Column("model_id", sa.String(length=255), nullable=False),
            sa.Column("average_score", sa.Float(), nullable=False, server_default="0"),
            sa.Column("tasks_solved", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tasks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("easy_avg", sa.Float(), nullable=True),
            sa.Column("medium_avg", sa.Float(), nullable=True),
            sa.Column("hard_avg", sa.Float(), nullable=True),
            sa.Column("avg_duration", sa.Float(), nullable=False, server_default="0"),
            sa.Column("last_updated", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_leaderboard_view_id", "leaderboard_view", ["id"])
        op.create_index("ix_leaderboard_view_model_name", "leaderboard_view", ["model_name"])
        op.create_index("ix_leaderboard_view_model_id", "leaderboard_view", ["model_id"])
        op.create_index("ix_leaderboard_view_average_score", "leaderboard_view", ["average_score"])
        op.create_index("ix_leaderboard_view_last_updated", "leaderboard_view", ["last_updated"])

    # 6. benchmark_jobs (new)
    if "benchmark_jobs" not in tables:
        op.create_table(
            "benchmark_jobs",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("job_id", sa.String(length=64), nullable=False),
            sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("run_id", sa.String(length=64), sa.ForeignKey("benchmark_summaries.run_id", ondelete="SET NULL"), nullable=True),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("total_tasks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("completed_tasks", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("current_model", sa.String(length=255), nullable=True),
            sa.Column("current_task", sa.String(length=255), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_benchmark_jobs_id", "benchmark_jobs", ["id"])
        op.create_index("ix_benchmark_jobs_job_id", "benchmark_jobs", ["job_id"], unique=True)
        op.create_index("ix_benchmark_jobs_owner_user_id", "benchmark_jobs", ["owner_user_id"])
        op.create_index("ix_benchmark_jobs_run_id", "benchmark_jobs", ["run_id"])
        op.create_index("ix_benchmark_jobs_status", "benchmark_jobs", ["status"])
        op.create_index("ix_benchmark_jobs_created_at", "benchmark_jobs", ["created_at"])

    # 7. session_records (new)
    if "session_records" not in tables:
        op.create_table(
            "session_records",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("session_id", sa.String(length=128), nullable=False),
            sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("seed", sa.Integer(), nullable=False, server_default="42"),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="active"),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("termination_reason", sa.String(length=64), nullable=True),
        )
        op.create_index("ix_session_records_id", "session_records", ["id"])
        op.create_index("ix_session_records_session_id", "session_records", ["session_id"], unique=True)
        op.create_index("ix_session_records_owner_user_id", "session_records", ["owner_user_id"])
        op.create_index("ix_session_records_status", "session_records", ["status"])
        op.create_index("ix_session_records_created_at", "session_records", ["created_at"])
        op.create_index("ix_session_records_last_activity_at", "session_records", ["last_activity_at"])
        op.create_index("ix_session_records_expires_at", "session_records", ["expires_at"])


def downgrade() -> None:
    # Conservative downgrade: only drop tables introduced by this revision.
    # Never blindly drop legacy user/benchmark data in downgrade paths.
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = _table_names(inspector)
    for table_name in ("session_records", "benchmark_jobs"):
        if table_name in tables:
            op.drop_table(table_name)
