.PHONY: up down migrate fmt check test test-integration metrics benchmark seed evaluate mutation policy-test worker api

up:
	docker compose up -d --wait

down:
	docker compose down

migrate:
	uv run alembic upgrade head

fmt:
	uv run ruff check --fix . && uv run ruff format .

check:
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run pytest -q

test:
	uv run pytest -q

test-integration:
	uv run pytest -q -m integration

metrics:
	uv run pytest -q -m "" --cov=packages --cov=apps --cov-report=term

seed:
	uv run python -m triage_world.seed

benchmark:
	uv run python scripts/benchmark.py

evaluate:
	uv run --env-file .env python scripts/evaluate.py

mutation:
	uv run python scripts/verifier_mutation.py

policy-test:
	docker run --rm -v "$(CURDIR)/packages/policies:/policies:ro" openpolicyagent/opa:1.23.3-static test /policies -v

worker:
	uv run --env-file .env python -m activities.main

api:
	uv run --env-file .env python -m api_server
