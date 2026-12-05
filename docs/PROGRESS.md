# KubeAgent — Progress and Agent Handoff

> 初始狀態：只有計畫書與開發交接文件，尚未驗證遠端環境、建立叢集、實作功能或建立實際 commit。本檔由 Codex / Claude Code 於每個主要階段驗收後更新。禁止將計畫或預期結果寫成完成事實。

## Current state

- Demo target: 2026-12-10（Asia/Taipei，確切時段未確認）；建議 12/09 feature freeze。
- Core status: NOT STARTED；priority enhancement: DEFERRED until core ready.
- Checkpoint backend: 尚未選定（優先 exact-ID PostgresSaver，60 分鐘 PoC 失敗採核准 JSONB）。
- Current milestone: **P0 — NOT STARTED**
- Actual Git branch / last commit: 尚未查詢（接手時從 Git 取得）
- Environment: 未指定實際整合主機、未驗證；P0 記錄 hostname/Docker context、daemon 權限、versions
- Docker / kind / gVisor: 未驗證
- LLM provider / credential: 未確認（不寫入秘密值）
- Blocking issue: 尚未檢查遠端環境
- Next action: 先閱讀 AGENTS.md、PROJECT_SPEC.md、IMPLEMENTATION_PLAN.md，檢查 repository 與 preflight；開始 P0。

## Milestone tracker

| Phase | Status | Verification evidence / blocker | Commit reference |
|---|---|---|---|
| P0 Scaffold/preflight | NOT STARTED | — | — |
| P1 Environment | NOT STARTED | — | — |
| P2 Actor runtime | NOT STARTED | — | — |
| P3 Coding agent/tools | NOT STARTED | — | — |
| P4a Checkpoint consistency | NOT STARTED | — | — |
| P4b Suspend/resume | NOT STARTED | — | — |
| P5a Pod Recovery (core) | NOT STARTED | — | — |
| P5b Node pause/fast detection (priority enhancement) | DEFERRED | Core ready 後優先 | — |
| P6a UI | NOT STARTED | — | — |
| P6b Security | NOT STARTED | — | — |
| P7 Evaluation | NOT STARTED | — | — |
| P8 Optional | DEFERRED | — | — |

Valid status: NOT STARTED / IN PROGRESS / BLOCKED / VERIFIED / DEFERRED. VERIFIED requires actual core acceptance results (enhancements tracked separately); missing environment or live LLM evidence must be qualified. Commit hash can be filled at the next session or obtained directly from Git log (a commit cannot contain its own final hash). Do not create an extra commit solely to record the current commit hash.

## Enhancement tracker (do not block core commits)

| Work | Status | Evidence / blocker |
|---|---|---|
| P5b Node pause/recovery, Lease and active probe | DEFERRED | — |
| 5/3 capacity integration + expanded experiment matrix | DEFERRED | — |
| Full scheduler/restart/orphan/failure injection suite | DEFERRED | — |
| P8 optional tooling | DEFERRED | — |

## Session log template (append actual entries)

### YYYY-MM-DD — Phase Px — Codex / Claude Code

- Goal:
- Changes / files:
- Verification commands and actual results:
- Environment / tested versions:
- Blockers, limitations, failed tests:
- Design decisions and reason (if changed):
- Commit message / hash (if already available):
- Next exact step:

## Known decisions / constraints

See AGENTS.md and PROJECT_SPEC.md. No Redis, no Substrate Runtime, no Go, no process snapshot. 3 default / 5 max Actors, 2 default / 3 max sandbox slots, 60s idle. Optional CI/CD/monitoring last. Keep all core decisions in SPEC; do not fork contradictory instructions here.
