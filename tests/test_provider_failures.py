"""
tests/test_provider_failures.py

Regression tests proving provider/API failures never become SQL benchmark results:
- No fallback SQL (`SELECT * FROM sqlite_master LIMIT 0`) is ever sent to the sandbox.
- Retry metrics survive both retry exhaustion and non-retryable exceptions.
- HTTP 429, 401/403, 402, 503, timeouts, and malformed responses map to explicit
  provider failure categories and never pollute SQL error_counts or solve rates.
- Partial runs with provider failures preserve completed task results, mark both
  BenchmarkSummary and BenchmarkJob as 'failed', and never overwrite the published
  leaderboard.
"""
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("ENV", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-" + "a" * 48)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
import requests
from sqlalchemy.orm import sessionmaker

import database
import run_benchmark as cli_bench
from benchmark import leaderboard as lb
from benchmark import persistence as bp
from benchmark.models import BenchmarkJob, BenchmarkRun, BenchmarkSummary, LeaderboardView, User
from benchmark.retry import (
    AuthenticationError,
    BillingError,
    InvalidResponseError,
    ProviderUnavailableError,
    RateLimitError,
    RetryConfig,
    RetryMetrics,
    TimeoutError as RetryTimeoutError,
    execute_with_retry,
    make_api_request,
)
from benchmark.runner import (
    BenchmarkRunner,
    ModelResult,
    ProviderExecutionError,
    ProviderFailure,
    TaskResult,
)


def _write_config(tmp_path: Path, model_count: int = 1, task_ids=None) -> str:
    task_ids = task_ids or ["fix_syntax_simple", "fix_table_name"]
    models_yaml = "\n".join(
        f"""  - id: "m{i}"
    name: "Model {i}"
    model_string: "org/m{i}" """
        for i in range(1, model_count + 1)
    )
    tasks_yaml = "\n".join(f"    - {t}" for t in task_ids)
    cfg = tmp_path / "models.yaml"
    cfg.write_text(
        f"""
benchmark_name: "SQLBench-OpenEnv"
version: "1.1.0"
provider: "custom"
api_key_env: "TEST_PF_API_KEY"
base_url: "https://example.invalid/v1"
models:
{models_yaml}
benchmark_tasks:
  easy:
{tasks_yaml}
settings:
  max_steps_per_episode: 2
  runs_per_task: 1
  seed: 42
""",
        encoding="utf-8",
    )
    return str(cfg)


def _mock_response(status_code: int, text: str = "", json_data=None, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.headers = headers or {}
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = json.JSONDecodeError("Expecting value", text, 0)
    return resp


def test_no_fallback_sql_in_runner_source():
    src = (Path(__file__).resolve().parent.parent / "benchmark" / "runner.py").read_text(encoding="utf-8")
    assert "sqlite_master" not in src


def test_retry_preserves_metrics_on_all_failure_modes():
    cfg = RetryConfig(max_retries=2, base_delay=0.0, max_delay=0.0, jitter_factor=0.0)

    # 1. Exhausted HTTP 429
    with patch("benchmark.retry.time.sleep"), \
         patch("benchmark.retry.requests.post", return_value=_mock_response(429, "Too Many Requests")):
        with pytest.raises(RateLimitError) as exc_info:
            make_api_request("https://example.invalid", {}, {}, config=cfg, caller_name="test")
        assert exc_info.value.retry_metrics.total_attempts == 2
        assert exc_info.value.retry_metrics.rate_limit_errors == 2

    # 2. HTTP 401 (non-retryable)
    with patch("benchmark.retry.requests.post", return_value=_mock_response(401, "Unauthorized")):
        with pytest.raises(AuthenticationError) as exc_info:
            make_api_request("https://example.invalid", {}, {}, config=cfg, caller_name="test")
        assert exc_info.value.retry_metrics.total_attempts == 1
        assert exc_info.value.retry_metrics.authentication_errors == 1

    # 3. HTTP 403 (non-retryable)
    with patch("benchmark.retry.requests.post", return_value=_mock_response(403, "Forbidden")):
        with pytest.raises(AuthenticationError) as exc_info:
            make_api_request("https://example.invalid", {}, {}, config=cfg, caller_name="test")
        assert exc_info.value.retry_metrics.total_attempts == 1
        assert exc_info.value.retry_metrics.authentication_errors == 1

    # 4. HTTP 402 (non-retryable)
    with patch("benchmark.retry.requests.post", return_value=_mock_response(402, "Payment Required")):
        with pytest.raises(BillingError) as exc_info:
            make_api_request("https://example.invalid", {}, {}, config=cfg, caller_name="test")
        assert exc_info.value.retry_metrics.total_attempts == 1
        assert exc_info.value.retry_metrics.billing_errors == 1

    # 5. HTTP 503 (retryable exhaustion)
    with patch("benchmark.retry.time.sleep"), \
         patch("benchmark.retry.requests.post", return_value=_mock_response(503, "Unavailable")):
        with pytest.raises(ProviderUnavailableError) as exc_info:
            make_api_request("https://example.invalid", {}, {}, config=cfg, caller_name="test")
        assert exc_info.value.retry_metrics.total_attempts == 2
        assert exc_info.value.retry_metrics.provider_unavailable_errors == 2

    # 6. Network timeout (retryable exhaustion)
    with patch("benchmark.retry.time.sleep"), \
         patch("benchmark.retry.requests.post", side_effect=requests.exceptions.Timeout("timed out")):
        with pytest.raises(RetryTimeoutError) as exc_info:
            make_api_request("https://example.invalid", {}, {}, config=cfg, caller_name="test")
        assert exc_info.value.retry_metrics.total_attempts == 2
        assert exc_info.value.retry_metrics.timeout_errors == 2

    # 7. Malformed response (missing 'choices')
    with patch("benchmark.retry.requests.post", return_value=_mock_response(200, json_data={"oops": []})):
        with pytest.raises(InvalidResponseError) as exc_info:
            make_api_request("https://example.invalid", {}, {}, config=cfg, caller_name="test")
        assert exc_info.value.retry_metrics.total_attempts == 1
        assert exc_info.value.retry_metrics.other_errors == 1


@pytest.mark.parametrize(
    "exc_factory,expected_category,expected_counter",
    [
        (lambda: RateLimitError("Rate limited (HTTP 429)"), "rate_limit_exhausted", "rate_limit_errors"),
        (lambda: AuthenticationError("Authentication failed (HTTP 401)"), "authentication_failure", "authentication_errors"),
        (lambda: BillingError("Billing/quota error (HTTP 402)"), "billing_failure", "billing_errors"),
        (lambda: ProviderUnavailableError("Provider unavailable (HTTP 503)"), "provider_unavailable", "provider_unavailable_errors"),
        (lambda: RetryTimeoutError("Request timeout"), "timeout_failure", "timeout_errors"),
        (lambda: InvalidResponseError("Missing 'choices' in response"), "invalid_provider_response", "other_errors"),
    ],
)
def test_run_episode_raises_provider_execution_error_without_calling_env_step(
    tmp_path, exc_factory, expected_category, expected_counter
):
    cfg = _write_config(tmp_path, task_ids=["fix_syntax_simple"])
    runner = BenchmarkRunner(config_path=cfg, api_key="test-key-123")

    err = exc_factory()
    metrics = RetryMetrics(total_attempts=3)
    setattr(metrics, expected_counter, 3)
    err.retry_metrics = metrics  # type: ignore[attr-defined]

    step_called = []
    closed = []

    class FakeEnv:
        def __init__(self, seed=42):
            pass

        def reset(self, task_id=None, seed=None):
            return MagicMock(
                schema_ddl="CREATE TABLE t (id INT);",
                expected_description="test",
                broken_query="SELECT 1",
                error_message="",
                previous_attempts=[],
            )

        def step(self, action):
            step_called.append(action)
            raise AssertionError("env.step() must never be called after a provider failure")

        def close(self):
            closed.append(True)

    with patch("benchmark.runner.throttle"), \
         patch("benchmark.runner.time.sleep"), \
         patch("benchmark.runner.SQLQueryEnv", FakeEnv), \
         patch("benchmark.runner.make_api_request", side_effect=err):
        with pytest.raises(ProviderExecutionError) as exc_info:
            runner._run_episode(
                client_config={"base_url": "https://example.invalid/v1", "headers": {}},
                model_cfg={"id": "m1", "name": "Model 1", "model_string": "org/m1"},
                task_id="fix_syntax_simple",
                difficulty="easy",
            )

    assert step_called == []
    assert closed == [True]
    pf = exc_info.value.failure
    assert pf.failure_category == expected_category
    assert pf.model_id == "m1"
    assert pf.task_id == "fix_syntax_simple"
    assert pf.retry_attempts == 3
    assert pf.retry_metrics[expected_counter] == 3
    assert pf.timestamp


def test_partial_provider_failure_preserves_results_and_never_publishes_leaderboard(tmp_path):
    cfg = _write_config(tmp_path, task_ids=["fix_syntax_simple", "fix_table_name"])
    runner = BenchmarkRunner(config_path=cfg, api_key="test-key-123")

    pf = ProviderFailure(
        model_id="m1",
        model_name="Model 1",
        task_id="fix_table_name",
        difficulty="easy",
        failure_category="rate_limit_exhausted",
        message="Rate limited (HTTP 429)",
        retry_attempts=5,
        retry_metrics={"total_attempts": 5, "rate_limit_errors": 5},
        step=1,
    )

    def fake_episode(client_cfg, model_cfg, task_id, difficulty):
        if task_id == "fix_syntax_simple":
            return TaskResult(task_id, difficulty, 1.0, 1, True, "success", 1.1, 0.3)
        raise ProviderExecutionError(pf)

    runner._run_episode = fake_episode
    results = runner.run()

    assert len(results) == 1
    mr = results[0]
    # Only the genuine SQL task result counts in task_results & error_counts
    assert len(mr.task_results) == 1
    assert mr.task_results[0].task_id == "fix_syntax_simple"
    assert mr.error_counts.total == 1
    assert mr.error_counts.success == 1
    # Provider failure recorded separately
    assert len(mr.provider_failures) == 1
    assert mr.provider_failures[0].failure_category == "rate_limit_exhausted"

    # Existing published leaderboard must NOT be overwritten
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    sentinel = {"benchmark": "SQLBench-OpenEnv", "timestamp": "sentinel", "rankings": [{"rank": 1, "model_id": "old"}]}
    (out_dir / "leaderboard.json").write_text(json.dumps(sentinel), encoding="utf-8")

    result_lb = lb.generate_leaderboard(results, output_dir=str(out_dir))
    assert result_lb["published"] is False
    assert result_lb["status"] == "failed"
    assert result_lb["rankings"] == []
    assert json.loads((out_dir / "leaderboard.json").read_text(encoding="utf-8")) == sentinel

    raw = json.loads((out_dir / "benchmark_results.json").read_text(encoding="utf-8"))
    assert raw["status"] == "failed"
    assert raw["has_provider_failures"] is True
    assert len(raw["provider_failures"]) == 1

    tax = json.loads((out_dir / "error_taxonomy.json").read_text(encoding="utf-8"))
    assert tax["models"]["m1"]["total_attempts"] == 1
    assert tax["models"]["m1"]["provider_failure_count"] == 1
    assert tax["provider_failures"]["m1"]["by_category"]["rate_limit_exhausted"] == 1


def test_background_job_marks_failed_on_provider_failure_and_preserves_partial_results(tmp_path, monkeypatch):
    import server.app as server_app

    eng = database.create_db_engine("sqlite:///:memory:", env_name="test")
    database.Base.metadata.create_all(bind=eng)
    Factory = sessionmaker(bind=eng, autocommit=False, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", Factory)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    sentinel = {"benchmark": "SQLBench-OpenEnv", "timestamp": "sentinel", "rankings": [{"rank": 1, "model_id": "good"}]}
    (out_dir / "leaderboard.json").write_text(json.dumps(sentinel), encoding="utf-8")
    monkeypatch.setattr(server_app, "OUTPUT_DIR", str(out_dir))

    try:
        with Factory() as db:
            u = User(username="pf_admin", email="pfa@test.local", hashed_password="h", is_admin=True, is_active=True)
            db.add(u)
            db.commit()
            db.refresh(u)
            owner_id = u.id

        job_id = "job-pf-1"
        bp.create_job_record(job_id, owner_user_id=owner_id, status="pending", session_factory=Factory)

        pf = ProviderFailure(
            model_id="m1",
            model_name="Model 1",
            task_id="fix_table_name",
            difficulty="easy",
            failure_category="rate_limit_exhausted",
            message="Rate limited (HTTP 429)",
            retry_attempts=5,
            retry_metrics={"total_attempts": 5, "rate_limit_errors": 5},
        )

        class FakeRunner:
            def __init__(self):
                self.config = {"models": [{"id": "m1", "name": "Model 1"}], "settings": {"seed": 42}}
                self.benchmark_tasks = [
                    {"id": "fix_syntax_simple", "difficulty": "easy"},
                    {"id": "fix_table_name", "difficulty": "easy"},
                ]

            def _run_episode(self, client, model_cfg, task_id, difficulty):
                if task_id == "fix_syntax_simple":
                    return TaskResult(task_id, difficulty, 1.0, 1, True, "success", 1.1, 0.2)
                raise ProviderExecutionError(pf)

            def run(self):
                tr = self._run_episode({}, self.config["models"][0], "fix_syntax_simple", "easy")
                return [ModelResult("m1", "Model 1", task_results=[tr], provider_failures=[pf])]

        with patch("benchmark.runner.BenchmarkRunner", FakeRunner):
            server_app.run_benchmark_background(job_id, owner_user_id=owner_id)

        with Factory() as db:
            job = db.query(BenchmarkJob).filter_by(job_id=job_id).first()
            summary = db.query(BenchmarkSummary).filter_by(run_id=job.run_id).first()
            runs = db.query(BenchmarkRun).filter_by(run_id=job.run_id).all()
            lb_rows = db.query(LeaderboardView).all()

            assert job.status == "failed"
            assert summary.status == "failed"
            assert summary.completed_tasks == 1
            assert len(runs) == 1
            assert runs[0].task_id == "fix_syntax_simple"
            assert lb_rows == []
            assert "provider_failures" in (summary.error_summary or "")

        assert json.loads((out_dir / "leaderboard.json").read_text(encoding="utf-8")) == sentinel
    finally:
        eng.dispose()


def test_cli_run_benchmark_exits_nonzero_on_provider_failure(tmp_path, monkeypatch):
    eng = database.create_db_engine("sqlite:///:memory:", env_name="test")
    database.Base.metadata.create_all(bind=eng)
    Factory = sessionmaker(bind=eng, autocommit=False, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", Factory)
    monkeypatch.setattr(cli_bench, "init_db", lambda: None)

    out_dir = tmp_path / "cli_out"
    out_dir.mkdir()
    sentinel = {"benchmark": "SQLBench-OpenEnv", "timestamp": "sentinel", "rankings": [{"rank": 1, "model_id": "good"}]}
    (out_dir / "leaderboard.json").write_text(json.dumps(sentinel), encoding="utf-8")
    monkeypatch.setattr(cli_bench, "OUTPUT_DIR", str(out_dir))

    pf = ProviderFailure(
        model_id="m1",
        model_name="Model 1",
        task_id="fix_table_name",
        difficulty="easy",
        failure_category="billing_failure",
        message="Billing/quota error (HTTP 402)",
        retry_attempts=1,
        retry_metrics={"total_attempts": 1, "billing_errors": 1},
    )

    class FakeRunner:
        def __init__(self):
            self.config = {"models": [{"id": "m1", "name": "Model 1"}], "settings": {"seed": 42}}
            self.benchmark_tasks = [
                {"id": "fix_syntax_simple", "difficulty": "easy"},
                {"id": "fix_table_name", "difficulty": "easy"},
            ]

        def _run_episode(self, client, model_cfg, task_id, difficulty):
            if task_id == "fix_syntax_simple":
                return TaskResult(task_id, difficulty, 1.0, 1, True, "success", 1.1, 0.2)
            raise ProviderExecutionError(pf)

        def run(self):
            tr = self._run_episode({}, self.config["models"][0], "fix_syntax_simple", "easy")
            return [ModelResult("m1", "Model 1", task_results=[tr], provider_failures=[pf])]

    try:
        with patch("run_benchmark.BenchmarkRunner", FakeRunner):
            with pytest.raises(SystemExit) as exc_info:
                cli_bench.main()
        assert exc_info.value.code == 1
        assert json.loads((out_dir / "leaderboard.json").read_text(encoding="utf-8")) == sentinel
        with Factory() as db:
            summary = db.query(BenchmarkSummary).first()
            assert summary.status == "failed"
            assert summary.completed_tasks == 1
    finally:
        eng.dispose()


def test_entire_run_succeeds_publishes_leaderboard(tmp_path):
    mr = ModelResult(
        model_id="m1",
        model_name="Model 1",
        task_results=[
            TaskResult("fix_syntax_simple", "easy", 1.0, 1, True, "success", 1.1, 0.4),
            TaskResult("fix_table_name", "easy", 1.0, 1, True, "success", 1.1, 0.5),
        ],
    )
    out_dir = tmp_path / "ok_out"
    result_lb = lb.generate_leaderboard([mr], output_dir=str(out_dir))
    assert result_lb["published"] is True
    assert result_lb["status"] == "completed"
    assert len(result_lb["rankings"]) == 1
    assert (out_dir / "leaderboard.json").exists()
    written = json.loads((out_dir / "leaderboard.json").read_text(encoding="utf-8"))
    assert written["rankings"][0]["solved_count"] == 2


def test_runner_rejects_unsupported_runs_per_task(tmp_path):
    cfg = tmp_path / "models_multi_run.yaml"
    cfg.write_text(
        """
benchmark_name: "SQLBench-OpenEnv"
version: "1.1.0"
provider: "custom"
api_key_env: "TEST_PF_API_KEY"
base_url: "https://example.invalid/v1"
models:
  - id: "m1"
    name: "Model 1"
    model_string: "org/m1"
benchmark_tasks:
  easy:
    - fix_syntax_simple
settings:
  max_steps_per_episode: 5
  runs_per_task: 3
  seed: 42
  timeout_seconds: 300
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="runs_per_task=3"):
        BenchmarkRunner(config_path=str(cfg), api_key="test-key-123")


def test_runner_enforces_task_timeout_seconds(tmp_path):
    cfg = _write_config(tmp_path, task_ids=["fix_syntax_simple"])
    runner = BenchmarkRunner(config_path=cfg, api_key="test-key-123")
    runner.timeout_seconds = 10.0

    step_called = []
    closed = []

    class FakeEnv:
        def __init__(self, seed=42):
            pass

        def reset(self, task_id=None, seed=None):
            return MagicMock(
                schema_ddl="CREATE TABLE t (id INT);",
                expected_description="test",
                broken_query="SELECT 1",
                error_message="",
                previous_attempts=[],
                max_steps=5,
            )

        def step(self, action):
            step_called.append(action)
            raise AssertionError("env.step() must not be called after timeout")

        def close(self):
            closed.append(True)

    # First monotonic() call sets deadline (100 + 10 = 110); next call returns 111 (expired).
    with patch("benchmark.runner.time.monotonic", side_effect=[100.0, 111.0]), \
         patch("benchmark.runner.time.sleep"), \
         patch("benchmark.runner.SQLQueryEnv", FakeEnv), \
         patch("benchmark.runner.make_api_request") as mock_req:
        with pytest.raises(ProviderExecutionError) as exc_info:
            runner._run_episode(
                client_config={"base_url": "https://example.invalid/v1", "headers": {}},
                model_cfg={"id": "m1", "name": "Model 1", "model_string": "org/m1"},
                task_id="fix_syntax_simple",
                difficulty="easy",
            )

    mock_req.assert_not_called()
    assert step_called == []
    assert closed == [True]
    assert exc_info.value.failure.failure_category == "timeout_failure"
    assert "timeout_seconds" in exc_info.value.failure.message


def test_runner_caps_max_steps_at_runner_and_task_limit(tmp_path):
    cfg = _write_config(tmp_path, task_ids=["ecommerce_supply_chain"])
    runner = BenchmarkRunner(config_path=cfg, api_key="test-key-123")
    runner.max_steps = 3

    calls = []

    class FakeEnv:
        def __init__(self, seed=42):
            pass

        def reset(self, task_id=None, seed=None):
            return MagicMock(
                schema_ddl="CREATE TABLE t (id INT);",
                expected_description="test",
                broken_query="SELECT 1",
                error_message="",
                previous_attempts=[],
                max_steps=12,
            )

        def step(self, action):
            calls.append(action)
            return (
                MagicMock(
                    schema_ddl="CREATE TABLE t (id INT);",
                    expected_description="test",
                    broken_query="SELECT 1",
                    error_message="wrong result",
                    previous_attempts=["SELECT 1"],
                    max_steps=12,
                ),
                MagicMock(value=0.0),
                False,
                {"episode_score": 0.0, "solved": False},
            )

        def close(self):
            pass

    ok_resp = (
        {"choices": [{"message": {"content": "SELECT 1"}}]},
        RetryMetrics(total_attempts=1, successful_attempts=1),
        {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    )

    with patch("benchmark.runner.throttle"), \
         patch("benchmark.runner.time.sleep"), \
         patch("benchmark.runner.SQLQueryEnv", FakeEnv), \
         patch("benchmark.runner.make_api_request", return_value=ok_resp):
        tr = runner._run_episode(
            client_config={"base_url": "https://example.invalid/v1", "headers": {}},
            model_cfg={"id": "m1", "name": "Model 1", "model_string": "org/m1"},
            task_id="ecommerce_supply_chain",
            difficulty="hard",
        )

    assert len(calls) == 3
    assert tr.steps_taken == 3
