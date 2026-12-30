# The eval library would otherwise read .env and send usage telemetry on import.
export DEEPEVAL_DISABLE_DOTENV = 1
export DEEPEVAL_TELEMETRY_OPT_OUT = 1

.PHONY: up down migrate fmt check test test-integration metrics benchmark seed evaluate mutation policy-test worker api chaos eval-record eval-gate ui ui-test demo tf-fmt tf-validate tf-test images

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
	uv run pytest -q -m integration --ignore=evals/chaos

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

chaos:
	uv run pytest -q -m integration evals/chaos

eval-record:
	uv run --env-file .env python evals/record.py $(ARGS)

eval-gate:
	TRIAGE_EVAL_GATE=1 uv run pytest -q evals --ignore=evals/chaos

# Point the console at another API with TRIAGE_API_URL (default http://127.0.0.1:8000).
ui: ui/node_modules
	cd ui && npm run dev

ui-test: ui/node_modules
	cd ui && npm test && npm run build

ui/node_modules: ui/package-lock.json
	cd ui && npm ci
	touch $@

# SCRIPTED demo, no model calls. Needs `make up && make migrate`.
demo:
	uv run python scripts/demo.py

# Offline Terraform checks: the provider is mocked. Nothing here contacts AWS.
tf-fmt:
	terraform -chdir=infra/terraform fmt -check -recursive

tf-validate:
	terraform -chdir=infra/terraform init -backend=false -input=false
	terraform -chdir=infra/terraform validate

tf-test: tf-validate
	terraform -chdir=infra/terraform test

images:
	docker build -f infra/docker/app.Dockerfile -t triage-app --build-context scenarios=data/scenarios .
	docker build -f infra/docker/opa.Dockerfile -t triage-opa .
