# KubeAgent developer shortcuts. Cluster targets touch only the kind cluster "kubeagent".
# Python runs through scripts/py: $PYTHON, an active venv/conda env, uv, or python3.
# Environment installation is documented in docs/guide/setup.md, not scripted here.
PY ?= scripts/py

.PHONY: requirements preflight test test-integration test-all lint cluster-up \
	sandbox-image storage netpol cluster-down init-users demo-reset serve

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

cluster-up:
	scripts/setup_cluster.sh

sandbox-image:
	docker build -t kubeagent-sandbox:0.1.0 -f docker/sandbox.Dockerfile docker
	kind load docker-image kubeagent-sandbox:0.1.0 --name kubeagent

storage:
	scripts/deploy_storage.sh

netpol:
	scripts/apply_network_policy.sh

# Keeps host-backed DB/S3 data; scripts/cleanup_cluster.sh --purge-storage erases it.
cluster-down:
	scripts/cleanup_cluster.sh

# Demo accounts; random passwords go to .local/secrets/demo-users.txt (mode 600).
init-users:
	$(PY) -m kubeagent.app init-users

# Erase all Actors, tasks, conversations and workspaces; issue new demo passwords.
# Keeps the cluster and storage deployment. Stop `make serve` first.
demo-reset:
	$(PY) -m kubeagent.app reset-demo --yes

# Trusted API + UI on http://127.0.0.1:8000/ui
serve:
	GRADIO_ANALYTICS_ENABLED=False $(PY) -m kubeagent.app serve
