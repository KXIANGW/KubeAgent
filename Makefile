# KubeAgent developer shortcuts. All targets are project-scoped and non-destructive.
.PHONY: sync test lint preflight

sync:
	uv sync

test:
	uv run pytest -q

lint:
	uv run ruff check src tests

# Runs with the system python3 (stdlib only), so it works before `uv sync`.
preflight:
	PYTHONPATH=src python3 -m kubeagent.preflight
