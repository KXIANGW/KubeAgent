"""Single-page Gradio UI: login, a chat-style conversation (task input, the agent's tool
steps and final reply), tool call log, security events, Actor status and the workspace
file panel. Everything shown is read from the durable event log / database / committed
workspace through the same ownership-checked service the REST API uses; nothing is
synthesised here. File edits and uploads are submitted as Actor tasks (kind "files")."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import gradio as gr

from kubeagent.agent.graph import test_status_text
from kubeagent.agent.tools import MAX_WRITE_BYTES
from kubeagent.api.service import (
    MAX_FILES_PER_SAVE,
    SECURITY_EVENTS,
    ActorBusy,
    AuthError,
    BadRequest,
    KubeAgentService,
    NotFound,
    WorkspaceChangedError,
)

TOOL_HEADERS = ["#", "tool", "command / args", "status", "executed", "exit", "ms", "output"]
SECURITY_HEADERS = ["time", "event", "detail"]
LIFECYCLE_HEADERS = ["time", "event", "detail"]
LIFECYCLE_EVENTS = {"ACTOR_STATUS", "ALLOCATION_RESERVED", "POD_READY", "WORKER_ASSIGNED",
                    "WORKSPACE_RESTORED", "WORKFLOW_RESUMED", "RECOVERY_POINT_COMMITTED",
                    "IDLE_TIMEOUT", "ACTOR_SUSPENDED", "ACTOR_QUEUED", "TASK_ACCEPTED",
                    "TASK_STARTED", "TASK_SUCCEEDED", "TASK_FAILED"}


def _args_summary(tool: str, args: dict[str, Any]) -> str:
    if tool == "run_command" and isinstance(args.get("argv"), list):
        text = shlex.join(str(a) for a in args["argv"])
    elif tool == "run_tests":
        text = f"pytest {args['path']}" if args.get("path") else "pytest (all tests)"
    elif tool in ("read_file", "list_files") and set(args) <= {"path"}:
        text = str(args.get("path") or ".")
    elif tool == "write_file":
        text = f"{args.get('path')} ({args.get('bytes')} bytes)"
    else:
        text = json.dumps(args, ensure_ascii=False)
    return text if len(text) <= 160 else text[:157] + "..."


def _output(payload: dict[str, Any]) -> str:
    parts = []
    if payload.get("stdout"):
        parts.append(payload["stdout"])
    if payload.get("stderr"):
        parts.append("[stderr] " + payload["stderr"])
    text = "\n".join(parts).strip()
    if payload.get("truncated"):
        text += "\n[truncated]"
    return text[:1500]


def tool_rows(events: list[dict[str, Any]]) -> list[list[Any]]:
    rows = []
    for e in events:
        if e["type"] != "TOOL_CALL":
            continue
        p = e["payload"]
        rows.append([len(rows) + 1, p.get("tool"), _args_summary(p.get("tool", ""),
                                                                   p.get("args") or {}),
                     p.get("status"), "yes" if p.get("executed") else "NO",
                     "" if p.get("exit_code") is None else p.get("exit_code"),
                     p.get("duration_ms"), _output(p)])
    return rows


def _time(e: dict[str, Any]) -> str:
    return str(e["created_at"])[11:19]


def security_rows(task_events: list[dict[str, Any]], actor_events: list[dict[str, Any]]
                  ) -> list[list[Any]]:
    rows = []
    for e in task_events:
        p = e["payload"]
        if e["type"] == "TOOL_CALL" and p.get("status") == "POLICY_DENIED":
            rows.append([_time(e), "POLICY_DENIED (not executed)",
                         f"{_args_summary(p.get('tool', ''), p.get('args') or {})} — "
                         f"{p.get('stderr', '')}"])
    for e in actor_events:
        if e["type"] in SECURITY_EVENTS:
            detail = json.dumps(e["payload"], ensure_ascii=False)
            rows.append([_time(e), e["type"], detail[:300]])
    return rows


def lifecycle_rows(actor_events: list[dict[str, Any]], limit: int = 15) -> list[list[Any]]:
    rows = []
    for e in actor_events:
        if e["type"] not in LIFECYCLE_EVENTS:
            continue
        p = e["payload"]
        if e["type"] == "ACTOR_STATUS":
            detail = f"{p.get('from')} → {p.get('to')} ({p.get('reason', '')})"
        else:
            keep = {k: v for k, v in p.items() if k in (
                "reason", "pod", "node", "rp_id", "step", "source", "idle_seconds",
                "total_seconds", "restore_seconds", "queue_wait_seconds", "mode")}
            detail = json.dumps(keep, ensure_ascii=False)
        rows.append([_time(e), e["type"], detail[:200]])
    return rows[-limit:]


def activity_markdown(result: dict[str, Any]) -> str:
    """What the task actually did, recorded from tool results (not the model's reply)."""
    if "tools_executed" not in result:  # tasks finished before this record existed
        test = result.get("last_test_status")
        return f"\n\nLast test run: {test}" if test else ""

    def listing(items: list[str]) -> str:
        return ", ".join(f"`{i}`" for i in items) if items else "none"

    lines = ["\n\n---\n**Recorded from this task's tool calls** (not written by the model)",
             f"- Files written: {listing(result.get('files_written') or [])}",
             f"- File commands / python3 runs: {listing(result.get('file_commands') or [])}"]
    if result.get("denied_calls"):
        lines.append(f"- Refused by policy (not executed): {listing(result['denied_calls'])}")
    lines.append(f"- Last test run: {test_status_text(result.get('last_test_status'))}")
    return "\n".join(lines)


def _tool_title(p: dict[str, Any]) -> str:
    status = p.get("status")
    if status == "SUCCESS":
        outcome, icon = "ok", "🔧"
    elif status == "POLICY_DENIED":
        outcome, icon = "refused by policy, not executed", "⛔"
    elif status == "TIMEOUT":
        outcome, icon = "timed out", "⚠️"
    elif p.get("tool") == "run_tests" and p.get("exit_code") == 1:
        outcome, icon = "tests failed", "⚠️"
    else:
        outcome, icon = f"exit {p.get('exit_code')}", "⚠️"
    if status == "SUCCESS" and p.get("tool") == "run_tests":
        outcome = "tests passed"
    who = " (you)" if (p.get("extra") or {}).get("by") == "user" else ""
    return f"{icon} {p.get('tool')}{who}: {_args_summary(p.get('tool', ''), p.get('args') or {})}" \
           f" — {outcome}"


def _tool_message(p: dict[str, Any]) -> dict[str, Any]:
    output = _output(p)
    args = p.get("args") or {}
    if p.get("tool") == "write_file" and p.get("status") == "SUCCESS":
        body = f"Wrote {args.get('bytes')} bytes to `{args.get('path')}`."
    else:
        body = f"```text\n{output}\n```" if output else "_(no output)_"
    return {"role": "assistant", "content": body,
            "metadata": {"title": _tool_title(p), "status": "done"}}


def _final_message(task: dict[str, Any], status: dict[str, Any]) -> str:
    result = task["result"] or {}
    if task["status"] == "PENDING":
        if status.get("queue_position"):
            return (f"⏳ _Waiting for a sandbox slot (queue position "
                    f"{status['queue_position']})…_")
        return f"⏳ _Preparing the sandbox ({status['status'].lower()})…_"
    if task["status"] == "RUNNING":
        return "⏳ _Working…_"
    text = result.get("reply") or ""
    if task.get("kind") == "files":
        return text if task["status"] == "SUCCEEDED" else \
            f"❌ **Not saved**: {task['error'] or text or 'unknown error'}"
    if task["status"] == "FAILED":
        text = f"❌ **Task failed**: {_error_hint(task['error'] or '')}" + (
            f"\n\n{text}" if text else "")
    return text + activity_markdown(result)


def _error_hint(error: str) -> str:
    """Readable cause for common model-service errors; the raw error is kept below."""
    hint = ""
    if "503" in error or "UNAVAILABLE" in error:
        hint = "the model service is overloaded right now (503). Try again in a minute."
    elif "429" in error or "RESOURCE_EXHAUSTED" in error:
        hint = "the model's request quota is used up (429). Try again later."
    if not hint:
        return error or "unknown error"
    return (f"{hint} Prompts starting with `[trace:...]` do not need the model.\n\n"
            f"```text\n{error[:400]}\n```")


MAX_EDITOR_BYTES = 256 * 1024
LANGUAGES = {".py": "python", ".md": "markdown", ".json": "json", ".yaml": "yaml",
             ".yml": "yaml", ".html": "html", ".css": "css", ".js": "javascript",
             ".ts": "typescript", ".sh": "shell", ".sql": "sql", ".c": "c", ".h": "c",
             ".cpp": "cpp", ".r": "r", ".dockerfile": "dockerfile"}
DOWNLOAD_DIR = Path(tempfile.gettempdir()) / "kubeagent-downloads"
DOWNLOAD_TTL_SECONDS = 600


def editor_language(path: str) -> str | None:
    return LANGUAGES.get(os.path.splitext(path)[1].lower())


def editor_text(data: bytes) -> str | None:
    """The file as editable text, or None for binary / too large files."""
    if len(data) > MAX_EDITOR_BYTES or b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def download_path(name: str, data: bytes) -> str:
    """Write a download into a private temp dir (old ones are removed after 10 min)."""
    DOWNLOAD_DIR.mkdir(mode=0o700, exist_ok=True)
    now = time.time()
    for old in DOWNLOAD_DIR.iterdir():
        try:
            if now - old.stat().st_mtime > DOWNLOAD_TTL_SECONDS:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    folder = Path(tempfile.mkdtemp(dir=DOWNLOAD_DIR))
    target = folder / (os.path.basename(name) or "download")
    target.write_bytes(data)
    return str(target)


def workspace_info(status: dict[str, Any], listing: dict[str, Any] | None) -> str:
    """``listing``: {"recovery_point", "task_id", "count"} of the shown file list."""
    if listing is None:
        return ""
    rp = listing["recovery_point"]
    source = (f"recovery point #{rp} (committed after task `{(listing['task_id'] or '')[:8]}`)"
              if rp else "the seed project (no task has run yet)")
    text = f"Showing **{listing['count']} files** from {source}."
    if status["status"] == "RUNNING" or status["latest_task"] and \
            status["latest_task"]["status"] in ("PENDING", "RUNNING"):
        text += (" ⏳ A task is running: this is the last committed state, and saving waits "
                 "until the task finishes.")
    elif status["status"] in ("SUSPENDED", "CREATED"):
        text += (" Saving resumes your Actor on a sandbox first (it may wait for a free "
                 "slot).")
    return text


def chat_messages(tasks: list[dict[str, Any]], events: list[dict[str, Any]],
                  status: dict[str, Any]) -> list[dict[str, Any]]:
    """Conversation view: each task's prompt, its executed tool steps (collapsible) and the
    final reply, all read from the task table and the durable TOOL_CALL events."""
    tools: dict[str, list[dict[str, Any]]] = {}
    for e in events:
        if e["type"] == "TOOL_CALL" and e["task_id"]:
            tools.setdefault(e["task_id"], []).append(e["payload"])
    messages: list[dict[str, Any]] = []
    for task in tasks:
        if task.get("kind") == "files":  # an edit/upload from the file panel
            messages.append({"role": "user", "content": f"📁 {task['prompt']}"})
        else:
            messages.append({"role": "user", "content": task["prompt"]})
        messages.extend(_tool_message(p) for p in tools.get(task["task_id"], []))
        messages.append({"role": "assistant", "content": _final_message(task, status)})
    return messages


def status_markdown(s: dict[str, Any]) -> str:
    lines = [f"### Actor `{s['actor_id']}` — **{s['status']}**",
             f"- Pod: `{s['pod_name'] or '—'}` on node `{s['node_name'] or '—'}`, "
             f"lease epoch {s['lease_epoch']}"]
    if s["queue_position"]:
        lines.append(f"- Waiting for a sandbox slot: queue position {s['queue_position']}")
    pool = s["pool"]
    lines.append(f"- Sandbox pool: {pool['standby']} standby, {pool['warming']} warming")
    if s["idle_seconds"] is not None:
        reclaim = ", sooner if a task needs this slot" if s["idle_reclaim_when_queued"] else ""
        lines.append(f"- Idle for {s['idle_seconds']:.0f}s "
                     f"(suspend after {s['idle_timeout_seconds']:.0f}s{reclaim})")
    lines.append(f"- Committed recovery point: {s['current_recovery_point_id'] or 'none'}; "
                 f"recovery attempts: {s['recovery_attempts']}")
    task = s["latest_task"]
    if task:
        lines.append(f"- Latest task `{task['task_id'][:8]}`: **{task['status']}**")
    return "\n".join(lines)


def build_page(service: KubeAgentService) -> gr.Blocks:
    def do_login(username: str, password: str):
        try:
            token = service.login(username or "", password or "")
        except AuthError:
            return None, "Login failed: invalid username or password.", ""
        return token, f"Signed in as **{service.user(token)}**.", ""

    def do_submit(token: str | None, prompt: str):
        try:
            user = service.user(token)
            result = service.submit(user, prompt)
        except AuthError:
            return "Please sign in first.", prompt
        except ActorBusy as exc:
            return (f"⚠️ Your Actor is busy (status {exc.status}); wait for task "
                    f"`{(exc.task_id or '')[:8]}` to finish.", prompt)
        except BadRequest as exc:
            return f"⚠️ {exc}", prompt
        mode = {"direct": "running on your existing sandbox",
                "queued": "queued for a sandbox slot",
                "deferred": "accepted; starts after the current lifecycle step"}[result["mode"]]
        return f"Task `{result['task_id'][:8]}` {mode}.", ""

    def refresh(token: str | None, shown: Any, files_rp: Any):
        try:
            user = service.user(token)
        except AuthError:
            return ("Not signed in.", [], [], [], [], None, "", gr.skip(), None)
        status = service.actor_status(user)
        actor_events = service.actor_events(user, 0, 1000, latest=True)
        tasks = service.tasks(user, 20)
        task_events: list[dict[str, Any]] = []
        if tasks:
            try:
                task_events = service.task_events(user, tasks[-1]["task_id"], 0, 1000)
            except NotFound:
                pass
        chat = chat_messages(tasks, actor_events, status)
        # Re-render the conversation only when it changed, so scrolling is not reset.
        key = json.dumps(chat, ensure_ascii=False, sort_keys=True)
        # The file list is read from storage only when a new recovery point is committed.
        rp = status["current_recovery_point_id"] or "seed"
        choices: Any = gr.skip()
        listing = files_rp
        if not files_rp or files_rp.get("rp") != rp:
            try:
                full = service.workspace(user)
            except BadRequest:
                full = None
            if full is not None:
                listing = {"rp": rp, "recovery_point": full["recovery_point"],
                           "task_id": full["task_id"], "count": len(full["files"])}
                choices = gr.update(choices=[f["path"] for f in full["files"]])
        return (status_markdown(status), gr.skip() if key == shown else chat,
                tool_rows(task_events), security_rows(task_events, actor_events),
                lifecycle_rows(actor_events), key, workspace_info(status, listing), choices,
                listing)

    def open_file(token: str | None, path: str | None):
        """Load a committed file into the editor; returns editor, download, opened, msg."""
        if not path:
            return gr.update(value="", language=None, interactive=False), None, None, ""
        try:
            user = service.user(token)
            data = service.read_workspace_file(user, path)
        except AuthError:
            return gr.skip(), None, None, "Please sign in first."
        except NotFound:  # a new file typed into the box
            opened = {"path": path, "sha256": None}
            return (gr.update(value="", language=editor_language(path), interactive=True),
                    None, opened, f"New file `{path}`: write it and press Save.")
        except BadRequest as exc:
            return gr.skip(), None, None, f"⚠️ {exc}"
        opened = {"path": path, "sha256": service.file_sha256(data)}
        text = editor_text(data)
        download = download_path(path, data)
        if text is None:
            return (gr.update(value=f"# binary or large file ({len(data)} bytes): "
                              "use Download", language=None, interactive=False),
                    download, None, "")
        return (gr.update(value=text, language=editor_language(path), interactive=True),
                download, opened, "")

    def save_file(token: str | None, opened: dict[str, Any] | None, content: str):
        if not opened:
            return opened, "Open or create a text file first."
        try:
            user = service.user(token)
            data = (content or "").encode("utf-8")
            result = service.save_workspace_files(
                user, [(opened["path"], data)], {opened["path"]: opened["sha256"]}, "Edit")
        except AuthError:
            return opened, "Please sign in first."
        except ActorBusy:
            return opened, "⚠️ Your Actor is busy; save again when the task has finished."
        except WorkspaceChangedError as exc:
            return opened, f"⚠️ Not saved: {exc}."
        except BadRequest as exc:
            return opened, f"⚠️ Not saved: {exc}"
        # Once committed, the saved content is the version this editor is based on.
        opened = {**opened, "sha256": service.file_sha256(data)}
        return opened, f"Saving `{opened['path']}` (task `{result['task_id'][:8]}`)…"

    def upload_files(token: str | None, folder: str, uploads: list[str] | None):
        if not uploads:
            return ""
        try:
            user = service.user(token)
            if len(uploads) > MAX_FILES_PER_SAVE:  # before reading any of them
                return f"⚠️ At most {MAX_FILES_PER_SAVE} files per upload."
            items = []
            for local in uploads:
                if os.path.getsize(local) > MAX_WRITE_BYTES:
                    return f"⚠️ {os.path.basename(local)} is larger than 1 MiB."
                name = os.path.basename(local)
                target = name if (folder or ".").strip() in ("", ".") else \
                    f"{folder.strip().strip('/')}/{name}"
                items.append((target, Path(local).read_bytes()))
            result = service.save_workspace_files(user, items, None, "Upload")
        except AuthError:
            return "Please sign in first."
        except ActorBusy:
            return "⚠️ Your Actor is busy; upload again when the task has finished."
        except BadRequest as exc:
            return f"⚠️ Not uploaded: {exc}"
        return (f"Uploading {', '.join(f'`{t}`' for t, _ in items)} "
                f"(task `{result['task_id'][:8]}`)…")

    def download_workspace(token: str | None):
        try:
            name, data = service.workspace_archive(service.user(token))
        except AuthError:
            return None
        except BadRequest:
            return None
        return download_path(name, data)

    # Downloads are copied into Gradio's cache: remove them after an hour.
    with gr.Blocks(title="KubeAgent", delete_cache=(600, 3600)) as page:
        token = gr.State(None)
        shown = gr.State(None)
        gr.Markdown("## KubeAgent — sandboxed coding agent on Kubernetes")
        with gr.Row():
            username = gr.Textbox(label="Username", scale=2)
            password = gr.Textbox(label="Password", type="password", scale=2)
            login_btn = gr.Button("Sign in", scale=1)
        login_msg = gr.Markdown()
        with gr.Row():
            with gr.Column(scale=3):
                chat = gr.Chatbot(label="Conversation", height=520,
                                  placeholder="Sign in and describe a task for the agent.")
                prompt = gr.Textbox(label="Task", lines=3,
                                    placeholder="e.g. Fix the failing tests in this project.")
                submit_btn = gr.Button("Submit task", variant="primary")
                submit_msg = gr.Markdown()
            with gr.Column(scale=2):
                status = gr.Markdown("Not signed in.")
                lifecycle = gr.Dataframe(headers=LIFECYCLE_HEADERS, label="Actor lifecycle",
                                         interactive=False, wrap=True)
        tools = gr.Dataframe(headers=TOOL_HEADERS, label="Tool call log (latest task)",
                             interactive=False, wrap=True)
        security = gr.Dataframe(headers=SECURITY_HEADERS, label="Security / fault events",
                                interactive=False, wrap=True)
        with gr.Accordion("Workspace files", open=True):
            files_info = gr.Markdown()
            with gr.Row():
                file_pick = gr.Dropdown(label="File (type a new path to create one)",
                                        choices=[], allow_custom_value=True, scale=4)
                reload_btn = gr.Button("Reload", scale=1)
                file_download = gr.DownloadButton("Download file", scale=1)
                archive_btn = gr.Button("Download workspace (.tar.gz)", scale=1)
            editor = gr.Code(label="Content", lines=18, interactive=False)
            with gr.Row():
                save_btn = gr.Button("Save", variant="primary", scale=1)
                upload_folder = gr.Textbox(label="Upload into folder", value=".", scale=2)
                upload_btn = gr.UploadButton("Upload files", file_count="multiple", scale=1)
            files_msg = gr.Markdown()
            archive_file = gr.File(label="Workspace archive", visible=True, interactive=False)
        opened = gr.State(None)
        files_rp = gr.State(None)
        outputs = [status, chat, tools, security, lifecycle, shown, files_info, file_pick,
                   files_rp]
        login_btn.click(do_login, [username, password], [token, login_msg, password])
        submit_btn.click(do_submit, [token, prompt], [submit_msg, prompt])
        file_pick.change(open_file, [token, file_pick],
                         [editor, file_download, opened, files_msg])
        reload_btn.click(open_file, [token, file_pick],
                         [editor, file_download, opened, files_msg])
        save_btn.click(save_file, [token, opened, editor], [opened, files_msg])
        upload_btn.upload(upload_files, [token, upload_folder, upload_btn], [files_msg])
        archive_btn.click(download_workspace, [token], [archive_file])
        timer = gr.Timer(1.0)
        timer.tick(refresh, [token, shown, files_rp], outputs, show_progress="hidden")
    return page
