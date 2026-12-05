# KubeAgent — Progress and Agent Handoff

> 初始狀態：只有計畫書與開發交接文件，尚未驗證遠端環境、建立叢集、實作功能或建立實際 commit。本檔由 Codex / Claude Code 於每個主要階段驗收後更新。禁止將計畫或預期結果寫成完成事實。

## Current state

- Demo target: 2026-12-10（Asia/Taipei，確切時段未確認）；建議 12/09 feature freeze。
- Core status: IN PROGRESS（P0 VERIFIED）；priority enhancement: DEFERRED until core ready.
- Checkpoint backend: 尚未選定（優先 exact-ID PostgresSaver，60 分鐘 PoC 失敗採核准 JSONB）。
- Current milestone: **P1 — NOT STARTED**（等待使用者確認 inotify 主機設定後開始）
- Actual Git branch / last commit: `main`；以 `git log -1` 取得
- Environment: 整合主機 `kk-linux`（Ubuntu 24.04.3, kernel 7.0.0-44-generic, x86_64, 20 CPU, 31 GiB RAM, ~196 GiB free）；user `kk` 屬 `docker` group，無 passwordless sudo
- Docker / kind / gVisor: Docker 28.5.1 local daemon 可用（cgroup v2/systemd, overlay2, containerd 1.7.28, runc 1.3.0）；kind v0.33.0 已安裝（default node `kindest/node:v1.37.0`，與 kubectl v1.37.2 同 minor）；cluster 尚未建立；gVisor 未驗證（官方 latest 發佈為 `gvisor.tar.zstd` / `.tar.bz2` bundle + sha512）
- LLM provider / credential: 未確認（P3 live demo 需要；不寫入秘密值）
- Blocking issue: 無硬性 blocker。`fs.inotify.max_user_instances=128`、`max_user_watches=65536` 低於 kind 多節點建議值（512 / 524288），調整需管理員權限，已請使用者決定
- Next action: 使用者確認 inotify 設定後開始 P1（kind 1 CP + 2 workers、gVisor bundle extraMounts、kindnet NetworkPolicy、PostgreSQL/RustFS、binary tar exec round trip）。

## Milestone tracker

| Phase | Status | Verification evidence / blocker | Commit reference |
|---|---|---|---|
| P0 Scaffold/preflight | VERIFIED | `uv sync` OK; `uv run pytest -q` 33 passed; `ruff check` clean; `make preflight` exit 0 on kk-linux (WARN INOTIFY_LOW) | docs: `add: project design and agent instructions`; scaffold: `add: project scaffold and development docs` |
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

## Session log

### 2026-12-06 — Phase P0 — Claude Code

- Goal: repository scaffold + environment preflight.
- Changes / files: `pyproject.toml`, `uv.lock`, `.python-version`, `.gitignore`, `.env.example`（placeholders）, `README.md`, `Makefile`, `src/kubeagent/{__init__,config,preflight}.py`, `tests/unit/{test_config,test_preflight}.py`. 先將原始 handoff 文件獨立提交（`add: project design and agent instructions`）。
- Host tools installed (user-level, no sudo, checksum verified against official release files): `kind v0.33.0`、`uv 0.13.13` → `~/.local/bin`。未修改任何 host/Docker/cluster 設定；既有 minikube context 與其他 Docker containers 未觸碰。
- Verification commands and actual results:
  - `uv sync` → OK（pydantic 2 / pydantic-settings 2.16.4 / pytest 9.2.0 / ruff 0.17.6）
  - `uv run pytest -q` → `33 passed`（config defaults、5/3 上限、超限與無效值拒絕、env override、immutability；preflight 分類：tool missing、Docker permission denied、daemon unavailable、cluster present/absent、read-only 及 context pinning、inotify）
  - `uv run ruff check src tests` → `All checks passed!`
  - `make preflight` → exit 0：Docker OK、tools OK、`CLUSTER_ABSENT`、`INOTIFY_LOW` warning
- Environment / tested versions: Ubuntu 24.04.3、kernel 7.0.0-44-generic、Python 3.12.3、Docker 28.5.1、containerd 1.7.28（host）、kubectl v1.37.2、kind v0.33.0、uv 0.13.13、git 2.43.0、GNU tar 1.35。
- Blockers, limitations, failed tests: 無失敗測試。inotify 限制偏低（需管理員調整，未自行修改）。live LLM credential 未提供（不影響 P1/P2）。
- Design decisions and reason: config 以 pydantic-settings（`KUBEAGENT_*` env）集中、frozen；硬上限（5 actors / 3 slots / 1 task per actor）寫死於程式；`kube_context` 限定為 `kind-<cluster_name>`，避免誤操作其他叢集。preflight 僅 stdlib，可在 `uv sync` 前執行。後續依賴（LangGraph、FastAPI 等）在使用的 Phase 再加入。
- Commit message / hash: 見 `git log`。
- Next exact step: 使用者確認 inotify 後，P1：決定 kind node image digest、下載 gVisor bundle 至 `.local/gvisor/` 並核對 sha512、檢查 node containerd 版本與 config schema。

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
