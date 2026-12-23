"""
tests/test_session_isolation_concurrency.py

Comprehensive tests for true session isolation, ownership enforcement,
concurrent execution (same-session serialization + cross-session parallelism),
race-free deletion and expiration cleanup, capacity limits, and failure handling.
"""
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

os.environ.setdefault("ENV", "test")
os.environ.setdefault("SECRET_KEY", "test-secret-key-" + "a" * 48)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from server.session_manager import (
    SessionAccessDeniedError,
    SessionCleanupError,
    SessionLimitExceeded,
    SessionManager,
    SessionNotFoundError,
    SessionState,
)
from sql_query_env.models import SQLAction


class TestMultiSessionIsolation:
    def test_multiple_sessions_per_user_and_cross_user_isolation(self):
        mgr = SessionManager(max_sessions=10, max_sessions_per_user=5)
        a1 = mgr.create_session(user_id="alice", owner_id=1, seed=1)
        a2 = mgr.create_session(user_id="alice", owner_id=1, seed=2)
        b1 = mgr.create_session(user_id="bob", owner_id=2, seed=3)

        # Initialize all three sessions on the same task
        for sid in (a1, a2, b1):
            with mgr.use_session(sid) as s:
                s.env.reset(task_id="fix_syntax_simple")

        # Step A1 once and B1 twice
        with mgr.use_session(a1) as s:
            s.env.step(SQLAction(query="SELECT 1"))
        with mgr.use_session(b1) as s:
            s.env.step(SQLAction(query="SELECT 1"))
            s.env.step(SQLAction(query="SELECT 2"))

        # Verify independent step counts before reset
        with mgr.use_session(a1) as s:
            assert s.env.state().step_count == 1
        with mgr.use_session(a2) as s:
            assert s.env.state().step_count == 0
        with mgr.use_session(b1) as s:
            assert s.env.state().step_count == 2

        # Reset A1: only A1 resets; A2 and B1 are untouched
        with mgr.use_session(a1) as s:
            s.env.reset(task_id="fix_table_name")

        with mgr.use_session(a1) as s:
            st = s.env.state()
            assert st.task_id == "fix_table_name"
            assert st.step_count == 0
        with mgr.use_session(a2) as s:
            st = s.env.state()
            assert st.task_id == "fix_syntax_simple"
            assert st.step_count == 0
        with mgr.use_session(b1) as s:
            st = s.env.state()
            assert st.task_id == "fix_syntax_simple"
            assert st.step_count == 2

        # Cleanup
        for sid in (a1, a2, b1):
            mgr.delete_session(sid)

    def test_session_ids_are_unpredictable_and_unique(self):
        mgr = SessionManager(max_sessions=20, max_sessions_per_user=20)
        ids = {mgr.create_session(user_id="u1", owner_id=1) for _ in range(10)}
        assert len(ids) == 10
        assert all(len(sid) >= 32 for sid in ids)
        for sid in ids:
            mgr.delete_session(sid)

    def test_public_state_never_exposes_ground_truth(self):
        mgr = SessionManager()
        sid = mgr.create_session(user_id="alice", owner_id=1)
        with mgr.use_session(sid) as s:
            s.env.reset(task_id="fix_syntax_simple")
            state_dict = s.env.state().model_dump()
        assert "ground_truth_query" not in state_dict
        assert "expected_result" not in state_dict
        mgr.delete_session(sid)


class TestSameSessionAndCrossSessionConcurrency:
    def test_concurrent_steps_on_same_session_are_serialized(self):
        mgr = SessionManager()
        sid = mgr.create_session(user_id="alice", owner_id=1)
        with mgr.use_session(sid) as s:
            s.env.reset(task_id="fix_join_logic")  # max_steps = 8

        n_threads = 5
        barrier = threading.Barrier(n_threads)
        errors = []
        steps_recorded = []
        steps_lock = threading.Lock()

        def do_step(i):
            barrier.wait()
            try:
                with mgr.use_session(sid) as s:
                    _, _, _, info = s.env.step(SQLAction(query=f"SELECT {i}"))
                    with steps_lock:
                        steps_recorded.append(info["step"])
            except Exception as exc:
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=n_threads) as ex:
            list(ex.map(do_step, range(n_threads)))

        assert not errors, f"Unexpected errors: {errors}"
        assert sorted(steps_recorded) == [1, 2, 3, 4, 5]
        with mgr.use_session(sid) as s:
            assert s.env.state().step_count == n_threads
        mgr.delete_session(sid)

    def test_different_sessions_execute_concurrently(self):
        """A Barrier across two different sessions would deadlock under a global lock."""
        mgr = SessionManager()
        s1 = mgr.create_session(user_id="alice", owner_id=1)
        s2 = mgr.create_session(user_id="bob", owner_id=2)
        barrier = threading.Barrier(2, timeout=5.0)

        def hold_session(sid):
            with mgr.use_session(sid):
                barrier.wait()
                return True

        with ThreadPoolExecutor(max_workers=2) as ex:
            results = list(ex.map(hold_session, (s1, s2)))

        assert results == [True, True]
        mgr.delete_session(s1)
        mgr.delete_session(s2)

    def test_concurrent_reset_and_step_do_not_corrupt_state(self):
        mgr = SessionManager()
        sid = mgr.create_session(user_id="alice", owner_id=1)
        with mgr.use_session(sid) as s:
            s.env.reset(task_id="fix_join_logic")

        errors = []

        def worker(i):
            try:
                with mgr.use_session(sid) as s:
                    if i % 2 == 0:
                        s.env.reset(task_id="fix_join_logic")
                    else:
                        s.env.step(SQLAction(query="SELECT 1"))
            except RuntimeError:
                # Acceptable if episode happened to be reset/done in another order
                pass
            except Exception as exc:
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(worker, range(12)))

        assert not errors, f"Unexpected errors: {errors}"
        with mgr.use_session(sid) as s:
            st = s.env.state()
            assert st.step_count >= 0
        mgr.delete_session(sid)

    def test_concurrent_delete_waits_for_in_flight_operation(self):
        """delete_session() MUST NOT close env while use_session() is active."""
        mgr = SessionManager(drain_timeout_seconds=5.0)
        sid = mgr.create_session(user_id="alice", owner_id=1)
        with mgr.use_session(sid) as s:
            s.env.reset(task_id="fix_syntax_simple")

        entered = threading.Event()
        allow_exit = threading.Event()
        delete_finished = threading.Event()
        op_error = []

        def long_op():
            try:
                with mgr.use_session(sid) as s:
                    entered.set()
                    allow_exit.wait(timeout=5.0)
                    # Environment and DB MUST still be open here!
                    _, err = s.env._db.execute_query("SELECT 1 AS ok")
                    assert err is None, f"DB error during in-flight op: {err}"
            except Exception as exc:
                op_error.append(exc)

        def deleter():
            entered.wait(timeout=5.0)
            mgr.delete_session(sid)
            delete_finished.set()

        t_op = threading.Thread(target=long_op)
        t_del = threading.Thread(target=deleter)
        t_op.start()
        t_del.start()

        # Give deleter a moment to mark CLOSING and block on drain
        time.sleep(0.15)
        assert not delete_finished.is_set(), "delete_session closed session while op was in flight!"

        # New caller must NOT be able to acquire the CLOSING session
        with pytest.raises(SessionNotFoundError):
            with mgr.use_session(sid):
                pass

        allow_exit.set()
        t_op.join(timeout=5.0)
        t_del.join(timeout=5.0)

        assert not op_error, f"In-flight operation failed: {op_error}"
        assert delete_finished.is_set()
        assert mgr.get_session(sid) is None

    def test_concurrent_create_enforces_global_and_per_user_limits(self):
        mgr = SessionManager(max_sessions=4, max_sessions_per_user=2)
        successes = []
        limit_errors = []
        res_lock = threading.Lock()

        def try_create(user):
            try:
                sid = mgr.create_session(user_id=user, owner_id=hash(user) & 0xFFFF)
                with res_lock:
                    successes.append((user, sid))
            except SessionLimitExceeded:
                with res_lock:
                    limit_errors.append(user)

        users = ["alice", "alice", "alice", "bob", "bob", "carol"]
        with ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(try_create, users))

        assert mgr.get_session_count() <= 4
        alice_count = sum(1 for u, _ in successes if u == "alice")
        assert alice_count <= 2
        assert len(successes) + len(limit_errors) == len(users)

        for _, sid in successes:
            mgr.delete_session(sid)


class TestLifecycleExpirationAndCleanup:
    def test_init_failure_leaves_no_partial_session_and_releases_slot(self):
        mgr = SessionManager(max_sessions=1, max_sessions_per_user=1)
        with patch("server.session_manager.SQLQueryEnv", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError, match="boom"):
                mgr.create_session(user_id="alice", owner_id=1)

        assert mgr.get_session_count() == 0
        # Capacity slot was released so subsequent creation succeeds
        sid = mgr.create_session(user_id="alice", owner_id=1)
        assert mgr.get_session_count() == 1
        mgr.delete_session(sid)

    def test_repeated_delete_is_safe_and_closes_once(self):
        mgr = SessionManager()
        sid = mgr.create_session(user_id="alice", owner_id=1)
        session = mgr.get_session(sid)
        close_calls = 0
        orig_close = session.env.close

        def counting_close():
            nonlocal close_calls
            close_calls += 1
            orig_close()

        session.env.close = counting_close

        assert mgr.delete_session(sid) is True
        assert mgr.delete_session(sid) is False
        assert close_calls == 1
        assert session.state == SessionState.CLOSED

    def test_cleanup_failure_still_marks_session_closed_and_unusable(self):
        mgr = SessionManager()
        sid = mgr.create_session(user_id="alice", owner_id=1)
        session = mgr.get_session(sid)
        orig_close = session.env.close

        def failing_close():
            orig_close()
            raise IOError("close failed")

        session.env.close = failing_close

        with pytest.raises(SessionCleanupError):
            mgr.delete_session(sid)

        assert session.state == SessionState.CLOSED
        assert mgr.get_session(sid) is None
        assert mgr.get_session_count() == 0

    def test_cleanup_expired_skips_in_flight_and_evicts_idle(self):
        mgr = SessionManager(session_timeout_minutes=1)
        mgr.session_timeout_seconds = 0.05  # fast test TTL

        s_idle = mgr.create_session(user_id="alice", owner_id=1)
        s_active = mgr.create_session(user_id="bob", owner_id=2)

        entered = threading.Event()
        release = threading.Event()

        def hold_active():
            with mgr.use_session(s_active):
                entered.set()
                release.wait(timeout=5.0)

        t = threading.Thread(target=hold_active)
        t.start()
        entered.wait(timeout=5.0)

        time.sleep(0.1)
        cleaned = mgr.cleanup_expired_sessions()
        # Only idle session evicted; active in-flight session must survive cleanup
        assert cleaned == 1
        assert mgr.get_session(s_idle) is None
        assert s_active in mgr.sessions

        release.set()
        t.join(timeout=5.0)

        # Now after waiting for TTL again, active session can be cleaned up
        time.sleep(0.1)
        assert mgr.cleanup_expired_sessions() == 1
        assert mgr.get_session_count() == 0

    def test_owner_check_blocks_unauthorized_access_and_delete(self):
        mgr = SessionManager()
        sid = mgr.create_session(user_id="alice", owner_id=1)

        with pytest.raises(SessionAccessDeniedError):
            with mgr.use_session(sid, owner_check=lambda s: s.owner_id == 2):
                pass

        with pytest.raises(SessionAccessDeniedError):
            mgr.delete_session(sid, owner_check=lambda s: s.owner_id == 2)

        # Session must still be ACTIVE for its real owner
        with mgr.use_session(sid, owner_check=lambda s: s.owner_id == 1) as s:
            assert s.state == SessionState.ACTIVE

        assert mgr.delete_session(sid, owner_check=lambda s: s.owner_id == 1) is True
