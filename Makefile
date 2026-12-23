.PHONY: install fmt lint typecheck test coverage check run diagrams kit-history metrics-history metrics-diff

install:
	uv sync

fmt:
	uv run ruff format src/ tests/ scripts/

lint:
	uv run ruff check src/ tests/ scripts/
	uv run ruff format --check src/ tests/ scripts/

# scripts/ holds the kit's scripts: several repos type-check theirs, so the canon is checked here.
typecheck:
	uv run pyright src/ tests/ scripts/

test:
	uv run pytest tests/ -q
	node --test tests/test_charts.cjs

# The same Python tests, run under coverage. Keeps covered and total lines and
# branches per function in .guardrail/coverage.json (never committed): evidence
# for a refactor, not a target. CI attaches it to each mainline commit as a git
# note, which the hub reads. `scripts/coverage_evidence.py show <file>` prints it.
coverage:
	uv run coverage run -m pytest tests/ -q
	uv run coverage json -q -o .guardrail/coverage-report.json
	uv run python scripts/coverage_evidence.py normalize .guardrail/coverage-report.json \
		--tests "pytest tests/"

# Serve the dashboard against the registry in your XDG config
# ($XDG_CONFIG_HOME/guardrail-hub/config.toml, or ./config.toml, or
# GUARDRAIL_HUB_CONFIG).
run:
	uv run guardrail-hub serve

# Regenerate docs/generated/ (architecture + domain diagrams, index,
# per-component pages) and write the local metrics snapshot to .guardrail/
# (never committed). Note `make test` runs the same tests, so a test run
# rewrites docs/generated/ as a side effect — commit the result if it changed.
diagrams:
	uv run pytest tests/guardrail/ -q

# Record the canonical kit's current state in src/guardrail_hub/kit_history.json,
# so `guardrail-hub upgrade` recognises a repo on this version as on a kit
# version and not as edited. Run after every change under kit/, and commit it.
kit-history:
	uv run python -c "from guardrail_hub import upgrade; print('recorded:', upgrade.record() or 'nothing new')"

# Print the architecture-metrics trend, measured over the newest LIMIT mainline
# commits (default 50; 0 = all) and cached under .guardrail/history/.
# FORMAT=csv|mermaid (default csv).
metrics-history:
	uv run python scripts/metrics_history.py --format $(or $(FORMAT),csv) --limit $(or $(LIMIT),50)

# Measure BASE (default origin/main) and the working tree with the same
# analyzer and show the delta. CHECK=1 enforces the [review] policy exactly as
# PR CI does. A base that cannot be measured compares as empty.
# `set -e` + `trap` so the recipe exits with metrics_diff.py's status, not rm's.
metrics-diff:
	@set -e; base=$$(mktemp); head=$$(mktemp); trap 'rm -f "$$base" "$$head"' EXIT; \
	uv run python scripts/measure.py --rev $(or $(BASE),origin/main) --out "$$base" || echo '{}' > "$$base"; \
	uv run python scripts/measure.py --out "$$head"; \
	uv run python scripts/metrics_diff.py "$$base" "$$head" $(if $(CHECK),--check)

check: lint typecheck test
