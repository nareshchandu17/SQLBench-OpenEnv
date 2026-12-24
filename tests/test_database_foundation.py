"""
tests/test_database_foundation.py

Tests for SQLAlchemy 2.x database configuration (SQLite dev/test & PostgreSQL),
ORM models, foreign-key relationships, unique constraints, transaction rollback,
session cleanup, health check, and Alembic migrations (fresh + legacy SQLite).
"""
import importlib.util
import os
import sqlite3
import sys

os.environ.setdefault("ENV", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-" + "a" * 48)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import database
from benchmark.models import (
    BenchmarkJob,
    BenchmarkRun,
    BenchmarkSummary,
    LeaderboardView,
    ModelPerformance,
    SessionRecord,
    User,
)

try:
    from alembic import command as _alembic_command  # noqa: F401
    HAS_ALEMBIC = True
except ImportError:
    HAS_ALEMBIC = False


# ── Configuration Tests ───────────────────────────────────────────────────────

def test_production_rejects_missing_or_sqlite_database_url():
    with pytest.raises(RuntimeError, match="DATABASE_URL is required"):
        database.resolve_database_url(database_url="", env_name="production")
    with pytest.raises(RuntimeError, match="SQLite DATABASE_URL is not allowed"):
        database.resolve_database_url(
            database_url="sqlite:///./benchmark.db",
            env_name="production",
        )


def test_postgres_url_normalization_and_redaction():
    url = database.resolve_database_url(
        database_url="postgres://appuser:s3cret@db.example.com:5432/sqlbench",
        env_name="production",
    )
    assert url.startswith("postgresql+psycopg2://")
    redacted = database.redact_database_url(url)
    assert "s3cret" not in redacted
    assert "***" in redacted
    assert "db.example.com:5432/sqlbench" in redacted

    explicit = database.resolve_database_url(
        database_url="postgresql+psycopg://appuser:s3cret@db.example.com:5432/sqlbench",
        env_name="production",
    )
    assert explicit.startswith("postgresql+psycopg://")


def test_postgresql_engine_pool_configuration(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "8")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "12")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "15")
    monkeypatch.setenv("DB_POOL_RECYCLE", "900")
    eng = database.create_db_engine(
        database_url="postgresql://user:pass@localhost:5432/testdb",
        env_name="production",
    )
    try:
        assert eng.pool._pre_ping is True
        assert eng.pool.size() == 8
        assert eng.pool._max_overflow == 12
        assert eng.pool._timeout == 15
        assert eng.pool._recycle == 900
    finally:
        eng.dispose()


def test_sqlite_file_vs_memory_pool_and_foreign_keys(tmp_path):
    mem_eng = database.create_db_engine("sqlite:///:memory:", env_name="test")
    file_eng = database.create_db_engine(f"sqlite:///{tmp_path / 'dev.db'}", env_name="development")
    try:
        assert isinstance(mem_eng.pool, StaticPool)
        assert not isinstance(file_eng.pool, StaticPool)

        for eng in (mem_eng, file_eng):
            with eng.connect() as conn:
                fk = conn.execute(text("PRAGMA foreign_keys")).scalar()
                assert fk == 1
            assert database.check_db_health(eng) is True
    finally:
        mem_eng.dispose()
        file_eng.dispose()


# ── ORM Models, Relationships & Constraints ───────────────────────────────────

@pytest.fixture()
def db_session():
    eng = database.create_db_engine("sqlite:///:memory:", env_name="test")
    database.Base.metadata.create_all(bind=eng)
    TestingSession = sessionmaker(bind=eng, autocommit=False, autoflush=False, expire_on_commit=False)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()
        eng.dispose()


def test_full_model_graph_and_relationships(db_session):
    user = User(
        username="db_alice",
        email="db_alice@test.local",
        hashed_password="hashed-value",
        is_admin=False,
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()

    summary = BenchmarkSummary(
        run_id="run-001",
        owner_user_id=user.id,
        status="completed",
        total_tasks=2,
        completed_tasks=2,
        average_score=0.75,
        total_duration=4.2,
    )
    db_session.add(summary)
    db_session.commit()

    run = BenchmarkRun(
        run_id="run-001",
        model_name="TestModel",
        model_id="test-model",
        task_id="fix_syntax_simple",
        task_difficulty="easy",
        trial_index=0,
        episode_score=1.0,
        total_reward=1.08,
        steps_taken=1,
        solved=True,
        duration_seconds=1.5,
        input_tokens=100,
        output_tokens=50,
        total_tokens=150,
        cost_usd=0.001,
    )
    perf = ModelPerformance(
        run_id="run-001",
        model_name="TestModel",
        model_id="test-model",
        average_score=0.75,
        tasks_solved=1,
        total_tasks=2,
        completed_tasks=2,
        solve_rate=0.5,
        avg_duration=2.1,
        total_duration=4.2,
        input_tokens=200,
        output_tokens=100,
        total_tokens=300,
        estimated_cost_usd=0.002,
    )
    job = BenchmarkJob(
        job_id="job-001",
        owner_user_id=user.id,
        run_id="run-001",
        status="completed",
        total_tasks=2,
        completed_tasks=2,
    )
    sess_rec = SessionRecord(
        session_id="sess-001",
        owner_user_id=user.id,
        seed=42,
        status="active",
    )
    lb = LeaderboardView(
        model_name="TestModel",
        model_id="test-model",
        average_score=0.75,
        tasks_solved=1,
        total_tasks=2,
    )
    db_session.add_all([run, perf, job, sess_rec, lb])
    db_session.commit()

    assert summary.owner.id == user.id
    assert len(summary.runs) == 1
    assert len(summary.model_performances) == 1
    assert len(user.benchmark_jobs) == 1
    assert len(user.session_records) == 1


def test_unique_and_foreign_key_constraints(db_session):
    # Foreign key enforced on benchmark_runs.run_id
    orphan = BenchmarkRun(
        run_id="nonexistent-run",
        model_name="M",
        model_id="m",
        task_id="t",
        task_difficulty="easy",
    )
    db_session.add(orphan)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    summary = BenchmarkSummary(run_id="run-uniq", status="running")
    db_session.add(summary)
    db_session.commit()

    # Duplicate run_id rejected
    db_session.add(BenchmarkSummary(run_id="run-uniq", status="running"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()

    # Duplicate (run_id, model_name) in model_performance rejected
    db_session.add(ModelPerformance(run_id="run-uniq", model_name="M1", model_id="m1"))
    db_session.commit()
    db_session.add(ModelPerformance(run_id="run-uniq", model_name="M1", model_id="m1"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_session_scope_rolls_back_on_error(tmp_path, monkeypatch):
    eng = database.create_db_engine(f"sqlite:///{tmp_path / 'rollback.db'}", env_name="test")
    database.Base.metadata.create_all(bind=eng)
    Local = sessionmaker(bind=eng, autocommit=False, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", Local)
    try:
        with pytest.raises(ValueError, match="abort"):
            with database.session_scope() as s:
                s.add(User(username="tmpuser", email="tmp@test.local", hashed_password="x"))
                s.flush()
                raise ValueError("abort")

        with Local() as check:
            assert check.query(User).filter(User.username == "tmpuser").first() is None
    finally:
        eng.dispose()


# ── Alembic Migration Tests ───────────────────────────────────────────────────

@pytest.mark.skipif(not HAS_ALEMBIC, reason="alembic is not installed in this environment")
def test_alembic_upgrade_fresh_sqlite_db(tmp_path):
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "fresh.db"
    cfg = Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    command.upgrade(cfg, "head")

    eng = database.create_db_engine(f"sqlite:///{db_file}", env_name="test")
    try:
        tables = set(inspect(eng).get_table_names())
        assert {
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
        }.issubset(tables)
    finally:
        eng.dispose()


@pytest.mark.skipif(not HAS_ALEMBIC, reason="alembic is not installed in this environment")
def test_alembic_upgrade_preserves_legacy_sqlite_data(tmp_path):
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "legacy.db"
    raw = sqlite3.connect(str(db_file))
    raw.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY,
            email VARCHAR NOT NULL UNIQUE,
            username VARCHAR NOT NULL UNIQUE,
            hashed_password VARCHAR NOT NULL,
            is_admin BOOLEAN,
            is_active BOOLEAN,
            created_at DATETIME,
            last_login DATETIME,
            api_calls_today INTEGER,
            last_api_call_date DATETIME
        );
        INSERT INTO users (id, email, username, hashed_password, is_admin, is_active, api_calls_today)
        VALUES (1, 'legacy@test.local', 'legacy_admin', 'hash123', 1, 1, 0);

        CREATE TABLE benchmark_summaries (
            id INTEGER PRIMARY KEY,
            run_id VARCHAR UNIQUE,
            started_at DATETIME,
            completed_at DATETIME,
            status VARCHAR,
            models_config TEXT,
            tasks_config TEXT,
            settings TEXT,
            total_tasks INTEGER,
            completed_tasks INTEGER,
            average_score FLOAT,
            total_duration FLOAT,
            error_summary TEXT,
            created_at DATETIME
        );
        INSERT INTO benchmark_summaries (id, run_id, status, total_tasks, completed_tasks, average_score, total_duration)
        VALUES (1, 'legacy-run-1', 'completed', 6, 6, 0.5, 12.0);
        """
    )
    raw.commit()
    raw.close()

    cfg = Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    command.upgrade(cfg, "head")

    eng = database.create_db_engine(f"sqlite:///{db_file}", env_name="test")
    try:
        insp = inspect(eng)
        assert "benchmark_jobs" in insp.get_table_names()
        assert "session_records" in insp.get_table_names()
        summary_cols = {c["name"] for c in insp.get_columns("benchmark_summaries")}
        assert "owner_user_id" in summary_cols
        assert "updated_at" in summary_cols

        with eng.connect() as conn:
            u = conn.execute(text("SELECT username FROM users WHERE id = 1")).scalar()
            r = conn.execute(text("SELECT run_id FROM benchmark_summaries WHERE id = 1")).scalar()
            assert u == "legacy_admin"
            assert r == "legacy-run-1"
    finally:
        eng.dispose()
