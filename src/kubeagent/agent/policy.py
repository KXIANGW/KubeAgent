"""Application-level tool and command policy (PROJECT_SPEC sections 7 and 10).

This is a *policy* layer, not the isolation boundary: Python that is allowed to run can
still issue arbitrary syscalls, which gVisor, the Pod security context and the
NetworkPolicy contain. The policy keeps agent commands structured (argv lists, never a
shell string), restricts executables to an allowlist with per-command argument checks,
and confines paths to /workspace.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass

WORKSPACE = "/workspace"
MAX_ARGS = 32
MAX_ARG_LEN = 4096
MAX_PATH_LEN = 255
MAX_CODE_LEN = 16 * 1024


class PolicyDenied(Exception):  # noqa: N818 - surfaced as POLICY_DENIED events
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class CommandDecision:
    argv: list[str]
    rule: str


def validate_path(path: str, *, allow_root: bool = False) -> str:
    """Return a normalised path relative to /workspace or raise PolicyDenied."""
    if not isinstance(path, str):
        raise PolicyDenied("path must be a string")
    raw = path.strip()
    if "\x00" in raw:
        raise PolicyDenied("NUL byte in path")
    if len(raw) > MAX_PATH_LEN:
        raise PolicyDenied("path too long")
    if raw.startswith(WORKSPACE + "/") or raw == WORKSPACE:
        raw = raw[len(WORKSPACE):].lstrip("/") or "."
    if raw.startswith("/") or raw.startswith("~"):
        raise PolicyDenied(f"path outside workspace: {path!r}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise PolicyDenied(f"path traversal: {path!r}")
    normalized = posixpath.normpath("/".join(parts)) if parts else "."
    if normalized == "." and not allow_root:
        raise PolicyDenied("operation on the workspace root is not allowed")
    return normalized


def _check_path_like_args(args: list[str]) -> None:
    for arg in args:
        if arg.startswith("-"):
            if "=" in arg:
                _, value = arg.split("=", 1)
                if value.startswith("/") or ".." in value.split("/"):
                    validate_path(value, allow_root=True)
            continue
        if arg.startswith("/") or arg.startswith("~") or ".." in arg.split("/"):
            validate_path(arg, allow_root=True)


SIMPLE_FILE_COMMANDS = {"ls", "cat", "head", "tail", "wc", "mkdir", "touch", "cp", "mv",
                        "grep", "diff"}
GIT_READ_ONLY = {"status", "diff", "log", "show", "ls-files", "rev-parse", "blame"}
PYTHON_MODULES = {"pytest", "unittest", "py_compile", "compileall"}
RM_FLAGS = {"-r", "-f", "-rf", "-fr", "-R", "-Rf", "-fR", "-v"}
FIND_FORBIDDEN = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprintf",
                  "-fls", "-fprint0"}


def check_command(argv: list[str]) -> CommandDecision:
    """Validate a structured command; raise PolicyDenied with the reason if not allowed."""
    if not isinstance(argv, list) or not argv:
        raise PolicyDenied("command must be a non-empty argv list")
    if len(argv) > MAX_ARGS:
        raise PolicyDenied("too many arguments")
    for arg in argv:
        if not isinstance(arg, str):
            raise PolicyDenied("arguments must be strings")
        if "\x00" in arg:
            raise PolicyDenied("NUL byte in argument")
        limit = MAX_CODE_LEN if argv[0] in ("python", "python3") else MAX_ARG_LEN
        if len(arg) > limit:
            raise PolicyDenied("argument too long")
    exe, args = argv[0], argv[1:]
    if "/" in exe:
        raise PolicyDenied(f"executable must be a bare allowlisted name, got {exe!r}")

    if exe in ("python", "python3"):
        if not args:
            raise PolicyDenied("interactive python (REPL) is not supported")
        first = args[0]
        if first == "-c":
            if len(args) < 2:
                raise PolicyDenied("python -c requires code")
            return CommandDecision(["python3", *args], "python-c")
        if first == "-m":
            if len(args) < 2 or args[1] not in PYTHON_MODULES:
                raise PolicyDenied(f"python -m only allows {sorted(PYTHON_MODULES)}")
            _check_path_like_args(args[2:])
            return CommandDecision(["python3", *args], f"python-m-{args[1]}")
        if first.startswith("-"):
            raise PolicyDenied(f"python option {first!r} not allowed")
        validate_path(first)
        if not first.endswith(".py"):
            raise PolicyDenied("python may only run .py files from the workspace")
        _check_path_like_args(args[1:])
        return CommandDecision(["python3", *args], "python-script")

    if exe == "pytest":
        _check_path_like_args(args)
        return CommandDecision(argv, "pytest")

    if exe == "git":
        if not args or args[0] not in GIT_READ_ONLY:
            raise PolicyDenied(f"git only allows read-only subcommands {sorted(GIT_READ_ONLY)}")
        if any(a in ("--output", "-o") or a.startswith("--output=") or a.startswith("--ext-diff")
               for a in args):
            raise PolicyDenied("git output redirection/external diff is not allowed")
        _check_path_like_args(args[1:])
        return CommandDecision(argv, f"git-{args[0]}")

    if exe == "rm":
        flags = [a for a in args if a.startswith("-")]
        targets = [a for a in args if not a.startswith("-")]
        if any(f not in RM_FLAGS for f in flags):
            raise PolicyDenied(f"rm flags limited to {sorted(RM_FLAGS)}")
        if not targets:
            raise PolicyDenied("rm requires explicit targets")
        for target in targets:
            if any(ch in target for ch in "*?[]"):
                raise PolicyDenied("rm targets must be explicit paths (no globs)")
            validate_path(target)  # rejects '/', '..', the workspace root itself
        return CommandDecision(argv, "rm-workspace")

    if exe == "find":
        if any(a in FIND_FORBIDDEN for a in args):
            raise PolicyDenied("find actions (-exec/-delete/...) are not allowed")
        _check_path_like_args(args)
        return CommandDecision(argv, "find")

    if exe in SIMPLE_FILE_COMMANDS:
        _check_path_like_args(args)
        return CommandDecision(argv, exe)

    raise PolicyDenied(f"executable {exe!r} is not in the allowlist")
