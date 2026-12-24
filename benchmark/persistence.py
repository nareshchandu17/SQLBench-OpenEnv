"""
benchmark/persistence.py

Unified database persistence service shared by BOTH the CLI (`run_benchmark.py`)
and the FastAPI dashboard/API (`server/app.py`).

Design guarantees:
- One short-lived SQLAlchemy session per DB operation (never shared across threads).
- Explicit commit / rollback / guaranteed close; no transactions held across LLM calls.
- Idempotent task-result persistence (updates existing row for same run/model/task/trial).
- Updates the existing BenchmarkSummary row by `run_id` rather than duplicating it.
- Sanitizes config snapshots (strips API keys/secrets) and error messages.
- Computes model & summary aggregates directly from actual persisted TaskResult rows.
- Never stores live Python environments, SQLite connections, locks, or runtime objects.
"""

from collections import defaultdict
from datetime import datetime, timezone
import json
import logging
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import desc
from sqlalchemy.orm import Session

import database
from benchmark.models import (
    BenchmarkJob,
    BenchmarkRun,
    BenchmarkSummary,
    LeaderboardView,
    ModelPerformance,
    SessionRecord,
    serialize_errors,
    serialize_extra_data,
)

logger = logging.getLogger(__name__)

_SECRET_CONFIG_KEYS = (
    "api_key",
    "secret",
    "password",
    "token",
    "authorization",
    "credential",
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _get_session_factory(session_factory: Optional[Callable[[], Session]] = None):
    return session_factory if session_factory is not None else database.SessionLocal


def _sanitize_error(message: Optional[str]) -> Optional[str]:
    if not message:
        return None
    try:
        from auth import sanitize_error_message
        return sanitize_error_message(str(message))
    except Exception:
        return "An internal error occurred"


def sanitize_config_snapshot(value: Any) -> Any:
    """Recursively strip secrets/keys/tokens from config snapshots before persisting."""
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            key_lower = str(k).lower()
            if any(tok in key_lower for tok in _SECRET_CONFIG_KEYS):
                continue
            cleaned[k] = sanitize_config_snapshot(v)
        return cleaned
    if isinstance(value, list):
        return [sanitize_config_snapshot(item) for item in value]
    return value


def _task_result_to_fields(task_result: Any) -> Dict[str, Any]:
    """
    Explicitly extract TaskResult fields without calling `.get()` on dataclasses.
    Supports TaskResult dataclass instances and plain dicts.
    """
    if isinstance(task_result, dict):
        return {
            "task_id": str(task_result["task_id"]),
            "difficulty": str(task_result["difficulty"]),
            "episode_score": float(task_result.get("episode_score", 0.0)),
            "steps_taken": int(task_result.get("steps_taken", 0)),
            "solved": bool(task_result.get("solved", False)),
            "error_category": task_result.get("error_category") or "",
            "total_reward": float(task_result.get("total_reward", 0.0)),
            "duration_seconds": float(task_result.get("duration_seconds", 0.0)),
            "api_errors": list(task_result.get("api_errors") or []),
            "input_tokens": int(task_result.get("input_tokens", 0)),
            "output_tokens": int(task_result.get("output_tokens", 0)),
            "total_tokens": int(task_result.get("total_tokens", 0)),
            "cost_usd": float(task_result.get("cost_usd", 0.0)),
            "rate_limit_errors": int(task_result.get("rate_limit_errors", 0)),
            "timeout_errors": int(task_result.get("timeout_errors", 0)),
            "auth_errors": int(task_result.get("auth_errors", 0)),
            "provider_errors": int(task_result.get("provider_errors", 0)),
        }

    # Explicit attribute extraction for TaskResult dataclass
    if not hasattr(task_result, "episode_score") or not hasattr(task_result, "task_id"):
        raise TypeError(
            f"Expected TaskResult (with task_id and episode_score), got {type(task_result).__name__}"
        )

    return {
        "task_id": str(task_result.task_id),
        "difficulty": str(task_result.difficulty),
        "episode_score": float(task_result.episode_score),
        "steps_taken": int(task_result.steps_taken),
        "solved": bool(task_result.solved),
        "error_category": getattr(task_result, "error_category", "") or "",
        "total_reward": float(task_result.total_reward),
        "duration_seconds": float(task_result.duration_seconds),
        "api_errors": list(getattr(task_result, "api_errors", None) or []),
        "input_tokens": int(getattr(task_result, "input_tokens", 0)),
        "output_tokens": int(getattr(task_result, "output_tokens", 0)),
        "total_tokens": int(getattr(task_result, "total_tokens", 0)),
        "cost_usd": float(getattr(task_result, "cost_usd", 0.0)),
        "rate_limit_errors": int(getattr(task_result, "rate_limit_errors", 0)),
        "timeout_errors": int(getattr(task_result, "timeout_errors", 0)),
        "auth_errors": int(getattr(task_result, "auth_errors", 0)),
        "provider_errors": int(getattr(task_result, "provider_errors", 0)),
    }


def serialize_task_result(task_result: Any, model_id: str, model_name: str) -> Dict[str, Any]:
    """Return a JSON-serializable dict for a TaskResult."""
    fields = _task_result_to_fields(task_result)
    fields["model_id"] = model_id
    fields["model_name"] = model_name
    fields["api_errors"] = [_sanitize_error(e) or "" for e in fields["api_errors"]]
    return fields


# ── Benchmark Summary & Task Persistence ─────────────────────────────────────

def create_benchmark_run_record(
    run_id: str,
    model_configs: List[Dict[str, Any]],
    task_configs: List[Dict[str, Any]],
    settings: Dict[str, Any],
    owner_user_id: Optional[int] = None,
    session_factory: Optional[Callable[[], Session]] = None,
) -> BenchmarkSummary:
    """Create the single initial BenchmarkSummary row with status='running'."""
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        existing = db.query(BenchmarkSummary).filter(BenchmarkSummary.run_id == run_id).first()
        if existing is not None:
            return existing

        total_tasks = len(model_configs) * len(task_configs)
        summary = BenchmarkSummary(
            run_id=run_id,
            owner_user_id=owner_user_id,
            started_at=_utcnow(),
            status="running",
            models_config=serialize_extra_data(sanitize_config_snapshot(model_configs)),
            tasks_config=serialize_extra_data(sanitize_config_snapshot(task_configs)),
            settings=serialize_extra_data(sanitize_config_snapshot(settings)),
            total_tasks=total_tasks,
            completed_tasks=0,
            average_score=0.0,
            total_duration=0.0,
        )
        db.add(summary)
        db.commit()
        db.refresh(summary)
        return summary
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def save_task_result(
    run_id: str,
    model_cfg: Dict[str, Any],
    task_info: Dict[str, Any],
    task_result: Any,
    trial_index: int = 0,
    session_factory: Optional[Callable[[], Session]] = None,
) -> BenchmarkRun:
    """
    Idempotently persist an individual TaskResult to `benchmark_runs`.
    If a row with the same (run_id, model_id, task_id, trial_index) already
    exists, updates it in place instead of inserting a duplicate.
    """
    fields = _task_result_to_fields(task_result)
    model_id = str(model_cfg.get("id") or model_cfg.get("name") or "unknown")
    model_name = str(model_cfg.get("name") or model_id)
    task_id = str(task_info.get("id") or fields["task_id"])
    difficulty = str(task_info.get("difficulty") or fields["difficulty"])
    sanitized_errors = [_sanitize_error(e) or "" for e in fields["api_errors"]]
    extra = {
        "rate_limit_errors": fields["rate_limit_errors"],
        "timeout_errors": fields["timeout_errors"],
        "auth_errors": fields["auth_errors"],
        "provider_errors": fields["provider_errors"],
    }

    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        entry = (
            db.query(BenchmarkRun)
            .filter(
                BenchmarkRun.run_id == run_id,
                BenchmarkRun.model_id == model_id,
                BenchmarkRun.task_id == task_id,
                BenchmarkRun.trial_index == trial_index,
            )
            .first()
        )
        if entry is None:
            entry = BenchmarkRun(
                run_id=run_id,
                model_id=model_id,
                model_name=model_name,
                task_id=task_id,
                task_difficulty=difficulty,
                trial_index=trial_index,
            )
            db.add(entry)

        entry.model_name = model_name
        entry.task_difficulty = difficulty
        entry.episode_score = fields["episode_score"]
        entry.total_reward = fields["total_reward"]
        entry.steps_taken = fields["steps_taken"]
        entry.solved = fields["solved"]
        entry.duration_seconds = fields["duration_seconds"]
        entry.input_tokens = fields["input_tokens"]
        entry.output_tokens = fields["output_tokens"]
        entry.total_tokens = fields["total_tokens"]
        entry.cost_usd = fields["cost_usd"]
        entry.error_category = fields["error_category"]
        entry.api_errors = serialize_errors(sanitized_errors)
        entry.extra_data = serialize_extra_data(extra)
        entry.status = "completed"

        db.commit()
        db.refresh(entry)
        return entry
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def save_model_performances_for_run(
    run_id: str,
    total_tasks_per_model: Optional[int] = None,
    session_factory: Optional[Callable[[], Session]] = None,
) -> List[ModelPerformance]:
    """
    Compute and upsert `ModelPerformance` rows directly from persisted
    `BenchmarkRun` rows for `run_id`. Prevents duplicate rows via upsert.
    """
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        rows = db.query(BenchmarkRun).filter(BenchmarkRun.run_id == run_id).all()
        by_model: Dict[str, List[BenchmarkRun]] = defaultdict(list)
        for row in rows:
            by_model[row.model_name].append(row)

        saved: List[ModelPerformance] = []
        for model_name, model_rows in by_model.items():
            completed = len(model_rows)
            total_tasks = total_tasks_per_model if total_tasks_per_model is not None else completed
            tasks_solved = sum(1 for r in model_rows if r.solved)
            avg_score = sum(r.episode_score for r in model_rows) / completed if completed else 0.0
            solve_rate = tasks_solved / total_tasks if total_tasks > 0 else 0.0
            total_duration = sum(r.duration_seconds for r in model_rows)
            avg_duration = total_duration / completed if completed else 0.0

            diff_buckets: Dict[str, List[float]] = defaultdict(list)
            error_dist: Dict[str, int] = defaultdict(int)
            in_tok = out_tok = tot_tok = 0
            cost = 0.0

            for r in model_rows:
                diff_buckets[str(r.task_difficulty).lower()].append(r.episode_score)
                if r.error_category:
                    error_dist[r.error_category] += 1
                in_tok += r.input_tokens or 0
                out_tok += r.output_tokens or 0
                tot_tok += r.total_tokens or 0
                cost += r.cost_usd or 0.0

            def _diff_avg(key: str) -> Optional[float]:
                vals = diff_buckets.get(key)
                return round(sum(vals) / len(vals), 4) if vals else None

            perf = (
                db.query(ModelPerformance)
                .filter(
                    ModelPerformance.run_id == run_id,
                    ModelPerformance.model_name == model_name,
                )
                .first()
            )
            if perf is None:
                perf = ModelPerformance(
                    run_id=run_id,
                    model_name=model_name,
                    model_id=model_rows[0].model_id,
                )
                db.add(perf)

            perf.model_id = model_rows[0].model_id
            perf.average_score = round(avg_score, 4)
            perf.tasks_solved = tasks_solved
            perf.total_tasks = total_tasks
            perf.completed_tasks = completed
            perf.solve_rate = round(solve_rate, 4)
            perf.avg_duration = round(avg_duration, 4)
            perf.total_duration = round(total_duration, 4)
            perf.easy_avg = _diff_avg("easy")
            perf.medium_avg = _diff_avg("medium")
            perf.hard_avg = _diff_avg("hard")
            perf.input_tokens = in_tok
            perf.output_tokens = out_tok
            perf.total_tokens = tot_tok
            perf.estimated_cost_usd = round(cost, 6)
            perf.error_categories = serialize_extra_data(dict(error_dist))
            saved.append(perf)

        db.commit()
        for perf in saved:
            db.refresh(perf)
        return saved
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def finalize_benchmark_summary(
    run_id: str,
    status: str = "completed",
    error_summary: Optional[Dict[str, Any]] = None,
    session_factory: Optional[Callable[[], Session]] = None,
) -> Optional[BenchmarkSummary]:
    """
    Update the existing BenchmarkSummary row using actual persisted BenchmarkRun
    records. Never inserts a duplicate summary and never marks a failed run completed.
    """
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        summary = db.query(BenchmarkSummary).filter(BenchmarkSummary.run_id == run_id).first()
        if summary is None:
            return None

        rows = db.query(BenchmarkRun).filter(BenchmarkRun.run_id == run_id).all()
        completed = len(rows)
        summary.completed_tasks = completed
        summary.average_score = (
            round(sum(r.episode_score for r in rows) / completed, 4) if completed else 0.0
        )
        summary.total_duration = round(sum(r.duration_seconds for r in rows), 4)
        summary.status = status
        if status == "completed":
            summary.completed_at = _utcnow()
        if error_summary is not None:
            summary.error_summary = serialize_extra_data(sanitize_config_snapshot(error_summary))

        db.commit()
        db.refresh(summary)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    if status == "completed":
        refresh_leaderboard_view(session_factory=session_factory)
    return summary


def refresh_leaderboard_view(
    session_factory: Optional[Callable[[], Session]] = None,
) -> List[LeaderboardView]:
    """
    Explicitly rebuild the `leaderboard_view` projection table from canonical
    `benchmark_runs` rows belonging to completed `benchmark_summaries`.
    """
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        rows = (
            db.query(BenchmarkRun)
            .join(BenchmarkSummary, BenchmarkRun.run_id == BenchmarkSummary.run_id)
            .filter(BenchmarkSummary.status == "completed")
            .all()
        )
        by_model: Dict[str, List[BenchmarkRun]] = defaultdict(list)
        for row in rows:
            by_model[row.model_name].append(row)

        db.query(LeaderboardView).delete()
        now = _utcnow()
        entries: List[LeaderboardView] = []
        for model_name, model_rows in by_model.items():
            total = len(model_rows)
            solved = sum(1 for r in model_rows if r.solved)
            avg_score = sum(r.episode_score for r in model_rows) / total if total else 0.0
            avg_dur = sum(r.duration_seconds for r in model_rows) / total if total else 0.0

            diff_buckets: Dict[str, List[float]] = defaultdict(list)
            for r in model_rows:
                diff_buckets[str(r.task_difficulty).lower()].append(r.episode_score)

            def _diff_avg(key: str) -> Optional[float]:
                vals = diff_buckets.get(key)
                return round(sum(vals) / len(vals), 4) if vals else None

            entry = LeaderboardView(
                model_name=model_name,
                model_id=model_rows[0].model_id,
                average_score=round(avg_score, 4),
                tasks_solved=solved,
                total_tasks=total,
                easy_avg=_diff_avg("easy"),
                medium_avg=_diff_avg("medium"),
                hard_avg=_diff_avg("hard"),
                avg_duration=round(avg_dur, 4),
                last_updated=now,
            )
            db.add(entry)
            entries.append(entry)

        db.commit()
        return entries
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_run_task_results_dicts(
    run_id: str,
    session_factory: Optional[Callable[[], Session]] = None,
) -> List[Dict[str, Any]]:
    """Return persisted task results for a run as JSON-serializable dicts."""
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        rows = (
            db.query(BenchmarkRun)
            .filter(BenchmarkRun.run_id == run_id)
            .order_by(BenchmarkRun.id)
            .all()
        )
        return [
            {
                "model_name": r.model_name,
                "model_id": r.model_id,
                "task_id": r.task_id,
                "difficulty": r.task_difficulty,
                "trial_index": r.trial_index,
                "episode_score": r.episode_score,
                "total_reward": r.total_reward,
                "steps_taken": r.steps_taken,
                "solved": r.solved,
                "duration_seconds": r.duration_seconds,
                "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens,
                "total_tokens": r.total_tokens,
                "cost_usd": r.cost_usd,
                "error_category": r.error_category or "",
                "status": r.status,
            }
            for r in rows
        ]
    finally:
        db.close()


# ── Job Persistence Helpers ──────────────────────────────────────────────────

def create_job_record(
    job_id: str,
    owner_user_id: Optional[int],
    status: str = "pending",
    session_factory: Optional[Callable[[], Session]] = None,
) -> BenchmarkJob:
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        job = BenchmarkJob(
            job_id=job_id,
            owner_user_id=owner_user_id,
            status=status,
            total_tasks=0,
            completed_tasks=0,
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        return job
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def update_job_progress(
    job_id: str,
    *,
    status: Optional[str] = None,
    run_id: Optional[str] = None,
    total_tasks: Optional[int] = None,
    completed_tasks: Optional[int] = None,
    current_model: Optional[str] = None,
    current_task: Optional[str] = None,
    error_message: Optional[str] = None,
    session_factory: Optional[Callable[[], Session]] = None,
) -> Optional[BenchmarkJob]:
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        job = db.query(BenchmarkJob).filter(BenchmarkJob.job_id == job_id).first()
        if job is None:
            return None
        now = _utcnow()
        if status is not None:
            job.status = status
            if status == "running" and job.started_at is None:
                job.started_at = now
            elif status == "completed":
                job.completed_at = now
            elif status in {"failed", "interrupted"}:
                job.failed_at = now
        if run_id is not None:
            job.run_id = run_id
        if total_tasks is not None:
            job.total_tasks = total_tasks
        if completed_tasks is not None:
            job.completed_tasks = completed_tasks
        if current_model is not None:
            job.current_model = current_model
        if current_task is not None:
            job.current_task = current_task
        if error_message is not None:
            job.error_message = _sanitize_error(error_message)
        db.commit()
        db.refresh(job)
        return job
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_job_record(
    job_id: str,
    session_factory: Optional[Callable[[], Session]] = None,
) -> Optional[BenchmarkJob]:
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        return db.query(BenchmarkJob).filter(BenchmarkJob.job_id == job_id).first()
    finally:
        db.close()


def list_job_records(
    owner_user_id: Optional[int] = None,
    is_admin: bool = False,
    limit: int = 100,
    offset: int = 0,
    session_factory: Optional[Callable[[], Session]] = None,
) -> List[BenchmarkJob]:
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        query = db.query(BenchmarkJob).order_by(desc(BenchmarkJob.created_at))
        if not is_admin:
            query = query.filter(BenchmarkJob.owner_user_id == owner_user_id)
        return query.offset(offset).limit(limit).all()
    finally:
        db.close()


def delete_job_record(
    job_id: str,
    session_factory: Optional[Callable[[], Session]] = None,
) -> bool:
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        job = db.query(BenchmarkJob).filter(BenchmarkJob.job_id == job_id).first()
        if job is None:
            return False
        db.delete(job)
        db.commit()
        return True
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def recover_interrupted_jobs(
    session_factory: Optional[Callable[[], Session]] = None,
) -> int:
    """
    Mark jobs left in `pending`/`running` across a server restart as `interrupted`
    and update their associated `running` BenchmarkSummary rows while preserving
    all already-committed BenchmarkRun task results.
    """
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        now = _utcnow()
        stale_jobs = (
            db.query(BenchmarkJob)
            .filter(BenchmarkJob.status.in_(["pending", "running"]))
            .all()
        )
        run_ids = set()
        for job in stale_jobs:
            job.status = "interrupted"
            job.failed_at = now
            job.error_message = "Job interrupted by server restart"
            if job.run_id:
                run_ids.add(job.run_id)

        if run_ids:
            stale_summaries = (
                db.query(BenchmarkSummary)
                .filter(
                    BenchmarkSummary.run_id.in_(run_ids),
                    BenchmarkSummary.status == "running",
                )
                .all()
            )
            for summary in stale_summaries:
                summary.status = "interrupted"

        db.commit()
        return len(stale_jobs)
    except Exception:
        db.rollback()
        logger.exception("Failed to recover interrupted jobs on startup")
        return 0
    finally:
        db.close()


# ── Session Metadata Persistence Helpers ─────────────────────────────────────

def record_session_created(
    session_id: str,
    owner_user_id: Optional[int],
    seed: int,
    expires_at: Optional[datetime] = None,
    session_factory: Optional[Callable[[], Session]] = None,
) -> None:
    if owner_user_id is None:
        return
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        now = _utcnow()
        record = SessionRecord(
            session_id=session_id,
            owner_user_id=owner_user_id,
            seed=seed,
            status="active",
            created_at=now,
            last_activity_at=now,
            expires_at=expires_at,
        )
        db.add(record)
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("Failed to persist session creation metadata for %s", session_id)
    finally:
        db.close()


def record_session_activity(
    session_id: str,
    expires_at: Optional[datetime] = None,
    session_factory: Optional[Callable[[], Session]] = None,
) -> None:
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        record = db.query(SessionRecord).filter(SessionRecord.session_id == session_id).first()
        if record is None or record.status != "active":
            return
        record.last_activity_at = _utcnow()
        if expires_at is not None:
            record.expires_at = expires_at
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("Failed to update session activity metadata for %s", session_id)
    finally:
        db.close()


def record_session_closed(
    session_id: str,
    status: str = "closed",
    reason: str = "deleted",
    session_factory: Optional[Callable[[], Session]] = None,
) -> None:
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        record = db.query(SessionRecord).filter(SessionRecord.session_id == session_id).first()
        if record is None:
            return
        record.status = status
        record.termination_reason = reason
        record.closed_at = _utcnow()
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("Failed to persist session closure metadata for %s", session_id)
    finally:
        db.close()


def record_session_episode_state(
    session_id: str,
    *,
    task_id: Optional[str] = None,
    step_count: int = 0,
    done: bool = False,
    cumulative_reward: float = 0.0,
    last_episode_score: float = 0.0,
    session_factory: Optional[Callable[[], Session]] = None,
) -> None:
    """Persist serializable episode progress on SessionRecord (no runtime objects)."""
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        record = db.query(SessionRecord).filter(SessionRecord.session_id == session_id).first()
        if record is None:
            return
        record.last_activity_at = _utcnow()
        record.current_task_id = task_id
        record.step_count = int(step_count)
        record.done = bool(done)
        record.cumulative_reward = float(cumulative_reward)
        record.last_episode_score = float(last_episode_score)
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("Failed to persist episode state for session %s", session_id)
    finally:
        db.close()


def get_error_taxonomy_from_db(
    session_factory: Optional[Callable[[], Session]] = None,
) -> Optional[Dict[str, Any]]:
    """Aggregate global error rates from completed BenchmarkRun rows in the DB."""
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        rows = (
            db.query(BenchmarkRun.error_category)
            .join(BenchmarkSummary, BenchmarkRun.run_id == BenchmarkSummary.run_id)
            .filter(BenchmarkSummary.status == "completed")
            .all()
        )
        if not rows:
            return None
        total = len(rows)
        counts: Dict[str, int] = defaultdict(int)
        for (cat,) in rows:
            if cat:
                counts[cat] += 1
        rates = {k: round((v / total) * 100.0, 2) for k, v in counts.items()}
        return {"global_error_rates": rates, "total_tasks": total, "source": "database"}
    except Exception:
        return None
    finally:
        db.close()


def get_leaderboard_from_db(
    session_factory: Optional[Callable[[], Session]] = None,
) -> Optional[Dict[str, Any]]:
    """Read leaderboard projection rows directly from the `leaderboard_view` DB table."""
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        rows = db.query(LeaderboardView).order_by(desc(LeaderboardView.average_score)).all()
        if not rows:
            return None
        rankings = [
            {
                "rank": idx,
                "model_id": r.model_id,
                "model_name": r.model_name,
                "easy": r.easy_avg if r.easy_avg is not None else 0.0,
                "medium": r.medium_avg if r.medium_avg is not None else 0.0,
                "hard": r.hard_avg if r.hard_avg is not None else 0.0,
                "average_score": r.average_score,
                "solved_count": r.tasks_solved,
                "total_tasks": r.total_tasks,
            }
            for idx, r in enumerate(rows, 1)
        ]
        latest = max((r.last_updated for r in rows if r.last_updated), default=None)
        return {
            "rankings": rankings,
            "timestamp": latest.isoformat() if latest else None,
            "source": "database",
        }
    except Exception:
        return None
    finally:
        db.close()


def recover_interrupted_sessions(
    session_factory: Optional[Callable[[], Session]] = None,
) -> int:
    """
    Mark sessions left in `active`/`closing` after a server restart as `expired`
    with termination_reason='server_restart'. In-memory environments are not
    restored across restarts.
    """
    factory = _get_session_factory(session_factory)
    db = factory()
    try:
        now = _utcnow()
        stale = (
            db.query(SessionRecord)
            .filter(SessionRecord.status.in_(["active", "closing"]))
            .all()
        )
        for rec in stale:
            rec.status = "expired"
            rec.termination_reason = "server_restart"
            rec.closed_at = now
        db.commit()
        return len(stale)
    except Exception:
        db.rollback()
        logger.exception("Failed to recover interrupted session records on startup")
        return 0
    finally:
        db.close()
