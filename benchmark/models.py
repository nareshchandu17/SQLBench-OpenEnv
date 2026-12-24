"""
benchmark/models.py

SQLAlchemy 2.x ORM models for SQLBench-OpenEnv persistence layer.
Supports both PostgreSQL (production) and SQLite (development/testing).

Note: Never store live Python environments, SQLite connections, locks, or
other runtime objects in database models.
"""

from datetime import datetime, timezone
import json
import uuid

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from database import Base


def _utcnow() -> datetime:
    """Timezone-aware UTC timestamp factory."""
    return datetime.now(timezone.utc)


class User(Base):
    """User authentication model for SQLBench dashboard and API."""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(254), unique=True, index=True, nullable=False)
    username = Column(String(64), unique=True, index=True, nullable=False)
    hashed_password = Column(String(255), nullable=False)

    # User roles & status
    is_admin = Column(Boolean, default=False, nullable=False, index=True)
    is_active = Column(Boolean, default=True, nullable=False, index=True)

    # Timestamps
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)
    last_login = Column(DateTime(timezone=True), nullable=True)

    # API rate limiting metadata
    api_calls_today = Column(Integer, default=0, nullable=False)
    last_api_call_date = Column(DateTime(timezone=True), nullable=True)

    # Relationships (User.id is the internal foreign key)
    benchmark_summaries = relationship("BenchmarkSummary", back_populates="owner")
    benchmark_jobs = relationship("BenchmarkJob", back_populates="owner")
    session_records = relationship(
        "SessionRecord",
        back_populates="owner",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<User id={self.id} username={self.username!r}>"


class BenchmarkSummary(Base):
    """Aggregated summary for each benchmark run."""
    __tablename__ = "benchmark_summaries"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(String(64), unique=True, index=True, nullable=False)
    owner_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Run metadata
    started_at = Column(DateTime(timezone=True), index=True, nullable=True)
    completed_at = Column(DateTime(timezone=True), index=True, nullable=True)
    status = Column(String(32), default="pending", nullable=False, index=True)

    # Configuration snapshot (JSON text)
    models_config = Column(Text, nullable=True)
    tasks_config = Column(Text, nullable=True)
    settings = Column(Text, nullable=True)

    # Aggregated metrics
    total_tasks = Column(Integer, default=0, nullable=False)
    completed_tasks = Column(Integer, default=0, nullable=False)
    average_score = Column(Float, default=0.0, nullable=False)
    total_duration = Column(Float, default=0.0, nullable=False)

    # Error summary (JSON text)
    error_summary = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False, index=True)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    # Relationships
    owner = relationship("User", back_populates="benchmark_summaries")
    runs = relationship(
        "BenchmarkRun",
        back_populates="summary",
        cascade="all, delete-orphan",
    )
    model_performances = relationship(
        "ModelPerformance",
        back_populates="summary",
        cascade="all, delete-orphan",
    )
    jobs = relationship("BenchmarkJob", back_populates="summary")


class BenchmarkRun(Base):
    """Individual benchmark run result for a specific model, task, and trial."""
    __tablename__ = "benchmark_runs"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(
        String(64),
        ForeignKey("benchmark_summaries.run_id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    model_name = Column(String(255), index=True, nullable=False)
    model_id = Column(String(255), index=True, nullable=False)
    task_id = Column(String(128), index=True, nullable=False)
    task_difficulty = Column(String(32), index=True, nullable=False)
    trial_index = Column(Integer, default=0, nullable=False)

    # Performance metrics
    episode_score = Column(Float, default=0.0, nullable=False, index=True)
    total_reward = Column(Float, default=0.0, nullable=False)
    steps_taken = Column(Integer, default=0, nullable=False)
    solved = Column(Boolean, default=False, nullable=False, index=True)

    # Timing & usage metadata
    duration_seconds = Column(Float, default=0.0, nullable=False)
    input_tokens = Column(Integer, default=0, nullable=False)
    output_tokens = Column(Integer, default=0, nullable=False)
    total_tokens = Column(Integer, default=0, nullable=False)
    cost_usd = Column(Float, default=0.0, nullable=False)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False, index=True)

    # Error information
    error_category = Column(String(64), nullable=True, index=True)
    api_errors = Column(Text, nullable=True)  # JSON string of sanitized API errors
    status = Column(String(32), default="completed", nullable=False, index=True)

    # Additional metadata
    extra_data = Column(Text, nullable=True)

    # Relationships
    summary = relationship("BenchmarkSummary", back_populates="runs")

    __table_args__ = (
        Index("idx_benchmark_runs_run_model_task", "run_id", "model_id", "task_id"),
    )


class ModelPerformance(Base):
    """Aggregated model performance per benchmark run for analytics."""
    __tablename__ = "model_performance"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(
        String(64),
        ForeignKey("benchmark_summaries.run_id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    model_name = Column(String(255), index=True, nullable=False)
    model_id = Column(String(255), index=True, nullable=False)

    # Performance metrics for this model in this run
    average_score = Column(Float, default=0.0, nullable=False, index=True)
    tasks_solved = Column(Integer, default=0, nullable=False)
    total_tasks = Column(Integer, default=0, nullable=False)
    completed_tasks = Column(Integer, default=0, nullable=False)
    solve_rate = Column(Float, default=0.0, nullable=False)

    # Timing
    avg_duration = Column(Float, default=0.0, nullable=False)
    total_duration = Column(Float, default=0.0, nullable=False)

    # Difficulty breakdown
    easy_avg = Column(Float, nullable=True)
    medium_avg = Column(Float, nullable=True)
    hard_avg = Column(Float, nullable=True)

    # Token usage & estimated cost
    input_tokens = Column(Integer, default=0, nullable=False)
    output_tokens = Column(Integer, default=0, nullable=False)
    total_tokens = Column(Integer, default=0, nullable=False)
    estimated_cost_usd = Column(Float, default=0.0, nullable=False)

    # Error analysis (JSON distribution)
    error_categories = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False, index=True)

    # Relationships
    summary = relationship("BenchmarkSummary", back_populates="model_performances")

    __table_args__ = (
        UniqueConstraint("run_id", "model_name", name="uq_model_performance_run_model"),
        Index("idx_run_model", "run_id", "model_name", unique=True),
    )


class LeaderboardView(Base):
    """Materialized view table for leaderboard queries (optional optimization)."""
    __tablename__ = "leaderboard_view"

    id = Column(Integer, primary_key=True, index=True)
    model_name = Column(String(255), index=True, nullable=False)
    model_id = Column(String(255), index=True, nullable=False)

    # Performance metrics
    average_score = Column(Float, default=0.0, nullable=False, index=True)
    tasks_solved = Column(Integer, default=0, nullable=False)
    total_tasks = Column(Integer, default=0, nullable=False)

    # Difficulty breakdown
    easy_avg = Column(Float, nullable=True)
    medium_avg = Column(Float, nullable=True)
    hard_avg = Column(Float, nullable=True)

    # Timing
    avg_duration = Column(Float, default=0.0, nullable=False)
    last_updated = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False, index=True)


class BenchmarkJob(Base):
    """Persistent metadata for background benchmark execution jobs."""
    __tablename__ = "benchmark_jobs"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(String(64), unique=True, index=True, nullable=False)
    owner_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    run_id = Column(
        String(64),
        ForeignKey("benchmark_summaries.run_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    status = Column(String(32), default="pending", nullable=False, index=True)
    total_tasks = Column(Integer, default=0, nullable=False)
    completed_tasks = Column(Integer, default=0, nullable=False)
    current_model = Column(String(255), nullable=True)
    current_task = Column(String(255), nullable=True)
    error_message = Column(Text, nullable=True)  # Sanitized error message only

    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False, index=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    failed_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    # Relationships
    owner = relationship("User", back_populates="benchmark_jobs")
    summary = relationship("BenchmarkSummary", back_populates="jobs")


class SessionRecord(Base):
    """
    Persistent metadata record for user sessions.
    Never stores live environments, SQLite connections, locks, or runtime objects.
    """
    __tablename__ = "session_records"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(String(128), unique=True, index=True, nullable=False)
    owner_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seed = Column(Integer, default=42, nullable=False)
    status = Column(String(32), default="active", nullable=False, index=True)

    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False, index=True)
    last_activity_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    termination_reason = Column(String(64), nullable=True)

    # Serializable episode snapshot (never stores live sqlite3 connections/locks)
    current_task_id = Column(String(128), nullable=True, index=True)
    step_count = Column(Integer, default=0, nullable=False)
    done = Column(Boolean, default=False, nullable=False)
    cumulative_reward = Column(Float, default=0.0, nullable=False)
    last_episode_score = Column(Float, default=0.0, nullable=False)

    # Relationships
    owner = relationship("User", back_populates="session_records")


class RevokedToken(Base):
    """Database-backed JWT revocation denylist keyed by token `jti`."""
    __tablename__ = "revoked_tokens"

    jti = Column(String(64), primary_key=True, index=True, nullable=False)
    expires_at = Column(Float, nullable=False, index=True)  # Unix timestamp for fast pruning
    revoked_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)


class LoginAttempt(Base):
    """Database-backed sliding-window login failure log for rate limiting."""
    __tablename__ = "login_attempts"

    id = Column(Integer, primary_key=True, index=True)
    rate_key = Column(String(255), nullable=False, index=True)
    attempted_at = Column(Float, nullable=False, index=True)  # Unix timestamp

    __table_args__ = (
        Index("idx_login_attempts_key_time", "rate_key", "attempted_at"),
    )


# Helper functions for database operations
def create_run_id() -> str:
    """Generate a unique run ID."""
    return str(uuid.uuid4())


def serialize_errors(errors):
    """Serialize error list to JSON string."""
    return json.dumps(errors) if errors else None


def deserialize_errors(error_string):
    """Deserialize JSON string to error list."""
    return json.loads(error_string) if error_string else []


def serialize_extra_data(data):
    """Serialize extra data dict to JSON string."""
    return json.dumps(data) if data else None


def deserialize_extra_data(extra_data_string):
    """Deserialize JSON string to extra data dict."""
    return json.loads(extra_data_string) if extra_data_string else None
