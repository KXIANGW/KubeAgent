"""Environment preflight for KubeAgent (stdlib only, read-only).

Runs before dependencies are installed (``PYTHONPATH=src python3 -m kubeagent.preflight``) and
never changes host, Docker or cluster state. It distinguishes missing tools,
Docker permission problems, an unavailable daemon, and whether the project
kind cluster exists, so P1 can be marked BLOCKED with a precise reason.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

CLUSTER_NAME = "kubeagent"
KUBE_CONTEXT = f"kind-{CLUSTER_NAME}"

# kind's documented recommendation for multi-node clusters ("too many open files").
INOTIFY_MIN_INSTANCES = 512
INOTIFY_MIN_WATCHES = 524288
MIN_MEMORY_BYTES = 8 * 1024**3
MIN_DISK_FREE_BYTES = 20 * 1024**3

OK, WARN, FAIL, INFO = "OK", "WARN", "FAIL", "INFO"

REQUIRED_TOOLS = ("docker", "kind", "kubectl", "git", "tar", "curl", "zstd")
OPTIONAL_TOOLS = ("uv",)  # venv or conda + pip work as well


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str]], CommandResult]


def run_command(argv: Sequence[str], timeout: float = 20.0) -> CommandResult:
    """Run a fixed argv (never a shell string) and capture text output."""
    try:
        proc = subprocess.run(
            list(argv), capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError:
        return CommandResult(127, "", f"{argv[0]}: command not found")
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"{argv[0]}: timed out after {timeout}s")
    return CommandResult(proc.returncode, proc.stdout.strip(), proc.stderr.strip())


@dataclass
class Check:
    name: str
    status: str
    detail: str
    code: str = ""


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    def add(self, name: str, status: str, detail: str, code: str = "") -> Check:
        check = Check(name, status, detail, code)
        self.checks.append(check)
        return check

    @property
    def p1_blockers(self) -> list[Check]:
        return [c for c in self.checks if c.status == FAIL]

    def to_dict(self) -> dict[str, object]:
        return {
            "p1_ready": not self.p1_blockers,
            "checks": [asdict(c) for c in self.checks],
        }


# ---------------------------------------------------------------- classifiers


def classify_docker(result: CommandResult) -> tuple[str, str]:
    """Classify ``docker info`` outcome into (status, code)."""
    if result.returncode == 0:
        return OK, "DOCKER_OK"
    text = f"{result.stdout}\n{result.stderr}".lower()
    if result.returncode == 127 or "command not found" in text:
        return FAIL, "DOCKER_CLI_MISSING"
    if "permission denied" in text:
        return FAIL, "DOCKER_PERMISSION_DENIED"
    if (
        "cannot connect to the docker daemon" in text
        or "is the docker daemon running" in text
        or "no such file or directory" in text
        or "connection refused" in text
    ):
        return FAIL, "DOCKER_DAEMON_UNAVAILABLE"
    if result.returncode == 124:
        return FAIL, "DOCKER_TIMEOUT"
    return FAIL, "DOCKER_UNKNOWN_ERROR"


def classify_cluster(result: CommandResult) -> tuple[str, str]:
    """Classify ``kind get clusters`` output into (status, code)."""
    if result.returncode == 127:
        return FAIL, "KIND_MISSING"
    if result.returncode != 0:
        return WARN, "KIND_QUERY_FAILED"
    clusters = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    if CLUSTER_NAME in clusters:
        return OK, "CLUSTER_PRESENT"
    return INFO, "CLUSTER_ABSENT"


def is_local_docker_endpoint(endpoint: str) -> bool:
    """kind extraMounts need bind paths on the Docker host: require a local socket."""
    return endpoint.startswith("unix://") or endpoint.startswith("npipe://")


# --------------------------------------------------------------------- checks


def check_tools(report: Report, which: Callable[[str], str | None], runner: Runner) -> None:
    version_args = {
        "docker": ["docker", "version", "--format", "{{.Client.Version}}"],
        "kind": ["kind", "version"],
        "kubectl": ["kubectl", "version", "--client", "-o", "json"],
        "uv": ["uv", "--version"],
        "git": ["git", "--version"],
        "tar": ["tar", "--version"],
        "curl": ["curl", "--version"],
        "zstd": ["zstd", "--version"],
    }
    for tool in OPTIONAL_TOOLS:
        found = which(tool) is not None
        detail = ((runner(version_args[tool]).stdout.splitlines() or ["found"])[0] if found
                  else "not found (optional; use venv or conda + pip)")
        report.add(f"tool:{tool}", OK if found else INFO, detail)
    for tool in REQUIRED_TOOLS:
        if which(tool) is None:
            report.add(f"tool:{tool}", FAIL, "not found on PATH", "TOOL_MISSING")
            continue
        res = runner(version_args[tool])
        detail = res.stdout.splitlines()[0] if res.stdout else res.stderr
        if tool == "kubectl" and res.returncode == 0:
            try:
                detail = json.loads(res.stdout)["clientVersion"]["gitVersion"]
            except (ValueError, KeyError):
                pass
        report.add(f"tool:{tool}", OK if res.returncode == 0 else WARN, detail)


def check_python(report: Report) -> None:
    version = platform.python_version()
    status = OK if sys.version_info[:2] == (3, 12) else WARN
    report.add("python", status, f"{version} ({sys.executable})")


def check_docker(report: Report, runner: Runner, which: Callable[[str], str | None]) -> bool:
    if which("docker") is None:
        report.add("docker:daemon", FAIL, "docker CLI missing", "DOCKER_CLI_MISSING")
        return False
    ctx = runner(["docker", "context", "show"])
    context_name = ctx.stdout or "unknown"
    endpoint = runner(
        ["docker", "context", "inspect", context_name, "--format", "{{.Endpoints.docker.Host}}"]
    ).stdout or os.environ.get("DOCKER_HOST", "unknown")
    local = is_local_docker_endpoint(endpoint)
    report.add(
        "docker:context",
        OK if local else WARN,
        f"{context_name} -> {endpoint}"
        + ("" if local else " (remote daemon: bind-mount paths must exist on that host)"),
    )
    info = runner(["docker", "info", "--format", "{{json .}}"])
    status, code = classify_docker(info)
    if status != OK:
        report.add("docker:daemon", status, info.stderr or info.stdout, code)
        return False
    try:
        data = json.loads(info.stdout)
    except ValueError:
        data = {}
    report.add(
        "docker:daemon",
        OK,
        "server {ver}, cgroup v{cg} ({drv}), storage {sd}, rootless={rl}".format(
            ver=data.get("ServerVersion", "?"),
            cg=data.get("CgroupVersion", "?"),
            drv=data.get("CgroupDriver", "?"),
            sd=data.get("Driver", "?"),
            rl="rootless" in " ".join(data.get("SecurityOptions") or []),
        ),
        code,
    )
    return True


def check_cluster(report: Report, runner: Runner, which: Callable[[str], str | None]) -> None:
    if which("kind") is None:
        report.add("kind:cluster", FAIL, "kind missing; cannot query clusters", "KIND_MISSING")
        return
    res = runner(["kind", "get", "clusters"])
    status, code = classify_cluster(res)
    detail = {
        "CLUSTER_PRESENT": f"kind cluster '{CLUSTER_NAME}' exists",
        "CLUSTER_ABSENT": f"kind cluster '{CLUSTER_NAME}' not created yet (expected before P1)",
    }.get(code, res.stderr or res.stdout)
    report.add("kind:cluster", status, detail, code)
    if code != "CLUSTER_PRESENT" or which("kubectl") is None:
        return
    nodes = runner(["kubectl", "--context", KUBE_CONTEXT, "get", "nodes", "--no-headers"])
    summary = "; ".join(" ".join(line.split()[:2]) for line in nodes.stdout.splitlines())
    report.add(
        "kind:nodes",
        OK if nodes.returncode == 0 else WARN,
        summary if nodes.returncode == 0 else nodes.stderr,
    )


def _read_int(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def check_inotify(report: Report, proc_root: Path = Path("/proc/sys/fs/inotify")) -> None:
    instances = _read_int(proc_root / "max_user_instances")
    watches = _read_int(proc_root / "max_user_watches")
    if instances is None or watches is None:
        report.add("host:inotify", WARN, "cannot read inotify limits")
        return
    low = instances < INOTIFY_MIN_INSTANCES or watches < INOTIFY_MIN_WATCHES
    report.add(
        "host:inotify",
        WARN if low else OK,
        f"max_user_instances={instances} max_user_watches={watches}"
        + (
            f" (kind recommends >= {INOTIFY_MIN_INSTANCES}/{INOTIFY_MIN_WATCHES} for "
            "multi-node; raising needs an administrator)"
            if low
            else ""
        ),
        "INOTIFY_LOW" if low else "",
    )


def check_resources(report: Report, repo: Path) -> None:
    report.add(
        "host:system",
        INFO,
        f"{platform.node()} {platform.system()} {platform.release()} {platform.machine()} "
        f"uid={os.getuid()} cpus={os.cpu_count()}",
    )
    mem_total = None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                mem_total = int(line.split()[1]) * 1024
    except OSError:
        pass
    if mem_total is not None:
        report.add(
            "host:memory",
            OK if mem_total >= MIN_MEMORY_BYTES else WARN,
            f"{mem_total / 1024**3:.1f} GiB total",
        )
    free = shutil.disk_usage(repo).free
    report.add(
        "host:disk",
        OK if free >= MIN_DISK_FREE_BYTES else WARN,
        f"{free / 1024**3:.1f} GiB free at {repo}",
    )


def check_contexts(report: Report, runner: Runner, which: Callable[[str], str | None]) -> None:
    if which("kubectl") is None:
        return
    res = runner(["kubectl", "config", "get-contexts", "-o", "name"])
    contexts = [c for c in res.stdout.splitlines() if c]
    current = runner(["kubectl", "config", "current-context"]).stdout or "(none)"
    report.add(
        "kube:contexts",
        INFO,
        f"available={contexts or '[]'} current={current}; KubeAgent only uses "
        f"--context {KUBE_CONTEXT} explicitly",
    )


def run_preflight(
    runner: Runner = run_command,
    which: Callable[[str], str | None] = shutil.which,
    repo: Path | None = None,
) -> Report:
    report = Report()
    repo = repo or Path(__file__).resolve().parents[2]
    check_resources(report, repo)
    check_python(report)
    check_tools(report, which, runner)
    check_inotify(report)
    if check_docker(report, runner, which):
        check_cluster(report, runner, which)
    check_contexts(report, runner, which)
    return report


def format_report(report: Report) -> str:
    lines = [f"{c.status:<5} {c.name:<16} {c.detail}" + (f"  [{c.code}]" if c.code else "")
             for c in report.checks]
    blockers = report.p1_blockers
    lines.append("")
    if blockers:
        lines.append("P1 BLOCKED: " + ", ".join(c.code or c.name for c in blockers))
    else:
        lines.append("P1 prerequisites satisfied (warnings above may still need attention)")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KubeAgent read-only environment preflight")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args(argv)
    report = run_preflight()
    print(json.dumps(report.to_dict(), indent=2) if args.json else format_report(report))
    return 1 if report.p1_blockers else 0


if __name__ == "__main__":
    raise SystemExit(main())
