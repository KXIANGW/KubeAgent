# KubeAgent — Progress and Agent Handoff

> 初始狀態：只有計畫書與開發交接文件，尚未驗證遠端環境、建立叢集、實作功能或建立實際 commit。本檔由 Codex / Claude Code 於每個主要階段驗收後更新。禁止將計畫或預期結果寫成完成事實。

## Current state

- Demo target: 2026-12-10（Asia/Taipei，確切時段未確認）；建議 12/09 feature freeze。
- Core status: IN PROGRESS（P0–P3 VERIFIED；P3 live LLM BLOCKED）；priority enhancement: DEFERRED until core ready.
- Checkpoint backend: 尚未選定（優先 exact-ID PostgresSaver，60 分鐘 PoC 失敗採核准 JSONB）。
- Current milestone: **P4a — IN PROGRESS**
- Actual Git branch / last commit: `main`；以 `git log -1` 取得
- Environment: 整合主機 `kk-linux`（Ubuntu 24.04.3, kernel 7.0.0-44-generic, x86_64, 20 CPU, 31 GiB RAM, ~196 GiB free）；user `kk` 屬 `docker` group，無 passwordless sudo
- Docker / kind / gVisor: Docker 28.5.1；kind v0.33.0 cluster `kubeagent`（node `kindest/node:v1.37.0@sha256:a1ed56cf…`, containerd 2.3.4, kindnetd v20260820）；gVisor `release-20261130.0` bundle（sha512 `8550a08e…4aaf`）以 extraMounts 掛載於兩 worker，RuntimeClass `gvisor`→handler `runsc` 實測可用
- LLM provider / credential: adapter `anthropic`（langchain-anthropic, default model `claude-opus-5-5`）已實作；主機上無 ANTHROPIC_API_KEY / `ant` 登入 → live LLM demo BLOCKED（需使用者提供 credential）。本機 Ollama 只有 `llama3.2:1b`（CPU），不適合作為 tool-calling demo。
- Blocking issue: 無。inotify 已由使用者調整為 512 / 524288（2026-12-06 驗證）
- Next action: P4a checkpoint（先做 60 分鐘 exact-ID PostgresSaver PoC）。

## Milestone tracker

| Phase | Status | Verification evidence / blocker | Commit reference |
|---|---|---|---|
| P0 Scaffold/preflight | VERIFIED | `uv sync` OK; `uv run pytest -q` 33 passed; `ruff check` clean; `make preflight` exit 0 on kk-linux (WARN INOTIFY_LOW) | docs: `add: project design and agent instructions`; scaffold: `add: project scaffold and development docs` |
| P1 Environment | VERIFIED | `uv run pytest tests/integration` 10 passed（3 Ready nodes、gVisor on both workers + runc baseline、hardening、PG/RustFS persistence、kindnet NetworkPolicy deny + positive controls、binary tar cross-node round trip） | `feat: set up local cluster and sandbox runtime` |
| P2 Actor runtime | VERIFIED | `tests/runtime` 19 passed（FakeKube + 真實 PG）；`tests/integration/test_p2_runtime.py` 真實 kind 3 actors/2 slots 通過；全套 87 passed | `feat: implement actor lifecycle and worker allocation` |
| P3 Coding agent/tools | VERIFIED (deterministic) / live LLM BLOCKED | `tests/integration/test_p3_agent.py` 3 passed（scripted bugfix trace 實際在 gVisor sandbox 執行 pytest 由 2 failed→4 passed；security probe trace）；unit policy/tools 全過；全套 156 passed | `feat: integrate coding agent and sandbox tools` |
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

### 2026-12-06 — Phase P1 — Claude Code

- Goal: kind multi-node + gVisor + storage + NetworkPolicy + binary exec PoC.
- Changes / files: `deploy/kind/{cluster.yaml.tmpl,runsc.toml}`、`deploy/kubernetes/{namespaces,runtimeclass,storage,networkpolicy,sandbox-pod.tmpl}.yaml`、`docker/sandbox.Dockerfile`、`scripts/{common,install_gvisor,setup_cluster,deploy_storage,apply_network_policy,cleanup_cluster}.sh`、`src/kubeagent/runtime/kube_exec.py`（固定 argv、binary、no TTY、bounded output、timeout、remote exit vs transport error）、`src/kubeagent/checkpoint/archive.py`（SPEC 8.2 archive validator + canonical rebuild，提前實作以解決 restore 問題）、config 增加 storage 欄位（SecretStr）、`tests/integration/*`、`tests/unit/test_archive.py`。
- Verification commands and actual results:
  - `scripts/setup_cluster.sh` → 3 nodes Ready（control-plane role=system；worker/worker2 role=sandbox）。
  - gVisor 證據：兩 worker 上 Pod 的 `/proc/version` = `Linux version 4.19.0-gvisor`；node 內 `crictl inspect` `runtimeType: io.containerd.runsc.v1`；runc Pod 顯示 host kernel 7.0.0-44 且 `io.containerd.runc.v2`。
  - containerd：node image 的 `/etc/containerd/config.toml` 為 `version = 2`；採 v2 patch（`io.containerd.grpc.v1.cri`），containerd 2.3.4 自動轉成 `io.containerd.cri.v1.runtime` runtimes.runsc。runsc 需 `systemd-cgroup = "true"`（runsc.toml，經 shim ConfigPath）。
  - Sandbox Pod 通過 PSS `restricted`；uid 10001、CapEff=0、無 SA token、read-only rootfs、`/workspace` `/tmp` emptyDir 可寫、limits 250m/1 CPU、256Mi/512Mi。
  - `uv run pytest tests/integration -q` → `10 passed in 45s`；`uv run pytest tests/unit -q` → `57 passed`。
  - NetworkPolicy（kindnet 原生支援，未改 CNI）：sandbox 對 PG svc/pod、RustFS、K8s API、DNS、internet(1.1.1.1:443)、另一 sandbox 全部無法連線；positive control：`kubeagent-system` 中 Pod 可連 PG/RustFS/API/DNS/internet，sandbox B 自身 listener 可用；不含 policy 的 `kubeagent-netcheck` namespace 可連 internet 但不能連 PG（storage ingress policy 生效）。
  - Storage：PG 17.12 / RustFS 1.0.7 固定在 control-plane，local PV 指向 host `.local/storage`（UID 1000 擁有，無需 sudo 清理）；rollout restart 後 PG row、RustFS object（1 MiB, sha256）皆保留。
  - Binary tar：含 NUL、非 ASCII 檔名/內容、200KB random，worker → worker2 經 trusted canonical archive 還原後 sha256 全一致。
- Environment / tested versions: kind v0.33.0、kindest/node v1.37.0、containerd 2.3.4、runsc release-20261130.0、kindnetd v20260820-69b56db7、postgres:17.12-alpine@sha256:f9cf3e1f…、rustfs/rustfs:1.0.7@sha256:69bd3c4d…、python:3.12.16-slim-trixie@sha256:5b5fe805…（sandbox base，pytest 9.2.0、git 2.47.3、GNU tar 1.35）。
- Blockers, limitations, failed tests:
  - 首次 restore 失敗（`tar: .: Cannot utime/Cannot change mode`）：sandbox 產生的 archive 含 `./` 根目錄 entry。依 SPEC 8.2 改為 trusted 端 canonical rebuild（只含 regular files/dirs、不含 root），之後通過。
  - `KUBERNETES_SERVICE_HOST` 由 kubelet 固定注入（非憑證）；API 不可達由 NetworkPolicy + 無 token 保證。
  - gVisor 中寫入唯讀 rootfs 回 `Permission denied`（runc 為 `Read-only file system`）；P6b 需分清 mechanism。
  - `kind create` 將 current-context 設為 `kind-kubeagent`（原本未設定 current-context）；專案所有指令仍明確帶 `--context`。
- Design decisions: 開發期間 trusted app 由 host 執行，經 loopback NodePort（127.0.0.1:15432 PG、127.0.0.1:19000 S3）存取 storage；credentials 本地生成於 `.local/secrets/`（git-ignored）。In-cluster app 部署留到 P6a/P7。
- Next exact step: P2 schema + scheduler。

### 2026-12-06 — Phase P2 — Claude Code

- Goal: Actor lifecycle、FIFO allocation、clean Pod worker manager（不依賴 LLM）。
- Changes / files: `src/kubeagent/db/{schema.sql,database.py}`（schema v1：users/actors/tasks/worker_slots/allocation_queue/recovery_points/events；partial unique index 保證每 Actor 1 個 active task、1 筆 active allocation；slot `actor_id` UNIQUE；FREE/RESERVED/ASSIGNED CHECK）、`src/kubeagent/actor/models.py`（狀態與合法 transition）、`src/kubeagent/runtime/{pods,runner,controller}.py`、`tests/conftest.py`（每測試獨立暫時 database）、`tests/runtime/*`、`tests/integration/test_p2_runtime.py`。
- 設計重點：DB transaction 原子 reserve（queue row → actor NOWAIT → FREE slot SKIP LOCKED；單一 scheduler thread，嚴格 FIFO by `enqueued_at, queue_id`），K8s 呼叫在 transaction 外，完成後以 epoch/assignment 驗證再套用；deterministic Pod name `ka-<actor>-e<epoch>`；create 結果不明時以名稱查詢、查不到才判定失敗、查詢也失敗則 QUARANTINED hold；Pod 刪除需確認 404/UID 不同才 FREE，否則 QUARANTINED 並由 quarantine tick 重查；`on_sandbox_lost` 先 bump epoch（fencing）再處理 slot；recovery 上限 1 initial + 2 retries；最小 startup reconcile（刪除殘留 Pod、actor 以 RECOVERY 重排或 SUSPENDED、未知 Pod 無法確認刪除時 quarantine 一個 FREE slot）。
- Verification commands and actual results:
  - `uv run pytest tests/runtime -q` → `19 passed`：3/2（2 RUNNING、1 QUEUED、無 Pod）、IDLE 保留 worker、suspend 後 FIFO 下一位拿到新 Pod、單 slot FIFO 順序、IDLE 直接執行不重新 enqueue、busy 拒絕、DB constraints、5/3 容量上限、create failure 重試、嘗試耗盡 FAILED、lost create response 不重複建 Pod、unknown outcome hold slot、stale result fencing、recovery retry limit、unconfirmed delete quarantine、CHECKPOINTING 期間新請求不遺失、Actor identity 與 Pod UID 無關、startup reconcile fail closed。
  - `uv run pytest tests/integration/test_p2_runtime.py -s` → passed：真實 gVisor Pods，2 RUNNING + 1 QUEUED，namespace 內 managed Pod 數最高 2；actor1 釋放後 actor3 取得不同 UID 新 Pod；FixtureRunner 回傳 hostname == Pod name（任務在自己的 sandbox 執行），3 個任務 SUCCEEDED，總時間 19.1s。
  - 全套 `uv run pytest -q` → `87 passed in 78s`；`ruff check` clean。
- Blockers, limitations: 並行 scheduler、多副本、完整 restart reconcile 依計畫延後；Idle 60s 自動 suspend 在 P4b。P2 的 `suspend_actor` 尚未做 checkpoint（`NoopLifecycle`），P4a 接入。
- Next exact step: P3 tools + agent（deterministic trace）。

### 2026-12-06 — Phase P3 — Claude Code

- Goal: LangChain + LangGraph coding agent，透過既有 runtime 在自己的 sandbox 執行受限工具。
- Changes / files: `src/kubeagent/agent/{policy,tools,graph,models,runner}.py`、`examples/demo-python-project/`（`calc.mean` off-by-one bug）、config 新增 LLM 欄位、`tests/unit/{test_policy,test_tools,test_models}.py`、`tests/integration/test_p3_agent.py`。
- 設計：LangGraph `agent → tools → agent` serial graph，`interrupt_after=["tools"]` 讓每個已執行工具成為 recovery boundary（P4a 接 commit）；一次只執行一個 tool call（多個時其餘回 "Not executed"）；step budget = `agent_max_steps`。工具皆為固定 argv：sandbox 端 helper script 為程式常數，agent 輸入只經 argv / stdin（不插入程式碼或 shell）；sandbox 端再做 realpath 檢查防 symlink escape。`run_command` 為 argv allowlist（python3 限 script/-c/-m pytest 等、pytest、read-only git、ls/cat/grep/find(無 -exec/-delete)/mkdir/cp/mv、rm 只能刪 workspace 內明確路徑）；`rm -rf /`、sh/bash、sudo、pip、curl、kubectl、docker、mount 等皆 POLICY_DENIED 且不 exec。TIMEOUT 時 reaper 殺除 PID 1 以外所有程序並確認；無法確認 → `SandboxLost`（回收 Pod、從 RP 恢復）。Tool 事件（TOOL_CALL）由 runtime 結果產生：status、executed、exit_code、duration、stdout/stderr（截斷、redact）。Scripted model 依對話內容決定下一步（恢復後可重播）。Seed workspace 由可信端 canonical archive 還原至空的 `/workspace`。
- Verification commands and actual results:
  - `uv run pytest tests/unit -q` → 123 passed（policy 31 deny / 13 allow cases、tools 不 exec 被拒指令、timeout reaper、adapter 建構）。
  - `uv run pytest tests/integration/test_p3_agent.py` → 3 passed：(1) bugfix trace：list_files SUCCESS → run_tests EXECUTION_ERROR（exit 1，"2 failed"）→ read_file → write_file → run_tests SUCCESS（exit 0，"4 passed"）；trusted verifier 以 sandbox 內 sha256sum 確認 calc.py = 修正版。(2) security probe：`rm -rf /` POLICY_DENIED、executed=false、exit_code null；寫入 `/usr/lib` 實際執行 exit 1（唯讀/權限錯誤）；env 無 KUBEAGENT/API_KEY/DATABASE/S3 等；mkdir/write/`rm -rf scratch` 合法成功且 calc.py 保留。(3) 兩 Actor 各自 Pod/workspace，內容不同。
  - 全套 `uv run pytest -q` → 156 passed（unit+runtime+integration）。
- Blockers: live LLM credential 未提供 → 真實 LLM E2E 未執行（不得宣稱）。`ScriptedChatModel` 僅供開發/量測，不等同真實 Agent demo。
- Next exact step: P4a exact checkpoint PoC。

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
