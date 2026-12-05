"""Helpers for integration tests against the project kind cluster only."""

from __future__ import annotations

import json
import secrets
import subprocess
from pathlib import Path

CONTEXT = "kind-kubeagent"
SANDBOX_NS = "kubeagent-sandbox"
REPO = Path(__file__).resolve().parents[2]
POD_TEMPLATE = REPO / "deploy/kubernetes/sandbox-pod.tmpl.yaml"


def kctl(*args: str, input: bytes | None = None, check: bool = True,
         timeout: float = 120) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(["kubectl", "--context", CONTEXT, *args], input=input,
                          capture_output=True, timeout=timeout, check=False)
    if check and proc.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {proc.stderr.decode()[-800:]}")
    return proc


def kjson(*args: str) -> dict:
    return json.loads(kctl(*args, "-o", "json").stdout)


def cluster_available() -> bool:
    try:
        out = subprocess.run(["kind", "get", "clusters"], capture_output=True, text=True,
                             timeout=20, check=False).stdout.split()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return "kubeagent" in out


def render_pod(name: str, *, runtime: str | None = "gvisor", node: str | None = None,
               namespace: str = SANDBOX_NS) -> str:
    text = POD_TEMPLATE.read_text()
    text = text.replace("@NAME@", name)
    text = text.replace("@RUNTIME_CLASS_LINE@", f"runtimeClassName: {runtime}" if runtime else "")
    text = text.replace("@NODE_NAME_LINE@", f"nodeName: {node}" if node else "")
    text = text.replace("namespace: kubeagent-sandbox", f"namespace: {namespace}")
    return text


def create_pod(prefix: str, **kw) -> tuple[str, str]:
    """Create a disposable PoC pod and wait for Ready. Returns (name, uid)."""
    name = f"{prefix}-{secrets.token_hex(3)}"
    namespace = kw.get("namespace", SANDBOX_NS)
    kctl("apply", "-f", "-", input=render_pod(name, **kw).encode())
    kctl("-n", namespace, "wait", "--for=condition=Ready", f"pod/{name}", "--timeout=120s",
         timeout=150)
    uid = kjson("-n", namespace, "get", "pod", name)["metadata"]["uid"]
    return name, uid


def delete_pod(name: str, namespace: str = SANDBOX_NS) -> None:
    kctl("-n", namespace, "delete", "pod", name, "--ignore-not-found", "--wait=false",
         check=False)


def exec_text(pod: str, *command: str, namespace: str = SANDBOX_NS,
              timeout: float = 60) -> subprocess.CompletedProcess[bytes]:
    return kctl("-n", namespace, "exec", pod, "-c", "sandbox", "--", *command, check=False,
                timeout=timeout)
