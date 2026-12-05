import json
from pathlib import Path

from kubeagent import preflight as pf
from kubeagent.preflight import CommandResult


def r(code=0, out="", err=""):
    return CommandResult(code, out, err)


def test_classify_docker_states():
    assert pf.classify_docker(r(0, "{}")) == (pf.OK, "DOCKER_OK")
    denied = r(1, err="permission denied while trying to connect to the Docker daemon socket "
                      "at unix:///var/run/docker.sock")
    assert pf.classify_docker(denied) == (pf.FAIL, "DOCKER_PERMISSION_DENIED")
    down = r(1, err="Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                    "Is the docker daemon running?")
    assert pf.classify_docker(down) == (pf.FAIL, "DOCKER_DAEMON_UNAVAILABLE")
    assert pf.classify_docker(r(127, err="docker: command not found")) == (
        pf.FAIL, "DOCKER_CLI_MISSING")
    assert pf.classify_docker(r(124, err="timed out")) == (pf.FAIL, "DOCKER_TIMEOUT")


def test_classify_cluster_states():
    assert pf.classify_cluster(r(0, "kubeagent\nother")) == (pf.OK, "CLUSTER_PRESENT")
    assert pf.classify_cluster(r(0, "")) == (pf.INFO, "CLUSTER_ABSENT")
    assert pf.classify_cluster(r(0, "kubeagent-old")) == (pf.INFO, "CLUSTER_ABSENT")
    assert pf.classify_cluster(r(127)) == (pf.FAIL, "KIND_MISSING")


def test_local_endpoint_detection():
    assert pf.is_local_docker_endpoint("unix:///var/run/docker.sock")
    assert not pf.is_local_docker_endpoint("tcp://10.0.0.5:2376")
    assert not pf.is_local_docker_endpoint("ssh://user@host")


def _fake_runner(responses):
    calls = []

    def runner(argv):
        calls.append(list(argv))
        for prefix, result in responses:
            if list(argv[: len(prefix)]) == prefix:
                return result
        return r(0, "")

    runner.calls = calls
    return runner


def _codes(report):
    return {c.name: c.code for c in report.checks}


def test_preflight_reports_missing_tools_as_blockers(tmp_path):
    report = pf.run_preflight(runner=_fake_runner([]), which=lambda t: None, repo=tmp_path)
    codes = _codes(report)
    assert codes["tool:kind"] == "TOOL_MISSING"
    assert codes["docker:daemon"] == "DOCKER_CLI_MISSING"
    assert not report.to_dict()["p1_ready"]


def test_preflight_docker_permission_denied_blocks_p1(tmp_path):
    runner = _fake_runner([
        (["docker", "context", "show"], r(0, "default")),
        (["docker", "context", "inspect"], r(0, "unix:///var/run/docker.sock")),
        (["docker", "info"], r(1, err="permission denied while trying to connect")),
    ])
    report = pf.run_preflight(runner=runner, which=lambda t: f"/usr/bin/{t}", repo=tmp_path)
    assert _codes(report)["docker:daemon"] == "DOCKER_PERMISSION_DENIED"
    assert "kind:cluster" not in _codes(report)  # cluster state unknown without Docker
    assert "DOCKER_PERMISSION_DENIED" in pf.format_report(report)


def test_preflight_ready_without_cluster(tmp_path):
    info = json.dumps({"ServerVersion": "28.5.1", "CgroupVersion": "2",
                       "CgroupDriver": "systemd", "Driver": "overlay2",
                       "SecurityOptions": ["name=cgroupns"]})
    runner = _fake_runner([
        (["docker", "context", "show"], r(0, "default")),
        (["docker", "context", "inspect"], r(0, "unix:///var/run/docker.sock")),
        (["docker", "info"], r(0, info)),
        (["kind", "get", "clusters"], r(0, "")),
    ])
    report = pf.run_preflight(runner=runner, which=lambda t: f"/usr/bin/{t}", repo=tmp_path)
    codes = _codes(report)
    assert codes["docker:daemon"] == "DOCKER_OK"
    assert codes["kind:cluster"] == "CLUSTER_ABSENT"
    # preflight is read-only: no create/delete/apply commands issued
    flat = [" ".join(c) for c in runner.calls]
    for forbidden in ("create", "delete", "apply", "pause", "use-context"):
        assert not any(f" {forbidden}" in c for c in flat), forbidden
    # every kubectl cluster query is pinned to the project context
    # (client-only `version --client` and local `config` reads do not contact a cluster)
    for call in runner.calls:
        if call[0] == "kubectl" and "config" not in call and "--client" not in call:
            assert call[1:3] == ["--context", pf.KUBE_CONTEXT]


def test_preflight_cluster_present_queries_project_context(tmp_path):
    runner = _fake_runner([
        (["docker", "context", "show"], r(0, "default")),
        (["docker", "context", "inspect"], r(0, "unix:///var/run/docker.sock")),
        (["docker", "info"], r(0, "{}")),
        (["kind", "get", "clusters"], r(0, "kubeagent")),
        (["kubectl", "--context", "kind-kubeagent", "get", "nodes"],
         r(0, "kubeagent-control-plane Ready control-plane 1m v1.35.0")),
    ])
    report = pf.run_preflight(runner=runner, which=lambda t: f"/usr/bin/{t}", repo=tmp_path)
    assert _codes(report)["kind:cluster"] == "CLUSTER_PRESENT"
    nodes = next(c for c in report.checks if c.name == "kind:nodes")
    assert nodes.detail == "kubeagent-control-plane Ready"


def test_inotify_warning(tmp_path: Path):
    (tmp_path / "max_user_instances").write_text("128\n")
    (tmp_path / "max_user_watches").write_text("65536\n")
    report = pf.Report()
    pf.check_inotify(report, proc_root=tmp_path)
    assert report.checks[0].status == pf.WARN and report.checks[0].code == "INOTIFY_LOW"
    (tmp_path / "max_user_instances").write_text("512\n")
    (tmp_path / "max_user_watches").write_text("524288\n")
    report = pf.Report()
    pf.check_inotify(report, proc_root=tmp_path)
    assert report.checks[0].status == pf.OK


def test_run_command_missing_binary():
    res = pf.run_command(["definitely-not-a-real-binary-kubeagent"])
    assert res.returncode == 127
