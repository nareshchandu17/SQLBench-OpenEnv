FROM python:3.11-slim

# Metadata
LABEL description="SQL Query Debugging Environment — OpenEnv"
LABEL openenv="true"
LABEL version="1.1.0"

# Set working directory
WORKDIR /app

# Set PYTHONPATH to include the root directory for module discovery
ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Install system dependencies first (cached layer)
RUN apt-get update && apt-get install -y \
    curl \
    git \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

# Create non-root user BEFORE copying application code
RUN useradd -m -u 1000 appuser

# Copy dependency manifests and application source before installing,
# so the pip layer is cached independently of source changes
COPY --chown=appuser:appuser pyproject.toml requirements.txt uv.lock ./
COPY --chown=appuser:appuser sql_query_env ./sql_query_env
COPY --chown=appuser:appuser server ./server
COPY --chown=appuser:appuser benchmark ./benchmark
COPY --chown=appuser:appuser auth.py bootstrap_admin.py database.py analytics.py \
    logging_config.py performance_monitor.py run_benchmark.py \
    generate_seed_data.py inference.py alembic.ini ./
COPY --chown=appuser:appuser alembic ./alembic

# Install dependencies and the package itself.
# --no-build-isolation: requirements.txt already provides setuptools>=69,
# and the isolated build env cannot import setuptools.buildmeta reliably.
RUN pip install --no-cache-dir -r requirements.txt && \
    pip install --no-cache-dir --no-build-isolation . && \
    rm -rf /root/.cache/pip

# Runtime directories owned by the non-root user. /app itself must be
# writable so SQLite can create/journal benchmark.db at runtime.
RUN chown appuser:appuser /app && \
    mkdir -p /app/logs /app/benchmark_output && \
    chown -R appuser:appuser /app/logs /app/benchmark_output

USER appuser

# Health check — validators will call this
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:7860/health || exit 1

# Expose port (HF Spaces uses 7860)
EXPOSE 7860

# Optimize Python runtime
ENV PYTHONOPTIMIZE=1

# Start the API server using module syntax to ensure proper path discovery
CMD ["python", "-m", "server.app"]
