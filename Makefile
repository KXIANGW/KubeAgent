# KubeAgent developer shortcuts. All targets are project-scoped and non-destructive.
.PHONY: sync test lint preflight cluster-up storage netpol sandbox-image test-integration cluster-down init-users serve

sync:
	uv sync

test:
	uv run pytest -q tests/unit

test-integration:
	uv run pytest -q tests/integration

lint:
	uv run ruff check src tests

# Runs with the system python3 (stdlib only), so it works before `uv sync`.
preflight:
	PYTHONPATH=src python3 -m kubeagent.preflight

# --- Project kind cluster (only the cluster named "kubeagent" is touched) ---
cluster-up:
	scripts/setup_cluster.sh

sandbox-image:
	docker build -t kubeagent-sandbox:0.1.0 -f docker/sandbox.Dockerfile docker
	kind load docker-image kubeagent-sandbox:0.1.0 --name kubeagent

storage:
	scripts/deploy_storage.sh

netpol:
	scripts/apply_network_policy.sh

# Keeps host-backed DB/S3 data; use scripts/cleanup_cluster.sh --purge-storage to erase it.
cluster-down:
	scripts/cleanup_cluster.sh

# Demo accounts (random passwords -> .local/secrets/demo-users.txt, mode 600).
init-users:
	uv run python -m kubeagent.app init-users

# Trusted API + single-page UI on http://127.0.0.1:8000/ui
serve:
	GRADIO_ANALYTICS_ENABLED=False uv run python -m kubeagent.app serve
