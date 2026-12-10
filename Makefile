.PHONY: dev dev-frontend test test-integration test-frontend test-all lint lint-fix format security migrate migrations-check seed pre-commit docker-up docker-down docker-prod docker-logs smoke help

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

# --- Development ---
dev: ## Start API server in dev mode
	cd app && uvicorn main:app --reload --host 0.0.0.0 --port 8000

dev-frontend: ## Start frontend dev server
	cd frontend && npm run dev

# --- Testing ---
test: ## Run backend unit tests
	pytest app/tests/ -v --tb=short -m "not integration"

test-integration: ## Run integration tests (requires Postgres + Redis)
	pytest app/tests/ -v --tb=short -m integration

test-frontend: ## Run frontend tests
	cd frontend && npm test

test-all: test test-frontend ## Run all unit tests (backend + frontend)

# --- Linting & Formatting ---
lint: ## Run all linters (ruff + eslint)
	ruff check app/
	cd frontend && npm run lint

lint-fix: ## Auto-fix lint issues
	ruff check app/ --fix
	cd frontend && npx eslint . --fix

format: ## Format Python code with ruff
	ruff format app/

# --- Security ---
security: ## Run security scans (bandit + npm audit)
	bandit -r app/ -c pyproject.toml
	cd frontend && npm audit --audit-level=high

# --- Database ---
migrate: ## Run Alembic migrations
	PYTHONPATH=app alembic -c alembic.ini upgrade head

migrations-check: ## Verify migrations: one head, no drift, rollback + round trip (uses DATABASE_URL; DESTROYS data in that DB)
	test "$$(PYTHONPATH=app alembic -c alembic.ini heads | wc -l)" -eq 1
	PYTHONPATH=app alembic -c alembic.ini upgrade head
	PYTHONPATH=app alembic -c alembic.ini check
	PYTHONPATH=app alembic -c alembic.ini downgrade -1
	PYTHONPATH=app alembic -c alembic.ini upgrade head
	PYTHONPATH=app alembic -c alembic.ini downgrade base
	PYTHONPATH=app alembic -c alembic.ini upgrade head
	PYTHONPATH=app alembic -c alembic.ini check

seed: ## Seed database with sample data
	PYTHONPATH=app python seed.py

# --- Pre-commit ---
pre-commit: ## Run pre-commit hooks on all files
	pre-commit run --all-files

# --- Docker ---
docker-up: ## Start dev environment with Docker Compose
	docker compose up -d --build

docker-down: ## Stop Docker Compose services
	docker compose down

docker-prod: ## Start production environment (reads .env.prod; see docs/OPERATIONS.md)
	test -f .env.prod || { echo "Missing .env.prod (see docs/OPERATIONS.md section 2)"; exit 1; }
	docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build

docker-logs: ## Tail Docker Compose logs
	docker compose logs -f

smoke: ## Smoke-test a running stack (needs SMOKE_USERNAME/SMOKE_PASSWORD; SMOKE_BASE_URL defaults to http://localhost:8000)
	python scripts/smoke_test.py
