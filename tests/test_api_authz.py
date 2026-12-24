"""
tests/test_api_authz.py

API authorization tests: unauthenticated access must 401, cross-user
session access must 403 (IDOR), admins see all sessions, and CORS must
reject disallowed origins.

Env vars are set BEFORE importing the app so the fail-closed SECRET_KEY
check and the test database are configured deterministically.
"""
import os
import sys

os.environ.setdefault("ENV", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-" + "a" * 48)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient

from server.app import app
from database import SessionLocal, init_db
from benchmark.models import User
from auth import get_password_hash


@pytest.fixture(scope="module")
def client():
    init_db()
    db = SessionLocal()
    try:
        for username in ("alice", "bob", "admin1"):
            if not db.query(User).filter(User.username == username).first():
                db.add(User(
                    username=username,
                    email=f"{username}@test.local",
                    hashed_password=get_password_hash("password123"),
                    is_admin=(username == "admin1"),
                    is_active=True,
                ))
        db.commit()
    finally:
        db.close()

    with TestClient(app) as c:
        yield c


def _token(client, username="alice", password="password123"):
    r = client.post(
        "/auth/login",
        data={"username": username, "password": password},
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


# ── Unauthenticated access → 401 ──────────────────────────────────────────────

def test_sessions_requires_auth(client):
    assert client.get("/sessions").status_code == 401


def test_session_create_requires_auth(client):
    assert client.post("/session/create", json={}).status_code == 401


def test_session_step_requires_auth(client):
    r = client.post("/session/fake/step", json={"query": "SELECT 1"})
    assert r.status_code == 401


def test_session_state_requires_auth(client):
    assert client.get("/session/fake/state").status_code == 401


def test_session_reset_requires_auth(client):
    assert client.post("/session/fake/reset", json={}).status_code == 401


def test_session_delete_requires_auth(client):
    assert client.delete("/session/fake").status_code == 401


def test_delete_job_requires_admin_auth(client):
    assert client.delete("/jobs/fake-id").status_code == 401


def test_job_read_routes_require_auth(client):
    assert client.get("/jobs").status_code == 401
    assert client.get("/status/fake-id").status_code == 401
    assert client.get("/results/fake-id").status_code == 401


def test_api_500_responses_are_sanitized(client, monkeypatch):
    from analytics import analytics_engine

    def _boom():
        raise RuntimeError("secret-db-password-leak-xyz")

    monkeypatch.setattr(analytics_engine, "get_model_comparison_data", _boom)
    r = client.get("/api/analytics/model-comparison")
    assert r.status_code == 500
    assert r.json() == {"detail": "Internal server error"}
    assert "secret-db-password-leak-xyz" not in r.text


# ── Ownership / IDOR → 403 ────────────────────────────────────────────────────

def test_cross_user_session_access_forbidden(client):
    alice = _token(client, "alice")
    bob = _token(client, "bob")

    r = client.post("/session/create", json={}, headers=alice)
    assert r.status_code == 200
    sid = r.json()["session_id"]

    # Bob cannot read, step, reset, or delete Alice's session (404 prevents existence leak)
    assert client.get(f"/session/{sid}/state", headers=bob).status_code == 404
    assert client.post(f"/session/{sid}/step", json={"query": "SELECT 1"}, headers=bob).status_code == 404
    assert client.post(f"/session/{sid}/reset", json={}, headers=bob).status_code == 404
    assert client.delete(f"/session/{sid}", headers=bob).status_code == 404

    # Alice can use her own session
    r = client.post(f"/session/{sid}/reset", json={"task_id": "fix_syntax_simple"}, headers=alice)
    assert r.status_code == 200
    r = client.get(f"/session/{sid}/state", headers=alice)
    assert r.status_code == 200

    # Admin can see it too
    admin = _token(client, "admin1")
    assert client.get(f"/session/{sid}/state", headers=admin).status_code == 200

    client.delete(f"/session/{sid}", headers=alice)


def test_sessions_list_scoped_to_owner(client):
    alice = _token(client, "alice")
    bob = _token(client, "bob")

    r1 = client.post("/session/create", json={}, headers=alice).json()["session_id"]
    r2 = client.post("/session/create", json={}, headers=bob).json()["session_id"]

    alice_sessions = client.get("/sessions", headers=alice).json()["sessions"]
    alice_ids = {s["session_id"] for s in alice_sessions}
    assert r1 in alice_ids
    assert r2 not in alice_ids

    admin_sessions = client.get("/sessions", headers=_token(client, "admin1")).json()["sessions"]
    admin_ids = {s["session_id"] for s in admin_sessions}
    assert r1 in admin_ids and r2 in admin_ids

    client.delete(f"/session/{r1}", headers=alice)
    client.delete(f"/session/{r2}", headers=bob)


def test_delete_job_owner_or_admin_only(client):
    alice = _token(client, "alice")
    admin = _token(client, "admin1")
    # Inaccessible/unknown job returns 404 to avoid leaking job existence
    assert client.delete("/jobs/fake-id", headers=alice).status_code == 404
    assert client.delete("/jobs/fake-id", headers=admin).status_code == 404


# ── CORS ──────────────────────────────────────────────────────────────────────

def test_cors_rejects_disallowed_origin(client):
    r = client.get("/health", headers={"Origin": "https://evil.example.com"})
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") != "https://evil.example.com"


def test_cors_allows_dev_origin(client):
    r = client.get("/health", headers={"Origin": "http://localhost:3000"})
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "http://localhost:3000"


def test_unauthorized_session_state_does_not_refresh_activity(client):
    from server.session_manager import session_manager

    alice = _token(client, "alice")
    bob = _token(client, "bob")

    sid = client.post("/session/create", json={}, headers=alice).json()["session_id"]
    sess = session_manager.get_session(sid, touch=False)
    assert sess is not None
    before_activity = sess.last_activity
    before_mono = sess.last_activity_monotonic

    r = client.get(f"/session/{sid}/state", headers=bob)
    assert r.status_code == 404  # non-leakage IDOR response

    assert sess.last_activity == before_activity
    assert sess.last_activity_monotonic == before_mono
    client.delete(f"/session/{sid}", headers=alice)


def test_legacy_state_before_reset_returns_400(client, monkeypatch):
    import server.app as server_app_module

    monkeypatch.setenv("ENABLE_LEGACY_GLOBAL_ENDPOINTS", "true")
    monkeypatch.setattr(server_app_module, "_legacy_env", None)

    admin = _token(client, "admin1")
    r = client.get("/state", headers=admin)
    assert r.status_code == 400


# ── Public Read-Only Dashboard & Catalog ──────────────────────────────────────

def test_public_dashboard_loads_without_blocking_login_wall(client):
    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert 'class="login-modal"' in html
    assert 'class="login-modal active"' not in html
    assert "Read-Only Preview" in html
    assert "Sign In" in html
    assert "fix_syntax_simple" in html
    assert "ecommerce_supply_chain" in html
    assert "ground_truth_query" not in html
    assert "expected_result" not in html
    # Regression: leaderboard & KPI must display real solved counts, not 0/0
    import json
    from pathlib import Path
    lb = json.loads(
        (Path(__file__).resolve().parent.parent / "benchmark_output" / "leaderboard.json").read_text(encoding="utf-8")
    )
    rankings = lb["rankings"]
    total_solved = sum(row["solved_count"] for row in rankings)
    total_tasks = sum(row["total_tasks"] for row in rankings)
    assert total_solved > 0
    for row in rankings:
        assert f'{row["solved_count"]}/{row["total_tasks"]} tasks solved' in html
    assert f"{total_solved}/{total_tasks}" in html
    assert "0/0 tasks solved" not in html


def test_public_leaderboard_and_tasks_no_auth_and_no_ground_truth(client):
    lb = client.get("/api/leaderboard")
    assert lb.status_code == 200
    lb_data = lb.json()
    assert len(lb_data["rankings"]) > 0

    tasks_resp = client.get("/api/tasks")
    assert tasks_resp.status_code == 200
    tasks = tasks_resp.json()["tasks"]
    assert len(tasks) == 6
    for t in tasks:
        assert "task_id" in t
        assert "difficulty" in t
        assert "broken_query" in t
        assert "schema" in t
        assert "ground_truth_query" not in t
        assert "expected_result" not in t


def test_custom_404_html_for_browser_and_json_for_api(client):
    html_r = client.get("/nonexistent-page", headers={"Accept": "text/html"})
    assert html_r.status_code == 404
    assert "text/html" in html_r.headers.get("content-type", "")
    assert "404 — SQLBench-OpenEnv" in html_r.text
    assert "SELECT * FROM routes" in html_r.text

    api_r = client.get("/api/nonexistent", headers={"Accept": "application/json"})
    assert api_r.status_code == 404
    assert "application/json" in api_r.headers.get("content-type", "")
