"""
benchmark/runner.py

Benchmark runner: evaluates multiple LLMs on all SQLBench tasks.
Produces structured JSON results for leaderboard generation.

Design constraints respected:
- 2 vCPU / 8GB RAM: no parallel execution, sequential only
- < 20 min total: max_steps kept low, models limited to HF-hosted small models
- Deterministic: fixed seed, temperature=0.1, same prompt format for all models
"""
import os
import sys
import json
import time
import random
import textwrap
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Any, Optional
from dataclasses import dataclass, field, asdict
from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv
import yaml
import requests

# Load .env FIRST to ensure API key availability
load_dotenv()

# Windows environment variable check
if not os.getenv("OPENROUTER_API_KEY"):
    print("⚠ WARNING: OPENROUTER_API_KEY not found in environment")
    print("Available env vars with 'API' or 'KEY':")
    for key in os.environ.keys():
        if 'API' in key.upper() or 'KEY' in key.upper():
            print(f"  {key}: [REDACTED]")
    print("")

sys.path.insert(0, str(Path(__file__).parent.parent))
from sql_query_env.environment import SQLQueryEnv
from sql_query_env.models import SQLAction
from benchmark.error_taxonomy import ErrorCounts, classify_error
from benchmark.retry import (
    RetryConfig,
    RetryMetrics,
    make_api_request,
    RateLimitError,
    AuthenticationError,
    BillingError,
    TimeoutError,
    ProviderUnavailableError,
    NetworkError,
    InvalidResponseError,
    ProviderError,
)

# ── Rate Limit Protection ───────────────────────────────────────────────────
LAST_REQUEST_TIME = 0
MIN_INTERVAL = 2  # Minimum seconds between requests

def throttle():
    """Global throttling to prevent request bursts."""
    global LAST_REQUEST_TIME
    now = time.time()
    elapsed = now - LAST_REQUEST_TIME
    if elapsed < MIN_INTERVAL:
        time.sleep(MIN_INTERVAL - elapsed)
    LAST_REQUEST_TIME = time.time()

# ── Prompt (identical across all models for fair comparison) ──────────────────
SYSTEM_PROMPT = textwrap.dedent("""
    You are an expert SQL developer. You will be given:
    1. A database schema (CREATE TABLE statements)
    2. A broken SQL query that contains errors
    3. A description of what the correct query should return

    Output ONLY the corrected SQL query — nothing else.
    No explanations, no markdown code blocks, no preamble.
    Only SELECT statements are permitted.
""").strip()

# ── Parallel Execution Configuration ──────────────────────────────────────────
MAX_WORKERS = 5  # Number of parallel tasks per model (safe for API rate limits)


def build_user_prompt(obs) -> str:
    parts = [
        f"## Schema\n{obs.schema_ddl}",
        f"## Task\n{obs.expected_description}",
        f"## Broken query\n{obs.broken_query}",
    ]
    if obs.error_message:
        parts.append(f"## Last error\n{obs.error_message}")
    if obs.previous_attempts:
        parts.append(f"## Previous attempt\n{obs.previous_attempts[-1]}")
    parts.append("Corrected SQL:")
    return "\n\n".join(parts)


def extract_sql(text: str) -> str:
    text = text.strip()
    for fence in ["```sql", "```"]:
        if fence in text.lower():
            start = text.lower().find(fence) + len(fence)
            end = text.find("```", start)
            if end > start:
                return text[start:end].strip()
    lines = [l for l in text.split("\n") if l.strip().upper().startswith("SELECT")]
    return "\n".join(lines).strip() if lines else text


# ── Data structures ───────────────────────────────────────────────────────────

@dataclass
class TaskResult:
    task_id: str
    difficulty: str
    episode_score: float
    steps_taken: int
    solved: bool
    error_category: str
    total_reward: float
    duration_seconds: float
    api_errors: List[str] = field(default_factory=list)
    # Enhanced metrics
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    rate_limit_errors: int = 0
    timeout_errors: int = 0
    auth_errors: int = 0
    provider_errors: int = 0


@dataclass
class ProviderFailure:
    """Structured record for an infrastructure/provider failure (never a SQL result)."""
    model_id: str
    model_name: str
    task_id: str
    difficulty: str
    failure_category: str
    message: str
    retry_attempts: int = 0
    retry_metrics: Dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    step: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ProviderExecutionError(RuntimeError):
    """Raised when an LLM provider call fails and must not be graded as SQL."""

    def __init__(self, failure: ProviderFailure):
        self.failure = failure
        super().__init__(f"{failure.failure_category}: {failure.message}")


def _sanitize_provider_message(message: str) -> str:
    """Sanitize provider error strings so secrets/tokens are never exposed."""
    try:
        from auth import sanitize_error_message
        return sanitize_error_message(message)
    except Exception:
        return "Provider request failed"


def _provider_failure_category(exc: Exception) -> str:
    """Map a provider exception class to a stable failure category."""
    if isinstance(exc, RateLimitError):
        return "rate_limit_exhausted"
    if isinstance(exc, AuthenticationError):
        return "authentication_failure"
    if isinstance(exc, BillingError):
        return "billing_failure"
    if isinstance(exc, ProviderUnavailableError):
        return "provider_unavailable"
    if isinstance(exc, TimeoutError):
        return "timeout_failure"
    if isinstance(exc, NetworkError):
        return "network_failure"
    if isinstance(exc, InvalidResponseError):
        return "invalid_provider_response"
    return "provider_failure"


@dataclass
class ModelResult:
    model_id: str
    model_name: str
    task_results: List[TaskResult] = field(default_factory=list)
    error_counts: ErrorCounts = field(default_factory=ErrorCounts)
    provider_failures: List[ProviderFailure] = field(default_factory=list)

    def score_by_difficulty(self) -> Dict[str, float]:
        by_diff: Dict[str, List[float]] = {}
        for tr in self.task_results:
            by_diff.setdefault(tr.difficulty, []).append(tr.episode_score)
        return {
            diff: round(sum(scores) / len(scores), 3)
            for diff, scores in by_diff.items()
        }

    def average_score(self) -> float:
        if not self.task_results:
            return 0.0
        return round(
            sum(tr.episode_score for tr in self.task_results) / len(self.task_results),
            3,
        )


# ── Runner ────────────────────────────────────────────────────────────────────

class BenchmarkRunner:
    """
    Evaluates multiple models against all benchmark tasks.
    Sequential execution — safe for 2vCPU / 8GB.
    """

    def __init__(
        self,
        config_path: str = "benchmark/models.yaml",
        api_base_url: Optional[str] = None,
        api_key: Optional[str] = None,
    ):
        with open(config_path) as f:
            self.config = yaml.safe_load(f)

        # Use global provider config from YAML
        self.api_base_url = api_base_url or self.config.get("base_url", "https://openrouter.ai/api/v1")
        
        # Load global API key (fallback gateway pattern)
        api_key_env = self.config.get("api_key_env", "OPENROUTER_API_KEY")
        raw_key = os.environ.get(api_key_env, "")
        self.default_api_key = api_key or raw_key.strip()

        if not self.default_api_key:
            from dotenv import load_dotenv
            load_dotenv()
            self.default_api_key = os.environ.get(api_key_env, "").strip()

        # Also check whether any per-model API key is configured
        has_model_key = any(
            bool(os.environ.get(m.get("api_key_env", ""), "").strip())
            for m in self.config.get("models", [])
            if m.get("api_key_env")
        )

        # Fail cleanly only when neither global nor any per-model key is configured.
        # Never print any prefix, suffix, or length of credentials.
        if not self.default_api_key and not has_model_key:
            raise ValueError(f"Missing required environment variable: {api_key_env}")

        print("[DEBUG] credential_configured=true")
        # Don't create shared env — each thread will create its own
        # to avoid SQLite threading issues
        settings = self.config["settings"]
        self.max_steps = int(settings["max_steps_per_episode"])
        self.seed = settings["seed"]
        self.timeout_seconds = float(settings.get("timeout_seconds", 300))
        self.runs_per_task = int(settings.get("runs_per_task", 1))
        if self.runs_per_task != 1:
            raise ValueError(
                f"runs_per_task={self.runs_per_task} is not supported yet by BenchmarkRunner; "
                "set runs_per_task: 1 in benchmark/models.yaml."
            )
        if self.max_steps <= 0:
            raise ValueError("max_steps_per_episode must be a positive integer.")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive.")

        # Flatten task list from config
        self.benchmark_tasks: List[Dict] = []
        for difficulty, task_ids in self.config["benchmark_tasks"].items():
            for task_id in task_ids:
                self.benchmark_tasks.append(
                    {"id": task_id, "difficulty": difficulty}
                )

    def _make_client_config(self, model_cfg: Dict) -> Dict:
        """
        Create HTTP client config for a model.
        Uses optional per-model `api_key_env` and `base_url` when set,
        falling back cleanly to the global gateway key and base URL.
        """
        model_key_env = model_cfg.get("api_key_env")
        model_key = os.environ.get(model_key_env, "").strip() if model_key_env else ""
        resolved_key = model_key or self.default_api_key
        resolved_base_url = model_cfg.get("base_url") or self.api_base_url

        return {
            "base_url": resolved_base_url,
            "api_key": resolved_key,
            "headers": {
                "Authorization": f"Bearer {resolved_key}",
                "Content-Type": "application/json",
            },
        }

    def _run_episode(
        self,
        client_config: Dict,
        model_cfg: Dict,
        task_id: str,
        difficulty: str,
    ) -> TaskResult:
        """Run one episode of one model on one task."""
        # Small delay to avoid rate limits
        time.sleep(0.2)
        
        t0 = time.time()
        deadline = time.monotonic() + self.timeout_seconds
        # Create fresh environment for this task and always close it in finally
        env = SQLQueryEnv(seed=self.seed)
        try:
            obs = env.reset(
                task_id=task_id,
                seed=self.config["settings"]["seed"],
            )
            messages = [{"role": "system", "content": SYSTEM_PROMPT}]

            # Runner cap: never exceed either runner max_steps_per_episode or task max_steps
            task_max_steps = getattr(obs, "max_steps", self.max_steps)
            effective_max_steps = min(
                self.max_steps,
                int(task_max_steps) if isinstance(task_max_steps, (int, float)) and task_max_steps > 0 else self.max_steps,
            )

            episode_score = 0.0
            total_reward = 0.0
            solved = False
            last_error = ""
            last_result = []
            last_query = obs.broken_query
            steps = 0

            api_errors = []
            # Track token usage and error counts
            total_input_tokens = 0
            total_output_tokens = 0
            total_tokens = 0
            total_rate_limit_errors = 0
            total_timeout_errors = 0
            total_auth_errors = 0
            total_provider_errors = 0
            for step in range(effective_max_steps):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    failure = ProviderFailure(
                        model_id=model_cfg.get("id", model_cfg.get("name", "unknown")),
                        model_name=model_cfg.get("name", model_cfg.get("id", "unknown")),
                        task_id=task_id,
                        difficulty=difficulty,
                        failure_category="timeout_failure",
                        message=f"Task exceeded configured timeout_seconds ({self.timeout_seconds:.0f}s)",
                        retry_attempts=0,
                        retry_metrics={},
                        step=step + 1,
                    )
                    print(
                        f"[PROVIDER_FAILURE] {failure.model_name} | {task_id} | "
                        f"Step {step+1} | timeout_failure (wall-clock budget exhausted)"
                    )
                    raise ProviderExecutionError(failure)

                # 1. Apply global throttling
                throttle()

                messages.append({"role": "user", "content": build_user_prompt(obs)})

                # 2. Make API call with retry system (clamped to remaining task budget)
                raw = ""
                remaining_after_throttle = deadline - time.monotonic()
                if remaining_after_throttle <= 0:
                    failure = ProviderFailure(
                        model_id=model_cfg.get("id", model_cfg.get("name", "unknown")),
                        model_name=model_cfg.get("name", model_cfg.get("id", "unknown")),
                        task_id=task_id,
                        difficulty=difficulty,
                        failure_category="timeout_failure",
                        message=f"Task exceeded configured timeout_seconds ({self.timeout_seconds:.0f}s)",
                        retry_attempts=0,
                        retry_metrics={},
                        step=step + 1,
                    )
                    raise ProviderExecutionError(failure)

                retry_config = RetryConfig(
                    max_retries=5,
                    base_delay=1.0,
                    max_delay=60.0,
                    exponential_base=2.0,
                    jitter_factor=0.1,
                    request_timeout=min(30.0, max(1.0, remaining_after_throttle)),
                    respect_retry_after=True,
                )

                try:
                    payload = {
                        "model": model_cfg["model_string"],
                        "messages": messages,
                        "max_tokens": model_cfg.get("max_tokens", 512),
                        "temperature": model_cfg.get("temperature", 0.1),
                    }

                    data, metrics, token_usage = make_api_request(
                        url=f"{client_config['base_url']}/chat/completions",
                        headers=client_config["headers"],
                        payload=payload,
                        config=retry_config,
                        caller_name=model_cfg["name"],
                    )

                    content = data["choices"][0]["message"].get("content")
                    raw = "" if content is None else str(content)

                    # Track token usage
                    total_input_tokens += token_usage["input_tokens"]
                    total_output_tokens += token_usage["output_tokens"]
                    total_tokens += token_usage["total_tokens"]

                    # Track error counts
                    total_rate_limit_errors += metrics.rate_limit_errors
                    total_timeout_errors += metrics.timeout_errors
                    total_auth_errors += metrics.authentication_errors
                    total_provider_errors += metrics.provider_unavailable_errors

                    if metrics.total_attempts > 1:
                        print(f"  [METRICS] {model_cfg['name']} | Attempts: {metrics.total_attempts} | "
                              f"Delay: {metrics.total_delay_seconds:.2f}s | "
                              f"Errors: {metrics.rate_limit_errors} rate limit, "
                              f"{metrics.timeout_errors} timeout, "
                              f"{metrics.provider_unavailable_errors} unavailable")

                except (
                    RateLimitError,
                    AuthenticationError,
                    BillingError,
                    TimeoutError,
                    ProviderUnavailableError,
                    NetworkError,
                    InvalidResponseError,
                    ProviderError,
                ) as exc:
                    retry_metrics = getattr(exc, "retry_metrics", None)
                    metrics_dict = retry_metrics.to_dict() if hasattr(retry_metrics, "to_dict") else {}
                    retry_attempts = int(metrics_dict.get("total_attempts", 0))
                    category = _provider_failure_category(exc)
                    sanitized_msg = _sanitize_provider_message(str(exc))
                    failure = ProviderFailure(
                        model_id=model_cfg.get("id", model_cfg.get("name", "unknown")),
                        model_name=model_cfg.get("name", model_cfg.get("id", "unknown")),
                        task_id=task_id,
                        difficulty=difficulty,
                        failure_category=category,
                        message=sanitized_msg,
                        retry_attempts=retry_attempts,
                        retry_metrics=metrics_dict,
                        step=step + 1,
                    )
                    print(
                        f"[PROVIDER_FAILURE] {failure.model_name} | {task_id} | "
                        f"Step {step+1} | {category} (attempts={retry_attempts})"
                    )
                    raise ProviderExecutionError(failure) from exc

                sql = extract_sql(raw)
                messages.append({"role": "assistant", "content": raw})

                try:
                    action = SQLAction(query=sql)
                    obs, reward, done, info = env.step(action)

                    total_reward += reward.value
                    episode_score = max(0.0, min(1.0, info.get("episode_score", 0.0)))
                    solved = info.get("solved", False)
                    last_error = obs.error_message
                except Exception as e:
                    print(f"      Step {step+1} error: {e}")
                    episode_score = max(0.0, min(1.0, episode_score))
                    solved = False
                    last_error = f"Step error: {str(e)}"
                    continue
                last_result = []  # not exposed directly but grader has it
                last_query = sql
                steps = step + 1

                if done:
                    break
        finally:
            env.close()

        # Classify the final-step error
        error_cat = classify_error(
            error_message=last_error,
            agent_result=last_result,
            expected_result=[],  # grader handles internally
            query=last_query,
            episode_score=episode_score,
        )

        duration = time.time() - t0

        # Simple cost estimation (OpenRouter-style pricing, can be customized)
        # Default: $0.001 per 1K input tokens, $0.002 per 1K output tokens
        cost_usd = (total_input_tokens * 0.001 / 1000) + (total_output_tokens * 0.002 / 1000)

        return TaskResult(
            task_id=task_id,
            difficulty=difficulty,
            episode_score=round(episode_score, 3),
            steps_taken=steps,
            solved=solved,
            error_category=error_cat,
            total_reward=round(total_reward, 3),
            duration_seconds=round(duration, 1),
            api_errors=api_errors,
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            total_tokens=total_tokens,
            cost_usd=round(cost_usd, 6),
            rate_limit_errors=total_rate_limit_errors,
            timeout_errors=total_timeout_errors,
            auth_errors=total_auth_errors,
            provider_errors=total_provider_errors,
        )

    def run(self) -> List[ModelResult]:
        """Run the full benchmark. Returns list of ModelResult objects."""
        models = self.config["models"]
        results: List[ModelResult] = []

        total_episodes = len(models) * len(self.benchmark_tasks)
        episode_num = 0
        wall_start = time.time()

        print(f"\n{'='*64}")
        print(f"  SQLBench-OpenEnv  |  {len(models)} models × {len(self.benchmark_tasks)} tasks")
        print(f"{'='*64}")

        for model_cfg in models:
            model_result = ModelResult(
                model_id=model_cfg["id"],
                model_name=model_cfg["name"],
            )
            client_config = self._make_client_config(model_cfg)

            print(f"\n  Model: {model_cfg['name']}")
            print(f"  {'─'*50}")

            # Sequential execution for rate limit resilience
            # Use parallel only for non-rate-limited scenarios
            use_parallel = False  # Disabled for rate limit safety
            
            if use_parallel:
                # Parallel execution (original approach)
                with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                    futures = {
                        executor.submit(
                            self._run_episode,
                            client_config,
                            model_cfg,
                            task_info["id"],
                            task_info["difficulty"]
                        ): task_info
                        for task_info in self.benchmark_tasks
                    }

                    for future in futures:
                        task_info = futures[future]
                        task_id = task_info["id"]
                        difficulty = task_info["difficulty"]
                        episode_num += 1

                        print(
                            f"  [{episode_num:02d}/{total_episodes}] "
                            f"{task_id:<32} [{difficulty}] ...",
                            end="",
                            flush=True,
                        )

                        try:
                            tr = future.result()
                            model_result.task_results.append(tr)
                            model_result.error_counts.add(tr.error_category)

                            status = "SOLVED" if tr.solved else f"{tr.episode_score:.2f}"
                            print(f" {status} ({tr.duration_seconds:.1f}s)")

                            for err in tr.api_errors:
                                print(f"      ⚠ API error: {err}")

                        except ProviderExecutionError as exc:
                            failure = exc.failure
                            model_result.provider_failures.append(failure)
                            print(
                                f" PROVIDER FAILURE [{failure.failure_category}]: "
                                f"{failure.message}"
                            )
                            continue

                        except Exception as e:
                            error_msg = str(e)
                            print(f" ERROR: {error_msg}")
                            
                            # Categorize error type for better debugging
                            if "401" in error_msg or "402" in error_msg:
                                error_category = "api_error"
                            elif "timeout" in error_msg.lower():
                                error_category = "timeout_error"
                            elif "rate" in error_msg.lower():
                                error_category = "rate_limit_error"
                            else:
                                error_category = "runtime_error"
                            
                            model_result.task_results.append(TaskResult(
                                task_id=task_id,
                                difficulty=difficulty,
                                episode_score=0.0,
                                steps_taken=0,
                                solved=False,
                                error_category=error_category,
                                total_reward=0.0,
                                duration_seconds=0.0,
                                api_errors=[error_msg],
                            ))
            else:
                # Sequential execution (rate limit safe)
                print(f"  [SEQUENTIAL] Running tasks sequentially for rate limit safety")
                for task_info in self.benchmark_tasks:
                    task_id = task_info["id"]
                    difficulty = task_info["difficulty"]
                    episode_num += 1

                    print(
                        f"  [{episode_num:02d}/{total_episodes}] "
                        f"{task_id:<32} [{difficulty}] ...",
                        end="",
                        flush=True,
                    )

                    try:
                        tr = self._run_episode(client_config, model_cfg, task_id, difficulty)
                        model_result.task_results.append(tr)
                        model_result.error_counts.add(tr.error_category)

                        status = "SOLVED" if tr.solved else f"{tr.episode_score:.2f}"
                        print(f" {status} ({tr.duration_seconds:.1f}s)")

                        for err in tr.api_errors:
                            print(f"      ⚠ API error: {err}")

                    except ProviderExecutionError as exc:
                        failure = exc.failure
                        model_result.provider_failures.append(failure)
                        print(
                            f" PROVIDER FAILURE [{failure.failure_category}]: "
                            f"{failure.message}"
                        )
                        continue

                    except Exception as e:
                        error_msg = str(e)
                        print(f" ERROR: {error_msg}")
                        if "401" in error_msg or "402" in error_msg or "auth" in error_msg.lower():
                            error_category = "api_error"
                        elif "timeout" in error_msg.lower():
                            error_category = "timeout_error"
                        elif "rate" in error_msg.lower():
                            error_category = "rate_limit_error"
                        else:
                            error_category = "runtime_error"

                        tr = TaskResult(
                            task_id=task_id,
                            difficulty=difficulty,
                            episode_score=0.0,
                            steps_taken=0,
                            solved=False,
                            error_category=error_category,
                            total_reward=0.0,
                            duration_seconds=0.0,
                            api_errors=[error_msg],
                        )
                        model_result.task_results.append(tr)
                        model_result.error_counts.add(error_category)
                        continue

            results.append(model_result)

        total_time = time.time() - wall_start
        print(f"\n{'='*64}")
        print(f"  Benchmark complete in {total_time:.1f}s")
        print(f"{'='*64}\n")

        return results