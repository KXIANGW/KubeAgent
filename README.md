# KubeAgent

**A Fault-Tolerant and Sandboxed Coding Agent Execution Platform on Kubernetes** — a
virtualization course project. Design: [docs/PROJECT_SPEC.md](docs/PROJECT_SPEC.md);
phase plan: [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md); actual progress and
verified evidence: [docs/PROGRESS.md](docs/PROGRESS.md). Agent rules: [AGENTS.md](AGENTS.md).

> Status: see docs/PROGRESS.md for what has actually been verified.

## Prerequisites (verified on the P0 host)

- Ubuntu 24.04, x86_64, Docker Engine with access to the local daemon (user in `docker` group)
- Python 3.12, [uv](https://docs.astral.sh/uv/) 0.13.x, kind v0.33.0, kubectl
- No sudo is required for project work; host-level settings (e.g. inotify limits) are
  an administrator's decision and are only reported by preflight.

## Quickstart (development)

```bash
make preflight     # read-only environment check (stdlib only; works before uv sync)
uv sync            # create .venv from uv.lock
make test          # uv run pytest -q
make lint          # uv run ruff check src tests
```

`make preflight` exits non-zero when P1 (cluster setup) is blocked and prints a reason code,
such as `TOOL_MISSING`, `DOCKER_PERMISSION_DENIED`, `DOCKER_DAEMON_UNAVAILABLE`, or
`KIND_MISSING`. `make preflight` also reports whether the `kubeagent` kind cluster exists
(`CLUSTER_PRESENT` / `CLUSTER_ABSENT`). Add `--json` (`PYTHONPATH=src python3 -m
kubeagent.preflight --json`) for machine-readable output. Preflight never creates, deletes, or
switches clusters or contexts.

## Local cluster (P1, verified on the P0 host)

```bash
make cluster-up        # kind cluster "kubeagent": 1 control-plane + 2 gVisor workers
make sandbox-image     # build + kind load kubeagent-sandbox:0.1.0
make storage           # PostgreSQL + RustFS on the control-plane (secrets in .local/secrets/)
make netpol            # default-deny sandbox + storage ingress policy
make test-integration  # P1 acceptance tests (skipped if the cluster does not exist)
make cluster-down      # delete only the kubeagent cluster; host-backed data is kept
```

The gVisor bundle (`release-20261130.0`, sha512-verified) is downloaded into `.local/gvisor/` and
mounted read-only into the workers via kind `extraMounts`. No host installation or sudo is
required. All commands pass `--context kind-kubeagent` explicitly.

## Configuration

All runtime parameters are in `src/kubeagent/config.py` and are read from `KUBEAGENT_*`
environment variables (see `.env.example`, placeholders only). Hard limits are enforced in
code: at most 5 Actors (default 3), at most 3 sandbox slots (default 2), and 1 task per Actor.
The idle timeout defaults to 60 s. The kube context is pinned to `kind-kubeagent`.

Never commit `.env`, kubeconfigs, credentials, workspace snapshots, or the `.local/` download
directory. These paths are git-ignored.
