# syntax=docker/dockerfile:1

# Same base in both stages: the virtualenv's python symlink must resolve in the final image.
ARG PYTHON_IMAGE=python:3.13-slim

# ---------------------------------------------------------------- build
FROM ${PYTHON_IMAGE} AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.10 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app

# Dependencies only, so this layer is rebuilt only when the lockfile changes.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-dev --no-install-project

# Then the app itself, installed into the venv (not linked to /app/src).
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

# ---------------------------------------------------------------- runtime
FROM ${PYTHON_IMAGE} AS runtime

RUN groupadd --system --gid 10001 ledger \
    && useradd --system --uid 10001 --gid ledger --no-create-home --shell /usr/sbin/nologin ledger

WORKDIR /app
# Owned by root and not writable by the app user: the code can't be changed at runtime.
COPY --from=build /app/.venv /app/.venv
COPY alembic.ini ./
COPY migrations ./migrations

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Numeric, so platforms that require a non-root UID can verify it without /etc/passwd.
USER 10001:10001
EXPOSE 8000

# Exec form: uvicorn is PID 1 and receives SIGTERM directly for a graceful shutdown.
# Worker processes: $WEB_CONCURRENCY (uvicorn's default for --workers), else 1.
CMD ["uvicorn", "ledger.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
