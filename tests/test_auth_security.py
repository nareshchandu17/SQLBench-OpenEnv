"""
tests/test_auth_security.py

Comprehensive authentication, authorization, CSRF, cookie security,
rate limiting, error sanitization, legacy route protection, dashboard
integration, and admin bootstrap tests.
"""
import io
import os
import sys
from datetime import timedelta
from unittest.mock import patch

os.environ.setdefault("ENV", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-" + "a" * 48)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient

import auth
import bootstrap_admin
from benchmark.models import User
from database import SessionLocal, init_db
from server import app as server_app_module
from server.app import app, jobs


@pytest.fixture(autouse=True)
def _reset_ephemeral_state(client):
    client.cookies.clear()
    auth.token_revocation_store.clear()
    auth.login_rate_limiter.clear()
    jobs.clear()
    yield
    client.cookies.clear()
    auth.token_revocation_store.clear()
    auth.login_rate_limiter.clear()
    jobs.clear()


@pytest.fixture(scope="module")
def client():
    init_db()
    db = SessionLocal()
    try:
        for username in ("user_alice", "user_bob", "sec_admin"):
            if not db.query(User).filter(User.username == username).first():
                db.add(User(
                    username=username,
                    email=f"{username}@test.local",
                    hashed_password=auth.get_password_hash("StrongPass123!"),
                    is_admin=(username == "sec_admin"),
                    is_active=True,
                ))
        db.commit()
    finally:
        db.close()

    with TestClient(app) as c:
        yield c


def _login(client, username="user_alice", password="StrongPass123!"):
    return client.post("/auth/login", data={"username": username, "password": password})


def _bearer(client, username="user_alice", password="StrongPass123!"):
    r = _login(client, username, password)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


# ── Authentication Tests ──────────────────────────────────────────────────────

def test_login_success_sets_cookie_and_returns_bearer(client):
    r = _login(client, "sec_admin")
    assert r.status_code == 200
    body = r.json()
    assert "access_token" in body
    assert body["token_type"] == "bearer"
    assert body["user"]["username"] == "sec_admin"
    assert body["user"]["role"] == "admin"
    assert "hashed_password" not in body["user"]
    assert "password" not in body["user"]

    # Cookies set
    assert auth.AUTH_COOKIE_NAME in r.cookies
    assert auth.CSRF_COOKIE_NAME in r.cookies
    set_cookie_headers = r.headers.get_list("set-cookie")
    auth_cookie_header = next(h for h in set_cookie_headers if h.startswith(f"{auth.AUTH_COOKIE_NAME}="))
    assert "httponly" in auth_cookie_header.lower()
    assert "samesite=lax" in auth_cookie_header.lower()


def test_login_invalid_credentials_generic_error(client):
    r_bad_user = _login(client, "no_such_user", "wrongpass")
    r_bad_pass = _login(client, "user_alice", "wrongpass")
    assert r_bad_user.status_code == 401
    assert r_bad_pass.status_code == 401
    assert r_bad_user.json()["detail"] == r_bad_pass.json()["detail"]


def test_auth_me_requires_auth_and_hides_hash(client):
    assert client.get("/auth/me").status_code == 401
    headers = _bearer(client, "user_alice")
    r = client.get("/auth/me", headers=headers)
    assert r.status_code == 200
    data = r.json()
    assert data["username"] == "user_alice"
    assert data["role"] == "user"
    assert "hashed_password" not in data


def test_expired_and_invalid_tokens_rejected(client):
    expired = auth.create_access_token(
        data={"sub": "user_alice"},
        expires_delta=timedelta(minutes=-5),
    )
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {expired}"}).status_code == 401
    assert client.get("/auth/me", headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401


def test_logout_revokes_token_and_clears_cookies(client):
    r = _login(client, "user_alice")
    assert r.status_code == 200
    token = r.json()["access_token"]
    csrf = r.cookies[auth.CSRF_COOKIE_NAME]
    auth_cookie = r.cookies[auth.AUTH_COOKIE_NAME]

    # Cookie auth works before logout
    me_before = client.get("/auth/me", cookies={auth.AUTH_COOKIE_NAME: auth_cookie, auth.CSRF_COOKIE_NAME: csrf})
    assert me_before.status_code == 200

    # Logout with CSRF header
    out = client.post(
        "/auth/logout",
        cookies={auth.AUTH_COOKIE_NAME: auth_cookie, auth.CSRF_COOKIE_NAME: csrf},
        headers={auth.CSRF_HEADER_NAME: csrf},
    )
    assert out.status_code == 200

    # Token is now revoked for both Bearer and cookie
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.get("/auth/me", cookies={auth.AUTH_COOKIE_NAME: auth_cookie}).status_code == 401


# ── Authorization & Job Ownership Tests ───────────────────────────────────────

def test_job_endpoints_require_auth(client):
    assert client.post("/run-benchmark").status_code == 401
    assert client.get("/jobs").status_code == 401
    assert client.get("/status/some-id").status_code == 401
    assert client.get("/results/some-id").status_code == 401
    assert client.delete("/jobs/some-id").status_code == 401


def test_regular_user_cannot_start_benchmark(client):
    alice = _bearer(client, "user_alice")
    r = client.post("/run-benchmark", headers=alice)
    assert r.status_code == 403


def test_admin_can_start_benchmark_and_owner_is_recorded(client):
    from benchmark import persistence as bp
    admin = _bearer(client, "sec_admin")
    with patch.object(server_app_module, "run_benchmark_background", return_value=None):
        r = client.post("/run-benchmark", headers=admin)
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    rec = bp.get_job_record(job_id)
    assert rec is not None
    assert rec.owner_user_id is not None


def test_job_ownership_isolation_and_404_non_leakage(client):
    from benchmark import persistence as bp
    from benchmark.runner import TaskResult

    alice = _bearer(client, "user_alice")
    bob = _bearer(client, "user_bob")
    admin = _bearer(client, "sec_admin")

    db = SessionLocal()
    try:
        alice_user = db.query(User).filter(User.username == "user_alice").first()
        alice_id = alice_user.id
    finally:
        db.close()

    run_id = "run-alice-auth-1"
    bp.create_benchmark_run_record(run_id, [{"id": "m1", "name": "M1"}], [{"id": "t1", "difficulty": "easy"}], {}, owner_user_id=alice_id)
    bp.save_task_result(
        run_id,
        {"id": "m1", "name": "M1"},
        {"id": "t1", "difficulty": "easy"},
        TaskResult(task_id="t1", difficulty="easy", episode_score=1.0, steps_taken=1, solved=True, error_category="", total_reward=1.0, duration_seconds=0.5),
    )
    bp.finalize_benchmark_summary(run_id, status="completed")

    bp.create_job_record("job-alice-1", owner_user_id=alice_id, status="pending")
    bp.update_job_progress("job-alice-1", status="completed", run_id=run_id, total_tasks=1, completed_tasks=1)

    # Alice sees her own job and results
    assert "job-alice-1" in client.get("/jobs", headers=alice).json()["jobs"]
    assert client.get("/status/job-alice-1", headers=alice).status_code == 200
    assert client.get("/results/job-alice-1", headers=alice).status_code == 200

    # Bob does NOT see Alice's job; status/results/delete return 404
    assert "job-alice-1" not in client.get("/jobs", headers=bob).json()["jobs"]
    assert client.get("/status/job-alice-1", headers=bob).status_code == 404
    assert client.get("/results/job-alice-1", headers=bob).status_code == 404
    assert client.delete("/jobs/job-alice-1", headers=bob).status_code == 404

    # Admin sees Alice's job and can delete it
    assert "job-alice-1" in client.get("/jobs", headers=admin).json()["jobs"]
    assert client.get("/status/job-alice-1", headers=admin).status_code == 200
    assert client.delete("/jobs/job-alice-1", headers=admin).status_code == 200


def test_user_can_delete_own_completed_job(client):
    from benchmark import persistence as bp

    alice = _bearer(client, "user_alice")
    db = SessionLocal()
    try:
        alice_user = db.query(User).filter(User.username == "user_alice").first()
        alice_id = alice_user.id
    finally:
        db.close()

    bp.create_job_record("job-alice-del", owner_user_id=alice_id, status="completed")
    r = client.delete("/jobs/job-alice-del", headers=alice)
    assert r.status_code == 200
    assert bp.get_job_record("job-alice-del") is None


def test_register_cannot_escalate_to_admin(client):
    alice = _bearer(client, "user_alice")
    # Regular user cannot register at all
    r = client.post(
        "/auth/register",
        json={"username": "eve_user", "email": "eve@test.local", "password": "StrongPassword1!", "is_admin": True},
        headers=alice,
    )
    assert r.status_code == 403

    # Even if admin passes extra is_admin=True, created user is strictly non-admin
    admin = _bearer(client, "sec_admin")
    r2 = client.post(
        "/auth/register",
        json={"username": "norm_user1", "email": "norm1@test.local", "password": "StrongPassword1!", "is_admin": True},
        headers=admin,
    )
    assert r2.status_code == 200
    assert r2.json()["user"]["is_admin"] is False
    assert r2.json()["user"]["role"] == "user"


# ── CSRF, Origin, Cookie Security & Rate Limiting Tests ───────────────────────

def test_cookie_auth_enforces_csrf_and_origin(client):
    r = _login(client, "sec_admin")
    assert r.status_code == 200
    auth_cookie = r.cookies[auth.AUTH_COOKIE_NAME]
    csrf_cookie = r.cookies[auth.CSRF_COOKIE_NAME]

    # Missing CSRF header rejected on POST
    with patch.object(server_app_module, "run_benchmark_background", return_value=None):
        no_csrf = client.post(
            "/run-benchmark",
            cookies={auth.AUTH_COOKIE_NAME: auth_cookie, auth.CSRF_COOKIE_NAME: csrf_cookie},
        )
    assert no_csrf.status_code == 403

    # Disallowed Origin rejected even with CSRF token
    bad_origin = client.post(
        "/run-benchmark",
        cookies={auth.AUTH_COOKIE_NAME: auth_cookie, auth.CSRF_COOKIE_NAME: csrf_cookie},
        headers={auth.CSRF_HEADER_NAME: csrf_cookie, "Origin": "https://attacker.example.com"},
    )
    assert bad_origin.status_code == 403

    # Valid CSRF + allowed Origin succeeds
    with patch.object(server_app_module, "run_benchmark_background", return_value=None):
        ok = client.post(
            "/run-benchmark",
            cookies={auth.AUTH_COOKIE_NAME: auth_cookie, auth.CSRF_COOKIE_NAME: csrf_cookie},
            headers={auth.CSRF_HEADER_NAME: csrf_cookie, "Origin": "http://localhost:7860"},
        )
    assert ok.status_code == 200


def test_secure_cookie_flag_in_production(monkeypatch):
    monkeypatch.setenv("ENV", "production")
    monkeypatch.delenv("COOKIE_SECURE", raising=False)
    assert auth.is_cookie_secure() is True

    monkeypatch.setenv("ENV", "development")
    assert auth.is_cookie_secure() is False


def test_login_rate_limiting(client, monkeypatch):
    monkeypatch.setattr(auth.login_rate_limiter, "max_attempts", 3)
    monkeypatch.setattr(auth.login_rate_limiter, "window_seconds", 60)

    for _ in range(3):
        r = _login(client, "user_alice", "wrong-password")
        assert r.status_code == 401

    limited = _login(client, "user_alice", "wrong-password")
    assert limited.status_code == 429
    assert "retry-after" in {k.lower() for k in limited.headers.keys()}


# ── Error Sanitization & Legacy Routes ────────────────────────────────────────

def test_job_error_sanitizes_secrets(client, monkeypatch):
    from benchmark import persistence as bp

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-supersecretvalue123456")
    raw_err = "Request failed with Bearer abcdef123456 and key sk-or-v1-supersecretvalue123456"
    sanitized = auth.sanitize_error_message(raw_err)
    assert "supersecretvalue123456" not in sanitized
    assert "abcdef123456" not in sanitized
    assert "[REDACTED]" in sanitized

    admin = _bearer(client, "sec_admin")
    db = SessionLocal()
    try:
        admin_user = db.query(User).filter(User.username == "sec_admin").first()
        admin_id = admin_user.id
    finally:
        db.close()

    bp.create_job_record("job-err-1", owner_user_id=admin_id, status="pending")
    bp.update_job_progress("job-err-1", status="failed", error_message=raw_err)

    r = client.get("/status/job-err-1", headers=admin)
    assert r.status_code == 200
    assert "supersecretvalue123456" not in r.json()["error"]
    assert "abcdef123456" not in r.json()["error"]


def test_legacy_global_endpoints_disabled_in_production(client, monkeypatch):
    admin = _bearer(client, "sec_admin")
    monkeypatch.setenv("ENV", "production")
    monkeypatch.delenv("ENABLE_LEGACY_GLOBAL_ENDPOINTS", raising=False)

    assert client.post("/reset", json={}, headers=admin).status_code == 404
    assert client.post("/step", json={"query": "SELECT 1"}, headers=admin).status_code == 404
    assert client.get("/state", headers=admin).status_code == 404


def test_legacy_global_endpoints_block_regular_users(client, monkeypatch):
    alice = _bearer(client, "user_alice")
    monkeypatch.setenv("ENABLE_LEGACY_GLOBAL_ENDPOINTS", "true")

    assert client.post("/reset", json={}, headers=alice).status_code == 403
    assert client.post("/step", json={"query": "SELECT 1"}, headers=alice).status_code == 403
    assert client.get("/state", headers=alice).status_code == 403


# ── Dashboard HTML Integration Tests ──────────────────────────────────────────

def test_dashboard_html_uses_secure_cookie_auth(client):
    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert 'id="loginModal"' in html
    assert 'id="loginForm"' in html
    assert 'id="logoutBtn"' in html
    assert 'id="dashboardContainer"' in html
    assert "localStorage" not in html
    assert 'value="admin"' not in html
    assert "Default: admin / admin" not in html
    assert "payload.jobs" in html
    assert "X-CSRF-Token" in html


# ── Secure Admin Bootstrap Tests ──────────────────────────────────────────────

def test_create_initial_admin_prevents_duplicates():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from database import Base

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)
    db = TestSession()
    try:
        # Weak password rejected
        with pytest.raises(ValueError):
            auth.create_initial_admin(db, "firstadmin", "admin@example.com", "short")

        admin = auth.create_initial_admin(db, "firstadmin", "admin@example.com", "VeryStrongPass!1")
        assert admin.is_admin is True
        assert admin.hashed_password != "VeryStrongPass!1"
        assert auth.verify_password("VeryStrongPass!1", admin.hashed_password)

        # Duplicate admin prevented
        with pytest.raises(ValueError):
            auth.create_initial_admin(db, "secondadmin", "admin2@example.com", "AnotherStrong!2")
    finally:
        db.close()


def test_bootstrap_admin_cli_with_stdin(monkeypatch, tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from database import Base

    db_path = tmp_path / "boot.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine)

    monkeypatch.setattr(bootstrap_admin, "init_db", lambda: None)
    monkeypatch.setattr(bootstrap_admin, "SessionLocal", TestSession)
    monkeypatch.setattr(sys, "stdin", io.StringIO("BootstrapSecret#99\n"))

    exit_code = bootstrap_admin.main([
        "--username", "bootadmin",
        "--email", "boot@example.com",
        "--password-stdin",
    ])
    assert exit_code == 0

    # Second run must fail (duplicate admin)
    monkeypatch.setattr(sys, "stdin", io.StringIO("AnotherSecret#99\n"))
    exit_code_dup = bootstrap_admin.main([
        "--username", "bootadmin2",
        "--email", "boot2@example.com",
        "--password-stdin",
    ])
    assert exit_code_dup == 1
