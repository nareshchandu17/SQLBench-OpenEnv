"""
tests/test_benchmark_pipeline.py

Regression tests for the 6 benchmark runner/reporting fixes:
1. Accepts non-'sk-or-v1-' API keys and never leaks key prefixes in errors/output.
2. Sequential runner.run() continues past a single task failure and finishes all models/tasks.
3. _run_episode() always closes SQLQueryEnv in finally (no SQLite leak).
4. Report export failure does not flip a completed DB benchmark job to 'failed'.
5. generate_error_taxonomy() and generate_leaderboard() populate global_error_rates.
6. benchmark_results.json uses version '1.1.0'.
"""
import json
import os
import sys
from unittest.mock import patch

os.environ.setdefault("ENV", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-" + "a" * 48)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from sqlalchemy.orm import sessionmaker

import database
from benchmark import leaderboard as lb
from benchmark import persistence as bp
from benchmark.models import BenchmarkJob, BenchmarkSummary, User
from benchmark.runner import BenchmarkRunner, ModelResult, TaskResult
from benchmark.error_taxonomy import ErrorCounts


def _write_minimal_config(tmp_path):
    cfg_path = tmp_path / "models.yaml"
    cfg_path.write_text(
        """
benchmark_name: "SQLBench-OpenEnv"
version: "1.1.0"
provider: "custom"
api_key_env: "TEST_BENCH_API_KEY"
base_url: "https://example.invalid/v1"
models:
  - id: "m1"
    name: "Model One"
    model_string: "org/m1"
  - id: "m2"
    name: "Model Two"
    model_string: "org/m2"
benchmark_tasks:
  easy:
    - fix_syntax_simple
    - fix_table_name
settings:
  max_steps_per_episode: 1
  runs_per_task: 1
  seed: 42
""",
        encoding="utf-8",
    )
    return str(cfg_path)


def test_runner_accepts_non_openrouter_api_key_and_does_not_leak(tmp_path, capsys, monkeypatch):
    cfg_path = _write_minimal_config(tmp_path)
    custom_key = "custom-provider-key-xyz-987654321"
    runner = BenchmarkRunner(config_path=cfg_path, api_key=custom_key)
    out = capsys.readouterr().out
    assert runner.default_api_key == custom_key
    assert "custom-provider-key" not in out
    assert "xyz-987" not in out

    monkeypatch.delenv("TEST_BENCH_API_KEY", raising=False)
    with patch("dotenv.load_dotenv", return_value=False):
        with pytest.raises(ValueError, match="TEST_BENCH_API_KEY"):
            BenchmarkRunner(config_path=cfg_path, api_key="")


def test_runner_continues_after_single_task_failure(tmp_path):
    cfg_path = _write_minimal_config(tmp_path)
    runner = BenchmarkRunner(config_path=cfg_path, api_key="any-valid-key-123")

    calls = []

    def fake_episode(client_cfg, model_cfg, task_id, difficulty):
        calls.append((model_cfg["id"], task_id))
        if model_cfg["id"] == "m1" and task_id == "fix_syntax_simple":
            raise RuntimeError("transient provider crash")
        return TaskResult(
            task_id=task_id,
            difficulty=difficulty,
            episode_score=1.0,
            steps_taken=1,
            solved=True,
            error_category="success",
            total_reward=1.1,
            duration_seconds=0.5,
        )

    runner._run_episode = fake_episode
    results = runner.run()

    # Must NOT return early — all 2 models x 2 tasks = 4 episodes must execute
    assert len(calls) == 4
    assert len(results) == 2
    assert len(results[0].task_results) == 2
    assert results[0].task_results[0].error_category == "runtime_error"
    assert results[0].task_results[1].solved is True
    assert results[1].average_score() == 1.0


def test_run_episode_always_closes_env(tmp_path):
    cfg_path = _write_minimal_config(tmp_path)
    runner = BenchmarkRunner(config_path=cfg_path, api_key="any-valid-key-123")
    closed = []

    class FakeEnv:
        def __init__(self, seed=42):
            pass

        def reset(self, task_id=None, seed=None):
            raise RuntimeError("reset exploded")

        def close(self):
            closed.append(True)

    with patch("benchmark.runner.SQLQueryEnv", FakeEnv):
        with pytest.raises(RuntimeError, match="reset exploded"):
            runner._run_episode(
                client_config={"base_url": "https://example.invalid", "headers": {}},
                model_cfg={"id": "m1", "name": "Model One", "model_string": "org/m1"},
                task_id="fix_syntax_simple",
                difficulty="easy",
            )
    assert closed == [True]


def test_generate_leaderboard_and_taxonomy_version_and_global_rates(tmp_path):
    ec = ErrorCounts()
    ec.add("success")
    ec.add("syntax_error")
    mr = ModelResult(
        model_id="m1",
        model_name="Model One",
        task_results=[
            TaskResult("t1", "easy", 1.0, 1, True, "success", 1.1, 0.5),
            TaskResult("t2", "hard", 0.0, 3, False, "syntax_error", -0.1, 1.5),
        ],
        error_counts=ec,
    )

    out_dir = str(tmp_path / "out")
    lb.generate_leaderboard([mr], output_dir=out_dir)

    raw = json.loads((tmp_path / "out" / "benchmark_results.json").read_text(encoding="utf-8"))
    assert raw["version"] == "1.1.0"

    tax = json.loads((tmp_path / "out" / "error_taxonomy.json").read_text(encoding="utf-8"))
    assert "global_error_rates" in tax
    assert tax["global_error_rates"]["syntax_error"] == pytest.approx(50.0)


def test_report_export_failure_does_not_fail_completed_job(tmp_path, monkeypatch):
    import server.app as server_app

    eng = database.create_db_engine("sqlite:///:memory:", env_name="test")
    database.Base.metadata.create_all(bind=eng)
    Factory = sessionmaker(bind=eng, autocommit=False, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", Factory)

    try:
        with Factory() as db:
            u = User(username="bench_admin", email="ba@test.local", hashed_password="h", is_admin=True, is_active=True)
            db.add(u)
            db.commit()
            db.refresh(u)
            owner_id = u.id

        job_id = "job-report-fail-1"
        bp.create_job_record(job_id, owner_user_id=owner_id, status="pending", session_factory=Factory)

        class FakeRunner:
            def __init__(self):
                self.config = {
                    "models": [{"id": "m1", "name": "Model One"}],
                    "settings": {"seed": 42},
                }
                self.benchmark_tasks = [{"id": "fix_syntax_simple", "difficulty": "easy"}]

            def _run_episode(self, client, model_cfg, task_id, difficulty):
                return TaskResult(task_id, difficulty, 1.0, 1, True, "success", 1.1, 0.2)

            def run(self):
                tr = self._run_episode({}, self.config["models"][0], "fix_syntax_simple", "easy")
                return [ModelResult("m1", "Model One", task_results=[tr])]

        with patch("benchmark.runner.BenchmarkRunner", FakeRunner), \
             patch("benchmark.report.generate_reports", side_effect=OSError("disk read-only")):
            server_app.run_benchmark_background(job_id, owner_user_id=owner_id)

        with Factory() as db:
            job = db.query(BenchmarkJob).filter_by(job_id=job_id).first()
            summary = db.query(BenchmarkSummary).filter_by(run_id=job.run_id).first()
            assert job.status == "completed"
            assert summary.status == "completed"
            assert summary.completed_tasks == 1
    finally:
        eng.dispose()
