# One image for the API, the worker and the migration task; the command picks the role.
# Build from the repository root:
#   docker build -f infra/docker/app.Dockerfile -t triage-app .
# The worker reads a git ledger from disk. Bake the seeded ones in with:
#   --build-context scenarios=data/scenarios
ARG PYTHON_IMAGE=python:3.12-slim-bookworm

# Empty unless overridden by the build context named above.
FROM scratch AS scenarios

FROM ghcr.io/astral-sh/uv:0.12.23 AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY apps ./apps
COPY packages ./packages
RUN uv sync --frozen --no-dev --all-packages --no-editable
# Alembic is a dev dependency of the workspace; install it here at the locked version.
RUN uv export --frozen --all-packages --all-groups --no-hashes --no-emit-workspace \
      > /tmp/locked.txt \
    && uv pip install --python /opt/venv/bin/python -c /tmp/locked.txt alembic

FROM ${PYTHON_IMAGE}
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin triage
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY alembic.ini ./
COPY infra/postgres/migrations ./infra/postgres/migrations
COPY --from=scenarios / /app/data/scenarios/
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    TRIAGE_DATA_DIR=/app/data LITELLM_LOCAL_MODEL_COST_MAP=True
USER 10001
EXPOSE 8000
CMD ["python", "-m", "api_server", "--host", "0.0.0.0"]
