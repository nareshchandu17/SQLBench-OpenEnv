"""
database.py

Production-ready database foundation for SQLBench-OpenEnv.
Supports PostgreSQL (production) and SQLite (development/testing) via SQLAlchemy 2.x.

Environment variables:
  DATABASE_URL       Connection URL (required non-SQLite PostgreSQL URL in production)
  DB_POOL_SIZE       PostgreSQL connection pool size (default: 5)
  DB_MAX_OVERFLOW    PostgreSQL max overflow connections (default: 10)
  DB_POOL_TIMEOUT    Connection checkout / SQLite timeout in seconds (default: 30)
  DB_POOL_RECYCLE    Connection recycle interval in seconds (default: 1800)
  DB_ECHO            Enable SQL echo logging (default: false)
"""

import logging
import os
from contextlib import contextmanager
from typing import Iterator, Optional
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

logger = logging.getLogger(__name__)


def _env_name() -> str:
    return (os.getenv("ENV") or os.getenv("ENVIRONMENT") or "development").lower()


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int_env(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        logger.warning("Invalid integer for %s; using default %d", name, default)
        return default


def redact_database_url(url: str) -> str:
    """Return a log-safe database URL with any password redacted."""
    if not url:
        return "<unset>"
    try:
        parts = urlsplit(url)
        if parts.password is None:
            return url
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        netloc = f"{parts.username or ''}:***@{host}" if parts.username else f"***@{host}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        return "<redacted>"


def is_sqlite_url(url: str) -> bool:
    return url.lower().startswith("sqlite")


def is_sqlite_memory_url(url: str) -> bool:
    lower = url.lower()
    if not lower.startswith("sqlite"):
        return False
    return (
        lower in {"sqlite://", "sqlite:///:memory:"}
        or ":memory:" in lower
        or "mode=memory" in lower
    )


def resolve_database_url(
    database_url: Optional[str] = None,
    env_name: Optional[str] = None,
) -> str:
    """
    Resolve and validate DATABASE_URL.
    Production fails closed if DATABASE_URL is missing or points to SQLite.
    """
    env = (env_name if env_name is not None else _env_name()).lower()
    url = (database_url if database_url is not None else os.getenv("DATABASE_URL", "")).strip()

    if env == "production":
        if not url:
            raise RuntimeError(
                "DATABASE_URL is required in production. "
                "Configure a PostgreSQL connection URL (SQLite fallback is disabled)."
            )
        if is_sqlite_url(url):
            raise RuntimeError(
                "SQLite DATABASE_URL is not allowed in production. "
                "Configure a PostgreSQL connection URL."
            )
    elif not url:
        url = "sqlite:///./benchmark.db"

    # Normalize legacy Heroku/platform scheme and bare postgresql:// to psycopg2
    # (SQLAlchemy 2.1+ defaults bare postgresql:// to psycopg v3, while this
    # project ships psycopg2-binary). Explicit driver URLs are preserved.
    if url.startswith("postgres://"):
        url = "postgresql+psycopg2://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg2://" + url[len("postgresql://"):]

    return url


def _attach_sqlite_pragmas(eng: Engine, is_memory: bool, timeout_seconds: int) -> None:
    """Enable SQLite foreign-key enforcement (and busy_timeout) on every connection."""
    busy_ms = max(1000, timeout_seconds * 1000)

    @event.listens_for(eng, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={busy_ms}")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
        finally:
            cursor.close()


def create_db_engine(
    database_url: Optional[str] = None,
    env_name: Optional[str] = None,
) -> Engine:
    """
    Create a properly configured SQLAlchemy 2.x Engine for SQLite or PostgreSQL.
    Uses StaticPool ONLY for in-memory SQLite test databases.
    """
    url = resolve_database_url(database_url=database_url, env_name=env_name)
    echo = _bool_env("DB_ECHO", False)
    pool_timeout = _int_env("DB_POOL_TIMEOUT", 30, minimum=1)

    if is_sqlite_url(url):
        is_memory = is_sqlite_memory_url(url)
        kwargs = {
            "echo": echo,
            "future": True,
            "connect_args": {
                "check_same_thread": False,
                "timeout": pool_timeout,
            },
        }
        if is_memory:
            kwargs["poolclass"] = StaticPool
        eng = create_engine(url, **kwargs)
        _attach_sqlite_pragmas(eng, is_memory=is_memory, timeout_seconds=pool_timeout)
        return eng

    # PostgreSQL (and other client-server relational backends)
    pool_size = _int_env("DB_POOL_SIZE", 5, minimum=1)
    max_overflow = _int_env("DB_MAX_OVERFLOW", 10, minimum=0)
    pool_recycle = _int_env("DB_POOL_RECYCLE", 1800, minimum=30)

    return create_engine(
        url,
        echo=echo,
        future=True,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_recycle=pool_recycle,
    )


# Module-level configuration (fail closed in production if misconfigured)
DATABASE_URL = resolve_database_url()
engine = create_db_engine(database_url=DATABASE_URL)

# Session factory
SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)

# Base class for ORM models
Base = declarative_base()


def get_db() -> Iterator[Session]:
    """
    FastAPI dependency providing a request-scoped SQLAlchemy session.
    Rolls back on unhandled exceptions and always closes the session.
    """
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional context manager for scripts and background tasks."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def check_db_health(target_engine: Optional[Engine] = None) -> bool:
    """Verify database connectivity without exposing credentials in logs."""
    eng = target_engine or engine
    try:
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.error("Database health check failed for %s: %s", redact_database_url(str(eng.url)), type(exc).__name__)
        return False


def get_current_schema_revision(target_engine: Optional[Engine] = None) -> Optional[str]:
    """Return the current Alembic revision stored in `alembic_version`, or None."""
    eng = target_engine or engine
    try:
        with eng.connect() as conn:
            return conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).scalar()
    except Exception:
        return None


def verify_schema_revision(
    expected_revision: str = "0002_db_auth_session_state",
    target_engine: Optional[Engine] = None,
) -> None:
    """
    Fail closed in production if the database schema is not migrated to the
    expected Alembic revision.
    """
    current = get_current_schema_revision(target_engine=target_engine)
    if current != expected_revision:
        raise RuntimeError(
            f"Database schema revision mismatch (current={current!r}, expected={expected_revision!r}). "
            "Run `alembic upgrade head` before starting the production server."
        )


def dispose_engine(target_engine: Optional[Engine] = None) -> None:
    """Dispose connection pool gracefully during application shutdown."""
    eng = target_engine or engine
    eng.dispose()


def init_db(target_engine: Optional[Engine] = None) -> None:
    """
    Initialize database tables for local development and tests.
    In production, use Alembic migrations (`alembic upgrade head`) instead.
    """
    # Ensure ORM models are registered on Base.metadata before create_all
    import benchmark.models  # noqa: F401

    if _env_name() == "production" and target_engine is None:
        logger.warning(
            "init_db() called in production; run `alembic upgrade head` for schema migrations."
        )
    Base.metadata.create_all(bind=target_engine or engine)
