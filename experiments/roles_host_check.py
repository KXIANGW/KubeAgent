"""Check of the split roles on the real kind cluster: host mode (T2) or in-cluster (T3).

Host mode starts the coordinator, the brain and the API as three separate processes;
``--cluster`` uses the Deployments in kubeagent-system (scripts/deploy_app.sh with the same
namespace, database and bucket) and a port-forward. Both are isolated from a running demo
(own sandbox namespace, database and bucket, port 8001). It drives the demo scenarios
through the REST API and checks the recorded events:

  1 bug fix (scripted trace)        5 sandbox Pod deleted mid-task
  2 3 Actors / 2 slots              6 brain process killed mid-task
  3 suspend / resume                7 file panel write
  4 policy and isolation probes     8 worker node pause (--node-pause)
  live: a real LLM bug fix (--live)
  cluster: brain replicas 1 -> 2 -> 1 (--cluster)

The namespace must exist (PSS restricted + default-deny NetworkPolicy, like
kubeagent-sandbox). The database is recreated on every run.

    uv run python -m experiments.roles_host_check [--cluster] [--node-pause] [--live]

``--cluster`` scales the three Deployments to 0 when it ends (no standby Pod left running).
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import psycopg

from kubeagent.config import project_settings

REPO = Path(__file__).resolve().parents[1]
NS = os.environ.get("CHECK_NAMESPACE", "kubeagent-sandbox-t")
DB = os.environ.get("CHECK_DATABASE", "kubeagent_target")
BUCKET = os.environ.get("CHECK_BUCKET", "kubeagent-target")
PORT = int(os.environ.get("CHECK_PORT", "8001"))
IDLE = os.environ.get("CHECK_IDLE_SECONDS", "20")
LOGS = Path(os.environ.get("CHECK_LOG_DIR", REPO / ".local/roles-check"))
BASE = f"http://127.0.0.1:{PORT}"
KCTL = ["kubectl", "--context", "kind-kubeagent", "-n", NS]
USERS_FILE = LOGS / "users.txt"  # never the demo's .local/secrets/demo-users.txt
ENV = {**os.environ, "KUBEAGENT_SANDBOX_NAMESPACE": NS, "KUBEAGENT_POSTGRES_DB": DB,
       "KUBEAGENT_S3_BUCKET": BUCKET, "KUBEAGENT_IDLE_TIMEOUT_SECONDS": IDLE,
       # Checks early reclaim and the standby Pod: both on here even if the project YAML
       # (demo settings) turns them off.
       "KUBEAGENT_IDLE_RECLAIM_WHEN_QUEUED": "true", "KUBEAGENT_STANDBY_MIN": "1",
       "KUBEAGENT_DEMO_USERS_FILE": str(USERS_FILE), "GRADIO_ANALYTICS_ENABLED": "False"}
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}", flush=True)


SYSTEM = ["kubectl", "--context", "kind-kubeagent", "-n", "kubeagent-system"]
DEPLOYS = ("kubeagent-coordinator", "kubeagent-brain", "kubeagent-api")


class Roles:
    """Host mode: one process per role."""

    def __init__(self) -> None:
        LOGS.mkdir(parents=True, exist_ok=True)
        self.procs: dict[str, subprocess.Popen[bytes]] = {}

    def start(self, role: str, *args: str, tag: str | None = None) -> None:
        log = (LOGS / f"{tag or role}.log").open("ab")
        self.procs[tag or role] = subprocess.Popen(
            [sys.executable, "-m", "kubeagent.app", role, *args], cwd=REPO, env=ENV,
            stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

    def signal(self, tag: str, sig: int) -> None:
        proc = self.procs[tag]
        if proc.poll() is None:
            os.killpg(proc.pid, sig)
        proc.wait(timeout=150)

    def up(self, admin_url: str) -> None:
        self.start("coordinator")
        wait(lambda: system_events(admin_url, "CONTROLLER_STARTED"), 60, what="coordinator")
        self.start("brain", tag="brain-1")
        self.start("api", "--port", str(PORT))

    def kill_brain(self, _holder: str) -> None:
        self.signal("brain-1", signal.SIGKILL)

    def after_brain_kill(self) -> None:
        self.start("brain", tag="brain-2")

    def stop_all(self) -> None:
        for tag in list(self.procs):
            try:
                self.signal(tag, signal.SIGTERM)
            except Exception:  # noqa: BLE001 - best effort shutdown
                os.killpg(self.procs[tag].pid, signal.SIGKILL)


class ClusterRoles:
    """In-cluster mode: the Deployments of scripts/deploy_app.sh."""

    def __init__(self) -> None:
        LOGS.mkdir(parents=True, exist_ok=True)
        self.forward: subprocess.Popen[bytes] | None = None
        out = subprocess.run([*SYSTEM, "get", "configmap", "kubeagent-env", "-o",
                              "jsonpath={.data.KUBEAGENT_SANDBOX_NAMESPACE} "
                              "{.data.KUBEAGENT_POSTGRES_DB} {.data.KUBEAGENT_S3_BUCKET}"],
                             capture_output=True, text=True, check=True).stdout.split()
        if out != [NS, DB, BUCKET]:  # the Deployments must use this check's resources
            raise SystemExit(f"kubeagent-system is deployed for {out}, not {[NS, DB, BUCKET]}")

    @staticmethod
    def scale(deploy: str, replicas: int) -> None:
        subprocess.run([*SYSTEM, "scale", f"deploy/{deploy}", f"--replicas={replicas}"],
                       check=True, capture_output=True)

    def down(self) -> None:
        for deploy in DEPLOYS:
            self.scale(deploy, 0)
        subprocess.run([*SYSTEM, "wait", "--for=delete", "pods", "-l",
                        "app in (kubeagent-coordinator,kubeagent-brain,kubeagent-api)",
                        "--timeout=180s"], check=False, capture_output=True)

    def up(self, admin_url: str) -> None:
        self.scale("kubeagent-coordinator", 1)
        wait(lambda: system_events(admin_url, "CONTROLLER_STARTED"), 120, what="coordinator")
        self.scale("kubeagent-brain", 1)
        self.scale("kubeagent-api", 1)
        for deploy in DEPLOYS:
            subprocess.run([*SYSTEM, "rollout", "status", f"deploy/{deploy}",
                            "--timeout=180s"], check=True, capture_output=True)
        self.forward = subprocess.Popen(
            [*SYSTEM, "port-forward", "svc/kubeagent-api", f"{PORT}:8000"],
            stdout=(LOGS / "port-forward.log").open("ab"), stderr=subprocess.STDOUT)

    @staticmethod
    def replicas() -> int:
        out = subprocess.run([*SYSTEM, "get", "deploy/kubeagent-brain", "-o",
                              "jsonpath={.spec.replicas}"], capture_output=True, text=True)
        return int(out.stdout or 0)

    def kill_brain(self, holder: str) -> None:
        # Grace 1 s: SIGTERM, then SIGKILL long before the job can finish (a crash).
        subprocess.run([*SYSTEM, "delete", "pod", holder, "--grace-period=1",
                        "--wait=false"], check=True, capture_output=True)

    def after_brain_kill(self) -> None:
        """The Deployment replaces the Pod; nothing to start."""

    def stop_all(self) -> None:
        for deploy in DEPLOYS:
            with (LOGS / f"{deploy}.log").open("w") as out:
                subprocess.run([*SYSTEM, "logs", "-l", f"app={deploy}", "--prefix",
                                "--tail=-1"], stdout=out, stderr=subprocess.STDOUT)
        if self.forward:
            self.forward.terminate()
        self.down()


def wait(pred, timeout: float = 120, interval: float = 0.5, what: str = "") -> Any:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            value = pred()
        except httpx.TransportError:
            value = None
        if value:
            return value
        time.sleep(interval)
    raise TimeoutError(what or str(pred))


class User:
    def __init__(self, name: str, password: str) -> None:
        self.name = name
        token = httpx.post(f"{BASE}/auth/login",
                           json={"username": name, "password": password}).json()["token"]
        self.c = httpx.Client(base_url=BASE, headers={"Authorization": f"Bearer {token}"},
                              timeout=30)

    def submit(self, prompt: str) -> dict[str, Any]:
        r = self.c.post("/actor/tasks", json={"prompt": prompt})
        r.raise_for_status()
        return r.json()

    def me(self) -> dict[str, Any]:
        return self.c.get("/actor/me").json()

    def task(self, task_id: str) -> dict[str, Any]:
        return self.c.get(f"/tasks/{task_id}").json()

    def done(self, task_id: str, timeout: float = 240) -> dict[str, Any]:
        return wait(lambda: (t := self.task(task_id))["status"] in ("SUCCEEDED", "FAILED")
                    and t, timeout, what=f"{self.name} task {task_id}")

    def events(self, task_id: str | None = None) -> list[dict[str, Any]]:
        path = f"/tasks/{task_id}/events" if task_id else "/actor/me/events"
        return self.c.get(path, params={"after": 0, "limit": 1000}).json()

    def types(self, task_id: str | None = None) -> list[str]:
        return [e["type"] for e in self.events(task_id)]

    def tools(self, task_id: str) -> list[tuple[str, str]]:
        return [(e["payload"]["tool"], e["payload"]["status"]) for e in self.events(task_id)
                if e["type"] == "TOOL_CALL"]


def pods() -> list[dict[str, str]]:
    out = subprocess.run([*KCTL, "get", "pods", "-o",
                          "jsonpath={range .items[*]}{.metadata.name} {.spec.nodeName} "
                          "{.metadata.labels.kubeagent\\.io/pool}{\"\\n\"}{end}"],
                         capture_output=True, text=True, check=True).stdout
    return [dict(zip(("name", "node", "pool"), line.split(), strict=False))
            for line in out.splitlines() if line.strip()]


def system_events(admin_url: str, kind: str) -> list[dict[str, Any]]:
    url = admin_url.rpartition("/")[0] + "/" + DB
    with psycopg.connect(url) as conn:
        return conn.execute("SELECT event_type, payload FROM events WHERE event_type=%s "
                            "ORDER BY event_id",
                            (kind,)).fetchall()


def job_holder(admin_url: str, task_id: str) -> str:
    """Host name of the brain running ``task_id`` (worker ids start with it)."""
    url = admin_url.rpartition("/")[0] + "/" + DB
    with psycopg.connect(url) as conn:
        row = conn.execute("SELECT claimed_by FROM brain_jobs WHERE task_id=%s AND "
                           "status='CLAIMED' AND kind='run_task'", (task_id,)).fetchone()
    return row[0].rpartition("-")[0] if row else ""


def wait_tool(user: User, task_id: str, tool: str, timeout: float = 120) -> None:
    wait(lambda: any(t == tool for t, _ in user.tools(task_id)), timeout,
         what=f"{tool} in {task_id}")


def refuse_demo_targets() -> None:
    """This check deletes every Pod in NS and recreates DB: never the demo's own."""
    demo = project_settings()
    if NS == demo.sandbox_namespace or DB == demo.postgres_db or BUCKET == demo.s3_bucket:
        raise SystemExit(f"refusing to run against the demo namespace/database/bucket "
                         f"({demo.sandbox_namespace}, {demo.postgres_db}, {demo.s3_bucket})")
    if not NS.startswith("kubeagent-sandbox-"):
        raise SystemExit(f"test namespace must be named kubeagent-sandbox-<suffix>, not {NS}")
    # KUBEAGENT_DATABASE_URL (environment or .env) wins over KUBEAGENT_POSTGRES_DB: check
    # the database the role processes will really use.
    used = project_settings(postgres_db=DB).database_url
    if used is None or urlsplit(used.get_secret_value()).path.lstrip("/") != DB:
        raise SystemExit(f"the configured database URL does not point at {DB}; "
                         "unset KUBEAGENT_DATABASE_URL")
    labels = subprocess.run(["kubectl", "--context", "kind-kubeagent", "get", "namespace", NS,
                             "-o", "jsonpath={.metadata.labels}"], capture_output=True,
                            text=True, check=True).stdout
    if '"pod-security.kubernetes.io/enforce":"restricted"' not in labels:
        raise SystemExit(f"namespace {NS} must enforce Pod Security 'restricted'")


def project_worker(node: str) -> str:
    """Docker container of a verified worker node of the project kind cluster."""
    out = subprocess.run(["docker", "inspect", "-f",
                          '{{index .Config.Labels "io.x-k8s.kind.cluster"}} '
                          '{{index .Config.Labels "io.x-k8s.kind.role"}}', node],
                         capture_output=True, text=True, check=True).stdout.split()
    if out != ["kubeagent", "worker"]:
        raise SystemExit(f"{node} is not a worker of the kubeagent kind cluster: {out}")
    return node


def prepare(admin_url: str) -> dict[str, str]:
    subprocess.run([*KCTL, "delete", "pods", "--all", "--wait=true", "--timeout=120s"],
                   check=True, capture_output=True)
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{DB}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{DB}"')
    out = subprocess.run([sys.executable, "-m", "kubeagent.app", "init-users", "--reset"],
                         cwd=REPO, env=ENV, capture_output=True, text=True, check=True)
    print(out.stdout.strip())
    lines = USERS_FILE.read_text().split()
    return dict(zip(lines[::2], lines[1::2], strict=True))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--node-pause", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--cluster", action="store_true")
    args = parser.parse_args()
    refuse_demo_targets()
    admin_url = project_settings().database_url.get_secret_value()
    roles: Roles | ClusterRoles = ClusterRoles() if args.cluster else Roles()
    if args.cluster:
        roles.down()  # release the database before it is recreated
    creds = prepare(admin_url)
    paused: str | None = None
    try:
        roles.up(admin_url)
        wait(lambda: httpx.get(f"{BASE}/health").status_code == 200, 90, what="api")
        u1, u2, u3 = (User(n, creds[n]) for n in ("user1", "user2", "user3"))
        wait(lambda: any(p["pool"] == "standby" for p in pods()), 60, what="standby pod")
        check("pool: standby Pod ready before the first task", True, str(pods()))

        # 1 bug fix (scripted)
        t = u1.submit("[trace:demo-bugfix] fix the bug")["task_id"]
        r = u1.done(t)
        tools = u1.tools(t)
        reserved = [e["payload"] for e in u1.events() if e["type"] == "ALLOCATION_RESERVED"]
        check("demo1: bug fix SUCCEEDED", r["status"] == "SUCCEEDED", str(tools))
        check("demo1: tests fail then pass", ("run_tests", "EXECUTION_ERROR") in tools
              and tools[-1] == ("run_tests", "SUCCESS"))
        check("demo1: first lease came from the standby Pod",
              reserved and reserved[0]["source"] == "standby", str(reserved[:1]))

        # 2 three Actors, two slots
        peak = 0
        ids = {u.name: u.submit("[trace:run-tests] check") for u in (u1, u2, u3)}
        check("demo2: user1 reuses its Pod (direct)", ids["user1"]["mode"] == "direct",
              str({k: v["mode"] for k, v in ids.items()}))
        end = time.monotonic() + 180
        while time.monotonic() < end:
            peak = max(peak, len(pods()))

            if all(u.task(ids[u.name]["task_id"])["status"] in ("SUCCEEDED", "FAILED")
                   for u in (u1, u2, u3)):
                break
            time.sleep(0.5)
        statuses = {u.name: u.task(ids[u.name]["task_id"])["status"] for u in (u1, u2, u3)}
        check("demo2: all three tasks SUCCEEDED", set(statuses.values()) == {"SUCCEEDED"},
              str(statuses))
        check("demo2: never more than 2 sandbox Pods", peak <= 2, f"peak={peak}")

        early = [u.name for u in (u1, u2, u3) if "IDLE_RECLAIM_EARLY" in u.types()]
        check("demo2: an idle Actor was reclaimed early for the waiting one", bool(early),
              str(early))

        # 3 suspend / resume
        before = wait(lambda: (m := u1.me())["status"] == "SUSPENDED" and m, 120,
                      what="user1 suspended")
        epoch_before = before["lease_epoch"]
        t = u1.submit("[trace:run-tests] check again")["task_id"]
        r = u1.done(t)
        after = u1.me()
        check("demo3: resume SUCCEEDED on a new Pod", r["status"] == "SUCCEEDED"
              and after["lease_epoch"] > epoch_before, f"epoch {epoch_before}->"
              f"{after['lease_epoch']} pod {after['pod_name']}")
        check("demo3: fixed code survived (tests pass)", u1.tools(t)[-1] == ("run_tests",
                                                                              "SUCCESS"))

        # 4 policy and isolation
        t = u2.submit("[trace:security-probe] run probes")["task_id"]
        r = u2.done(t)
        tools = u2.tools(t)
        check("demo4: probe task finished", r["status"] in ("SUCCEEDED", "FAILED"), str(tools))
        check("demo4: dangerous command POLICY_DENIED",
              any(s == "POLICY_DENIED" for _, s in tools))
        # The probe results themselves are verified by tests/integration/test_p6b_security.py.
        check("demo4: isolation probes ran in the sandbox",
              any(s != "POLICY_DENIED" for _, s in tools), str(tools))

        # 5 sandbox Pod deleted mid-task
        t = u1.submit("[trace:slow-bugfix] fix and benchmark")["task_id"]
        wait_tool(u1, t, "write_file")
        pod = u1.me()["pod_name"]
        subprocess.run([*KCTL, "delete", "pod", pod, "--wait=false"], check=True,
                       capture_output=True)
        r = u1.done(t)
        types = u1.types(t) + u1.types()
        check("demo5: task SUCCEEDED after the Pod was deleted", r["status"] == "SUCCEEDED")
        check("demo5: lost, fenced, resumed from the recovery point",
              {"SANDBOX_LOST_DETECTED", "ACTOR_FENCED", "WORKFLOW_RESUMED"} <= set(types))

        # 6 brain process killed mid-task (lease expiry, fence, new Pod, resume)
        wait(lambda: all(u.me()["status"] in ("SUSPENDED", "IDLE") for u in (u1, u2, u3)),
             120, what="all actors settled")
        t = u2.submit("[trace:slow-bugfix] brain crash")["task_id"]
        wait_tool(u2, t, "write_file")
        old_pod = u2.me()["pod_name"]
        holder = job_holder(admin_url, t)
        killed = time.monotonic()
        roles.kill_brain(holder)
        wait(lambda: "BRAIN_LEASE_EXPIRED" in u2.types(t) + u2.types(), 90,
             what="brain lease expired")
        expired_after = time.monotonic() - killed
        roles.after_brain_kill()
        r = u2.done(t)
        fenced = [e["payload"] for e in u2.events() if e["type"] == "ACTOR_FENCED"]
        check("brain-kill: lease expired after the brain died", True,
              f"{expired_after:.1f}s after the kill ({holder or 'host process'})")
        check("brain-kill: fenced with reason 'brain lease expired'",
              any(f["reason"] == "brain lease expired" for f in fenced))
        check("brain-kill: task SUCCEEDED on a new Pod via the new brain",
              r["status"] == "SUCCEEDED" and u2.me()["pod_name"] != old_pod
              and "WORKFLOW_RESUMED" in u2.types(t))

        # 7 file panel write goes through the Actor and commits a recovery point
        r = u3.c.put("/actor/workspace/file", params={"path": "notes.txt",
                                                      "base_sha256": "none"},
                      content=b"written from the file panel\n")
        check("files: write accepted", r.status_code == 202, r.text[:200])
        u3.done(r.json()["task_id"])
        got = u3.c.get("/actor/workspace/file", params={"path": "notes.txt"})
        check("files: committed content readable", got.text == "written from the file panel\n")

        # 8 worker node pause
        if args.node_pause:
            wait(lambda: all(u.me()["status"] == "SUSPENDED" for u in (u2, u3)), 120,
                 what="others suspended")
            t = u1.submit("[trace:slow-bugfix] node pause")["task_id"]
            wait_tool(u1, t, "write_file")
            paused = project_worker(u1.me()["node_name"])
            subprocess.run(["docker", "pause", paused], check=True)
            started = time.monotonic()
            r = u1.done(t, timeout=240)
            took = time.monotonic() - started
            check("node-pause: task SUCCEEDED on the other node", r["status"] == "SUCCEEDED"
                  and u1.me()["node_name"] != paused, f"{took:.1f}s after pause")
            check("node-pause: node failure confirmed",
                  bool(system_events(admin_url, "NODE_FAILURE_CONFIRMED")))
            subprocess.run(["docker", "unpause", paused], check=True)
            paused = None
            wait(lambda: system_events(admin_url, "NODE_RECOVERED"), 120, what="node back")
            check("node-pause: node recovered after unpause", True)

        if args.live:
            t = u3.submit("The tests in this project fail. Find the bug, fix it, and make "
                          "sure all tests pass.")["task_id"]
            r = u3.done(t, timeout=600)
            model = [e["payload"] for e in u3.events(t) if e["type"] == "AGENT_MODEL"]
            check("live: LLM bug fix", r["status"] == "SUCCEEDED" and bool(model)
                  and model[0].get("provider") != "scripted"
                  and u3.tools(t)[-1] == ("run_tests", "SUCCESS"), f"{model[:1]} "
                  f"{r.get('error') or ''}")
        if args.cluster:  # two long tasks at once: one job per brain replica
            wait(lambda: all(u.me()["status"] == "SUSPENDED" for u in (u1, u2, u3)), 180,
                 what="all actors suspended")
            busy = [u.submit("[trace:slow-bugfix] scale out")["task_id"] for u in (u1, u3)]
            wait(lambda: roles.replicas() == 2, 60, what="brain scale-out")
            started = time.monotonic()
            wait(lambda: len(subprocess.run(
                [*SYSTEM, "get", "pods", "-l", "app=kubeagent-brain", "--field-selector",
                 "status.phase=Running", "-o", "name"], capture_output=True,
                text=True).stdout.split()) == 2, 120, what="second brain running")
            check("cluster: brain scaled out to 2 under load", True,
                  f"second brain Running {time.monotonic() - started:.1f}s after scale")
            results = [u.done(task) for u, task in zip((u1, u3), busy, strict=True)]
            check("cluster: both long tasks SUCCEEDED",
                  all(r["status"] == "SUCCEEDED" for r in results))
            wait(lambda: roles.replicas() == 1, 180, what="brain scale-in")
            scaled = [p["to"] for _, p in system_events(admin_url, "BRAIN_SCALED")]
            check("cluster: brain replicas 1 -> 2 -> 1", 2 in scaled and scaled[-1] == 1,
                  str(scaled))
    except Exception as exc:  # noqa: BLE001 - report and clean up
        check("harness", False, f"{type(exc).__name__}: {exc}")
    finally:
        if paused:
            subprocess.run(["docker", "unpause", paused], check=False)
        roles.stop_all()
        subprocess.run([*KCTL, "delete", "pods", "--all", "--wait=false"], check=False,
                       capture_output=True)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed; logs in {LOGS}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
