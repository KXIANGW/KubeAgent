# KubeAgent developer shortcuts. Cluster targets touch only the kind cluster "kubeagent".
# Python runs through scripts/py: $PYTHON, an active venv/conda env, uv, or python3.
# Environment installation is documented in docs/guide/setup.md, not scripted here.
PY ?= scripts/py

.PHONY: requirements preflight test test-integration test-all lint cluster cluster-up \
	sandbox-image storage netpol init-users serve coordinator brain api pods demo-reset \
	cluster-down clean-all

# Regenerate requirements.txt (pip/conda install) from uv.lock.
requirements:
	uv export --format requirements.txt --no-hashes --all-groups --no-emit-project \
		--output-file requirements.txt

# Stdlib only: works before dependencies are installed.
preflight:
	PYTHONPATH=src python3 -m kubeagent.preflight

# Unit + runtime + API tests (runtime/API tests need PostgreSQL, else skipped).
test:
	$(PY) -m pytest -q -m "not integration"

# Tests against the kind cluster (skipped when it does not exist).
test-integration:
	$(PY) -m pytest -q -m integration

test-all:
	$(PY) -m pytest -q

lint:
	$(PY) -m ruff check src tests experiments

# Cluster, sandbox image, storage, NetworkPolicy and demo accounts in one step.
# Every step is idempotent, so this is also the rebuild after cluster-down or clean-all.
cluster: cluster-up sandbox-image storage netpol init-users

cluster-up:
	scripts/setup_cluster.sh

sandbox-image:
	docker build -t kubeagent-sandbox:0.1.0 -f docker/sandbox.Dockerfile docker
	kind load docker-image kubeagent-sandbox:0.1.0 --name kubeagent

storage:
	scripts/deploy_storage.sh

netpol:
	scripts/apply_network_policy.sh

# Demo accounts; random passwords go to .local/secrets/demo-users.txt (mode 600).
# Existing accounts are kept.
init-users:
	$(PY) -m kubeagent.app init-users

# Trusted API + UI on http://127.0.0.1:8000/ui (Ctrl+C stops it at once).
serve:
	GRADIO_ANALYTICS_ENABLED=False $(PY) -m kubeagent.app serve

# The same roles as separate processes (PROJECT_SPEC 15.1); start each in its own terminal.
# Only one coordinator at a time. Brains can be started more than once.
coordinator:
	$(PY) -m kubeagent.app coordinator

brain:
	$(PY) -m kubeagent.app brain

api:
	GRADIO_ANALYTICS_ENABLED=False $(PY) -m kubeagent.app api

# Sandbox Pods with their Actor and epoch, refreshed every second.
pods:
	watch -n1 kubectl --context kind-kubeagent -n kubeagent-sandbox get pods -o wide \
		-L kubeagent.io/actor,kubeagent.io/epoch

# --- Cleanup, smallest first. Stop `make serve` before any of them. ---

# Erase tasks, conversations, workspaces and sandbox Pods; issue new demo passwords.
# Keeps the cluster and storage deployment.
demo-reset:
	$(PY) -m kubeagent.app reset-demo --yes

# Delete the kind cluster; PostgreSQL/RustFS data in .local/storage is kept.
cluster-down:
	scripts/cleanup_cluster.sh

# Delete the kind cluster, the data in .local/storage and the demo passwords.
# Keeps .env and .local/gvisor.
clean-all:
	scripts/cleanup_cluster.sh --purge-storage
