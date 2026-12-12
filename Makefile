.PHONY: help setup lint test up down logs ps smoke gen-setup seed live stats gen-reset

help:            ## show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-10s %s\n", $$1, $$2}'

# ---------- Python (uv) ----------
setup:           ## install Python 3.12 + all dependencies into .venv (uses uv.lock)
	uv sync

lint:            ## lint Python code
	uv run ruff check .

test:            ## run Python unit tests
	uv run pytest -q

# ---------- Local platform (Docker) ----------
up:              ## start the local platform
	docker compose up -d

down:            ## stop containers (data in volumes is kept)
	docker compose down

logs:            ## follow container logs
	docker compose logs -f

ps:              ## show running containers
	docker compose ps

smoke:           ## check the lake works through the S3 API
	uv run python scripts/smoke_test_lake.py

# ---------- Sources: data generator ----------
gen-setup:       ## create Postgres schema + Mongo validators/indexes (safe to re-run)
	uv run python -m generator.cli setup

seed:            ## backfill history (resumable). Quick test: make seed DAYS=3
	uv run python -m generator.cli backfill $(if $(DAYS),--days $(DAYS),)

live:            ## keep inserting + updating source data (Ctrl+C to stop)
	uv run python -m generator.cli live

stats:           ## row/document counts and Mongo size
	uv run python -m generator.cli stats

gen-reset:       ## DELETE all generated data (asks for confirmation)
	uv run python -m generator.cli reset