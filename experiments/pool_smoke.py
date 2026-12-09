"""T1 smoke - Sandbox Pool on the real kind cluster (gVisor).

Standby Pod creation, lease from standby (same Pod UID, no Pod start in the request path),
lease label patch, refill, idle release. FixtureRunner + NoopLifecycle (no workspace
restore), a throw-away database, and its own sandbox namespace so a running demo is not
touched. Create the namespace first (PSS restricted + default-deny NetworkPolicy, as for
kubeagent-sandbox), then:

    KUBEAGENT_T1_NAMESPACE=kubeagent-sandbox-t uv run python -m experiments.pool_smoke
"""
import json
import os
import secrets
import subprocess
import time

import psycopg

from kubeagent.config import project_settings
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.pods import RealKube
from kubeagent.runtime.runner import FixtureRunner

NS = os.environ.get("KUBEAGENT_T1_NAMESPACE", "kubeagent-sandbox-t")
base = project_settings(llm_provider="scripted")
admin = base.database_url.get_secret_value()
dbname = f"kubeagent_t1smoke_{secrets.token_hex(3)}"
with psycopg.connect(admin, autocommit=True) as c:
    c.execute(f'CREATE DATABASE "{dbname}"')
url = admin.rpartition("/")[0] + "/" + dbname
s = project_settings(llm_provider="scripted", sandbox_namespace=NS, database_url=url,
                     standby_min=1, sandbox_slots=2, actor_count=3, idle_timeout_seconds=5)
db = Database(url, max_size=20)
ctl = RuntimeController(s, db, RealKube(s), FixtureRunner(), loop_interval=0.1)


def pods():
    out = subprocess.run(["kubectl", "--context", "kind-kubeagent", "-n", NS, "get", "pods",
                          "-o", "json"], capture_output=True, text=True, check=True).stdout
    return [(p["metadata"]["name"], p["metadata"]["uid"], p["spec"].get("nodeName"),
             p["spec"].get("runtimeClassName"), p["metadata"]["labels"])
            for p in json.loads(out)["items"]]


def slots():
    with db.tx() as conn:
        return [(r["slot_id"], r["state"], r["pod_name"], r["actor_id"])
                for r in conn.execute("SELECT * FROM worker_slots ORDER BY slot_id")]


def events(kind):
    with db.tx() as conn:
        return conn.execute("SELECT * FROM events WHERE event_type=%s ORDER BY event_id",
                            (kind,)).fetchall()


def finished(task_id):
    task = ctl.get_task(task_id)
    return task if task and task["status"] in ("SUCCEEDED", "FAILED") else None


def wait(pred, timeout=120):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.2)
    raise SystemExit(f"timeout waiting: {pred}")


try:
    ctl.bootstrap()
    for u in ("user1", "user2"):
        ctl.create_actor(u, u, "x")
    t0 = time.monotonic()
    ctl.start()
    wait(lambda: any(st == "STANDBY" for _, st, _, _ in slots()))
    print(f"standby ready after {time.monotonic() - t0:.2f}s; slots={slots()}")
    standby = [p for p in pods()]
    print("pods:", [(n, node, rc, lab.get("kubeagent.io/pool")) for n, _, node, rc, lab in standby])
    standby_uid = standby[0][1]

    r = ctl.submit_task("user1", "hello")
    t = wait(lambda: finished(r["task_id"]))
    print("task1:", t["status"], t["result"])
    res = events("ALLOCATION_RESERVED")[0]["payload"]
    ready = events("POD_READY")[0]["payload"]
    print("reserved:", res["source"], "ready_seconds:", ready["ready_seconds"],
          "same uid as standby:", ready["pod_uid"] == standby_uid)
    leased = [p for p in pods() if p[1] == standby_uid][0]
    labels = {k: v for k, v in leased[4].items() if k.startswith("kubeagent.io")}
    print("leased pod labels:", labels)
    if t["result"]["hostname"] != leased[0]:
        raise SystemExit("task did not run in the leased standby pod")

    wait(lambda: sum(st == "STANDBY" for _, st, _, _ in slots()) == 1 and
         sum(st == "ASSIGNED" for _, st, _, _ in slots()) == 1)
    print("refilled; slots:", slots(), "pods:", len(pods()))

    r2 = ctl.submit_task("user2", "hello2")
    t2 = wait(lambda: finished(r2["task_id"]))
    sources = [e["payload"]["source"] for e in events("ALLOCATION_RESERVED")]
    print("task2:", t2["status"], "sources:", sources)
    print("max pods check:", len(pods()), "<= 2")
    wait(lambda: not any(st in ("ASSIGNED",) for _, st, _, _ in slots()), timeout=60)
    print("after idle suspend; slots:", slots())
    time.sleep(3)
    print("final pods:", [(n, lab.get("kubeagent.io/pool")) for n, _, _, _, lab in pods()])
finally:
    ctl.stop(wait=False)
    subprocess.run(["kubectl", "--context", "kind-kubeagent", "-n", NS, "delete", "pods", "--all",
                    "--wait=true", "--timeout=60s"], capture_output=True)
    db.close()
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
    print("cleaned up")
