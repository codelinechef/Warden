# Warden task runner for Linux/CI. Mirrors scripts/tasks.ps1 (use that on Windows).
.PHONY: help sync lint format test test-integration up migrate download parse chunk load chunk-stats ingest down ps logs stats doctor smoke precommit ci-local check-env check-ollama

help:
	@echo "Available commands: sync lint format test test-integration up migrate download parse chunk load chunk-stats ingest down ps logs stats doctor smoke precommit ci-local"

sync:
	uv sync

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff check --fix .
	uv run ruff format .

# Integration/openrouter tests are excluded by addopts in pyproject.toml; -m overrides it.
test:
	uv run pytest

# Spends ~2 OpenRouter free-tier requests per run.
test-integration:
	uv run pytest -m "integration or openrouter"

# Fails if .env is missing or a required key is empty. Never prints values.
REQUIRED_ENV := POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB \
	LITELLM_MASTER_KEY OPENROUTER_API_KEY PLANNER_MODEL PLANNER_FALLBACK_MODEL \
	LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY LANGFUSE_NEXTAUTH_SECRET LANGFUSE_SALT \
	LANGFUSE_ENCRYPTION_KEY LANGFUSE_POSTGRES_PASSWORD LANGFUSE_CLICKHOUSE_PASSWORD \
	LANGFUSE_REDIS_PASSWORD LANGFUSE_MINIO_PASSWORD LANGFUSE_INIT_USER_EMAIL \
	LANGFUSE_INIT_USER_PASSWORD GRAFANA_ADMIN_PASSWORD

check-env:
	@test -f .env || { echo "ERROR: .env not found. Run: cp .env.example .env (then fill in values)"; exit 1; }
	@for k in $(REQUIRED_ENV); do \
		grep -Eq "^[[:space:]]*$$k[[:space:]]*=[[:space:]]*[^[:space:]]" .env \
			|| { echo "ERROR: $$k is missing or empty in .env"; exit 1; }; \
	done

# Ollama runs on the host and is not started by Compose.
check-ollama:
	@curl -fsS --max-time 5 http://127.0.0.1:11434/api/version >/dev/null \
		|| { echo "ERROR: Ollama is not answering at http://127.0.0.1:11434/api/version. It runs on the host and is not started by Compose: start it (ollama serve), then run make up again."; exit 1; }

# After the containers are healthy, doctor checks every published port too.
up: check-env check-ollama
	docker compose up -d --wait
	uv run python scripts/doctor.py

# Apply database migrations up to the latest. Needs the stack up; reads POSTGRES_* from env/.env.
migrate:
	uv run alembic upgrade head

# Download/verify the 10-K corpus from SEC EDGAR. Needs EDGAR_USER_AGENT; ARGS=--refresh.
download:
	uv run python -m warden.ingest.edgar download $(ARGS)

parse:
	uv run python -m warden.ingest.parse

chunk:
	uv run python -m warden.ingest.chunk

# Load data/chunks into Postgres for one allowlisted tenant (config/tenants.toml). Needs migrate.
TENANT ?= firm-a
load:
	uv run python -m warden.ingest.load --tenant $(TENANT)

# Phase 1 chunk-statistics report from Postgres (read-only). `stats` is docker stats.
chunk-stats:
	uv run python -m warden.ingest.stats --tenant $(TENANT)

# Whole Phase 1 pipeline in order; make stops at the first failing step. No logic of its own.
ingest:
	$(MAKE) download
	$(MAKE) parse
	$(MAKE) chunk
	$(MAKE) load TENANT=firm-a
	$(MAKE) chunk-stats TENANT=firm-a

# Volumes are kept on purpose (no -v).
down:
	docker compose down

ps:
	docker compose ps

logs:
	docker compose logs --tail 100

stats:
	docker stats --no-stream

# Exit 0 only if every service is OK. Reads no secrets, calls no models.
doctor:
	uv run python scripts/doctor.py

# Phase 0 smoke test. Spends exactly 1 OpenRouter request; ARGS=--local-only spends none.
smoke:
	uv run python scripts/smoke.py $(ARGS)

# Every pre-commit hook on every file.
precommit:
	uv run pre-commit run --all-files

# What .github/workflows/ci.yml runs, in the same order. Keep the image pin in step with it.
GITLEAKS_IMAGE := ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f
ci-local:
	uv sync --locked
	uv run ruff check .
	uv run ruff format --check .
	uv run pytest
	docker run --rm -v "$(CURDIR):/repo" $(GITLEAKS_IMAGE) git /repo --redact --verbose --exit-code 1
