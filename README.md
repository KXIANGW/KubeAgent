# KubeAgent

**A Fault-Tolerant and Sandboxed Coding Agent Execution Platform on Kubernetes** — a
virtualization course project. Design: [docs/PROJECT_SPEC.md](docs/PROJECT_SPEC.md);
phase plan: [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md); actual progress and
verified evidence: [docs/PROGRESS.md](docs/PROGRESS.md). Agent rules: [AGENTS.md](AGENTS.md).

> Status (2026-12-06): core MVP P0–P7 verified with the deterministic scripted agent on a
> real kind + gVisor cluster, plus P5b (worker node pause recovery). A **live LLM demo has
> not been run** (no API credential on the host). See docs/PROGRESS.md for evidence.

## What it does

- **Actor / Worker separation**: each user has one durable Actor (PostgreSQL); sandbox Pods
  (gVisor) are short-lived workers allocated from a FIFO queue onto 2 (max 3) slots.
- **Stateful suspend / resume**: after 60 s idle the Pod is deleted and the slot released; the
  next request restores the committed workspace + LangGraph state into a clean Pod.
- **Compute multiplexing**: 3 (max 5) Actors share 2 (max 3) slots.
- **Paired recovery points**: after every tool step, exact LangGraph `PostgresSaver`
  checkpoint ID + validated workspace archive in RustFS, committed in one PG transaction.
- **Fault recovery**: Pod watch/relist detects lost sandboxes; exec probes + Node Lease
  detect a frozen worker node (excluded from placement, old slot held until its Pod is
  confirmed gone); lease-epoch fencing rejects stale results/commits; the task resumes from
  the last committed step in a new Pod.
- **Sandbox isolation**: gVisor, non-root, read-only rootfs, drop ALL, no SA token, no
  hostPath, default-deny NetworkPolicy, plus an argv allowlist command policy.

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

## Run the demo (trusted app on the host)

```bash
make cluster-up sandbox-image storage netpol   # once (see "Local cluster")
make init-users    # 3 demo accounts; passwords in .local/secrets/demo-users.txt (0600)
make serve         # http://127.0.0.1:8000/ui  (REST API on the same port)
```

The default LLM provider is `scripted` (deterministic traces, no API key). To use Claude, put
`KUBEAGENT_LLM_PROVIDER=anthropic` and `KUBEAGENT_LLM_API_KEY=...` (or `ANTHROPIC_API_KEY`) in
a local `.env` (git-ignored; default model `claude-opus-5-5`). Credentials stay in the trusted
app and are never passed to a sandbox. The five-demo script is in
[docs/DEMO.md](docs/DEMO.md).

REST API (bearer token from `POST /auth/login`): `GET /actor/me`, `GET /actor/me/events`,
`POST /actor/tasks` (202, or 409 when the Actor is busy), `GET /tasks/{id}`,
`GET /tasks/{id}/events?after=<cursor>`, `GET /health`.

## Tests and experiments

```bash
make test               # unit + runtime + API + integration (integration skipped without cluster)
uv run pytest -q -m "not integration"
uv run python -m experiments.resource_efficiency   # each writes experiments/results/<name>.json
uv run python -m experiments.suspend_resume
uv run python -m experiments.fault_recovery
uv run python -m experiments.sandbox_overhead
uv run --group experiments python -m experiments.report   # plots + results/SUMMARY.md
```

Measured results (2026-12-06): [experiments/results/SUMMARY.md](experiments/results/SUMMARY.md).

## Tested versions

Ubuntu 24.04 x86_64, Docker 28.5.1, kind v0.33.0 (`kindest/node:v1.37.0`), kubectl v1.37.2,
gVisor `release-20261130.0`, PostgreSQL `17.12-alpine`, RustFS `1.0.7`, Python 3.12, uv 0.13.13,
langgraph 1.2.25 + langgraph-checkpoint-postgres 3.2.1, FastAPI 0.165, Gradio 6.33.

## Security assumptions and known limitations

- The trusted app runs on the host with the project kube context; in-cluster deployment of the
  app (image + RBAC) is not done. Demo auth is local-demo grade (fixed accounts, scrypt,
  random bearer tokens).
- The command policy is an application-layer guard, not the isolation boundary; Python that
  is allowed to run can issue arbitrary syscalls, which gVisor, the Pod securityContext and
  NetworkPolicy contain.
- Only committed recovery points are restored: work after the last tool boundary is redone;
  RAM, processes and background jobs are never preserved.
- Single controller, no HA; startup reconcile is minimal and fails closed (unknown Pods/slots
  are quarantined, not reused).
- Node failure is confirmed only from probe failures + a stale Node Lease with the API
  reachable (~27 s for a paused kind worker); arbitrary network partitions are not handled
  as HA. A force-deleted Pod object is treated as gone.
- Not done / deferred: live LLM demo (needs a credential), 50 MiB / repeated
  experiment matrices, OOM stress matrix, full controller-restart reconcile, per-Pod CPU/RAM metrics
  (no metrics-server).

## Cleanup

```bash
make cluster-down                    # deletes only the kind cluster "kubeagent"; data kept
scripts/cleanup_cluster.sh --purge-storage   # ALSO destroys PG/RustFS data - only with explicit intent
```
