# KubeAgent demo guide (five core demos)

Prerequisites: cluster, storage and network policy are up (`make cluster-up sandbox-image
storage netpol`), demo users exist (`make init-users`) and the app runs (`make serve`).
Open http://127.0.0.1:8000/ui in up to three browser windows (one per demo user; passwords
in `.local/secrets/demo-users.txt`). Keep a terminal next to it:

```bash
watch -n1 kubectl --context kind-kubeagent -n kubeagent-sandbox get pods -o wide \
  -L kubeagent.io/actor,kubeagent.io/epoch
```

Everything the UI shows comes from the durable event log; the scripted provider replays a
fixed tool-call trace but every tool really runs in the sandbox. Prompts without the marker
use the live model selected in `config/kubeagent.yaml` (default `gemini-3.5-flash-lite`; key
in `.env`); the `AGENT_MODEL` event shows which one ran. Live bugfix demo: a user whose
workspace still has the seed bug types `The tests in this project fail. Find the bug, fix it,
and make sure all tests pass.` (verified once: 8 LLM calls, about 50 s at 10 requests/min).

| # | Demo | What to do | What to point at | Automated evidence |
|---|---|---|---|---|
| 1 | Coding bugfix | user1: `Fix the failing tests in this project.` | Tool log: run_tests EXECUTION_ERROR (2 failed) → read_file → write_file → run_tests SUCCESS (4 passed); reply | `tests/integration/test_p3_agent.py` |
| 2 | 3 actors / 2 slots | user1, user2, user3 submit at once | user3 status QUEUED (position 1); only 2 Pods in the terminal; user3 starts automatically once an Idle Actor is suspended (60 s) | `tests/api/test_api.py`, `experiments/resource_efficiency.py` |
| 3 | 60 s suspend / resume | wait 60 s after a task finishes, then submit `[trace:run-tests] check again` | lifecycle IDLE → CHECKPOINTING → SUSPENDED, Pod disappears; new request → QUEUED → RESTORING (new Pod name/epoch) → tests still pass (fix survived), conversation continues | `tests/integration/test_p4b_suspend_resume.py` |
| 4 | Policy vs isolation | user2: `[trace:security-probe] run probes` | Security panel: `rm -rf /` POLICY_DENIED (not executed, no exit code); write to `/usr/lib` actually executed → exit 1 (read-only rootfs / permissions); env has no credentials; legitimate `rm -rf scratch` succeeds | `tests/integration/test_p6b_security.py` (full suite incl. network + canaries) |
| 5 | Pod fault recovery | user1: `[trace:slow-bugfix] fix and benchmark`; when the 20 s step starts run `kubectl --context kind-kubeagent -n kubeagent-sandbox delete pod <user1 pod> --wait=false` | Security/fault panel: SANDBOX_LOST_DETECTED, ACTOR_FENCED; lifecycle RECOVERING → QUEUED → RESTORING; new Pod; WORKFLOW_RESUMED at step 4; only the interrupted step and later ones re-run; task SUCCEEDED | `tests/integration/test_p5a_pod_recovery.py`, `experiments/fault_recovery.py` |

Optional (priority enhancement) - worker node pause: with only user1 running
`[trace:slow-bugfix] ...`, find its node (`-o wide`), then `docker pause <that kubeagent-worker>`
(never the control-plane). Expect SANDBOX_SUSPECT (~20 s), NODE_FAILURE_CONFIRMED (~27 s,
Node Lease stale), a new Pod on the other worker, WORKFLOW_RESUMED at step 4, and the old
slot QUARANTINED. Then **always** `docker unpause <node>`: the old Pod's deletion completes,
SLOT_RELEASED (after quarantine) and NODE_RECOVERED follow. Automated:
`tests/integration/test_p5b_node_pause.py` (unpauses in `finally`).

Notes
- Demo 5 timing: the slow step starts right after `write_file` appears in the tool log.
- `kubectl delete pod` (graceful) is the only manual fault injection and targets only the
  project namespace. Do not use `--force --grace-period=0`: a force delete removes the API
  object before the kubelet confirms the container stopped, and the controller treats a
  missing Pod object as gone (known limitation; node-level confirmation is part of P5b).
- After the demo: stop the app (Ctrl-C). Idle sandboxes left by a stopped app are handled by
  the startup reconcile on the next start, or delete them with
  `kubectl --context kind-kubeagent -n kubeagent-sandbox delete pods -l app.kubernetes.io/managed-by=kubeagent`.
