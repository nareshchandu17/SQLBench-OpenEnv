"""
server/session_manager.py

Production-grade, concurrency-safe session isolation manager for SQLBench-OpenEnv.

Architecture:
  User A -> Session A1 -> SQLQueryEnv A1 -> SQLite :memory: A1
  User A -> Session A2 -> SQLQueryEnv A2 -> SQLite :memory: A2
  User B -> Session B1 -> SQLQueryEnv B1 -> SQLite :memory: B1

Key guarantees:
- Independent environment and in-memory SQLite DB per session.
- Cryptographically secure unpredictable session IDs (secrets.token_urlsafe(32)).
- Explicit lifecycle states: ACTIVE -> CLOSING -> CLOSED.
- Race-free deletion and expiration using in-flight reference counting and
  drain Events; `env.close()` runs strictly once after all in-flight operations
  have finished and released the per-session lock.
- Monotonic clock (time.monotonic()) for TTL/expiration calculations.
- Atomic global and per-user session capacity reservations.
- Strict lock ordering (manager.lock is never held during SQL execution or
  while waiting for session drain) -> deadlock-free by construction.

IMPORTANT:
  Sessions are stored in process memory. This implementation supports a single
  application worker process. Running multiple worker processes requires
  sticky routing or an external shared session store.
"""
import logging
import os
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from threading import Event, Lock
from typing import Callable, Dict, Iterator, List, Optional

from sql_query_env.environment import SQLQueryEnv

logger = logging.getLogger(__name__)


class SessionState(str, Enum):
    """Explicit lifecycle states for a managed session."""
    ACTIVE = "active"
    CLOSING = "closing"
    CLOSED = "closed"


class SessionLimitExceeded(Exception):
    """Raised when global or per-user session capacity is reached."""


class SessionNotFoundError(Exception):
    """Raised when a session does not exist, has expired, or is closing/closed."""


class SessionAccessDeniedError(Exception):
    """Raised when a caller is not authorized to access a session."""


class SessionCleanupError(Exception):
    """Raised when closing a session environment fails (session remains closed)."""


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _generate_session_id() -> str:
    """Generate a cryptographically secure, unpredictable session identifier."""
    return secrets.token_urlsafe(32)


@dataclass
class Session:
    """Represents a single isolated user session with explicit lifecycle state."""
    session_id: str
    env: SQLQueryEnv
    created_at: datetime
    last_activity: datetime
    last_activity_monotonic: float
    user_id: Optional[str] = None
    owner_id: Optional[int] = None
    state: SessionState = SessionState.ACTIVE
    in_flight: int = 0
    cleanup_error: Optional[str] = None
    # Serializes operations within THIS session only (never global)
    lock: Lock = field(default_factory=Lock)
    # Signaled when in_flight reaches 0 during CLOSING transition
    _drain_event: Event = field(default_factory=Event)

    def __post_init__(self) -> None:
        self._drain_event.set()

    def update_activity(self, now_monotonic: Optional[float] = None) -> None:
        """Update wall-clock and monotonic activity timestamps."""
        self.last_activity = datetime.now(timezone.utc)
        self.last_activity_monotonic = (
            now_monotonic if now_monotonic is not None else time.monotonic()
        )

    def is_expired(
        self,
        timeout_seconds: float,
        now_monotonic: Optional[float] = None,
    ) -> bool:
        """Check expiration using monotonic clock (immune to wall-clock jumps)."""
        current = now_monotonic if now_monotonic is not None else time.monotonic()
        return (current - self.last_activity_monotonic) > timeout_seconds


class SessionManager:
    """
    Thread-safe, race-free manager for isolated environment sessions.

    Lock ordering invariant:
    - `self.lock` is a short-lived registry lock protecting `self.sessions`,
      reservation counts, `session.state`, and `session.in_flight`.
    - `self.lock` is NEVER held while running `SQLQueryEnv` operations,
      constructing/closing environments, or waiting for `_drain_event`.
    - `session.lock` is NEVER held while acquiring `self.lock`.
    This guarantees zero deadlocks and full concurrency across distinct sessions.
    """

    def __init__(
        self,
        session_timeout_minutes: int = 30,
        max_sessions: int = 100,
        max_sessions_per_user: int = 10,
        drain_timeout_seconds: float = 30.0,
        persist_metadata: bool = False,
    ):
        self.sessions: Dict[str, Session] = {}
        self.lock = Lock()
        self.session_timeout_minutes = max(1, session_timeout_minutes)
        self.session_timeout_seconds = self.session_timeout_minutes * 60.0
        self.max_sessions = max(1, max_sessions)
        self.max_sessions_per_user = max(1, max_sessions_per_user)
        self.drain_timeout_seconds = max(0.1, drain_timeout_seconds)
        self.persist_metadata = persist_metadata

        # Pending capacity reservations during async/out-of-lock env init
        self._pending_total = 0
        self._pending_per_user: Dict[str, int] = {}

    def _expires_at_utc(self) -> datetime:
        return datetime.now(timezone.utc) + timedelta(seconds=self.session_timeout_seconds)

    def _persist_created(self, session: Session) -> None:
        if not self.persist_metadata or session.owner_id is None:
            return
        from benchmark import persistence as bp
        bp.record_session_created(
            session_id=session.session_id,
            owner_user_id=session.owner_id,
            seed=getattr(session, "seed", 42),
            expires_at=self._expires_at_utc(),
        )

    def _persist_activity(self, session_id: str) -> None:
        if not self.persist_metadata:
            return
        from benchmark import persistence as bp
        bp.record_session_activity(
            session_id=session_id,
            expires_at=self._expires_at_utc(),
        )

    def _persist_closed(self, session_id: str, status: str = "closed", reason: str = "deleted") -> None:
        if not self.persist_metadata:
            return
        from benchmark import persistence as bp
        bp.record_session_closed(session_id=session_id, status=status, reason=reason)

    def _owner_key(self, user_id: Optional[str], owner_id: Optional[int]) -> Optional[str]:
        if owner_id is not None:
            return f"id:{owner_id}"
        if user_id is not None:
            return f"user:{user_id}"
        return None

    def _count_user_sessions_locked(
        self,
        user_id: Optional[str],
        owner_id: Optional[int],
    ) -> int:
        owner_key = self._owner_key(user_id, owner_id)
        if owner_key is None:
            return 0
        active = 0
        for s in self.sessions.values():
            if s.state == SessionState.ACTIVE and self._owner_key(s.user_id, s.owner_id) == owner_key:
                active += 1
        return active + self._pending_per_user.get(owner_key, 0)

    def _reserve_slot_locked(
        self,
        user_id: Optional[str],
        owner_id: Optional[int],
    ) -> Optional[str]:
        """Reserve global and per-user capacity atomically while holding self.lock."""
        total_used = len(self.sessions) + self._pending_total
        if total_used >= self.max_sessions:
            raise SessionLimitExceeded(
                f"Session limit reached ({self.max_sessions}); try again later"
            )
        owner_key = self._owner_key(user_id, owner_id)
        if owner_key is not None:
            user_used = self._count_user_sessions_locked(user_id, owner_id)
            if user_used >= self.max_sessions_per_user:
                raise SessionLimitExceeded(
                    f"Per-user session limit reached ({self.max_sessions_per_user}); delete an unused session first"
                )
            self._pending_per_user[owner_key] = self._pending_per_user.get(owner_key, 0) + 1
        self._pending_total += 1
        return owner_key

    def _release_reservation_locked(self, owner_key: Optional[str]) -> None:
        self._pending_total = max(0, self._pending_total - 1)
        if owner_key is not None:
            remaining = self._pending_per_user.get(owner_key, 0) - 1
            if remaining <= 0:
                self._pending_per_user.pop(owner_key, None)
            else:
                self._pending_per_user[owner_key] = remaining

    def create_session(
        self,
        user_id: Optional[str] = None,
        seed: int = 42,
        owner_id: Optional[int] = None,
    ) -> str:
        """
        Create a new isolated session atomically respecting capacity limits.
        If global capacity is reached, evicts expired sessions once and retries
        before raising SessionLimitExceeded.
        Environment initialization runs outside `self.lock`. If initialization
        fails, the reservation is released and no partial session is registered.
        """
        try:
            with self.lock:
                owner_key = self._reserve_slot_locked(user_id, owner_id)
        except SessionLimitExceeded:
            cleaned = self.cleanup_expired_sessions()
            if cleaned <= 0:
                raise
            with self.lock:
                owner_key = self._reserve_slot_locked(user_id, owner_id)

        env: Optional[SQLQueryEnv] = None
        registered = False
        try:
            env = SQLQueryEnv(seed=seed)
            now_utc = datetime.now(timezone.utc)
            now_mono = time.monotonic()

            with self.lock:
                session_id = _generate_session_id()
                while session_id in self.sessions:
                    session_id = _generate_session_id()

                session = Session(
                    session_id=session_id,
                    env=env,
                    created_at=now_utc,
                    last_activity=now_utc,
                    last_activity_monotonic=now_mono,
                    user_id=user_id,
                    owner_id=owner_id,
                    state=SessionState.ACTIVE,
                )
                session.seed = seed  # metadata only
                self.sessions[session_id] = session
                registered = True
                self._release_reservation_locked(owner_key)

            self._persist_created(session)
            return session_id
        except Exception:
            if not registered:
                with self.lock:
                    self._release_reservation_locked(owner_key)
                if env is not None:
                    try:
                        env.close()
                    except Exception:
                        logger.exception("Failed to close env after session init failure")
            raise

    def _begin_close_locked(self, session_id: str) -> Optional[Session]:
        """
        Transition an ACTIVE session to CLOSING and remove it from the registry.
        Caller must hold `self.lock`, then call `_finalize_close(session)` AFTER
        releasing `self.lock`.
        """
        session = self.sessions.get(session_id)
        if session is None or session.state != SessionState.ACTIVE:
            return None
        session.state = SessionState.CLOSING
        self.sessions.pop(session_id, None)
        if session.in_flight > 0:
            session._drain_event.clear()
        return session

    def _finalize_close(self, session: Session) -> Optional[str]:
        """
        Wait for all in-flight operations to exit, acquire `session.lock`,
        close the environment strictly once, and mark state as CLOSED.
        Returns cleanup error string if closing failed, else None.
        """
        drained = session._drain_event.wait(timeout=self.drain_timeout_seconds)
        if not drained:
            logger.warning(
                "Timed out waiting for %d in-flight operation(s) on session %s; acquiring lock to close",
                session.in_flight,
                session.session_id,
            )

        error_msg: Optional[str] = None
        with session.lock:
            if session.state == SessionState.CLOSED:
                return session.cleanup_error
            try:
                session.env.close()
            except Exception as exc:
                error_msg = str(exc)
                session.cleanup_error = error_msg
                logger.exception(
                    "Failed to close environment for session %s",
                    session.session_id,
                )
            finally:
                session.state = SessionState.CLOSED
        return error_msg

    def _try_acquire_locked(
        self,
        session_id: str,
        owner_check: Optional[Callable[[Session], bool]] = None,
    ) -> tuple[Optional[Session], Optional[Session], bool]:
        """
        Attempt to acquire an ACTIVE session under `self.lock`.
        Returns (acquired_session, expired_session_to_close, access_denied).
        """
        now_mono = time.monotonic()
        session = self.sessions.get(session_id)
        if session is None or session.state != SessionState.ACTIVE:
            return None, None, False

        if session.is_expired(self.session_timeout_seconds, now_mono):
            # Only expire if no active operation is currently holding it
            if session.in_flight == 0:
                expired = self._begin_close_locked(session_id)
                return None, expired, False
            # An in-flight operation is actively using it; do not evict mid-op
            return None, None, False

        if owner_check is not None and not owner_check(session):
            return None, None, True

        session.in_flight += 1
        session._drain_event.clear()
        session.update_activity(now_mono)
        return session, None, False

    @contextmanager
    def use_session(
        self,
        session_id: str,
        owner_check: Optional[Callable[[Session], bool]] = None,
    ) -> Iterator[Session]:
        """
        Safely acquire an isolated session for the duration of an operation.

        Guarantees:
        - Deletion and expiration cannot close `session.env` until this context exits.
        - Concurrent operations on the same session are serialized via `session.lock`.
        - Operations on different sessions proceed concurrently.
        """
        expired_to_close: Optional[Session] = None
        with self.lock:
            session, expired_to_close, access_denied = self._try_acquire_locked(
                session_id, owner_check=owner_check
            )

        if expired_to_close is not None:
            self._finalize_close(expired_to_close)

        if access_denied:
            raise SessionAccessDeniedError("Access to this session is forbidden")

        if session is None:
            raise SessionNotFoundError(f"Session {session_id} not found or expired")

        locked = False
        try:
            session.lock.acquire()
            locked = True

            # Verify session was not transitioned out of ACTIVE while queued
            with self.lock:
                still_active = session.state == SessionState.ACTIVE
                if still_active:
                    session.update_activity()
            if not still_active:
                raise SessionNotFoundError(f"Session {session_id} is closing or closed")

            yield session
        finally:
            if locked:
                session.lock.release()
            persist_act = False
            with self.lock:
                session.in_flight = max(0, session.in_flight - 1)
                if session.state == SessionState.ACTIVE:
                    session.update_activity()
                    persist_act = True
                if session.in_flight == 0:
                    session._drain_event.set()
            if persist_act:
                self._persist_activity(session_id)

    def get_session(self, session_id: str, touch: bool = True) -> Optional[Session]:
        """
        Backward-compatible lookup for an active, non-expired session.
        Pass `touch=False` when checking ownership before refreshing activity.
        Prefer `use_session()` for any operation that touches `session.env`
        so deletion/expiration cannot race with execution.
        """
        expired_to_close: Optional[Session] = None
        with self.lock:
            session = self.sessions.get(session_id)
            if session is None or session.state != SessionState.ACTIVE:
                return None
            now_mono = time.monotonic()
            if session.is_expired(self.session_timeout_seconds, now_mono):
                if session.in_flight == 0:
                    expired_to_close = self._begin_close_locked(session_id)
                return None
            if touch:
                session.update_activity(now_mono)

        if expired_to_close is not None:
            self._finalize_close(expired_to_close)
            return None
        return session

    def delete_session(
        self,
        session_id: str,
        owner_check: Optional[Callable[[Session], bool]] = None,
    ) -> bool:
        """
        Safely delete a session with full lifecycle coordination.

        1. Checks ownership (if provided) before mutating lifecycle.
        2. Marks session CLOSING and removes it from the registry immediately.
        3. Waits for any in-flight operations to drain.
        4. Acquires `session.lock`, closes `session.env` exactly once, marks CLOSED.
        Returns True if the session was deleted, False if not found/already closing.
        """
        with self.lock:
            existing = self.sessions.get(session_id)
            if existing is None or existing.state != SessionState.ACTIVE:
                return False
            if owner_check is not None and not owner_check(existing):
                raise SessionAccessDeniedError("Access to this session is forbidden")
            session = self._begin_close_locked(session_id)

        if session is None:
            return False

        cleanup_error = self._finalize_close(session)
        self._persist_closed(session.session_id, status="closed", reason="deleted")
        if cleanup_error is not None:
            raise SessionCleanupError(f"Session removed but cleanup failed: {cleanup_error}")
        return True

    def cleanup_expired_sessions(self) -> int:
        """
        Safely evict and close expired sessions that have no in-flight operations.
        Never closes an environment while an operation is actively using it.
        Returns the number of expired sessions cleaned up.
        """
        to_close: List[Session] = []
        now_mono = time.monotonic()

        with self.lock:
            expired_ids = [
                sid
                for sid, session in self.sessions.items()
                if (
                    session.state == SessionState.ACTIVE
                    and session.in_flight == 0
                    and session.is_expired(self.session_timeout_seconds, now_mono)
                )
            ]
            for sid in expired_ids:
                session = self._begin_close_locked(sid)
                if session is not None:
                    to_close.append(session)

        for session in to_close:
            self._finalize_close(session)
            self._persist_closed(session.session_id, status="expired", reason="idle_timeout")

        return len(to_close)

    def get_session_count(self) -> int:
        """Get the current number of active sessions."""
        with self.lock:
            return len(self.sessions)

    def get_all_sessions(self) -> Dict[str, Session]:
        """Return a shallow snapshot of active sessions (metadata inspection only)."""
        with self.lock:
            return {
                sid: s
                for sid, s in self.sessions.items()
                if s.state == SessionState.ACTIVE
            }


# Global session manager instance (single-process in-memory registry;
# metadata persisted to `session_records` table)
session_manager = SessionManager(
    session_timeout_minutes=_int_env("SESSION_TIMEOUT_MINUTES", 30),
    max_sessions=_int_env("MAX_SESSIONS", 100),
    max_sessions_per_user=_int_env("MAX_SESSIONS_PER_USER", 10),
    drain_timeout_seconds=float(os.getenv("SESSION_DRAIN_TIMEOUT_SECONDS", "30")),
    persist_metadata=True,
)
