.PHONY: setup run test test-unit lint lint-infra format typecheck audit migrate seed smoke-twilio smoke-twilio-live smoke-aws smoke-aws-dry

setup:
	uv sync

run:
	docker compose up --build

# Full suite with coverage; enforces the fail_under threshold in pyproject.toml.
test:
	uv run pytest --cov

# Domain + architecture only (no Docker). Deliberately without --cov: the threshold is
# calibrated for the full suite and this subset would fail it for the wrong reason.
test-unit:
	uv run pytest -m "not integration"

lint:
	uv run ruff format --check .
	uv run ruff check .

# The CloudFormation templates in deploy/, checked against AWS's resource schemas. Offline and
# credential-free, which is why it can run in CI: applying a template needs an admin nobody in
# this repository has. It does not validate everything — MatchingEventTypes is typed as a plain
# array of strings, so a typo there passes here and stops delivery silently. `make smoke-aws`
# after the deploy is what covers that.
lint-infra:
	uv run cfn-lint deploy/*.yaml

format:
	uv run ruff format .
	uv run ruff check --fix .

typecheck:
	uv run mypy

# CVE audit of the dependencies that actually ship. Audits the exported production set
# (matching the Dockerfile's `uv sync --no-dev`), not the local venv: environment mode also
# tries to look up this project itself on PyPI, where it does not exist.
audit:
	uv export --no-dev --no-emit-project --format requirements-txt > .audit-requirements.txt
	uv run pip-audit --strict --requirement .audit-requirements.txt; \
		status=$$?; rm -f .audit-requirements.txt; exit $$status

migrate:
	uv run alembic upgrade head

seed:
	uv run python scripts/seed.py

# Smoke test of the real TwilioSmsProvider (see docs/decisions.md D-019):
# - smoke-twilio: Test Credentials + magic numbers (older accounts only; OneConsole has none).
# - smoke-twilio-live: ONE real send between account numbers (real cost; used at deploy).
smoke-twilio:
	uv run python scripts/twilio_smoke.py

smoke-twilio-live:
	uv run python scripts/twilio_smoke.py --live

# Smoke test of the real AwsSmsProvider against a live AWS account (see docs/decisions.md D-024).
# Uses the simulator numbers: nothing reaches a carrier, and it works inside the sandbox.
# - smoke-aws-dry: the free validation only (DryRun). Sends nothing.
# - smoke-aws: DryRun + a success send + a failure send + waits for the reports on the queue.
smoke-aws-dry:
	uv run python scripts/aws_smoke.py --dry-run-only

smoke-aws:
	uv run python scripts/aws_smoke.py --watch-queue
