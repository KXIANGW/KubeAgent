# KubeAgent

**A Fault-Tolerant and Sandboxed Coding Agent Execution Platform on Kubernetes** — a
virtualization course project. Design: [docs/PROJECT_SPEC.md](docs/PROJECT_SPEC.md);
phase plan: [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md); actual progress and
verified evidence: [docs/PROGRESS.md](docs/PROGRESS.md). Agent rules: [AGENTS.md](AGENTS.md).

> Status (2026-12-06): core MVP P0–P7 verified with the deterministic scripted agent on a
> real kind + gVisor cluster, plus P5b (worker node pause recovery). A live bugfix with
> Gemini (`gemini-3.5-flash-lite`, free tier) was verified once on a fresh workspace. See
> docs/PROGRESS.md for evidence.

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
make storage           # PostgreSQL + RustFS on the control-plane (credentials in .env)
make netpol            # default-deny sandbox + storage ingress policy
make test-integration  # P1 acceptance tests (skipped if the cluster does not exist)
make cluster-down      # delete only the kubeagent cluster; host-backed data is kept
```

The gVisor bundle (`release-20261130.0`, sha512-verified) is downloaded into `.local/gvisor/` and
mounted read-only into the workers via kind `extraMounts`. No host installation or sudo is
required. All commands pass `--context kind-kubeagent` explicitly.

## Configuration

Configuration is split so that a teammate's checkout works after editing two files:

| File | Committed | Holds |
|---|---|---|
| [`config/kubeagent.yaml`](config/kubeagent.yaml) | yes | shared, non-secret settings: **LLM model selection** (`llm.use`), step/rate budgets, capacity, timeouts, storage host ports |
| `.env` (from [`.env.example`](.env.example)) | **no** (git-ignored, 0600) | per-developer secrets: `KUBEAGENT_GOOGLE_API_KEY`, `KUBEAGENT_ANTHROPIC_API_KEY`, storage passwords |

Precedence: `KUBEAGENT_*` environment variables > `.env` > YAML > code defaults
(`src/kubeagent/config.py`). `KUBEAGENT_CONFIG_FILE=/path/other.yaml` selects a personal YAML
without editing the shared one. The loader rejects unknown keys and secrets placed in the YAML.
Hard limits are enforced in code: at most 5 Actors (default 3), at most 3 sandbox slots
(default 2), and 1 task per Actor. The kube context is pinned to `kind-kubeagent`.

```bash
cp .env.example .env && chmod 600 .env   # then paste your API key
uv run python -m kubeagent.config show   # effective settings (secrets masked)
```

`make storage` fills empty storage passwords in `.env` (random) and creates the Kubernetes
Secrets from them; the scripts read ports and names through the same loader
(`python -m kubeagent.config shell`). Changing a storage port needs a cluster recreate.

Never commit `.env`, kubeconfigs, credentials, workspace snapshots, or the `.local/` download
directory. These paths are git-ignored.

## Run the demo (trusted app on the host)

```bash
make cluster-up sandbox-image storage netpol   # once (see "Local cluster")
make init-users    # 3 demo accounts; passwords in .local/secrets/demo-users.txt (0600)
make serve         # http://127.0.0.1:8000/ui  (REST API on the same port)
```

The model is chosen in `config/kubeagent.yaml` (`llm.use`): the default is
`gemini-3.5-flash-lite` (Gemini API free tier; key in `.env` as `KUBEAGENT_GOOGLE_API_KEY`);
alternatives listed there are `gemini-3.1-flash-lite`, `gemini-3.8-flash`, `claude-opus-5-5`
(`KUBEAGENT_ANTHROPIC_API_KEY`) and `scripted` (no key, no network). Usage is bounded by
`agent.max_steps` (LLM calls per task) and a process-wide `llm.requests_per_minute` throttle.
Prompts starting with `[trace:<name>]` still run the deterministic scripted model (used by
the security and fault demos); every task records an `AGENT_MODEL` event naming the model
that actually ran. Free-tier Gemini prompts may be used by Google to improve its products:
only use the bundled demo project. Credentials stay in the trusted app and are never passed
to a sandbox. The five-demo script is in [docs/DEMO.md](docs/DEMO.md).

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
- Live LLM quality: `gemini-3.5-flash-lite` fixed the demo bug on a fresh workspace, but it
  may restate earlier fixes from the Actor's conversation as its own; the tool-call log, not
  the reply text, is the evidence. Free-tier quotas are per Google Cloud project and are
  shown only in AI Studio.
- Not done / deferred: 50 MiB / repeated experiment matrices, OOM stress matrix, full controller-restart reconcile, per-Pod CPU/RAM metrics
  (no metrics-server).

## Cleanup

```bash
make cluster-down                    # deletes only the kind cluster "kubeagent"; data kept
scripts/cleanup_cluster.sh --purge-storage   # ALSO destroys PG/RustFS data - only with explicit intent
```
