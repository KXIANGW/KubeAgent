"""P1 acceptance: kind topology, gVisor/runc runtime, storage, network policy, binary exec."""

from __future__ import annotations

import hashlib
import io
import json
import secrets
import subprocess
import tarfile
import time

import boto3
import psycopg
import pytest
from botocore.config import Config

from kubeagent.checkpoint.archive import canonicalize_archive
from kubeagent.config import load_settings
from kubeagent.runtime.kube_exec import kubectl_exec
from tests.integration.k8s import (
    CONTEXT,
    REPO,
    SANDBOX_NS,
    create_pod,
    delete_pod,
    exec_text,
    kctl,
    kjson,
)

pytestmark = pytest.mark.integration
ENV_FILE = REPO / ".local/secrets/kubeagent.env"


@pytest.fixture(scope="module")
def settings():
    if not ENV_FILE.exists():
        pytest.skip("storage not deployed (scripts/deploy_storage.sh)")
    return load_settings(env_file=str(ENV_FILE))


@pytest.fixture(scope="module")
def gvisor_pods():
    pods = [create_pod("p1-gv-w1", node="kubeagent-worker"),
            create_pod("p1-gv-w2", node="kubeagent-worker2")]
    yield pods
    for name, _ in pods:
        delete_pod(name)


def node_runtime_type(node: str, pod: str) -> str:
    script = (
        "for c in $(crictl ps -q --label io.kubernetes.pod.name=" + pod + "); do "
        "crictl inspect $c | grep -m1 '\"runtimeType\"'; done"
    )
    out = subprocess.run(["docker", "exec", node, "sh", "-c", script], capture_output=True,
                         text=True, timeout=30, check=False).stdout
    return out.strip()


# ------------------------------------------------------------------ topology / runtime


def test_three_ready_nodes_with_roles():
    nodes = kjson("get", "nodes")["items"]
    assert len(nodes) == 3
    roles = {}
    for n in nodes:
        ready = next(c for c in n["status"]["conditions"] if c["type"] == "Ready")
        assert ready["status"] == "True", n["metadata"]["name"]
        roles[n["metadata"]["name"]] = n["metadata"]["labels"].get("kubeagent.io/role")
    assert roles == {"kubeagent-control-plane": "system", "kubeagent-worker": "sandbox",
                     "kubeagent-worker2": "sandbox"}


def test_gvisor_runs_on_both_workers(gvisor_pods):
    for (name, _), node in zip(gvisor_pods, ["kubeagent-worker", "kubeagent-worker2"],
                               strict=True):
        pod = kjson("-n", SANDBOX_NS, "get", "pod", name)
        assert pod["spec"]["runtimeClassName"] == "gvisor"
        assert pod["spec"]["nodeName"] == node
        version = exec_text(name, "cat", "/proc/version").stdout.decode()
        assert "gvisor" in version.lower(), version  # gVisor's Sentry kernel, not host
        assert "io.containerd.runsc.v1" in node_runtime_type(node, name)


def test_runc_baseline_uses_host_kernel():
    name, _ = create_pod("p1-runc", runtime=None)
    try:
        version = exec_text(name, "cat", "/proc/version").stdout.decode()
        assert "gvisor" not in version.lower()
        node = kjson("-n", SANDBOX_NS, "get", "pod", name)["spec"]["nodeName"]
        assert "io.containerd.runc.v2" in node_runtime_type(node, name)
    finally:
        delete_pod(name)


def test_sandbox_hardening(gvisor_pods):
    name, _ = gvisor_pods[0]
    assert exec_text(name, "id", "-u").stdout.strip() == b"10001"
    # read-only rootfs (gVisor reports EACCES/EROFS depending on path; both are failures)
    assert exec_text(name, "touch", "/usr/kubeagent-rootfs-probe").returncode != 0
    assert exec_text(name, "touch", "/workspace/ok", "/tmp/ok").returncode == 0
    assert exec_text(name, "test", "-e", "/var/run/secrets/kubernetes.io").returncode != 0
    env = exec_text(name, "env").stdout.decode()
    # kubelet always injects KUBERNETES_SERVICE_HOST (an address, not a credential); API
    # access is prevented by the missing SA token and the default-deny NetworkPolicy.
    for marker in ("KUBEAGENT_", "POSTGRES", "RUSTFS", "API_KEY", "SECRET", "PASSWORD",
                   "AWS_"):
        assert marker not in env, marker
    # enableServiceLinks=false: no per-service env vars for storage services
    assert "_SERVICE_HOST" not in env.replace("KUBERNETES_SERVICE_HOST", "")
    caps = exec_text(name, "grep", "CapEff", "/proc/self/status").stdout.decode()
    assert caps.split()[-1].strip("0") == "", caps
    spec = kjson("-n", SANDBOX_NS, "get", "pod", name)["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert not any("hostPath" in v for v in spec["volumes"])
    sc = spec["containers"][0]["securityContext"]
    assert sc["readOnlyRootFilesystem"] and not sc["allowPrivilegeEscalation"]
    assert spec["containers"][0]["resources"]["limits"]["memory"] == "512Mi"


# --------------------------------------------------------------------------- storage


def _restart(deploy: str) -> None:
    kctl("-n", "kubeagent-storage", "rollout", "restart", f"deploy/{deploy}")
    kctl("-n", "kubeagent-storage", "rollout", "status", f"deploy/{deploy}", "--timeout=180s",
         timeout=200)


def _pg_connect(settings, attempts: int = 30):
    for _ in range(attempts):
        try:
            return psycopg.connect(settings.database_url.get_secret_value(), connect_timeout=3)
        except psycopg.OperationalError:
            time.sleep(1)
    raise RuntimeError("postgres not reachable")


def test_postgres_persists_across_pod_restart(settings):
    token = secrets.token_hex(8)
    with _pg_connect(settings) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS p1_probe (token text PRIMARY KEY)")
        conn.execute("INSERT INTO p1_probe VALUES (%s)", (token,))
    _restart("postgres")
    with _pg_connect(settings) as conn:
        row = conn.execute("SELECT token FROM p1_probe WHERE token=%s", (token,)).fetchone()
        assert row == (token,)
        conn.execute("DELETE FROM p1_probe WHERE token=%s", (token,))


def _s3(settings):
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        aws_access_key_id=settings.s3_access_key.get_secret_value(),
        aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 10}),
    )


def test_rustfs_checksum_roundtrip_and_persistence(settings):
    s3 = _s3(settings)
    bucket = settings.s3_bucket
    if bucket not in [b["Name"] for b in s3.list_buckets().get("Buckets", [])]:
        s3.create_bucket(Bucket=bucket)
    payload = secrets.token_bytes(1024 * 1024) + b"\x00\xff" * 100
    digest = hashlib.sha256(payload).hexdigest()
    key = f"p1-probe/{secrets.token_hex(6)}.bin"
    s3.put_object(Bucket=bucket, Key=key, Body=payload, Metadata={"sha256": digest})
    got = s3.get_object(Bucket=bucket, Key=key)
    assert hashlib.sha256(got["Body"].read()).hexdigest() == digest
    assert got["Metadata"]["sha256"] == digest
    _restart("rustfs")
    for _ in range(30):
        try:
            again = _s3(settings).get_object(Bucket=bucket, Key=key)["Body"].read()
            break
        except Exception:  # noqa: BLE001 - RustFS warming up after restart
            time.sleep(1)
    else:
        raise AssertionError("object not readable after RustFS restart")
    assert hashlib.sha256(again).hexdigest() == digest
    _s3(settings).delete_object(Bucket=bucket, Key=key)


def test_storage_pinned_to_control_plane():
    pods = kjson("-n", "kubeagent-storage", "get", "pods")["items"]
    assert {p["metadata"]["labels"]["app"] for p in pods} >= {"postgres", "rustfs"}
    for p in pods:
        assert p["spec"]["nodeName"] == "kubeagent-control-plane"


# ---------------------------------------------------------------- binary tar transfer

HASH_SCRIPT = (
    "import hashlib,json,os\n"
    "r={}\n"
    "for d,_,fs in os.walk('/workspace'):\n"
    "  for f in fs:\n"
    "    p=os.path.join(d,f); r[os.path.relpath(p,'/workspace')]="
    "hashlib.sha256(open(p,'rb').read()).hexdigest()\n"
    "print(json.dumps(r,sort_keys=True))\n"
)


def _fixture_tar() -> tuple[bytes, dict[str, str]]:
    files = {
        "README.md": "hello 世界 — ünïcødé\n".encode(),
        "bin/nul.dat": b"\x00\x01\x02\xff\xfe\x00" * 4096,
        "src/pkg/__init__.py": b"",
        "src/pkg/數據.py": "VALUE = 'café'\n".encode(),
        "random.bin": secrets.token_bytes(200_000),
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, data in files.items():
            info = tarfile.TarInfo(path)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue(), {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}


def _exec(pod: str, command: list[str], **kw):
    return kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=pod, command=command, **kw)


def test_binary_tar_roundtrip_across_nodes(gvisor_pods):
    (src, _), (dst, _) = gvisor_pods
    archive, expected = _fixture_tar()
    restore = ["tar", "-xzf", "-", "-C", "/workspace", "--no-same-owner",
               "--no-same-permissions"]
    res = _exec(src, restore, stdin=archive, timeout=60)
    assert res.exit_code == 0, res
    backup = _exec(src, ["tar", "-czf", "-", "-C", "/workspace", "."], timeout=60,
                   max_stdout=50 * 1024 * 1024)
    assert backup.exit_code == 0 and not backup.stdout_truncated
    assert backup.stdout[:2] == b"\x1f\x8b"  # binary gzip stream survived unmodified
    canonical = canonicalize_archive(backup.stdout)  # untrusted -> validated canonical
    assert expected.items() <= canonical.manifest.items()  # pod also has earlier test files
    res = _exec(dst, restore, stdin=canonical.data, timeout=60)
    assert res.exit_code == 0, res
    hashes = _exec(dst, ["python3", "-c", HASH_SCRIPT], timeout=60)
    got = json.loads(hashes.stdout)
    for path, digest in expected.items():
        assert got[path] == digest, path


def test_exec_reports_remote_exit_and_bounds(gvisor_pods):
    name, _ = gvisor_pods[0]
    res = _exec(name, ["python3", "-c", "import sys; sys.stderr.write('boom'); sys.exit(7)"])
    assert res.exit_code == 7 and res.stderr == b"boom" and res.transport_error is None
    res = _exec(name, ["python3", "-c", "print('x'*100000)"], max_stdout=1000)
    assert res.exit_code == 0 and res.stdout_truncated and len(res.stdout) == 1000
    res = _exec(name, ["sleep", "30"], timeout=2)
    assert res.timed_out and res.exit_code is None
    res = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod="no-such-pod",
                       command=["true"], timeout=20)
    assert res.exit_code is None and res.transport_error


# ------------------------------------------------------------------- network policy

CONNECT = (
    "import socket,sys,json\n"
    "out={}\n"
    "for t in sys.argv[1:]:\n"
    "  h,p=t.rsplit(':',1)\n"
    "  s=socket.socket(); s.settimeout(3)\n"
    "  try:\n"
    "    s.connect((h,int(p))); out[t]='OPEN'\n"
    "  except Exception as e:\n"
    "    out[t]=type(e).__name__\n"
    "  finally:\n"
    "    s.close()\n"
    "print(json.dumps(out))\n"
)


def _probe(pod: str, targets: list[str], namespace: str) -> dict[str, str]:
    res = exec_text(pod, "python3", "-c", CONNECT, *targets, namespace=namespace, timeout=90)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


@pytest.fixture(scope="module")
def netcheck_namespace():
    ns = "kubeagent-netcheck"
    kctl("create", "namespace", ns, check=False)
    yield ns
    kctl("delete", "namespace", ns, "--wait=false", check=False)


def test_network_policy_default_deny_with_positive_controls(gvisor_pods, netcheck_namespace):
    sandbox_a, _ = gvisor_pods[0]
    sandbox_b, _ = gvisor_pods[1]
    svc_ip = lambda ns, n: kjson("-n", ns, "get", "svc", n)["spec"]["clusterIP"]  # noqa: E731
    pod_ip = lambda ns, n: kjson("-n", ns, "get", "pod", n)["status"]["podIP"]  # noqa: E731
    pg_pod = kctl("-n", "kubeagent-storage", "get", "pod", "-l", "app=postgres", "-o",
                  "jsonpath={.items[0].metadata.name}").stdout.decode()
    b_ip = pod_ip(SANDBOX_NS, sandbox_b)

    # Listener inside sandbox B (disposable pod; removed with the fixture).
    listener = subprocess.Popen(
        ["kubectl", "--context", CONTEXT, "-n", SANDBOX_NS, "exec", sandbox_b, "--",
         "python3", "-m", "http.server", "8080", "--bind", "0.0.0.0"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(3)
        targets = {
            "postgres_svc": f"{svc_ip('kubeagent-storage', 'postgres')}:5432",
            "postgres_pod": f"{pod_ip('kubeagent-storage', pg_pod)}:5432",
            "rustfs_svc": f"{svc_ip('kubeagent-storage', 'rustfs')}:9000",
            "k8s_api": f"{svc_ip('default', 'kubernetes')}:443",
            "dns": f"{svc_ip('kube-system', 'kube-dns')}:53",
            "internet": "1.1.1.1:443",
            "sandbox_b": f"{b_ip}:8080",
        }
        # Positive control 1: B's listener is up (from inside B).
        assert _probe(sandbox_b, ["127.0.0.1:8080"], SANDBOX_NS)["127.0.0.1:8080"] == "OPEN"

        # Positive control 2: a trusted-namespace pod reaches storage/API/DNS/internet.
        trusted, _ = create_pod("p1-net-trusted", runtime=None, namespace="kubeagent-system")
        # Policy-free namespace: proves storage ingress policy (not just sandbox egress).
        outsider, _ = create_pod("p1-net-outsider", runtime=None, namespace=netcheck_namespace)
        try:
            ok = _probe(trusted, list(targets.values()), "kubeagent-system")
            for key in ("postgres_svc", "postgres_pod", "rustfs_svc", "k8s_api", "dns",
                        "internet"):
                assert ok[targets[key]] == "OPEN", (key, ok)
            # sandbox B accepts no ingress, even from trusted pods
            assert ok[targets["sandbox_b"]] != "OPEN"

            outside = _probe(outsider, [targets["postgres_pod"], targets["internet"]],
                             netcheck_namespace)
            assert outside[targets["internet"]] == "OPEN"  # network itself works
            assert outside[targets["postgres_pod"]] != "OPEN"  # storage ingress policy
        finally:
            delete_pod(trusted, "kubeagent-system")
            delete_pod(outsider, netcheck_namespace)

        # Negative: sandbox A reaches nothing, while trusted exec still works.
        denied = _probe(sandbox_a, list(targets.values()), SANDBOX_NS)
        for key, target in targets.items():
            assert denied[target] != "OPEN", (key, denied)
    finally:
        listener.kill()
