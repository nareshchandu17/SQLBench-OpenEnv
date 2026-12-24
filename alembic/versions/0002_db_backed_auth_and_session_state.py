"""Add database-backed revoked_tokens, login_attempts, and session state columns.

Replaces in-memory TokenRevocationStore and LoginRateLimiter dicts with durable
database tables, and adds serializable episode state columns to session_records.

Revision ID: 0002_db_auth_session_state
Revises: 0001_initial_schema
Create Date: 2026-12-24 11:32:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_db_auth_session_state"
down_revision: Union[str, None] = "0001_initial_schema"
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


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = _table_names(inspector)

    # 1. revoked_tokens (replaces in-memory TokenRevocationStore)
    if "revoked_tokens" not in tables:
        op.create_table(
            "revoked_tokens",
            sa.Column("jti", sa.String(length=64), primary_key=True, nullable=False),
            sa.Column("expires_at", sa.Float(), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_revoked_tokens_jti", "revoked_tokens", ["jti"])
        op.create_index("ix_revoked_tokens_expires_at", "revoked_tokens", ["expires_at"])

    # 2. login_attempts (replaces in-memory LoginRateLimiter)
    if "login_attempts" not in tables:
        op.create_table(
            "login_attempts",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("rate_key", sa.String(length=255), nullable=False),
            sa.Column("attempted_at", sa.Float(), nullable=False),
        )
        op.create_index("ix_login_attempts_id", "login_attempts", ["id"])
        op.create_index("ix_login_attempts_rate_key", "login_attempts", ["rate_key"])
        op.create_index("ix_login_attempts_attempted_at", "login_attempts", ["attempted_at"])
        op.create_index("idx_login_attempts_key_time", "login_attempts", ["rate_key", "attempted_at"])

    # 3. serializable episode snapshot columns on session_records
    if "session_records" in tables:
        for col in (
            sa.Column("current_task_id", sa.String(length=128), nullable=True),
            sa.Column("step_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("done", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("cumulative_reward", sa.Float(), nullable=False, server_default="0"),
            sa.Column("last_episode_score", sa.Float(), nullable=False, server_default="0"),
        ):
            _add_column_if_missing(inspector, "session_records", col)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = _table_names(inspector)
    for table_name in ("login_attempts", "revoked_tokens"):
        if table_name in tables:
            op.drop_table(table_name)
    if "session_records" in tables:
        cols = _column_names(inspector, "session_records")
        with op.batch_alter_table("session_records") as batch_op:
            for col_name in ("last_episode_score", "cumulative_reward", "done", "step_count", "current_task_id"):
                if col_name in cols:
                    batch_op.drop_column(col_name)
