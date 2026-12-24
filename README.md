---
title: SQLBench-OpenEnv
emoji: 🦀
colorFrom: indigo
colorTo: blue
sdk: docker
pinned: false
license: mit
short_description: SQL debugging benchmark for evaluating LLM agents
---

# SQLBench-OpenEnv

[![CI](https://github.com/nareshchandu17/SQLBench-OpenEnv/actions/workflows/ci.yml/badge.svg)](https://github.com/nareshchandu17/SQLBench-OpenEnv/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.10%2B-green)](https://python.org)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow)](LICENSE)
[![OpenEnv](https://img.shields.io/badge/OpenEnv-0.1.0-blue)](https://github.com/openenv/openenv)

A reproducible [OpenEnv](https://github.com/openenv/openenv) benchmark for evaluating
large language models on SQL debugging and repair. An agent receives a broken query, a
schema, and a description of the correct result — it must diagnose and fix the fault
within a step budget.

No LLM-as-judge. Grading is fully deterministic: both the agent's query and the
ground-truth are executed against an isolated in-memory SQLite database and the result
sets are compared directly.

---

## Leaderboard (seed=42, 2026-12-24)

| Rank | Model | Easy | Medium | Hard | Avg | Solved |
|---|---|---|---|---|---|---|
| 1 | Particle-1 (Free) | 1.00 | 1.00 | 0.50 | **0.833** | 5/6 |
| 2 | Nemotron 3.5 Lightning (Free) | 1.00 | 1.00 | 0.00 | **0.667** | 4/6 |
| 3 | Gemma 4 26B A4B (Free) | 0.03 | 0.50 | 0.50 | **0.344** | 2/6 |

Reproduce with `python run_benchmark.py`. Full per-task breakdown in
[`benchmark_output/benchmark_results.json`](benchmark_output/benchmark_results.json).
Design decisions and grader rationale in [BENCHMARK_CARD.md](BENCHMARK_CARD.md).

---

## What this is

SQLBench-OpenEnv simulates a task developers face daily: a broken SQL query, a schema,
and a description of what it should return. The agent must diagnose the fault and
produce a working fix.

The environment exposes the standard OpenEnv interface. At each step the agent receives
the schema, the broken query, any error message from its last attempt, and a preview of
its last result. A deterministic grader compares result sets — no subjectivity, no
secondary model calls.

**Why SQL repair, not generation?**
Existing benchmarks (Spider, BIRD) measure generation from scratch. Repair is harder
and more common in production: the developer already has a query, it's broken, and they
need it fixed under time pressure. This benchmark measures that task directly.

---

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.jpg">
  <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.png">
  <img alt="SQLBench-OpenEnv System Architecture" src="assets/architecture-light.png">
</picture>

- **Clients:** LLM agents call the FastAPI server over REST (via OpenRouter); users view the public read-only leaderboard or sign in from the dashboard over HTTP.
- **API & Validation:** FastAPI handles authentication, session ownership, and job lifecycle while Pydantic validates typed `SQLObservation` / `SQLAction` payloads.
- **Isolated Execution:** Each `SQLQueryEnv` session runs against its own in-memory SQLite sandbox (read-only `SELECT` / `WITH` queries enforced).
- **Deterministic Grading & Reward:** Result sets are graded with a multiset row F1 + column schema check, feeding a high-water-mark delta reward back into the episode loop.

---

## Dashboard

**Live demo:** https://huggingface.co/spaces/nareshchandu18/my-openenv

The dashboard loads immediately in **public read-only mode** showing the latest leaderboard,
analytics, and task catalog (with ground-truth queries strictly redacted). Sign in via the
top-right modal to run live benchmarks as an admin or interact with authenticated API sessions.

### Overview & Leaderboard
![SQLBench-OpenEnv Dashboard Overview and Leaderboard](assets/dashboard-leaderboard.jpg)

### Model Performance, Difficulty Analysis & Error Distribution
![SQLBench-OpenEnv Model Performance and Analytics](assets/dashboard-analytics.jpg)

### SQL Benchmark Tasks
![SQLBench-OpenEnv SQL Benchmark Tasks](assets/dashboard-tasks.jpg)

### Run locally

```bash
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
python bootstrap_admin.py --username admin --email admin@example.com
python server.py          # http://localhost:7860
```

---

## Quick start

```bash
git clone https://github.com/nareshchandu17/SQLBench-OpenEnv
cd SQLBench-OpenEnv
pip install -r requirements.txt
cp .env.example .env          # add OpenRouter / per-model API keys
python run_benchmark.py       # writes to benchmark_output/
```

---

## Running benchmarks

```bash
python run_benchmark.py
```

Runs all models configured in `benchmark/models.yaml` against all 6 tasks and writes:

- `benchmark_output/leaderboard.json` — ranked summary
- `benchmark_output/benchmark_results.json` — per-model, per-task detail
- `benchmark_output/error_taxonomy.json` — error category breakdown
- `benchmark_output/metrics.json` — detailed run metrics

Each model in `benchmark/models.yaml` can specify its own `api_key_env` (falling back
automatically to `OPENROUTER_API_KEY` when unset).

---

## Environment design

### Observation and action spaces

**Observation** (`SQLObservation`):

| Field | Type | Description |
|---|---|---|
| `task_id` | str | Current task identifier |
| `schema_ddl` | str | `CREATE TABLE` statements |
| `broken_query` | str | The query to fix |
| `error_message` | str | SQLite error from last attempt, empty if none |
| `expected_description` | str | Natural language description of the correct result |
| `step_count` | int | Steps used so far |
| `max_steps` | int | Step budget |
| `previous_attempts` | list[str] | All queries submitted this episode |
| `last_execution_result` | str or null | First 5 rows of last result |

**Action** (`SQLAction`):

| Field | Type | Description |
|---|---|---|
| `query` | str | A read-only SQL `SELECT` / `WITH` statement |

Only `SELECT` and `WITH` queries are permitted. Destructive operations (`DELETE`, `DROP`, `INSERT`) return an error and consume a step.

### Tasks

| ID | Difficulty | Task max steps | Fault class |
|---|---|---|---|
| `fix_syntax_simple` | easy | 5 | Missing comma in SELECT list |
| `fix_table_name` | easy | 5 | Misspelled table identifier |
| `fix_join_logic` | medium | 8 | Wrong JOIN predicate column |
| `fix_aggregate_logic` | medium | 8 | Wrong GROUP BY / HAVING column |
| `multi_constraint_query` | hard | 10 | Four simultaneous logic errors |
| `ecommerce_supply_chain` | hard | 12 | Triple-join + aggregation filter |

> **Automated runner execution budget:** `benchmark/models.yaml` sets `max_steps_per_episode: 5` as a hard cap across all tasks (so the automated runner allows at most 5 steps even where the environment's task definition permits 8, 10, or 12). That gives `3 × 6 × 5 = 90` maximum **logical model-step slots** — each logical step can perform up to 5 HTTP attempts under retry (`max_retries=5`), up to 450 HTTP requests worst-case. Each task also enforces a `timeout_seconds: 300` wall-clock timeout, and `runs_per_task` currently supports `1` (other values fail fast with a `ValueError`).

Full task descriptions, grader design, and design decisions in
[BENCHMARK_CARD.md](BENCHMARK_CARD.md).

### Reward function

State scoring (`graders.py`) and step reward (`reward.py`) are strictly
separated. The grader scores each query's result against ground truth in
$[0, 1]$ using multiset row/column F1 (preserving column schema even on
0-row results); the reward pays out **only net new progress** past a
monotonic high-water mark:

```
R = (H_t - H_{t-1})     # progress delta — telescopes to <= 1.0 per episode
  - 0.02                # per-step latency penalty
  - 0.05 / 0.15         # SQL error / security-blocked query
  + 0.10                # solve bonus (once, on exact correctness)
  + <= 0.10             # efficiency bonus (solved medium/hard only)
```

Because progress deltas telescope, repeating or oscillating queries earns
zero progress — reward hacking is mathematically dominated by solving.

### Use the environment directly

```python
from sql_query_env.environment import SQLQueryEnv
from sql_query_env.models import SQLAction

env = SQLQueryEnv(seed=42)

obs = env.reset(task_id="fix_join_logic")
print(obs.schema_ddl)
print(obs.broken_query)
print(obs.expected_description)

action = SQLAction(query="""
    SELECT c.customer_name, p.product, p.amount
    FROM customers c
    JOIN purchases p ON c.customer_id = p.customer_id
    WHERE p.amount > 500
""")

obs, reward, done, info = env.step(action)
print(f"Score: {info['episode_score']:.3f}  Solved: {info['solved']}")
print(f"Reward: {reward.value:.3f}  Breakdown: {reward.breakdown}")
```

---

## HTTP API & security

### Public read-only endpoints

```bash
# Health check
curl https://nareshchandu18-my-openenv.hf.space/health

# Public leaderboard
curl https://nareshchandu18-my-openenv.hf.space/api/leaderboard

# Public task catalog (ground truth redacted)
curl https://nareshchandu18-my-openenv.hf.space/api/tasks

# Protected: create an isolated RL session (requires Bearer token or cookie)
curl -X POST https://nareshchandu18-my-openenv.hf.space/session/create \
  -H "Authorization: Bearer <TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{}'

# Legacy JSON aliases
curl https://nareshchandu18-my-openenv.hf.space/leaderboard
curl https://nareshchandu18-my-openenv.hf.space/tasks
```

### Authentication & admin bootstrap

- **Browser dashboard:** Uses `HttpOnly` JWT cookies (`sqlbench_access_token`) with double-submit CSRF protection (`sqlbench_csrf_token` cookie + `X-CSRF-Token` header) and `Origin` validation against `ALLOWED_ORIGINS`. Cookies set `Secure=true` automatically when `ENV=production`.
- **Programmatic API clients:** Pass the JWT returned by `POST /auth/login` as `Authorization: Bearer <token>`.
- **Fail-closed secret:** `SECRET_KEY` must be at least 32 characters outside `ENV=test`.
- **No default admin credentials:** `ALLOW_DEFAULT_ADMIN` is disabled by default.

On a fresh database, create the first administrator with the one-time CLI bootstrap command:

```bash
python bootstrap_admin.py --username admin --email admin@example.com
```

You will be prompted securely for a password (minimum 8 characters). Duplicate administrator creation is blocked automatically.

For non-interactive deployments (reading from a secret manager via stdin):

```bash
printf '%s\n' "$ADMIN_PASSWORD" | python bootstrap_admin.py \
  --username admin --email admin@example.com --password-stdin
```

### Auth & job API endpoints

| Endpoint | Access | Notes |
|---|---|---|
| `POST /auth/login` | Public (rate-limited) | Sets HttpOnly JWT + CSRF cookies and returns Bearer token |
| `POST /auth/logout` | Authenticated / cookie | Revokes JWT (`jti`) and clears auth/CSRF cookies |
| `GET /auth/me` | Authenticated | Returns current user profile and role (`admin` / `user`) |
| `POST /auth/register` | Admin only | Creates a regular `user` account (no self-assigned admin) |
| `POST /auth/change-password` | Authenticated | Updates password and revokes current token |
| `POST /run-benchmark` | Admin only | Launches benchmark job and records creator ownership |
| `GET /jobs` | Authenticated | Returns `{"jobs": {...}}` scoped to owner (or all for admin) |
| `GET /status/{job_id}` | Owner or admin | Returns sanitized job status (`404` if inaccessible) |
| `GET /results/{job_id}` | Owner or admin | Returns job results (`404` if inaccessible) |
| `DELETE /jobs/{job_id}` | Owner or admin | Deletes non-running job (`404` if inaccessible) |

### Session isolation & lifecycle

Each session created via `POST /session/create` gets an independent `SQLQueryEnv` instance and its own in-memory SQLite database, identified by a cryptographically secure token (`secrets.token_urlsafe(32)`) and bound to the authenticated caller's `owner_id`.

| Endpoint | Access | Notes |
|---|---|---|
| `POST /session/create` | Authenticated | Creates an isolated session (enforces `MAX_SESSIONS` and `MAX_SESSIONS_PER_USER`) |
| `POST /session/{id}/reset` | Owner or admin | Resets only this session (`404` if inaccessible/expired/closing) |
| `POST /session/{id}/step` | Owner or admin | Serialized per session; independent sessions run concurrently |
| `GET /session/{id}/state` | Owner or admin | Returns public state (ground truth excluded) |
| `DELETE /session/{id}` | Owner or admin | Transitions `ACTIVE → CLOSING → CLOSED`, drains in-flight ops, closes once |
| `GET /sessions` | Authenticated | Own active sessions for users; all for admins |

- **Lifecycle & expiration:** Expiration uses a monotonic clock (`SESSION_TIMEOUT_MINUTES`, default `30`). Both manual deletion and periodic cleanup mark the session `CLOSING`, remove it from the active registry, wait for in-flight operations to finish, and close the environment strictly once.
- **Process model & restarts:** Live sessions reside in process memory (single application worker process). Restarting the server clears active sessions and marks them interrupted in database metadata.

### Legacy global endpoints

The shared global environment endpoints (`POST /reset`, `POST /step`, `GET /state`) are **disabled by default in production** (`ENV=production`) and restricted to admins when explicitly enabled with `ENABLE_LEGACY_GLOBAL_ENDPOINTS=true` in development. Use the isolated session-based API above instead.

---

## Database & migrations (Alembic)

- **Production:** Set `DATABASE_URL` to a PostgreSQL URL (`postgresql://...`). Production fails closed if `DATABASE_URL` is missing or points to SQLite.
- **Development / Testing:** Defaults to file-backed SQLite (`sqlite:///./benchmark.db`) with foreign-key enforcement (`PRAGMA foreign_keys=ON`) and WAL mode. `StaticPool` is used only for in-memory SQLite test databases.
- **Pool settings:** `DB_POOL_SIZE` (`5`), `DB_MAX_OVERFLOW` (`10`), `DB_POOL_TIMEOUT` (`30`), `DB_POOL_RECYCLE` (`1800`), `DB_ECHO` (`false`).

Run migrations once during deployment (not concurrently across workers):

```bash
alembic upgrade head
alembic current
alembic history
alembic revision --autogenerate -m "migration_description"
```

The initial migration (`0001_initial_schema`) is safe for both fresh databases and existing legacy SQLite installations — it never drops existing tables or deletes rows.

---

## Docker

Production mode (`ENV=production`) **requires PostgreSQL via `DATABASE_URL`** and verifies
that Alembic migrations are at `head` before serving traffic. Run migrations once as a
deployment step before starting the server container:

```bash
# 1. Build the image
docker build -t sql-query-env .

# 2. Apply database migrations once against PostgreSQL (not per worker)
docker run --rm \
  -e ENV=production \
  -e DATABASE_URL="postgresql+psycopg2://USER:PASSWORD@HOST:5432/DATABASE" \
  sql-query-env alembic upgrade head

# 3. Start the production server
docker run -d --name sqlbench -p 7860:7860 \
  -e ENV=production \
  -e DATABASE_URL="postgresql+psycopg2://USER:PASSWORD@HOST:5432/DATABASE" \
  -e SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')" \
  -e ALLOWED_ORIGINS="https://your-dashboard.example.com" \
  -e OPENROUTER_API_KEY="sk-or-v1-..." \
  sql-query-env
```

> **Per-model keys:** You can also pass `GLM_FREE_API_KEY`, `NEMOTRON_FREE_API_KEY`, and
> `GEMMA4_FREE_API_KEY` instead of (or alongside) `OPENROUTER_API_KEY`.
>
> **Local container without PostgreSQL:** Use `-e ENV=development` (omits the PostgreSQL
> requirement and stores application state in container-local SQLite).
>
> **Verification note:** The Docker image build is verified; running the full
> production container against a live PostgreSQL instance should be verified in your
> target deployment environment (or via `docker-compose.postgres.yml` in CI).

To bootstrap the first admin inside a running container:

```bash
docker exec -it sqlbench python bootstrap_admin.py --username admin --email admin@example.com
```

---

## Repository structure

```
sql-query-env/
├── README.md
├── BENCHMARK_CARD.md         Task definitions, grader design, design decisions
├── openenv.yaml              OpenEnv spec metadata
├── Dockerfile
├── docker-compose.postgres.yml
├── requirements.txt
├── alembic.ini
├── run_benchmark.py
├── bootstrap_admin.py
├── server.py                 FastAPI dashboard server entrypoint
├── assets/                   Dashboard screenshots and architecture diagrams
├── alembic/                  Database migrations
│
├── sql_query_env/
│   ├── environment.py        SQLQueryEnv — reset / step / state
│   ├── models.py             Pydantic observation / action / reward types
│   ├── tasks.py              Task definitions (schema, broken query, ground truth)
│   ├── graders.py            Deterministic graders
│   ├── database.py           SQLite manager (setup, execute, teardown)
│   ├── security.py           Read-only SQL validation
│   └── reward.py             Step reward function
│
├── benchmark/
│   ├── models.yaml           Model registry
│   ├── runner.py             Multi-model evaluation loop
│   ├── leaderboard.py        Leaderboard + error taxonomy generation
│   └── error_taxonomy.py     Error classification
│
├── tests/                    Unit, integration, authz, session & grader tests
│
└── benchmark_output/
    ├── leaderboard.json
    ├── benchmark_results.json
    ├── error_taxonomy.json
    └── metrics.json
```

## Infrastructure

- CPU-only, ≤ 2 vCPU, ≤ 8 GB RAM
- No GPU required
- Application persistence via PostgreSQL (production) or SQLite (local/dev); isolated in-memory SQLite per benchmark session
- API calls only in `run_benchmark.py` / admin benchmark runs (via OpenRouter)

---

## Honest limitations

- **Small task suite:** The benchmark currently includes 6 curated SQL repair tasks (2 easy, 2 medium, 2 hard). That is enough to validate the grading/RL loop and compare models cleanly, but not large enough to be a statistically exhaustive leaderboard on its own.
- **Free-tier provider volatility:** Default `:free` OpenRouter models share global rate limits (`429`) and can be deprecated (`404`) by upstream providers outside this repository's control.
- **Single-node runtime state:** Live Python `SQLQueryEnv` sessions and in-memory SQLite sandboxes live in a single server process. Session metadata is persisted to the database, but restarting the server marks active sessions and running jobs as interrupted rather than resuming them.
- **SQLite dialect only:** Benchmark execution sandboxes use SQLite. Dialect-specific features from PostgreSQL, MySQL, or BigQuery are not evaluated.
- **Single-page dashboard UI:** The web UI is intentionally a single page with a sign-in modal. Session management, job history, user management, and password changes are exposed as authenticated JSON API routes rather than separate UI pages.
- **No concurrent benchmark queue:** `POST /run-benchmark` is admin-only to protect API quotas, and there is no distributed worker queue (e.g., Celery/Redis) for high-volume multi-user benchmark execution.
- **Local PostgreSQL test coverage:** The 3 PostgreSQL integration tests are skipped in local SQLite-only runs and require a running PostgreSQL instance (e.g., via `docker-compose.postgres.yml` or CI).

---

## Future improvements

- **Single-flight / queued benchmark runs:** Limit concurrent live runs per provider key and queue overflow requests to avoid overlapping `429` rate-limit errors.
- **Bring Your Own Key (BYOK):** Let authenticated users supply their own API key for isolated live runs (in-memory only, never persisted or logged).
- **Larger, multi-dialect task suite:** Expand from 6 tasks to 30–50+ repair scenarios across more fault classes (CTEs, window functions, NULL semantics, correlated subqueries) and optional PostgreSQL/DuckDB execution backends.
- **Dedicated UI views:** Add tabbed views for interactive RL session stepping, persisted job history/logs, and admin user management on top of the existing API routes.
- **Provider fallback & quota telemetry:** Automatically fall back across configured models on sustained `429`/`5xx` errors and surface clear per-task rate-limit badges in the dashboard.
- **Multi-trial variance reporting:** Run `runs_per_task >= 3` by default to tighten 95% confidence intervals once higher-quota provider keys are configured.
- **Automated PostgreSQL production deployment:** Wire a managed PostgreSQL instance for durable production persistence instead of container-local SQLite.

---

## License

MIT. See [LICENSE](LICENSE).

---

## Related work

- [OpenEnv](https://github.com/openenv/openenv) — the RL environment framework this builds on
- [Spider](https://yale-lily.github.io/spider) — text-to-SQL benchmark (generation, not repair)
- [BIRD](https://bird-bench.github.io) — large-scale text-to-SQL benchmark
- [HELM](https://crfm.stanford.edu/helm/) — holistic LLM evaluation
- [LM Evaluation Harness](https://github.com/EleutherAI/lm-evaluation-harness) — EleutherAI evaluation suite
