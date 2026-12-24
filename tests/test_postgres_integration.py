"""
tests/test_postgres_integration.py

Dedicated integration tests that execute against a REAL PostgreSQL instance.
Configured via TEST_DATABASE_URL (or DATABASE_URL when pointing to PostgreSQL).

NEVER substitutes SQLite: if no reachable PostgreSQL database is configured,
these tests are skipped cleanly with an explicit reason.
"""
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import auth
import database
from analytics import AnalyticsEngine
from benchmark import persistence as bp
from benchmark.models import (
    BenchmarkJob,
    BenchmarkRun,
    BenchmarkSummary,
    LeaderboardView,
    ModelPerformance,
    SessionRecord,
    User,
)
from benchmark.runner import TaskResult


def _postgres_url() -> str:
    candidate = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL") or ""
    lower = candidate.lower()
    if lower.startswith(("postgres://", "postgresql://", "postgresql+psycopg2://", "postgresql+psycopg://")):
        return database.resolve_database_url(database_url=candidate, env_name="test")
    return ""


PG_URL = _postgres_url()

pytestmark = pytest.mark.skipif(
    not PG_URL,
    reason="No PostgreSQL TEST_DATABASE_URL/DATABASE_URL configured; SQLite is never substituted.",
)


@pytest.fixture(scope="module")
def pg_engine():
    eng = database.create_db_engine(database_url=PG_URL, env_name="test")
    if not database.check_db_health(eng):
        eng.dispose()
        pytest.skip("Configured PostgreSQL database is not reachable.")
    try:
        yield eng
    finally:
        eng.dispose()


@pytest.fixture(scope="module")
def pg_session_factory(pg_engine):
    # Apply Alembic migrations (idempotent) to ensure schema matches production
    from alembic import command
    from alembic.config import Config

    cfg = Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", PG_URL)
    command.upgrade(cfg, "head")

    return sessionmaker(bind=pg_engine, autocommit=False, autoflush=False, expire_on_commit=False)


def test_postgres_schema_and_all_seven_models(pg_engine, pg_session_factory):
    tables = set(inspect(pg_engine).get_table_names())
    expected = {
        "alembic_version",
        "users",
        "benchmark_summaries",
        "benchmark_runs",
        "model_performance",
        "leaderboard_view",
        "benchmark_jobs",
        "session_records",
        "revoked_tokens",
        "login_attempts",
    }
    assert expected.issubset(tables)
    assert database.get_current_schema_revision(pg_engine) == "0002_db_auth_session_state"


def test_postgres_auth_user_uniqueness_and_rollback(pg_session_factory):
    suffix = uuid.uuid4().hex[:8]
    uname = f"pg_user_{suffix}"
    email = f"{uname}@test.local"

    with pg_session_factory() as db:
        u = User(
            username=uname,
            email=email,
            hashed_password=auth.get_password_hash("PgPass123!"),
            is_admin=False,
            is_active=True,
        )
        db.add(u)
        db.commit()
        assert auth.verify_password("PgPass123!", u.hashed_password)

    with pg_session_factory() as db:
        dup = User(username=uname, email=f"other_{email}", hashed_password="x")
        db.add(dup)
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # Clean up test record
    with pg_session_factory() as db:
        db.query(User).filter_by(username=uname).delete()
        db.commit()


def test_postgres_full_benchmark_job_session_and_leaderboard_flow(pg_session_factory, monkeypatch):
    suffix = uuid.uuid4().hex[:8]
    uname = f"pg_owner_{suffix}"
    run_id = f"pg-run-{suffix}"
    job_id = f"pg-job-{suffix}"
    sess_id = f"pg-sess-{suffix}"

    with pg_session_factory() as db:
        owner = User(username=uname, email=f"{uname}@test.local", hashed_password="h", is_admin=True, is_active=True)
        db.add(owner)
        db.commit()
        db.refresh(owner)
        owner_id = owner.id

    try:
        # 1. Benchmark summary + nested TaskResult + upsert idempotency
        bp.create_benchmark_run_record(
            run_id,
            [{"id": "pg-m1", "name": f"PGModel-{suffix}", "api_key": "sk-secret"}],
            [{"id": "fix_syntax_simple", "difficulty": "easy"}],
            {"seed": 42},
            owner_user_id=owner_id,
            session_factory=pg_session_factory,
        )
        bp.save_task_result(
            run_id,
            {"id": "pg-m1", "name": f"PGModel-{suffix}"},
            {"id": "fix_syntax_simple", "difficulty": "easy"},
            TaskResult("fix_syntax_simple", "easy", 1.0, 1, True, "", 1.1, 0.9, input_tokens=40, output_tokens=15, total_tokens=55, cost_usd=0.004),
            session_factory=pg_session_factory,
        )
        bp.save_model_performances_for_run(run_id, total_tasks_per_model=1, session_factory=pg_session_factory)
        summary = bp.finalize_benchmark_summary(run_id, status="completed", session_factory=pg_session_factory)
        assert summary.status == "completed"
        assert summary.completed_tasks == 1

        # 2. LeaderboardView projection populated from completed runs
        with pg_session_factory() as db:
            lb_row = db.query(LeaderboardView).filter_by(model_name=f"PGModel-{suffix}").first()
            assert lb_row is not None
            assert lb_row.average_score == pytest.approx(1.0)

        # 3. Job persistence
        bp.create_job_record(job_id, owner_user_id=owner_id, status="pending", session_factory=pg_session_factory)
        bp.update_job_progress(job_id, status="running", run_id=run_id, total_tasks=1, completed_tasks=1, session_factory=pg_session_factory)
        bp.update_job_progress(job_id, status="completed", completed_tasks=1, session_factory=pg_session_factory)
        rec = bp.get_job_record(job_id, session_factory=pg_session_factory)
        assert rec is not None and rec.status == "completed" and rec.run_id == run_id

        # 4. Session metadata persistence
        bp.record_session_created(sess_id, owner_id, seed=42, session_factory=pg_session_factory)
        bp.record_session_activity(sess_id, session_factory=pg_session_factory)
        bp.record_session_closed(sess_id, status="closed", reason="deleted", session_factory=pg_session_factory)
        with pg_session_factory() as db:
            sr = db.query(SessionRecord).filter_by(session_id=sess_id).first()
            assert sr is not None and sr.status == "closed" and sr.termination_reason == "deleted"

        # 5. Analytics query against PostgreSQL
        monkeypatch.setattr(database, "SessionLocal", pg_session_factory)
        data = AnalyticsEngine().get_model_comparison_data(completed_only=True)
        assert f"PGModel-{suffix}" in data
        assert data[f"PGModel-{suffix}"][0]["total_tokens"] == 55
    finally:
        with pg_session_factory() as db:
            db.query(BenchmarkJob).filter_by(job_id=job_id).delete()
            db.query(SessionRecord).filter_by(session_id=sess_id).delete()
            db.query(BenchmarkSummary).filter_by(run_id=run_id).delete()
            db.query(LeaderboardView).filter_by(model_name=f"PGModel-{suffix}").delete()
            db.query(User).filter_by(id=owner_id).delete()
            db.commit()
