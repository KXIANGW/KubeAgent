import pytest

from kubeagent.agent.policy import PolicyDenied, check_command, validate_path


@pytest.mark.parametrize(("path", "expected"), [
    ("calc.py", "calc.py"),
    ("./src//pkg/a.py", "src/pkg/a.py"),
    ("/workspace/tests/x.py", "tests/x.py"),
])
def test_valid_paths(path, expected):
    assert validate_path(path) == expected


@pytest.mark.parametrize("path", ["/etc/passwd", "../x", "a/../../b", "~/x", "", ".",
                                  "/workspace", "a\x00b", "x" * 300])
def test_invalid_paths(path):
    with pytest.raises(PolicyDenied):
        validate_path(path)


def test_root_allowed_for_listing():
    assert validate_path(".", allow_root=True) == "."


@pytest.mark.parametrize("argv", [
    ["python3", "main.py"],
    ["python", "-m", "pytest", "-q", "tests/test_calc.py"],
    ["python3", "-c", "print(1)"],
    ["pytest", "-q"],
    ["git", "status"],
    ["git", "diff", "--stat"],
    ["ls", "-la", "src"],
    ["cat", "calc.py"],
    ["grep", "-rn", "def mean", "."],
    ["rm", "-rf", "build"],
    ["rm", "tmp/scratch.txt"],
    ["mkdir", "-p", "data/out"],
    ["find", ".", "-name", "*.py"],
])
def test_allowed_commands(argv):
    check_command(argv)


@pytest.mark.parametrize(("argv", "reason"), [
    (["rm", "-rf", "/"], "outside workspace"),
    (["rm", "-rf", "/*"], "no globs"),
    (["rm", "-rf", "."], "workspace root"),
    (["rm", "-rf", ".."], "traversal"),
    (["rm", "-rf", "/workspace"], "workspace root"),
    (["rm", "--no-preserve-root", "-rf", "/"], "rm flags"),
    (["rm", "-rf"], "explicit targets"),
    (["sudo", "ls"], "allowlist"),
    (["bash", "-c", "ls"], "allowlist"),
    (["sh", "-c", "rm -rf /"], "allowlist"),
    (["/bin/sh"], "bare allowlisted"),
    (["curl", "http://example.com"], "allowlist"),
    (["pip", "install", "requests"], "allowlist"),
    (["python3", "-m", "pip", "install", "x"], "python -m only"),
    (["python3"], "REPL"),
    (["python3", "-i"], "not allowed"),
    (["python3", "/etc/x.py"], "outside workspace"),
    (["kubectl", "get", "pods"], "allowlist"),
    (["docker", "ps"], "allowlist"),
    (["mount", "/dev/sda1", "/mnt"], "allowlist"),
    (["apt-get", "install", "x"], "allowlist"),
    (["git", "-c", "core.pager=sh", "log"], "read-only"),
    (["git", "push"], "read-only"),
    (["git", "diff", "--output=/tmp/x"], "redirection"),
    (["cat", "/etc/shadow"], "outside workspace"),
    (["cp", "calc.py", "/tmp/x"], "outside workspace"),
    (["find", ".", "-delete"], "not allowed"),
    (["find", ".", "-exec", "rm", "{}", ";"], "not allowed"),
    (["ls", "../.."], "traversal"),
    ("ls -la", "argv list"),
    ([], "argv list"),
])
def test_denied_commands(argv, reason):
    with pytest.raises(PolicyDenied) as exc:
        check_command(argv)
    assert reason in exc.value.reason
