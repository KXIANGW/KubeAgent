"""Render plots and a Markdown summary from the raw experiment JSON (no re-measurement).

    uv run --group experiments python -m experiments.report
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

RESULTS = Path(__file__).resolve().parent / "results"
BLUE, ORANGE = "#257de0", "#f47230"  # reference categorical slots 1-2
TEXT, MUTED, GRID = "#191919", "#666666", "#e6e6e6"


def load(name: str) -> dict[str, Any] | None:
    path = RESULTS / f"{name}.json"
    return json.loads(path.read_text()) if path.exists() else None


def style(ax: Any, title: str, ylabel: str) -> None:
    ax.set_title(title, loc="left", color=TEXT, fontsize=11)
    ax.set_ylabel(ylabel, color=MUTED, fontsize=9)
    ax.tick_params(colors=MUTED, labelsize=8.5)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)


def paired_bars(ax: Any, groups: list[str], a: list[float], b: list[float],
                labels: tuple[str, str], fmt: str = "{:.2f}") -> None:
    width = 0.36
    xs = range(len(groups))
    for offset, values, color, label in ((-width / 2 - 0.01, a, BLUE, labels[0]),
                                         (width / 2 + 0.01, b, ORANGE, labels[1])):
        bars = ax.bar([x + offset for x in xs], values, width, color=color, label=label)
        for bar, v in zip(bars, values, strict=True):
            ax.annotate(fmt.format(v), (bar.get_x() + bar.get_width() / 2, bar.get_height()),
                        ha="center", va="bottom", fontsize=8, color=TEXT,
                        xytext=(0, 2), textcoords="offset points")
    ax.set_xticks(list(xs), groups)
    ax.legend(frameon=False, fontsize=8.5, labelcolor=TEXT)


def resource(data: dict[str, Any], lines: list[str]) -> None:
    by = {r["config"]: r for r in data["results"]}
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10, 3.6), width_ratios=(2.2, 1))
    for cfg, color in (("always-on", BLUE), ("dynamic", ORANGE)):
        tl = by[cfg]["pod_count_timeline"]
        ax1.step([t for t, _ in tl], [n for _, n in tl], where="post", color=color,
                 linewidth=2, label=f"{cfg} ({by[cfg]['slots']} slots)")
        ax1.annotate(cfg, (tl[-1][0], tl[-1][1]), color=TEXT, fontsize=8.5,
                     xytext=(4, 0), textcoords="offset points", va="center")
    style(ax1, "Sandbox Pods over time (3 actors, same workload)", "running sandbox Pods")
    ax1.set_xlabel("seconds since first request", color=MUTED, fontsize=9)
    ax1.set_yticks([0, 1, 2, 3])
    ax1.legend(frameon=False, fontsize=8.5, loc="lower left")
    vals = [by["always-on"]["pod_seconds"], by["dynamic"]["pod_seconds"]]
    bars = ax2.bar(["always-on", "dynamic"], vals, color=[BLUE, ORANGE], width=0.55)
    for bar, v in zip(bars, vals, strict=True):
        ax2.annotate(f"{v:.0f}", (bar.get_x() + bar.get_width() / 2, v), ha="center",
                     va="bottom", fontsize=8.5, color=TEXT, xytext=(0, 2),
                     textcoords="offset points")
    style(ax2, "Pod-seconds in 200 s", "pod-seconds")
    fig.tight_layout()
    fig.savefig(RESULTS / "resource_efficiency.png", dpi=150)
    plt.close(fig)
    lines += ["## 1. Resource efficiency (3 actors; always-on 3 slots vs dynamic 2 slots)", "",
              "| config | slots | idle timeout | pod-seconds | max Pods | mean Pods | tasks ok |"
              " max queue wait | median task latency |", "|---|---|---|---|---|---|---|---|---|"]
    for r in data["results"]:
        lines.append(f"| {r['config']} | {r['slots']} | {r['idle_timeout_s']:.0f} s | "
                     f"{r['pod_seconds']:.0f} | {r['max_pods']} | {r['mean_pods']} | "
                     f"{r['tasks_succeeded']}/{r['tasks_total']} | "
                     f"{r['queue_wait_s']['max']} s | {r['task_latency_s']['median']} s |")
    lines += ["", "CPU/RAM per Pod: NA (no metrics-server; host docker stats not used).",
              "![resource](resource_efficiency.png)", ""]


def suspend(data: dict[str, Any], lines: list[str]) -> None:
    rows = data["results"]
    groups = [f"{r['workspace_mib']} MiB" for r in rows]
    warm = [r["summary"]["warm_start_latency_s"]["median"] for r in rows]
    sus = [r["summary"]["suspended_start_latency_s"]["median"] for r in rows]
    fig, ax = plt.subplots(figsize=(6, 3.4))
    paired_bars(ax, groups, warm, sus, ("warm (Idle, holds Pod)", "suspended (new Pod)"),
                "{:.3f}")
    style(ax, "Task start latency (median of 3)", "seconds")
    fig.tight_layout()
    fig.savefig(RESULTS / "suspend_resume.png", dpi=150)
    plt.close(fig)
    lines += ["## 2. Warm vs suspended Actor (median of 3 per cell)", "",
              "| workspace | warm start | suspended start | Pod ready | restore | checkpoint "
              "commit | suspend | hash / conversation / test parity / new Pod |",
              "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        s = r["summary"]
        lines.append(
            f"| {r['workspace_mib']} MiB | {s['warm_start_latency_s']['median']} s | "
            f"{s['suspended_start_latency_s']['median']} s | {s['pod_ready_s']['median']} s | "
            f"{s['restore_s']['median']} s | {s['checkpoint_commit_s']['median']} s | "
            f"{s['suspend_s']['median']} s | {s['all_hash_ok']} / {s['all_conversation_ok']}"
            f" / {s['test_parity']} / {s['all_new_pod_after_resume']} |")
    lines += ["", "![suspend](suspend_resume.png)", ""]


def fault(data: dict[str, Any], lines: list[str]) -> None:
    rows = data["results"]
    scen = sorted({r["scenario"] for r in rows})
    get = {(r["scenario"], r["mode"]): r["summary"] for r in rows}
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10, 3.4))
    paired_bars(ax1, [f"scenario {s}" for s in scen],
                [get[(s, "restart")]["total_task_s"]["median"] for s in scen],
                [get[(s, "recovery")]["total_task_s"]["median"] for s in scen],
                ("restart whole task", "recovery point"), "{:.1f}")
    style(ax1, "Total task time with a Pod fault", "seconds")
    paired_bars(ax2, [f"scenario {s}" for s in scen],
                [get[(s, "restart")]["repeated_tool_executions"]["median"] for s in scen],
                [get[(s, "recovery")]["repeated_tool_executions"]["median"] for s in scen],
                ("restart whole task", "recovery point"), "{:.0f}")
    style(ax2, "Repeated tool executions", "tool calls")
    fig.tight_layout()
    fig.savefig(RESULTS / "fault_recovery.png", dpi=150)
    plt.close(fig)
    lines += ["## 3. Pod fault: restart whole task vs committed recovery point (3 runs each)",
              "", "A = fault during the first expensive step (nothing expensive committed yet);"
              " B = fault after an expensive step was committed.", "",
              "| scenario | mode | detect | new worker ready | fault→done | total task | "
              "repeated tools | all succeeded |", "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        s = r["summary"]
        lines.append(
            f"| {r['scenario']} | {r['mode']} | {s['detect_s']['median']} s | "
            f"{s['new_worker_s']['median']} s | {s['after_fault_to_done_s']['median']} s | "
            f"{s['total_task_s']['median']} s | {s['repeated_tool_executions']['values']} | "
            f"{s['all_succeeded']} |")
    lines += ["", "![fault](fault_recovery.png)", ""]


def overhead(data: dict[str, Any], lines: list[str]) -> None:
    by = {r["runtime"]: r["summary"] for r in data["results"]}
    keys = [("ready_s", "Pod ready"), ("exec_noop_s", "exec no-op"), ("cpu_s", "CPU loop"),
            ("file_io_s", "file I/O"), ("pytest_s", "pytest")]
    fig, ax = plt.subplots(figsize=(8, 3.4))
    paired_bars(ax, [k[1] for k in keys], [by["runc"][k]["median"] for k, _ in keys],
                [by["gvisor"][k]["median"] for k, _ in keys], ("runc", "gVisor (runsc)"),
                "{:.2f}")
    style(ax, "runc vs gVisor (median of 3 Pods; trusted-side wall time)", "seconds")
    fig.tight_layout()
    fig.savefig(RESULTS / "sandbox_overhead.png", dpi=150)
    plt.close(fig)
    lines += ["## 4. Sandbox overhead: runc vs gVisor (3 Pods each; per-Pod medians)", "",
              "| metric | runc | gVisor |", "|---|---|---|"]
    for k, label in keys:
        lines.append(f"| {label} | {by['runc'][k]['median']} s | {by['gvisor'][k]['median']} s |")
    lines += ["", "Times include the `kubectl exec` round trip (~0.13 s). runc is a baseline "
              "only.", "![overhead](sandbox_overhead.png)", ""]


def main() -> None:
    lines = ["# KubeAgent experiment summary", "",
             "Generated by `experiments/report.py` from the raw JSON in this directory "
             "(deterministic scripted agent, real kind + gVisor + PostgreSQL + RustFS).", ""]
    for name, fn in (("resource_efficiency", resource), ("suspend_resume", suspend),
                     ("fault_recovery", fault), ("sandbox_overhead", overhead)):
        data = load(name)
        if data is None:
            lines += [f"## {name}: not run", ""]
        else:
            fn(data, lines)
    lines += ["## 5. Security", "", "See `tests/integration/test_p6b_security.py` and the P6b "
              "table in docs/project/PROGRESS.md (policy vs. runtime isolation, with positive "
              "controls).", ""]
    (RESULTS / "SUMMARY.md").write_text("\n".join(lines))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
