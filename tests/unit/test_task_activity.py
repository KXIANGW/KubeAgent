"""The per-task record is built from tool results only and covers the current task."""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from kubeagent.agent.graph import render_task_status, task_activity
from kubeagent.config import DEFAULT_CONFIG_FILE, load_settings
from kubeagent.ui.page import activity_markdown


def call(cid, name, args):
    return AIMessage(content="", tool_calls=[{"id": cid, "name": name, "args": args,
                                              "type": "tool_call"}])


def result(cid, status="SUCCESS", executed=True):
    return ToolMessage(content="out", tool_call_id=cid,
                       artifact={"status": status, "executed": executed, "exit_code": 0})


def conversation():
    return [
        # earlier task: fixed calc.py
        HumanMessage("fix the bug"),
        call("a1", "write_file", {"path": "calc.py", "content": "x"}), result("a1"),
        call("a2", "run_tests", {}), result("a2"),
        AIMessage(content="Fixed calc.py."),
        # current task
        HumanMessage("fix the bug again"),
        call("b1", "run_tests", {}), result("b1", "EXECUTION_ERROR"),
        call("b2", "run_command", {"argv": ["rm", "-rf", "/"]}),
        result("b2", "POLICY_DENIED", executed=False),
        call("b3", "run_command", {"argv": ["ls"]}), result("b3"),
        call("b4", "run_command", {"argv": ["mv", "a.py", "b.py"]}), result("b4"),
        call("b5", "run_command", {"argv": ["python3", "-m", "pytest", "-q"]}), result("b5"),
        call("b6", "run_command", {"argv": ["python3", "gen.py"]}), result("b6"),
        call("b7", "write_file", {"path": "notes.md", "content": "y"}), result("b7"),
        call("b8", "run_tests", {}), result("b8"),
    ]


def test_activity_covers_only_the_current_task_and_executed_tools():
    activity = task_activity(conversation())
    assert activity == {
        "tools_executed": 7,  # the policy-denied rm is not counted
        "files_written": ["notes.md"],  # calc.py was written by the earlier task
        "file_commands": ["mv a.py b.py", "python3 gen.py"],
        "denied_calls": ["rm -rf /"],
        "last_test_status": "SUCCESS",
    }


def test_task_without_changes_reports_none():
    messages = conversation()[:7] + [
        HumanMessage("are the tests green?"),
        call("c1", "run_tests", {}), result("c1"),
    ]
    activity = task_activity(messages)
    assert activity["files_written"] == [] and activity["file_commands"] == []
    template = load_settings(config_file=DEFAULT_CONFIG_FILE).agent_task_status_prompt()
    text = render_task_status(template, activity)
    assert "Files written by write_file in this task: none" in text
    assert "Last test run in this task: passed" in text
    assert "(not executed): none" in text
    assert "$" not in text


def test_reply_panel_shows_the_record_separately():
    text = activity_markdown(task_activity(conversation()))
    assert "not written by the model" in text and "`notes.md`" in text
    assert activity_markdown({"reply": "old", "last_test_status": "SUCCESS"}).endswith(
        "Last test run: SUCCESS")
