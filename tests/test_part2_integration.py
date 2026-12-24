"""
tests/test_part2_integration.py

End-to-end integration tests for Part 2:
- Benchmark persistence (TaskResult dataclasses, idempotency, model aggregations,
  difficulty averages, summary update-not-duplicate, failure preservation,
  config secret sanitization)
- Job persistence & restart recovery (`recover_interrupted_jobs`)
- Session metadata persistence & restart recovery (`recover_interrupted_sessions`)
- Analytics engine (completed-only filtering, pagination, empty DB, no duplicates)
"""
import os
import sys

os.environ.setdefault("ENV", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-" + "a" * 48)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from sqlalchemy.orm import sessionmaker

import database
from analytics import AnalyticsEngine
from benchmark import persistence as bp
from benchmark.models import (
    BenchmarkJob,
    BenchmarkRun,
    BenchmarkSummary,
    ModelPerformance,
    SessionRecord,
    User,
)
from benchmark.runner import TaskResult


@pytest.fixture()
def isolated_db():
    eng = database.create_db_engine("sqlite:///:memory:", env_name="test")
    database.Base.metadata.create_all(bind=eng)
    Factory = sessionmaker(bind=eng, autocommit=False, autoflush=False, expire_on_commit=False)
    try:
        yield Factory
    finally:
        eng.dispose()


def _create_user(Factory, username="owner1", email="owner1@test.local"):
    with Factory() as db:
        u = User(username=username, email=email, hashed_password="h", is_admin=True, is_active=True)
        db.add(u)
        db.commit()
        db.refresh(u)
        return u.id


# ── Benchmark Result Persistence ──────────────────────────────────────────────

def test_full_benchmark_persistence_lifecycle_and_idempotency(isolated_db):
    owner_id = _create_user(isolated_db)
    models = [{"id": "m-alpha", "name": "Alpha", "api_key": "sk-or-v1-should-be-stripped"}]
    tasks = [
        {"id": "t_easy", "difficulty": "easy"},
        {"id": "t_med", "difficulty": "medium"},
        {"id": "t_hard", "difficulty": "hard"},
    ]
    settings = {"seed": 42, "api_token": "secret-token"}

    summary = bp.create_benchmark_run_record(
        "run-100", models, tasks, settings, owner_user_id=owner_id, session_factory=isolated_db
    )
    assert summary.status == "running"
    assert summary.total_tasks == 3
    assert "should-be-stripped" not in (summary.models_config or "")
    assert "secret-token" not in (summary.settings or "")

    # Calling create again with same run_id must NOT duplicate
    summary_again = bp.create_benchmark_run_record(
        "run-100", models, tasks, settings, owner_user_id=owner_id, session_factory=isolated_db
    )
    assert summary_again.id == summary.id

    # Save nested TaskResult dataclasses
    tr_easy = TaskResult("t_easy", "easy", 1.0, 1, True, "", 1.1, 1.0, input_tokens=10, output_tokens=5, total_tokens=15, cost_usd=0.01)
    tr_med = TaskResult("t_med", "medium", 0.5, 4, False, "wrong_join", 0.4, 2.0, input_tokens=20, output_tokens=10, total_tokens=30, cost_usd=0.02)
    tr_hard = TaskResult("t_hard", "hard", 0.0, 5, False, "syntax_error", -0.2, 3.0, input_tokens=30, output_tokens=15, total_tokens=45, cost_usd=0.03)

    bp.save_task_result("run-100", models[0], tasks[0], tr_easy, session_factory=isolated_db)
    bp.save_task_result("run-100", models[0], tasks[1], tr_med, session_factory=isolated_db)
    bp.save_task_result("run-100", models[0], tasks[2], tr_hard, session_factory=isolated_db)

    # Re-saving same task result (retry) must update in place, NOT duplicate
    tr_easy_retry = TaskResult("t_easy", "easy", 1.0, 1, True, "", 1.1, 0.8, input_tokens=12, output_tokens=6, total_tokens=18, cost_usd=0.012)
    bp.save_task_result("run-100", models[0], tasks[0], tr_easy_retry, session_factory=isolated_db)

    with isolated_db() as db:
        assert db.query(BenchmarkRun).filter_by(run_id="run-100").count() == 3

    # Model performance aggregation
    perfs = bp.save_model_performances_for_run("run-100", total_tasks_per_model=3, session_factory=isolated_db)
    assert len(perfs) == 1
    p = perfs[0]
    assert p.average_score == pytest.approx(0.5, abs=1e-4)
    assert p.tasks_solved == 1
    assert p.completed_tasks == 3
    assert p.solve_rate == pytest.approx(1 / 3, abs=1e-3)
    assert p.easy_avg == pytest.approx(1.0)
    assert p.medium_avg == pytest.approx(0.5)
    assert p.hard_avg == pytest.approx(0.0)
    assert p.total_tokens == 18 + 30 + 45
    assert p.estimated_cost_usd == pytest.approx(0.062, abs=1e-5)

    # Re-running aggregation must upsert, not duplicate
    bp.save_model_performances_for_run("run-100", total_tasks_per_model=3, session_factory=isolated_db)
    with isolated_db() as db:
        assert db.query(ModelPerformance).filter_by(run_id="run-100").count() == 1

    # Finalize updates existing summary
    final = bp.finalize_benchmark_summary("run-100", status="completed", session_factory=isolated_db)
    assert final.status == "completed"
    assert final.completed_at is not None
    assert final.completed_tasks == 3
    assert final.average_score == pytest.approx(0.5, abs=1e-4)

    with isolated_db() as db:
        assert db.query(BenchmarkSummary).filter_by(run_id="run-100").count() == 1


def test_failed_benchmark_preserves_completed_task_results(isolated_db):
    models = [{"id": "m1", "name": "M1"}]
    tasks = [{"id": "t1", "difficulty": "easy"}, {"id": "t2", "difficulty": "medium"}]
    bp.create_benchmark_run_record("run-fail", models, tasks, {}, session_factory=isolated_db)
    bp.save_task_result(
        "run-fail", models[0], tasks[0],
        TaskResult("t1", "easy", 1.0, 1, True, "", 1.0, 1.0),
        session_factory=isolated_db,
    )
    final = bp.finalize_benchmark_summary(
        "run-fail", status="failed", error_summary={"error": "timeout"}, session_factory=isolated_db
    )
    assert final.status == "failed"
    assert final.completed_at is None
    assert final.completed_tasks == 1


# ── Job Persistence & Restart Recovery ────────────────────────────────────────

def test_recover_interrupted_jobs_preserves_task_results(isolated_db):
    owner_id = _create_user(isolated_db)
    bp.create_benchmark_run_record(
        "run-int", [{"id": "m1", "name": "M1"}], [{"id": "t1", "difficulty": "easy"}], {},
        owner_user_id=owner_id, session_factory=isolated_db,
    )
    bp.save_task_result(
        "run-int", {"id": "m1", "name": "M1"}, {"id": "t1", "difficulty": "easy"},
        TaskResult("t1", "easy", 0.8, 2, False, "", 0.8, 1.0),
        session_factory=isolated_db,
    )
    bp.create_job_record("job-int", owner_user_id=owner_id, status="pending", session_factory=isolated_db)
    bp.update_job_progress("job-int", status="running", run_id="run-int", total_tasks=2, completed_tasks=1, session_factory=isolated_db)

    recovered = bp.recover_interrupted_jobs(session_factory=isolated_db)
    assert recovered == 1

    with isolated_db() as db:
        job = db.query(BenchmarkJob).filter_by(job_id="job-int").first()
        summary = db.query(BenchmarkSummary).filter_by(run_id="run-int").first()
        assert job.status == "interrupted"
        assert summary.status == "interrupted"
        assert db.query(BenchmarkRun).filter_by(run_id="run-int").count() == 1


# ── Session Metadata Persistence & Restart Recovery ───────────────────────────

def test_session_metadata_lifecycle_and_recovery(isolated_db):
    owner_id = _create_user(isolated_db, username="sessuser", email="sessuser@test.local")

    bp.record_session_created("s-active", owner_id, seed=42, session_factory=isolated_db)
    bp.record_session_activity("s-active", session_factory=isolated_db)

    bp.record_session_created("s-del", owner_id, seed=7, session_factory=isolated_db)
    bp.record_session_closed("s-del", status="closed", reason="deleted", session_factory=isolated_db)

    recovered = bp.recover_interrupted_sessions(session_factory=isolated_db)
    assert recovered == 1

    with isolated_db() as db:
        s1 = db.query(SessionRecord).filter_by(session_id="s-active").first()
        s2 = db.query(SessionRecord).filter_by(session_id="s-del").first()
        assert s1.status == "expired"
        assert s1.termination_reason == "server_restart"
        assert s1.closed_at is not None
        assert s2.status == "closed"
        assert s2.termination_reason == "deleted"


# ── Analytics Integration ─────────────────────────────────────────────────────

def test_analytics_filters_completed_runs_and_handles_empty_db(isolated_db, monkeypatch):
    monkeypatch.setattr(database, "SessionLocal", isolated_db)
    engine = AnalyticsEngine()

    # Empty DB returns empty dict cleanly
    assert engine.get_model_comparison_data() == {}

    # Completed run
    bp.create_benchmark_run_record("r-ok", [{"id": "m1", "name": "ModelA"}], [{"id": "t1", "difficulty": "easy"}], {}, session_factory=isolated_db)
    bp.save_task_result("r-ok", {"id": "m1", "name": "ModelA"}, {"id": "t1", "difficulty": "easy"}, TaskResult("t1", "easy", 0.9, 1, True, "", 0.9, 1.2, input_tokens=50, output_tokens=20, total_tokens=70, cost_usd=0.05), session_factory=isolated_db)
    bp.save_model_performances_for_run("r-ok", total_tasks_per_model=1, session_factory=isolated_db)
    bp.finalize_benchmark_summary("r-ok", status="completed", session_factory=isolated_db)

    # Incomplete/failed run should be excluded by default
    bp.create_benchmark_run_record("r-inc", [{"id": "m1", "name": "ModelA"}], [{"id": "t1", "difficulty": "easy"}], {}, session_factory=isolated_db)
    bp.save_task_result("r-inc", {"id": "m1", "name": "ModelA"}, {"id": "t1", "difficulty": "easy"}, TaskResult("t1", "easy", 0.1, 5, False, "err", 0.0, 4.0), session_factory=isolated_db)
    bp.save_model_performances_for_run("r-inc", total_tasks_per_model=1, session_factory=isolated_db)
    bp.finalize_benchmark_summary("r-inc", status="failed", session_factory=isolated_db)

    data = engine.get_model_comparison_data(completed_only=True)
    assert "ModelA" in data
    assert len(data["ModelA"]) == 1
    assert data["ModelA"][0]["run_id"] == "r-ok"
    assert data["ModelA"][0]["total_tokens"] == 70
    assert data["ModelA"][0]["easy_avg"] == pytest.approx(0.9)

    all_data = engine.get_model_comparison_data(completed_only=False)
    assert len(all_data["ModelA"]) == 2


def test_leaderboard_view_projection_updated_on_completion(isolated_db):
    from benchmark.models import LeaderboardView

    bp.create_benchmark_run_record("r-lb", [{"id": "m-lb", "name": "LBModel"}], [{"id": "t1", "difficulty": "easy"}], {}, session_factory=isolated_db)
    bp.save_task_result("r-lb", {"id": "m-lb", "name": "LBModel"}, {"id": "t1", "difficulty": "easy"}, TaskResult("t1", "easy", 0.75, 2, True, "", 0.8, 1.0), session_factory=isolated_db)
    bp.finalize_benchmark_summary("r-lb", status="completed", session_factory=isolated_db)

    with isolated_db() as db:
        row = db.query(LeaderboardView).filter_by(model_name="LBModel").first()
        assert row is not None
        assert row.average_score == pytest.approx(0.75)
        assert row.tasks_solved == 1
        assert row.total_tasks == 1
        assert row.easy_avg == pytest.approx(0.75)


def test_session_episode_state_and_db_backed_leaderboard_taxonomy(isolated_db):
    owner_id = _create_user(isolated_db, username="epuser", email="epuser@test.local")
    bp.record_session_created("s-ep-1", owner_id, seed=99, session_factory=isolated_db)
    bp.record_session_episode_state(
        "s-ep-1",
        task_id="fix_join_logic",
        step_count=3,
        done=False,
        cumulative_reward=0.65,
        last_episode_score=0.72,
        session_factory=isolated_db,
    )
    with isolated_db() as db:
        rec = db.query(SessionRecord).filter_by(session_id="s-ep-1").first()
        assert rec.current_task_id == "fix_join_logic"
        assert rec.step_count == 3
        assert rec.done is False
        assert rec.cumulative_reward == pytest.approx(0.65)
        assert rec.last_episode_score == pytest.approx(0.72)

    bp.create_benchmark_run_record("r-tax", [{"id": "m-t", "name": "TaxModel"}], [{"id": "t1", "difficulty": "easy"}], {}, session_factory=isolated_db)
    bp.save_task_result(
        "r-tax", {"id": "m-t", "name": "TaxModel"}, {"id": "t1", "difficulty": "easy"},
        TaskResult("t1", "easy", 0.2, 5, False, "syntax_error", 0.0, 1.0),
        session_factory=isolated_db,
    )
    bp.finalize_benchmark_summary("r-tax", status="completed", session_factory=isolated_db)

    lb = bp.get_leaderboard_from_db(session_factory=isolated_db)
    assert lb is not None and lb["source"] == "database"
    assert lb["rankings"][0]["model_name"] == "TaxModel"

    tax = bp.get_error_taxonomy_from_db(session_factory=isolated_db)
    assert tax is not None and tax["source"] == "database"
    assert tax["global_error_rates"]["syntax_error"] == pytest.approx(100.0)
