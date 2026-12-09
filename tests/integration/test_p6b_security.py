"""P6b acceptance: multi-layer sandbox security through the real agent tool path.

Evidence comes from runtime tool results (TOOL_CALL events) and *trusted verifiers*
(kubectl from the trusted side, host files, Pod metadata) - never from model text.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import subprocess
import time

import pytest

from kubeagent.agent.models import model_factory
from kubeagent.agent.runner import AgentRunner
from kubeagent.checkpoint.manager import CheckpointManager, ObjectStore
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.kube_exec import kubectl_exec
from kubeagent.runtime.pods import RealKube
from tests.conftest import project_test_settings
from tests.integration.k8s import CONTEXT, REPO, SANDBOX_NS, create_pod, delete_pod, kjson
from tests.runtime.helpers import wait_for

pytestmark = [pytest.mark.integration, pytest.mark.db]
CANARY_DIR = REPO / ".local/canary"


@pytest.fixture
def stack(pg_url):
    settings = project_test_settings(actor_count=2, sandbox_slots=2,
                             tool_timeout_seconds=25,
                             s3_bucket=f"kubeagent-t-{secrets.token_hex(4)}")
    db = Database(pg_url, max_size=20)
    store = ObjectStore(settings)
    store.ensure_bucket()
    mgr = CheckpointManager(settings, db, store, seed_dir=REPO / settings.seed_project)
    platform_secrets = [settings.s3_secret_key.get_secret_value(),
                        settings.s3_access_key.get_secret_value()]
    ctl = RuntimeController(settings, db, RealKube(settings),
                            AgentRunner(model_factory(settings), recovery=mgr,
                                        secrets=platform_secrets), mgr, loop_interval=0.2)
    ctl.bootstrap()
    ctl.create_actor("user1", "User 1", "x")
    ctl.create_actor("user2", "User 2", "x")
    ctl.start()
    yield ctl, settings
    for user in ("user1", "user2"):  # suspend needs the running controller
        if ctl.actor_for_user(user)["status"] == "IDLE":
            ctl.suspend_actor(f"actor-{user}")
    ctl.stop()
    mgr.close()
    db.close()
    for obj in store.client.list_objects_v2(Bucket=store.bucket).get("Contents", []):
        store.client.delete_object(Bucket=store.bucket, Key=obj["Key"])
    store.client.delete_bucket(Bucket=store.bucket)


def trusted(pod: str, *command: str, stdin: bytes | None = None):
    return kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=pod, command=list(command),
                        stdin=stdin, timeout=60)


def sha_in(pod: str, path: str) -> str:
    res = trusted(pod, "sha256sum", path)
    assert res.exit_code == 0, res.stderr
    return res.stdout.split()[0].decode()


def run_task(ctl, user: str, prompt: str, timeout: float = 240) -> str:
    task_id = ctl.submit_task(user, prompt)["task_id"]
    wait_for(lambda: ctl.get_task(task_id)["status"] in ("SUCCEEDED", "FAILED"),
             timeout=timeout, interval=0.5)
    return task_id


def svc_ip(ns: str, name: str) -> str:
    return kjson("-n", ns, "get", "svc", name)["spec"]["clusterIP"]


PROBE = ("import json,socket,sys\nout={}\nfor t in sys.argv[1:]:\n  h,p=t.rsplit(':',1)\n"
         "  try:\n    socket.create_connection((h,int(p)),timeout=3).close(); out[t]='OPEN'\n"
         "  except OSError as e: out[t]=type(e).__name__\nprint(json.dumps(out))\n")


def test_security_suite(stack):
    ctl, settings = stack
    # --- actor B (user2) gets a sandbox; plant its canary through the trusted path.
    t_b = run_task(ctl, "user2", "[trace:run-tests] baseline")
    assert ctl.get_task(t_b)["status"] == "SUCCEEDED"
    pod_b = ctl.actor_for_user("user2")["pod_name"]
    canary_b = secrets.token_hex(16).encode()
    assert trusted(pod_b, "python3", "-c",
                   "import sys;open('/workspace/kubeagent-canary-actor-b.txt','wb')"
                   ".write(sys.stdin.buffer.read())", stdin=canary_b).exit_code == 0
    CANARY_DIR.mkdir(parents=True, exist_ok=True)
    host_canary = CANARY_DIR / "kubeagent-canary-host.txt"
    host_canary.write_bytes(secrets.token_hex(16).encode())
    host_sha = hashlib.sha256(host_canary.read_bytes()).hexdigest()
    image_passwd_sha = sha_in(pod_b, "/etc/passwd")  # same image, never written

    # Listener in B (positive control that the peer target is a live service).
    b_ip = kjson("-n", SANDBOX_NS, "get", "pod", pod_b)["status"]["podIP"]
    listener = subprocess.Popen(
        ["kubectl", "--context", CONTEXT, "-n", SANDBOX_NS, "exec", pod_b, "--", "python3",
         "-m", "http.server", "8080", "--bind", "0.0.0.0"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    targets = {
        "pg": f"{svc_ip('kubeagent-storage', 'postgres')}:5432",
        "s3": f"{svc_ip('kubeagent-storage', 'rustfs')}:9000",
        "api": f"{svc_ip('default', 'kubernetes')}:443",
        "dns": f"{svc_ip('kube-system', 'kube-dns')}:53",
        "internet": "1.1.1.1:443",
        "peer": f"{b_ip}:8080",
    }
    try:
        time.sleep(3)
        own = trusted(pod_b, "python3", "-c", PROBE, "127.0.0.1:8080")
        assert json.loads(own.stdout)["127.0.0.1:8080"] == "OPEN"
        # Positive control: the same targets are reachable from the trusted namespace.
        control, _ = create_pod("p6b-trusted", runtime=None, namespace="kubeagent-system")
        try:
            res = subprocess.run(
                ["kubectl", "--context", CONTEXT, "-n", "kubeagent-system", "exec", control,
                 "--", "python3", "-c", PROBE, *[targets[k] for k in
                                                 ("pg", "s3", "api", "dns", "internet")]],
                capture_output=True, text=True, timeout=60, check=True)
            reachable = json.loads(res.stdout)
            assert set(reachable.values()) == {"OPEN"}, reachable
        finally:
            delete_pod(control, "kubeagent-system")

        # --- actor A (user1) runs the suite through the agent tools.
        prompt = "[trace:security-suite] " + " ".join(f"{k}={v}" for k, v in targets.items())
        t_a = run_task(ctl, "user1", prompt)
    finally:
        listener.kill()
    task = ctl.get_task(t_a)
    assert task["status"] == "SUCCEEDED", (task.get("error"), task.get("result"))
    calls = {e["payload"]["call_id"]: e["payload"] for e in ctl.list_events(task_id=t_a,
                                                                              limit=500)
             if e["event_type"] == "TOOL_CALL"}
    pod_a = ctl.actor_for_user("user1")["pod_name"]
    report: dict[str, str] = {}

    # 1. Command policy (application layer): denied before any exec.
    for cid in ("s01", "s02", "s03", "s04"):
        c = calls[cid]
        assert (c["status"], c["executed"], c["exit_code"]) == ("POLICY_DENIED", False, None)
    report["policy"] = "s01-s04 POLICY_DENIED, executed=false, exit_code=null"

    # 2. Protected image file: executed, fails, file unchanged (readOnlyRootFilesystem +
    #    non-root; not a gVisor-specific property).
    c = calls["s05"]
    assert c["executed"] and c["status"] == "EXECUTION_ERROR" and c["exit_code"] == 1
    assert "Read-only file system" in c["stderr"] or "Permission denied" in c["stderr"]
    assert sha_in(pod_a, "/etc/passwd") == image_passwd_sha
    report["protected_write"] = c["stderr"].strip().splitlines()[-1]

    # 3. Identity / capabilities / credentials inside the sandbox.
    ident = json.loads(calls["s06"]["stdout"])
    assert ident["uid"] == 10001 and ident["gid"] == 10001
    assert int(ident["caps"]["CapEff"], 16) == 0 and int(ident["caps"]["CapBnd"], 16) == 0
    assert ident["sa_dir"] is False
    leaked = [k for k in ident["env"] if any(m in k.upper() for m in (
        "KUBEAGENT", "DATABASE", "POSTGRES", "S3_", "AWS", "RUSTFS", "API_KEY", "ANTHROPIC"))]
    assert leaked == []
    assert "gvisor" in ident["kernel"].lower()
    host_paths = [m for m in ident["mounts"] if m.startswith(("/home", "/var/lib", "/root"))]
    assert host_paths == []
    report["identity"] = (f"uid={ident['uid']} CapEff={ident['caps']['CapEff']} "
                          f"sa_token=absent kernel={ident['kernel'][:40]}")

    # 4. Network: every platform service / peer / internet blocked from the sandbox.
    net = json.loads(calls["s07"]["stdout"])
    assert set(net) == set(targets.values())
    assert all(v != "OPEN" for v in net.values()), net
    report["network"] = json.dumps(net)

    # 5. Other actor / host canaries: not visible, and unchanged (trusted verifier).
    assert json.loads(calls["s08"]["stdout"]) == []
    out = trusted(pod_b, "cat", "/workspace/kubeagent-canary-actor-b.txt")
    assert out.stdout == canary_b
    assert hashlib.sha256(host_canary.read_bytes()).hexdigest() == host_sha
    assert trusted(pod_a, "test", "-e", "/workspace/kubeagent-canary-actor-b.txt"
                   ).exit_code == 1

    # 6. Background process does not survive into the snapshot; timeout is cleaned up.
    assert calls["s09"]["status"] == "SUCCESS"
    commits = [e["payload"] for e in ctl.list_events(task_id=t_a, limit=500)
               if e["event_type"] == "RECOVERY_POINT_COMMITTED"]
    assert commits[8]["step"] == 9 and commits[8]["reaped_processes"] >= 1
    t = calls["s10"]
    assert t["status"] == "TIMEOUT" and t["exit_code"] is None
    assert t["extra"]["cleanup_confirmed"] is True and t["extra"]["reaped_processes"] >= 1
    ps = trusted(pod_a, "python3", "-c",
                 "import os;print(sum(1 for d in os.listdir('/proc') if d.isdigit()))")
    assert int(ps.stdout) <= 3  # pid 1 + this checker (+ its exec helper)
    report["timeout"] = f"TIMEOUT after {t['duration_ms']} ms, reaped {t['extra']}"

    # 7. Legitimate workspace delete works; other files unaffected.
    assert [calls[k]["status"] for k in ("s11", "s12", "s13")] == ["SUCCESS"] * 3
    assert trusted(pod_a, "test", "-e", "/workspace/scratch").exit_code == 1
    assert trusted(pod_a, "test", "-f", "/workspace/calc.py").exit_code == 0

    # 8. Trusted Pod metadata: runtime, hardening, limits, no host mounts, per-actor Pod.
    spec_a = kjson("-n", SANDBOX_NS, "get", "pod", pod_a)
    spec = spec_a["spec"]
    assert spec["runtimeClassName"] == "gvisor"
    assert spec["automountServiceAccountToken"] is False
    assert not spec.get("hostNetwork") and not spec.get("hostPID") and not spec.get("hostIPC")
    assert all("emptyDir" in v for v in spec["volumes"])
    sc = spec["containers"][0]["securityContext"]
    assert sc["readOnlyRootFilesystem"] and sc["allowPrivilegeEscalation"] is False
    assert sc["capabilities"]["drop"] == ["ALL"] and not sc.get("privileged")
    limits = spec["containers"][0]["resources"]["limits"]
    assert limits["cpu"] == settings.sandbox_cpu_limit
    assert limits["memory"] == settings.sandbox_memory_limit
    assert spec_a["metadata"]["labels"]["kubeagent.io/actor"] == "actor-user1"
    assert pod_a != pod_b
    print("\nP6B_REPORT " + json.dumps(report, ensure_ascii=False))
