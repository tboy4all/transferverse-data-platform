.PHONY: help setup up down logs ps smoke lint test mongo-setup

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

# ---------- Sources ----------
mongo-setup:     ## create Mongo collections + validators + indexes (mongosh via Docker, safe to re-run)
	docker run --rm --env-file .env -v "$(CURDIR)":/work -w /work mongo:8.0 \
		sh -c 'mongosh "$$MONGO_URI" --quiet generator/mongo/setup_collections.js'

# Later steps add: seed / live (generator), extract, dbt-build, dbt-test, tf-plan