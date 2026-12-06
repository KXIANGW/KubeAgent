"""Single-page Gradio UI: login, task input, agent reply, tool call log, security events
and Actor status. Everything shown is read from the durable event log / database through
the same ownership-checked service the REST API uses; nothing is synthesised here."""

from __future__ import annotations

import json
import shlex
from typing import Any

import gradio as gr

from kubeagent.api.service import (
    SECURITY_EVENTS,
    ActorBusy,
    AuthError,
    BadRequest,
    KubeAgentService,
    NotFound,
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

    return ("\n\n---\n**Recorded from this task's tool calls** (not written by the model)\n"
            f"- Files written: {listing(result.get('files_written') or [])}\n"
            f"- File commands / python3 runs: {listing(result.get('file_commands') or [])}\n"
            f"- Last test run: {result.get('last_test_status') or 'not run'}")


def status_markdown(s: dict[str, Any]) -> str:
    lines = [f"### Actor `{s['actor_id']}` — **{s['status']}**",
             f"- Pod: `{s['pod_name'] or '—'}` on node `{s['node_name'] or '—'}`, "
             f"lease epoch {s['lease_epoch']}"]
    if s["queue_position"]:
        lines.append(f"- Waiting for a sandbox slot: queue position {s['queue_position']}")
    if s["idle_seconds"] is not None:
        lines.append(f"- Idle for {s['idle_seconds']:.0f}s "
                     f"(suspend after {s['idle_timeout_seconds']:.0f}s)")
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
            return None, None, "Login failed: invalid username or password.", ""
        user = service.user(token)
        latest = service.actor_status(user)["latest_task"]
        return token, latest["task_id"] if latest else None, f"Signed in as **{user}**.", ""

    def do_submit(token: str | None, prompt: str, task_id: str | None):
        try:
            user = service.user(token)
            result = service.submit(user, prompt)
        except AuthError:
            return task_id, "Please sign in first.", prompt
        except ActorBusy as exc:
            return (task_id, f"⚠️ Your Actor is busy (status {exc.status}); wait for task "
                    f"`{(exc.task_id or '')[:8]}` to finish.", prompt)
        except BadRequest as exc:
            return task_id, f"⚠️ {exc}", prompt
        mode = {"direct": "running on your existing sandbox",
                "queued": "queued for a sandbox slot",
                "deferred": "accepted; starts after the current lifecycle step"}[result["mode"]]
        return result["task_id"], f"Task `{result['task_id'][:8]}` {mode}.", ""

    def refresh(token: str | None, task_id: str | None):
        try:
            user = service.user(token)
        except AuthError:
            return ("Not signed in.", "", [], [], [])
        status = service.actor_status(user)
        actor_events = service.actor_events(user, 0, 1000)
        task_events: list[dict[str, Any]] = []
        reply = ""
        if task_id:
            try:
                task = service.task(user, task_id)
                task_events = service.task_events(user, task_id, 0, 1000)
            except NotFound:
                task = None
            if task:
                if task["status"] in ("SUCCEEDED", "FAILED"):
                    result = task["result"] or {}
                    reply = (f"**{task['status']}** — {result.get('reply') or ''}"
                             + (f"\n\nError: {task['error']}" if task["error"] else "")
                             + activity_markdown(result))
                else:
                    reply = f"_Task {task['status'].lower()}…_"
        return (status_markdown(status), reply, tool_rows(task_events),
                security_rows(task_events, actor_events), lifecycle_rows(actor_events))

    with gr.Blocks(title="KubeAgent") as page:
        token = gr.State(None)
        task_id = gr.State(None)
        gr.Markdown("## KubeAgent — sandboxed coding agent on Kubernetes")
        with gr.Row():
            username = gr.Textbox(label="Username", scale=2)
            password = gr.Textbox(label="Password", type="password", scale=2)
            login_btn = gr.Button("Sign in", scale=1)
        login_msg = gr.Markdown()
        with gr.Row():
            with gr.Column(scale=3):
                prompt = gr.Textbox(label="Task", lines=3,
                                    placeholder="e.g. Fix the failing tests in this project.")
                submit_btn = gr.Button("Submit task", variant="primary")
                submit_msg = gr.Markdown()
                reply = gr.Markdown(label="Agent reply")
            with gr.Column(scale=2):
                status = gr.Markdown("Not signed in.")
                lifecycle = gr.Dataframe(headers=LIFECYCLE_HEADERS, label="Actor lifecycle",
                                         interactive=False, wrap=True)
        tools = gr.Dataframe(headers=TOOL_HEADERS, label="Tool call log", interactive=False,
                             wrap=True)
        security = gr.Dataframe(headers=SECURITY_HEADERS, label="Security / fault events",
                                interactive=False, wrap=True)
        outputs = [status, reply, tools, security, lifecycle]
        login_btn.click(do_login, [username, password], [token, task_id, login_msg, password])
        submit_btn.click(do_submit, [token, prompt, task_id], [task_id, submit_msg, prompt])
        timer = gr.Timer(1.0)
        timer.tick(refresh, [token, task_id], outputs, show_progress="hidden")
    return page
