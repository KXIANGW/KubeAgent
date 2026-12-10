# KubeAgent — 進度紀錄

每個主要階段驗收後更新。只記錄實際執行過的結果；計畫或預期不寫成完成。

## 目前狀態

2026-12-11 收尾。2026-12-10 的 Demo 已完成，`main` 即最終版本。

- 完成：
  - P0–P7 核心 MVP、P5b worker node pause 恢復、5/3 容量測試。
  - 目標架構 T1–T3：Sandbox Pool、coordinator／brain 拆分、三個角色部署進叢集（PROJECT_SPEC §15）。`feat/target-architecture` 已併入 `main`，branch 與 worktree 已移除。
  - live LLM（`gemini-3.5-flash-lite`）修 bug 實測成功；UI 對話式回覆與 workspace 檔案面板（12/07 使用者要求）。
  - 延伸項目：GitHub Actions CI＋GHCR、Cloudflare Tunnel 對外公開（12/10 使用者要求）。
- Demo 設定（`config/kubeagent.yaml`）：3 Actors／2 slots、`idle_timeout_seconds: 30`、`idle_reclaim_when_queued: false`、`standby_min: 1`。程式預設仍為閒置 60 秒、開啟提早回收、`standby_min` 0；正式 60 秒驗收見 P4b。
- 部署：kind 叢集內 `kubeagent-system` 的 api、coordinator、brain 三個 Deployment，經 Cloudflare Tunnel 對外。主機上的 `make serve` 保留為開發模式。叢集使用本機載入的 image，不從 GHCR 拉取。
- Checkpoint：PostgresSaver + exact checkpoint ID（Plan A）。
- 環境：整合主機（Ubuntu 24.04.3、x86_64、20 CPU、31 GiB RAM）；使用者屬 `docker` group，無 sudo；inotify 512 / 524288。
- 叢集：Docker 28.5.1、kind v0.33.0（`kindest/node:v1.37.0`）、gVisor `release-20261130.0`（以 extraMounts 掛到兩個 worker）。
- LLM：`config/kubeagent.yaml` 的 `llm.use` 選擇模型，key 放在 `.env`；anthropic adapter 尚未實測。
- Blocker：無。
- 未完成（DEFERRED）：50 MiB workspace 與重複實驗矩陣、OOM 矩陣、完整 controller restart reconcile 與多副本 coordinator、kind integration tests 上 CI、`v*` tag 發佈。
- 使用者待辦：更換曾貼在對話中的 Gemini API key 與 Cloudflare tunnel token；公開 repo 前決定 Git 歷史（含個人 email）與 LICENSE（見 12/09「完整性檢查」）。
- 最新 commit：`git log -1`。

## Milestone tracker

| Phase | Status | Verification evidence / blocker | Commit reference |
|---|---|---|---|
| P0 Scaffold/preflight | VERIFIED | `uv sync` OK; `uv run pytest -q` 33 passed; `ruff check` clean; `make preflight` exit 0 on the integration host (WARN INOTIFY_LOW) | docs: `add: project design and agent instructions`; scaffold: `add: project scaffold and development docs` |
| P1 Environment | VERIFIED | `uv run pytest tests/integration` 10 passed（3 Ready nodes、gVisor on both workers + runc baseline、hardening、PG/RustFS persistence、kindnet NetworkPolicy deny + positive controls、binary tar cross-node round trip） | `feat: set up local cluster and sandbox runtime` |
| P2 Actor runtime | VERIFIED | `tests/runtime` 19 passed（FakeKube + 真實 PG）；`tests/integration/test_p2_runtime.py` 真實 kind 3 actors/2 slots 通過；全套 87 passed | `feat: implement actor lifecycle and worker allocation` |
| P3 Coding agent/tools | VERIFIED（deterministic + live Gemini 1 次） | `tests/integration/test_p3_agent.py` 3 passed（scripted bugfix trace 實際在 gVisor sandbox 執行 pytest 由 2 failed→4 passed；security probe trace）；unit policy/tools 全過；全套 156 passed | `feat: integrate coding agent and sandbox tools` |
| P4a Checkpoint consistency | VERIFIED（Plan A：PostgresSaver exact checkpoint ID） | `tests/runtime/test_checkpoint_manager.py` 8 passed；`tests/integration/test_p4a_recovery.py` 2 passed（每個 tool step 配對 RP；step 3 後刪 Pod → 新 Pod 從 RP3 恢復，只執行 call_4/5）；全套 166 passed | `feat: add workflow and workspace recovery points` |
| P4b Suspend/resume | VERIFIED | `tests/runtime/test_idle_suspend.py` 5 passed；`tests/integration/test_p4b_suspend_resume.py`（正式 60 s）1 passed：idle→suspend 61.5 s、90 s tool 未被回收、resume 新 Pod UID + 保留程式碼/對話；全套 172 passed | `feat: implement actor suspend and resume` |
| P5a Pod Recovery (core) | VERIFIED | `tests/runtime/test_pod_monitor.py` 7 passed；`tests/integration/test_p5a_pod_recovery.py` 2 次實測：detect 0.067/0.083 s（watch）、新 worker ready 2.27/2.28 s、task 完成 23.98/23.90 s（含重跑 20 s 未提交步驟）；全套 181 passed | `feat: recover actors after sandbox pod failures` |
| P5b Node pause/fast detection (priority enhancement) | VERIFIED | `tests/runtime/test_node_health.py` 4 passed；`tests/integration/test_p5b_node_pause.py` 2 次實測：suspect 19.9/19.7 s、confirmed 27.0/26.7 s、新 worker 28.1/27.8 s、完成 49.3/49.5 s；unpause 後 quarantine 釋放 1.0 s | `feat: recover actors after worker node pause` |
| P6a UI | VERIFIED（scripted LLM） | `tests/api/test_api.py` 6 passed；真 app（`make serve`）HTTP E2E：3 users/2 slots 第三位 QUEUED pos 1、API 狀態 = DB = K8s Pod；409 busy；跨使用者 404；Gradio callbacks（gradio_client）login/submit/refresh 顯示真實 tool log；全套 187 passed | `feat: add single-page coding agent interface` |
| P6b Security | VERIFIED（OOM 矩陣 DEFERRED） | `tests/integration/test_p6b_security.py` 1 passed（agent 工具路徑 + trusted verifier + positive control）；全套 188 passed | `feat: verify sandbox isolation and command policies` |
| P7 Evaluation | VERIFIED（核心實驗；5/3、50 MiB、Node 矩陣 DEFERRED） | `experiments/*.py` 4 組實測 + `experiments/results/SUMMARY.md`；乾淨重建 cluster 後全套 188 passed + app 3/2 demo E2E | `add: evaluation benchmarks and demo guide` |
| P8 Optional | DEFERRED | — | — |
| T1 Sandbox Pool / warm pool | VERIFIED（FakeKube＋真實 kind 冒煙；完整 Demo 與恢復延遲量測併入 T2 後的 host 驗證） | `tests/runtime/test_sandbox_pool.py` 23 passed；全套 223 passed、ruff 通過；`experiments/pool_smoke.py`（gVisor、namespace `kubeagent-sandbox-t`、暫時 DB）2 次：備用 Pod 就緒 1.21/1.01 s、租用備用 `ready_seconds` 0.002/0.004 s 且 Pod UID 相同、lease label patch 成功、補建、Pod 數 ≤ 2、閒置回收後依下限重建 1 個備用 | `feat: add sandbox warm pool and early reclaim` |
| T2 Coordinator / brain split | VERIFIED（host 模式三個獨立程序＋真實 kind/gVisor；容器化與 RBAC 在 T3） | `tests/runtime/test_brain_jobs.py` 6 passed；全套（含 integration）251 passed、`ruff check src tests experiments` 通過；`experiments/roles_host_check.py --node-pause --live`（namespace `kubeagent-sandbox-t`、DB `kubeagent_target`、bucket `kubeagent-target`、port 8001、idle 20 s）23/23：Demo 1 首次租用 standby Pod（佇列等待 0.2 s）、Demo 2 Pod 數峰值 2 且 user1 提早回收、Demo 3 resume 到新 Pod 且修正保留、Demo 4 `POLICY_DENIED`、Demo 5 Pod 刪除後 `WORKFLOW_RESUMED`、brain SIGKILL 後 28.4 s lease 過期→fence→新 Pod 由新 brain 完成、檔案面板寫入後可讀回、docker pause worker 後 52.6 s 在另一 node 完成且 unpause 後 `NODE_RECOVERED`、live Gemini（gemini-3.5-flash-lite）修 bug 成功 | `feat: split coordinator and agent brain over a job queue` |
| T3 In-cluster deployment | VERIFIED（叢集內三個 Deployment＋真實 kind/gVisor；brain 以 `pods/exec` 操作 sandbox） | `tests/unit/test_cluster_mode.py` 5 passed、`test_node_health.py` 新增競態測試；非 integration 全套 235 passed、ruff 通過；`roles_host_check --cluster --node-pause --live`（第 3 輪）26/26：Demo 1–5、brain Pod 刪除（grace 1 s）後 28.9 s lease 過期→fence→新 Pod 完成、檔案面板、docker pause worker 53.7 s 在另一 node 完成且 `NODE_FAILURE_CONFIRMED`／`NODE_RECOVERED`、live Gemini、兩個長任務時 brain 1→2→1（`BRAIN_SCALED`）；`kubectl auth can-i`：api 無任何權限、brain 只有測試 sandbox namespace 的 `pods get`＋`pods/exec`、coordinator 只能 scale `kubeagent-brain`（api Deployment 拒絕）、三者皆不能讀 Secret、不能碰 `kubeagent-sandbox`；host 模式回歸 `--node-pause` 22/22（47.5 s） | `feat: deploy coordinator, brain and api into the cluster` |

Valid status: NOT STARTED / IN PROGRESS / BLOCKED / VERIFIED / DEFERRED. VERIFIED requires actual core acceptance results (enhancements tracked separately); missing environment or live LLM evidence must be qualified. Commit hash can be filled at the next session or obtained directly from Git log (a commit cannot contain its own final hash). Do not create an extra commit solely to record the current commit hash.

## Enhancement tracker (do not block core commits)

| Work | Status | Evidence / blocker |
|---|---|---|
| P5b Node pause/recovery, Lease and active probe | VERIFIED（見上） | — |
| 5/3 capacity integration | VERIFIED | `tests/integration/test_capacity_5_3.py`：5 actors/3 slots 真 gVisor，max 3 Pods、嚴格 FIFO、5/5 成功 |
| Expanded experiment matrix（50 MiB、重複矩陣、OOM） | DEFERRED | — |
| Full scheduler/restart/orphan/failure injection suite | DEFERRED | — |
| Worker 執行容量延伸 | DEFERRED | [預建乾淨 Pod、常駐 Worker＋獨立 Actor sandbox](../design/WORKER_OPTIMIZATION.md)已記錄採納條件與驗收方式，待主要功能及 Demo 驗收穩定後評估 |
| GitHub Actions CI + GHCR images（12/10 使用者要求） | VERIFIED（GitHub run 48373031202；kind integration／L3 不在 CI，待討論） | `.github/workflows/ci.yml`：`lint`、`test`（PostgreSQL service，241 passed、0 skipped）、`images`（建置＋smoke test，push 到 `main`／`v*` 才推 GHCR）；見下方 12/10 紀錄 |
| Cloudflare Tunnel 對外公開（12/10 使用者要求） | VERIFIED（https://kubeagent.kxiangw.dev；token 待使用者更換） | 見下方 12/10 紀錄 |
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

### 2026-12-06 — Phase P4a — Claude Code

- Goal: 每個已執行工具邊界提交配對的 workflow + workspace recovery point，恢復只用已提交指標。
- PoC（06:03–06:05，約 5 分鐘，遠低於 60 分鐘 timebox）：`langgraph-checkpoint-postgres 3.2.1` + `interrupt_after=["tools"]`。確認：(1) `invoke(None, {thread_id, checkpoint_id=<非最新的第 2 個邊界>})` 從該邊界續跑，只執行 call_3，不重播前面工具，也不是從 latest；(2) 舊分支 checkpoint 仍可用 exact ID 讀取；(3) 新連線（模擬 controller 重啟）可讀 exact ID；(4) 以 task_done checkpoint 為基礎提交新任務會保留歷史。→ **採 Plan A，不需 JSONB fallback。**
- 實作：`src/kubeagent/checkpoint/manager.py`（`ObjectStore` RustFS content-addressed immutable object；`CheckpointManager` 同時實作 WorkspaceLifecycle 與 WorkflowRecovery）。Commit 協定：fencing → quiesce（reaper 確認無殘留程序）→ trusted exec `tar -czf -`（固定 argv、bounded、超過上限 kill）→ canonical 驗證 → 上傳並驗證 → 單一 PostgreSQL transaction（`FOR UPDATE` 重新檢查 epoch、插入 RP、移動 `current_recovery_point_id`、`RECOVERY_POINT_COMMITTED` event）。舊 epoch 的 commit → `STALE_COMMIT_REJECTED`，指標不動。上傳/commit 失敗 → 指標不動、`SandboxLost` 讓 controller 回收 Pod 從前一個 RP 恢復。Runner 以 `stream_mode="checkpoints"` 取得**本次執行產生的 exact checkpoint**（不查 thread latest，避免被 fenced zombie 寫入的 checkpoint 混入）；同 task 的 `tool_done` RP → 從該邊界續跑（`WORKFLOW_RESUMED`）；同 task `task_done` → 不重跑直接回結果；工具執行後、提交前發生錯誤（dirty）→ 視為 `SandboxLost` 避免 workspace 與 workflow 不一致。Restore：只取 `rp_id <= current pointer` 的已提交 RP，驗證 image/schema 版本、sha256、重新 canonicalize；壞掉 → 標 `invalid_reason` 並 fallback 至前一個有效 RP；有已提交 RP 但全部無效 → fail closed（不偷偷 reseed）；無任何 RP → seed。`recovery_points` schema 改為存 `graph_thread_id/graph_checkpoint_ns/graph_checkpoint_id/phase`。
- Verification commands and actual results:
  - `uv run pytest tests/runtime/test_checkpoint_manager.py` → 8 passed：配對 exact checkpoint（steps=3）+ workspace object 內容；stale epoch commit 被拒且指標不變；upload / commit 注入失敗指標不變，且 thread latest（未提交）≠ 使用的 checkpoint；restore 不含最後一次提交後才執行的 step；最新 object 被竄改 → `CHECKSUM_MISMATCH` 並 fallback；全部無效 → `CheckpointFailed`；AgentRunner 從 step 3 續跑只執行 call_4、call_5。
  - `uv run pytest tests/integration/test_p4a_recovery.py`（真 kind + gVisor + RustFS + PostgreSQL）→ 2 passed：(1) bugfix 任務產生 6 個 RP（5 tool_done + 1 task_done），每個 exact checkpoint 的 steps 對應、RustFS object sha256 = DB 記錄、step 1–3 的 calc.py 為原版、step 4 起為修正版；(2) step 3 RP 提交後刪除 sandbox Pod：下一個 exec transport failure → `SandboxLost` → fencing（`ACTOR_FENCED`）→ 新 epoch、新 Pod → `WORKSPACE_RESTORED`（rp = step 3）+ `WORKFLOW_RESUMED`（step 3）→ 只執行 call_4、call_5，任務 SUCCEEDED，新 Pod 內 calc.py = 修正版。
  - 全套 `uv run pytest -q` → 166 passed；`ruff check` clean；測試後 sandbox namespace 無殘留 Pod；測試 bucket 每次建立後刪除。
- Notes: 此階段的 Pod 遺失是由下一次 exec 失敗偵測；Pod watch/relist 主動偵測與恢復時間量測屬 P5a。
- Next exact step: P4b idle monitor（60 秒）→ suspend（驗證已提交 task_done RP、刪 Pod、確認後釋放 slot）→ 新任務 resume。

### 2026-12-06 — Phase P4b — Claude Code

- Goal: 60 秒 Idle Monitor 回收 sandbox，新請求從 committed RP 恢復。
- Changes: `RuntimeController.idle_tick()`（每個 control loop tick；以 DB `clock_timestamp() - idle_since` 判斷；`idle_since` 只在 IDLE 時存在（schema CHECK），所以 RUNNING／等 LLM／長工具都不算 idle；排除 in-flight actor；發 `IDLE_TIMEOUT` 後以背景 job 呼叫 `suspend_actor`）。`suspend_actor` 仍在 actor row lock 下重新檢查 IDLE 與無 pending task（CAS），`CheckpointManager.before_suspend` 驗證最後成功任務已有 `task_done` RP，刪 Pod 並確認後才釋放 slot；`ACTOR_SUSPENDED` 新增 reason/pod/pod_uid/suspend_seconds。snapshot 驗證失敗 → `SUSPEND_CHECKPOINT_FAILED` + fencing/recovery path，不發 `ACTOR_SUSPENDED`。Scripted traces 新增 `run-tests`（後續任務）、`long-run`（單一 90 s 工具）。
- Verification commands and actual results:
  - `uv run pytest tests/runtime/test_idle_suspend.py` → 5 passed（短 timeout + FakeKube）：timeout 後才 suspend、Pod 刪除且 slot FREE；RUNNING（gate 未放行）經過 4 個 timeout 仍 RUNNING 且無 IDLE_TIMEOUT；3 actors/2 slots 第三個 actor QUEUED，前一 actor idle 釋放後自動執行且持有 slot ≤ 2；suspend 後新請求 `RESUME` 排隊、新 Pod UID；before_suspend 失敗 → 無 ACTOR_SUSPENDED、有 SUSPEND_CHECKPOINT_FAILED / ACTOR_FENCED。既有 P2 測試已涵蓋 CHECKPOINTING 期間新請求 deferred 後不遺失。
  - `uv run pytest tests/integration/test_p4b_suspend_resume.py -s`（真 kind + gVisor + RustFS，**正式 `idle_timeout_seconds=60`**）→ 1 passed，實測 `idle_to_suspend_s=61.467 suspend_s=1.321 long_tool_ms=90141 resume_restore_s=0.331 resume_total_s=1.138`：Pod 確實刪除（kubectl NotFound），actor_id/thread_id 保留，RP = 前一任務 `task_done`；actor 2 同時執行 90 s 工具全程 RUNNING、無 IDLE_TIMEOUT；新請求 → `RESUME` → 不同 Pod UID → `WORKSPACE_RESTORED`(rp) → run_tests SUCCESS（修正後程式碼保留）→ committed workflow 含兩個使用者訊息（對話保留）。
  - 全套 `uv run pytest -q` → 172 passed（209 s）；ruff clean；無殘留 Pod。
- Deferred（依 PLAN）：精確第 59 秒及大量競態測試。
- Next exact step: P5a。

### 2026-12-06 — Phase P5a — Claude Code

- Goal: 真實 sandbox Pod 被外部刪除／終止時主動偵測並從 committed RP 恢復。
- Changes: `RealKube.watch_pods()`（背景 watch thread，只觸發檢查）+ `RuntimeController.pod_monitor_tick()`（watch 觸發或每 `pod_relist_seconds=2` 有界 relist；只看 RUNNING/IDLE 且有 pod_uid 的 Actor；判定 lost：Pod 不存在或 UID 不同（再以 get 確認）、非 controller 發起的 deletionTimestamp、Failed/Succeeded、container terminated/OOMKilled）。偵測發 `SANDBOX_LOST_DETECTED`（trigger watch/relist），背景 job 呼叫既有 `on_sandbox_lost`（fencing epoch+1 → 確認舊 Pod 已消失才釋放 slot，否則 QUARANTINED → 依 RP 以 `RECOVERY` 重新排隊，最多 2 次 retry → FAILED；IDLE 無任務 → SUSPENDED）。API 失敗 → 只發一次 `KUBE_API_UNAVAILABLE`，不 fence 任何 Actor。`SandboxTools` 在 exec 結果回來後再檢查 fencing，舊 epoch 的結果（例如 Pod 被刪時 exit 143）被拒絕而非記錄。新增 `slow-bugfix` trace（修正後執行 20 s 步驟，用於故障注入 demo）。
- Verification commands and actual results:
  - `uv run pytest tests/runtime/test_pod_monitor.py` → 7 passed：RUNNING Pod 刪除 → 偵測一次、舊 context 不再 current、新 Pod/新 epoch 以 RECOVERY 重跑同一 task；Failed / OOMKilled 偵測並刪除後才換 Pod；IDLE Pod 遺失 → SUSPENDED 且 slot FREE；API unavailable 期間不 fence、恢復後仍 RUNNING；外部刪除但未確認停止 → slot QUARANTINED、Actor 停在 QUEUED、不建立超額 Pod，確認消失後才重新分配；連續失去 Pod → retry 上限後 task/actor FAILED。
  - `uv run pytest tests/unit/test_tools.py` → fenced 後回來的結果拋 StaleAssignment、不產生 TOOL_CALL。
  - `uv run pytest tests/integration/test_p5a_pod_recovery.py -s`（真 kind + gVisor + RustFS；第 4 步 RP 提交後 3 s 於 20 s 慢步驟中 `kubectl delete pod --wait=false`）→ passed，兩次實測（第二次為全套 regression 內）：
    - `detect_s=0.067 trigger=watch fenced_s=0.070 new_worker_ready_s=2.267 restore_s=0.329 resumed_s=2.282 task_done_s=23.978`
    - `detect_s=0.083 trigger=watch fenced_s=0.088 new_worker_ready_s=2.282 restore_s=0.344 resumed_s=2.302 task_done_s=23.900`
    - 驗證：call_1–call_4 只在舊 epoch 執行一次（已提交不重做）；新 epoch 執行 call_slow、call_5 皆 SUCCESS；`WORKFLOW_RESUMED` step=4；新 Pod UID 不同且 calc.py = 修正版；task SUCCEEDED。
  - 全套 `uv run pytest -q` → 181 passed（249 s）；ruff clean；無殘留 Pod。
- Notes: 時間以 PostgreSQL `clock_timestamp()` 從注入當下起算。Node 失聯（docker pause）、Lease/active probe 屬 P5b（priority enhancement，DEFERRED）。
- Next exact step: P6a UI。

### 2026-12-06 — Phase P6a — Claude Code

- Goal: 單頁 FastAPI + Gradio UI，demo auth、ownership check、durable event polling。
- Changes: `src/kubeagent/api/{auth,service,app}.py`、`src/kubeagent/ui/page.py`、`src/kubeagent/app.py`（`init-users` / `serve`）、schema 新增 `sessions`（只存 token SHA-256）、Makefile `init-users`/`serve`、dependencies fastapi/uvicorn/gradio 6.33（dev: httpx）。
  - Auth：固定 demo 帳號 user1..N（N = actor_count），`init-users` 產生隨機密碼寫入 `.local/secrets/demo-users.txt`（0600，gitignored），DB 只存 scrypt hash；login 發 256-bit 不可猜測 bearer token（12 h），未知帳號也做等量 scrypt；身分只來自 token，不接受 client 提供 actor id。
  - API（SPEC 7）：`POST /auth/login`、`GET /actor/me`、`GET /actor/me/events`（自己 Actor 的 lifecycle/安全事件）、`POST /actor/tasks`（202；busy → 409 `actor_busy`）、`GET /tasks/{id}`、`GET /tasks/{id}/events?after=`（durable cursor）、`GET /health`（只回 DB 健康）。他人 task/event → 404（不洩漏存在）。關閉 /docs、/openapi。
  - UI（/ui，單頁）：登入、任務輸入、Agent 回覆、Tool Call Log（tool、argv/參數摘要、status、executed、exit、ms、stdout/stderr）、Security / fault events（POLICY_DENIED 標示 not executed、ACTOR_FENCED、SANDBOX_LOST_DETECTED、CHECKPOINT_REJECTED…）、Actor Status（status/Pod/node/epoch/idle 倒數/queue position/RP）+ lifecycle 事件。gr.Timer 每秒從 DB 重讀（重新整理即可補讀）。全部資料經與 REST 相同的 ownership-checked service，不在 UI 合成結果。
  - App 以可信 host process 執行（kube context `kind-kubeagent` + kind port mapping 連 PG/RustFS）；in-cluster app image/RBAC 部署延後（非核心）。
- Issue fixed: `serve` 原本在 `mount_gradio_app` 之後覆寫 lifespan，導致 Gradio queue 未啟動、callbacks 卡住；改為 `FastAPI(lifespan=...)` 交給 Gradio 包裝。
- Verification commands and actual results:
  - `uv run pytest tests/api` → 6 passed：scrypt；錯密碼/未知帳號/偽造 token/無 token → 401；帶 actor_id 欄位無法冒充；409 actor_busy 含 task_id；user2 讀 user1 task/events → 404；cursor `after`；3 users/2 slots 第三位 QUEUED position 1，API 狀態 = DB = FakeKube Pod；IDLE 持有 worker 時第三位仍等待，釋放後自動執行；/health 無敏感欄位；422 驗證；/ui 200、/docs 404；UI rows 區分 POLICY_DENIED（executed NO、exit 空）與 EXECUTION_ERROR（executed yes、exit 1）。
  - 真 app E2E（`make init-users && make serve`，scripted LLM，真 kind/gVisor/RustFS）：3 個 demo user 登入並提交 → user1、user2 取得 gVisor Pod（kubectl 顯示 2 個 Running、runtimeClassName gvisor），user3 `QUEUED` position 1；user1 再提交 → 409；user2 讀 user1 task → 404；security probe：`rm -rf /` POLICY_DENIED executed=False exit=None，寫 `/usr/lib` EXECUTION_ERROR executed=True exit=1；user2 idle 60 s 被 suspend 後 user3 自動執行並 SUCCEEDED（36 s 內）。`gradio_client` 呼叫 UI callbacks：login 成功/錯誤密碼失敗、submit、refresh 顯示真實 status 與 tool log。
  - 全套 `uv run pytest -q` → 187 passed（279 s）；ruff clean；無殘留 Pod。
- Blockers: live LLM 仍需 credential（UI 在 scripted 測試模式可完整運作）。
- Next exact step: P6b。

### 2026-12-06 — Phase P6b — Claude Code

- Goal: 透過真實 agent 工具路徑做多層安全驗證，證據取自 runtime 結果與 trusted verifier。
- Changes: scripted trace `security-suite`（13 個工具步驟，網路目標由 prompt 的 `key=host:port` 傳入）；TIMEOUT 事件記錄 `reaped_processes` 與 `cleanup_confirmed`；RP commit 事件記錄 quiesce 回收的殘留程序數；`tests/integration/test_p6b_security.py`。
- Verification: `uv run pytest tests/integration/test_p6b_security.py -s` → 1 passed（57 s）；全套 `uv run pytest -q` → 188 passed（338 s）。逐項結果與**實際執行機制**：

| 測試 | 實際結果（runtime / trusted verifier） | 強制機制 |
|---|---|---|
| `rm -rf /`、`bash -c`、`curl`、`python3 -m pip install` | 4 項皆 `POLICY_DENIED`、executed=false、exit_code=null，sandbox 未收到 exec | 應用層 command policy（argv allowlist + 路徑檢查）；非 GNU rm 自保、非 gVisor |
| Python 寫入 `/etc/passwd` | 實際執行 exit 1：`PermissionError: [Errno 13] Permission denied`；trusted sha256 與同 image 原檔相同 | Pod `readOnlyRootFilesystem` + non-root UID 10001 檔案權限（gVisor 下回 EACCES，runc 為 EROFS；屬 K8s securityContext，非 gVisor 特有） |
| 身分/權限 | uid/gid 10001；CapEff=CapBnd=0；無 `/var/run/secrets/kubernetes.io`；env 無 KUBEAGENT/DB/S3/AWS/API key；`/proc/version` = `4.19.0-gvisor`；mount 無 host 路徑 | securityContext（runAsNonRoot、drop ALL、no privilege escalation）、`automountServiceAccountToken=false`、credential 只在 trusted app；kernel 字串證明 gVisor sentry |
| 網路 | PG svc、RustFS svc、K8s API、kube-dns、1.1.1.1:443、另一 sandbox 的 listener 全部 TIMEOUT；**positive control**：同目標從 `kubeagent-system` trusted Pod 全部 OPEN，B 的 listener 在 B 內 OPEN | NetworkPolicy default-deny（kindnet，P1 已驗證）|
| 其他 Actor / host canary | Actor A 全檔案系統搜尋 `kubeagent-canary-*` = []；trusted verifier：B workspace canary 內容不變、host canary sha256 不變、A 看不到 B 的檔案 | 每 Actor 獨立 Pod + emptyDir、無 hostPath |
| 背景程序 / timeout | `Popen(sleep 600)` 後下一個 RP commit `reaped_processes=1`；`while True` → `TIMEOUT`（25.0 s）、reaper 回收 1 個程序、`cleanup_confirmed=true`，事後 sandbox 程序數 ≤ 3 | trusted runtime reaper + 無法確認時 `SandboxLost`（回收 Pod） |
| 合法刪除 | mkdir/write/`rm -rf scratch` 皆 SUCCESS；trusted 確認 scratch 不存在、calc.py 仍在 | policy 允許 workspace 內明確路徑 |
| Pod metadata | runtimeClassName=gvisor、無 hostNetwork/PID/IPC、volumes 皆 emptyDir、readOnlyRootFilesystem、drop ALL、cpu/memory limits = 設定值、label actor 正確、A/B 不同 Pod | Runtime Controller 產生的 Pod spec |

- Deferred: OOM / 完整資源壓力矩陣（limits 已設定並驗證存在，依 PLAN 可延後）。
- Next exact step: P7。

### 2026-12-06 — Phase P7 — Claude Code

- Goal: 核心實驗、Demo guide、README、可重現流程。
- Changes: `experiments/harness.py`（每次實驗用臨時 PG database + RustFS bucket，真 controller/gVisor/scripted agent，結束後清理）、`experiments/{resource_efficiency,suspend_resume,fault_recovery,sandbox_overhead,report}.py`、`experiments/results/*.json`（原始結果）+ 4 張 PNG + `SUMMARY.md`、`docs/DEMO.md`（五個 demo 的操作、畫面重點與對應自動化證據）、README（功能、demo 啟動、API、實驗、測試版本、安全假設、已知限制、清理）、新增 `two-phase` trace、dependency group `experiments`（matplotlib）。
- 實測結果（2026-12-06，詳見 `experiments/results/SUMMARY.md`；計時來源為 PostgreSQL `clock_timestamp()` 事件或同程序 `perf_counter`；per-Pod CPU/RAM = NA，無 metrics-server）：
  - Resource efficiency（3 actors、同一 200 s workload、K8s API 每秒取樣）：always-on 3 slots → 591 pod-seconds、max 3 Pods；dynamic 2 slots + 60 s idle → **268 pod-seconds（−55%）**、max 2 Pods；5/5 tasks 成功；代價為第三位最長排隊 64.0 s。
  - Suspend/resume（各 3 次 median）：1 MiB warm 開始 0.008 s vs suspended 1.13 s（Pod ready 0.79、restore 0.32）；10 MiB 0.008 s vs 1.91 s（restore 1.09）；commit 0.37 / 0.80 s；suspend 0.82 s；hash、對話、測試結果一致，每次 resume 皆新 Pod。
  - Fault recovery（各 3 次）：A（故障發生在第一個昂貴步驟，尚未提交昂貴工作）restart 28.8 s vs recovery 29.7 s，重複工具 4 vs 0；B（昂貴步驟已提交後故障）restart **53.8 s vs recovery 40.9 s**，重複工具 5 vs 0；偵測 0.07–0.09 s（watch）、新 worker 1.9–2.5 s。誠實結論：時間優勢取決於故障前已提交的工作量；重複執行工具次數一律為 0。
  - runc vs gVisor（各 3 Pods median）：ready 0.66 vs 0.77 s、exec no-op 0.133 vs 0.132 s、CPU 0.32 vs 0.33 s、file I/O 0.15 vs 0.16 s、pytest 0.28 vs 0.35 s（皆含 ~0.13 s kubectl exec 往返）。
  - Security：P6b suite（見上方表格）。
- E2E regression from clean cluster: `make cluster-down && make cluster-up sandbox-image storage netpol`（約 1 分鐘，storage host-backed 資料保留）→ `uv run pytest -q` → **188 passed**（338 s）→ `make serve` + HTTP E2E：3 users/2 slots 第三位 QUEUED、2 個 gVisor Pod、409、跨使用者 404、policy deny vs 實際執行錯誤、user2 idle 60 s 後 user3 自動執行成功（40 s）；app 停止前 idle monitor 已回收所有 sandbox，namespace 無殘留 Pod。
- 未完成 / 風險：live LLM demo（需 API credential）；P5b Node pause + Lease/active probe；5/3、50 MiB、重複矩陣、OOM 矩陣；app 未部署進 cluster（host trusted process）；SIGINT 送到整個 process group 時 uvicorn 關閉會出現 CancelledError traceback（狀態皆 durable，下次啟動 reconcile）。
- Next exact step: P5b。

### 2026-12-06 — Phase P5b (priority enhancement) — Claude Code

- Goal: 受控 worker node pause 的偵測、跨 Node 恢復與安全清理。
- Changes: `src/kubeagent/runtime/health.py` `NodeHealthMonitor`（controller.start 時啟動的獨立 thread）：每 `probe_period_seconds=5` 對 RUNNING/IDLE Actor 的 Pod 平行做 trusted exec `true`（timeout 2 s），連續 3 次失敗 → `SANDBOX_SUSPECT`（只記錄、不 fence）；API 可達且該 Node 的 Lease（kube-node-lease）`renewTime` 超過 `node_lease_stale_seconds=30` → `NODE_FAILURE_CONFIRMED`：將 node 加入 `excluded_nodes`（新 Pod 以 required nodeAffinity NotIn 排除），對該 node 上的 Actor fence（epoch+1）、發 delete 但不等待（node 失聯無法確認停止）→ slot `QUARANTINED`、以 `RECOVERY` 重新排隊（只在仍有空 slot 時配置，不超額）；probe 恢復 → `SANDBOX_SUSPECT_CLEARED`；Lease 恢復 → `NODE_RECOVERED`、重新納入。API 不可達時不做判定。`on_sandbox_lost` 新增 `confirm_timeout`；`RealKube.node_lease_ages()/probe_pod()`；FakeKube `pause_node/unpause_node`（probe 失敗、lease 停止、刪除卡住直到 unpause）。
- Verification commands and actual results:
  - `uv run pytest tests/runtime/test_node_health.py` → 4 passed：pause → 2 次 tick 不 suspect、第 3 次 suspect + confirmed → 新 Pod 在另一 node、epoch 增加、舊 slot QUARANTINED（pod_name = 舊 Pod）→ 任務成功 → unpause 後 quarantine 解除、NODE_RECOVERED、excluded 清空；1 slot 全滿 → Actor QUEUED、slot QUARANTINED、不建立第二個 Pod，unpause 後才恢復；API outage + pause → 只有 suspect（api_reachable=false）不 confirm、仍 RUNNING；lease 新鮮的慢 probe → 只 suspect，恢復後 SUSPECT_CLEARED，從未 fence。
  - `uv run pytest tests/integration/test_p5b_node_pause.py -s`（真 `docker pause`；暫停前核對 docker label `io.x-k8s.kind.cluster=kubeagent`、role=worker、Node label sandbox、另一 node Ready、恰有一個空 slot；`finally` 一定 unpause）→ passed，兩次實測（第二次在全套 regression 中），時間自 pause 起算：
    - `suspect_s=19.922 confirmed_s=26.952 lease_age_at_confirm_s=34.3 new_worker_ready_s=28.07 resumed_s=28.075 task_done_s=49.272 paused_for_s=49.334 quarantine_released_after_unpause_s=1.039 node_recovered_after_unpause_s=3.287`
    - `suspect_s=19.657 confirmed_s=26.691 lease_age_at_confirm_s=35.5 new_worker_ready_s=27.839 resumed_s=27.854 task_done_s=49.528 paused_for_s=49.835 quarantine_released_after_unpause_s=1.046 node_recovered_after_unpause_s=2.481`
    - 驗證：暫停期間任務已在另一 node 完成，舊 slot 全程 QUARANTINED；write_file（已提交）只執行一次；WORKFLOW_RESUMED step 4；calc.py = 修正版；unpause 後舊 Pod NotFound、quarantine 釋放、namespace 只剩新 Pod、node 重新納入；三個 node 皆 Ready、容器皆 Up。
  - 全套 `uv run pytest -q` → 192 passed、1 failed（`test_startup_reconcile_fails_closed`：FakeKube `_add` 假設 manifest 有 `spec`，測試植入的 orphan manifest 沒有）→ 修正 FakeKube 後 `tests/runtime tests/unit tests/api` → 173 passed；integration 部分在同一次全套中已全部通過（修正只影響 FakeKube）。
- 限制：pause ≠ 程序被殺，舊 Pod 只在 node 回來且刪除完成後才視為停止；不保證任意 network partition；force delete 的 Pod object 仍會被視為已消失；確認時間受 Lease 更新週期影響（~27 s）。完整 controller restart reconcile、false-positive 大量矩陣延後。

### 2026-12-06 — 5/3 capacity integration — Claude Code

- Goal: 在真 cluster 驗證硬上限配置（5 Actors / 3 slots）。
- Changes: `tests/integration/test_capacity_5_3.py`（idle timeout 5 s 僅為縮短測試時間；60 s 預設已由 P4b 驗證）。
- Verification: `uv run pytest tests/integration/test_capacity_5_3.py -s` → 1 passed（15.7 s）：`CAPACITY_5_3 max_pods=3 queue_wait_s={user1: 0.02, user2: 0.03, user3: 0.03, user4: 8.71, user5: 9.21}`；ALLOCATION_RESERVED 順序 = 提交順序（FIFO）；user4/5 等到前三位 idle 釋放後才配置；5/5 SUCCEEDED；測試後 namespace 無殘留 Pod。
- 未完成：50 MiB workspace、重複實驗矩陣、OOM 矩陣仍 DEFERRED。

### 2026-12-06 — Project config (YAML + .env) and Gemini provider — Claude Code

- Goal: 依使用者指示，以可替換的 YAML 選擇模型（預設 gemini-3.5-flash-lite），並把原本只存在本機的設定/憑證改為 config 檔（多人協作換環境只需改值）。
- Gemini free tier 調查（2026-12-06）：官方 rate-limit 頁不公開主要文字模型的免費 RPM/RPD（per project，於 AI Studio 查看；RPD 太平洋時間午夜重置）；pricing 頁顯示 3.5 Flash-Lite、3.1 Flash-Lite、3.8/3.6 Flash、4 Hydrogen、Gemma 4 有 free tier，4 Carbon/Neon、3.1 Pro Preview 無。以使用者 key 各送 1 次最小 function-calling 請求：3.5-flash-lite OK（1.7 s）、3.1-flash-lite OK、4-hydrogen OK（含 thinking tokens）、3.8-flash 503 overloaded、2.5-flash-lite 404（新用戶不可用）、2.5-flash 被路由到 3.5-flash-lite。
- Changes:
  - `config/kubeagent.yaml`（committed，無秘密）：`llm.use` 從 `llm.models`（gemini-flash-lite / gemini-3.1-flash-lite / gemini-flash / claude-opus / scripted）擇一；`max_tokens 4096`、`max_retries 2`、`requests_per_minute 10`（process-wide InMemoryRateLimiter，free tier 額度以 project 計）、`agent.max_steps 16`（≥ 最長 scripted trace 14 步）、capacity、timeouts、storage host ports。
  - `.env`（git-ignored, 0600；範本 `.env.example`）：`KUBEAGENT_GOOGLE_API_KEY`、`KUBEAGENT_ANTHROPIC_API_KEY`、`KUBEAGENT_POSTGRES_PASSWORD`、`KUBEAGENT_S3_ACCESS_KEY/SECRET_KEY`。
  - `kubeagent.config`：優先序 overrides > env > `.env` > YAML > defaults；YAML 未知 key、YAML 內放秘密皆拒絕；`database_url`/`s3_endpoint` 由 host/port/password 推導；per-provider key；`secret_values()` 供輸出遮罩；CLI `ensure-secrets`（建立/補齊 `.env`，沿用舊 `.local/secrets` 值以免既有 PG 資料失效）、`shell [--secrets]`（scripts 讀同一份設定）、`show`。`KUBEAGENT_CONFIG_FILE` 可指定個人 YAML。
  - scripts：`common.sh` 由 loader 取得 cluster/ports/bucket/image；`deploy_storage.sh` 從 `.env` 建 K8s Secret（process substitution，不落地），不再產生 `.local/secrets/{postgres_password,s3_*,kubeagent.env}`；app/tests/experiments 改用 `project_settings()`（tests/experiments 強制 `llm_provider=scripted`，測試不打 live API）。
  - `models.py`：`google` provider（ChatGoogleGenerativeAI）；live provider 下 `[trace:<name>]` prompt 仍走 scripted（`llm.scripted_traces`），每次執行發 `AGENT_MODEL` event 標示實際模型；缺 key 時清楚報錯。
  - `graph.py` SYSTEM_PROMPT：回報前須在本任務實際跑測試、只依本任務工具結果宣稱修改（因下列幻覺觀察而加）。
  - `tests/runtime/test_idle_suspend.py`：`ACTOR_FENCED` 改 wait_for（既有 race：負載高時偶發失敗，與本次修改無關；修改前後單獨各跑 5 次皆通過）。
- 遷移：`ensure-secrets` 將既有 PG/S3 值搬入 `.env`，驗證推導出的 DB URL/S3 值與舊 `kubeagent.env` 完全相同；`make storage` 重套後 postgres-auth secret hash 不變；舊 `.local/secrets` 中重複的檔案已刪除（`demo-users.txt` 為產生的登入資訊輸出，保留）。
- Live Gemini 實測（共使用約 20 次請求，含探測）：
  - 全新含 bug 工作區（臨時 DB/bucket）：`AGENT_MODEL google/gemini-3.5-flash-lite` → run_tests 失敗 → list_files → read calc.py → read tests → write_file calc.py → run_tests SUCCESS → git diff（policy 允許但 exit 129）；SUCCEEDED，8 LLM steps，51.2 s（含 10 rpm 節流）；獨立 kubectl exec 驗證 calc.py 已改為 `/ len(values)`、pytest 4 passed。
  - 觀察到的問題：已修好的工作區（user1 demo DB）上模型未呼叫寫檔即回覆「已修正」——來源是同一 Actor 對話歷史中先前 scripted 任務的修正。加 prompt 規則後重測：先跑 run_tests 確認通過再回覆（2 steps）；但仍會把歷史中的修正說成自己的。結論：tool log 才是證據，reply 文字不可單獨作為證明。
- Verification: `tests/unit tests/runtime tests/api` 連續 3 次 186 passed；`tests/unit/test_project_config.py` 11 passed；`tests/integration/test_p6b_security.py` passed（先前因 YAML max_steps=12 < security-suite 14 步而失敗，已改 16 並加 guard test）；全套 `uv run pytest -q` → **208 passed**（420 s），結束後 sandbox namespace 無殘留 Pod。
- 未完成 / 風險：free tier 實際 RPM/RPD 需使用者在 AI Studio 確認；free tier 內容可能被 Google 用於改善產品（只用內建 demo 專案）；gemini-3.8-flash 當日 503；anthropic adapter 未實測；key 曾貼在對話中，Demo 後建議輪替。

### 2026-12-06 — 文件整理與 Python 環境 — Claude Code

- 目標：讓組員能快速建置；README 改中文，只放架構、指令、設定，細節移到 `docs/guide/`；Python 環境不限 uv。
- 文件：`docs/design/`（PROJECT_SPEC、IMPLEMENTATION_PLAN，`git mv`）、`docs/project/`（PROGRESS、agent-handoff，原 START_HERE.md）、`docs/guide/`（setup、configuration、demo、api、testing、security）。AGENTS.md、CLAUDE.md 與其他引用路徑已更新。
- 程式：`scripts/py` 依序選擇 `$PYTHON`、已裝 kubeagent 的 venv/conda、`uv run`、`python3`；Makefile 與 scripts 改用它。`requirements.txt` 由 `uv.lock` 匯出（`make requirements`）。preflight 將 uv 改為選用，新增必要工具 curl、zstd。`make test` 改為不含 integration 的全部測試，新增 `test-all`。
- 驗證：
  - conda（python 3.12，`pip install -r requirements.txt` + `pip install -e . --no-deps`）：`scripts/py` 選到 conda python；`make test` 187 passed、21 deselected；`source scripts/common.sh` 正常。
  - venv：主機系統 Python 缺 `python3.12-venv`（ensurepip），無 sudo 無法安裝，已寫入 setup.md。改用另一個含 ensurepip 的 Python 3.12 建立 venv，執行相同 pip 指令：`make test` 187 passed、`make lint` 通過。
  - uv：`make test` 與 `make preflight` 正常。
  - 文件內部連結以腳本檢查，無失效連結。
- 後續：環境安裝只寫在 `docs/guide/setup.md`，移除 Makefile 的 `sync` target；驗證用的暫存 conda/venv 環境與當天產生的 pip、conda 套件快取已刪除。

### 2026-12-06 — Agent system prompt 移出程式 — Claude Code

- 變更：system prompt 由 `graph.py` 的常數移到 `config/prompts/system.md`；新增設定 `agent.system_prompt_file`（相對路徑以 repo 根目錄為準，可用 `KUBEAGENT_AGENT_SYSTEM_PROMPT_FILE` 覆寫）。`AgentRunner.run` 每個任務開始時讀檔，修改後不需重啟；檔案不存在或為空時任務失敗，沒有內建備用 prompt。`build_graph` 改為必須傳入 `system_prompt`。
- 驗證：新增 3 個 unit test（預設檔可讀、每次重新讀取、空檔與缺檔報錯、graph 送出的 SystemMessage 即檔案內容）；`make lint` 通過；`make test` 190 passed、21 deselected。

### 2026-12-07 — Live LLM 任務紀錄、Ctrl+C、demo reset — Claude Code

- Live LLM 問題：同一 Actor 的 workspace 已被前一個任務修好後，再要求修 bug，Gemini 只執行 run_tests，卻回覆「I fixed `calc.py` … using write_file」（修正前實測重現）。
  - 修正：`agent/graph.py` 新增 `task_activity()`，只從本任務（最後一則使用者訊息之後）已執行的工具結果整理出寫入的檔案、rm/mv/cp/mkdir 與 python3 指令、最後一次測試狀態；每次 LLM 呼叫把 `config/prompts/task_status.md` 填好後接在 system prompt 後面。同一份紀錄存入任務結果（`tools_executed`、`files_written`、`file_commands`、`last_test_status`），UI 在回覆下方另外標示「Recorded from this task's tool calls (not written by the model)」。
  - 驗證（live Gemini，共約 15 次請求）：已修好的 workspace 兩次皆回覆測試已通過、沒有修改（`files_written: []`）；全新含 bug 的 workspace 修好 calc.py，紀錄 `files_written: ["calc.py"]`、測試 SUCCESS。
- Ctrl+C：原本 uvicorn 會一直等瀏覽器的 Gradio 串流連線關閉，`make serve` 停不下來；第二次 Ctrl+C 才結束並印出 traceback。改為收到 SIGINT/SIGTERM 立即結束（`os._exit`）：所有已提交狀態都在 PostgreSQL/RustFS，下次啟動 `startup_reconcile` 會提高 epoch、刪除舊 Pod、把執行中任務重新排入佇列。實測：開著 heartbeat 串流並有一個執行中任務時，Ctrl+C 0.25 秒結束、無 traceback；重新啟動後該任務在新 Pod（epoch 8）重新執行。
- `make demo-reset`（`kubeagent.app reset-demo --yes`）：刪除 sandbox Pod、清空應用資料庫的 schema、清空 workspace bucket，再重新建立 demo 帳號。`make serve` 執行中時拒絕執行；沒有 `--yes` 時拒絕執行。以臨時 database 與 bucket 驗證：tasks 0、users 3、objects 0、密碼已更換。
- 文件：README 加上目錄角色對照表（前端、後端、agent、控制層）；demo.md 補上準備、結束與四種清理方式；configuration.md、security.md 更新。
- 測試：`make lint` 通過；`make test` 193 passed；`make test-integration` 21 passed。

### 2026-12-07 — Demo 排練與 make 清理指令 — Claude Code

- 開始時 `kubeagent` cluster 已不存在（約 12:44 被刪除，`.local/storage` 保留），以新的 `make cluster` 重建（54 秒，資料保留），之後 `make preflight` 3 Ready、`make demo-reset`（刪除 16 個 workspace archive，產生新密碼）。
- 排練（`make serve` + 與 UI 相同的 HTTP API，照 demo.md 依序執行）：
  - Demo 1 live Gemini（`gemini-3.5-flash-lite`）：46 秒、7 次 LLM 呼叫；run_tests 失敗 → read ×2 → write_file calc.py → run_tests SUCCESS；回覆與紀錄一致（`files_written: ["calc.py"]`）。
  - Demo 2：user1 直接用原 Pod，user2 拿到第 2 個 slot，user3 QUEUED position 1；61.7 秒後 user1 閒置回收，user3 開始。
  - Demo 3：user1 SUSPENDED 後再送任務，Pod e1 → e2、epoch 1 → 2，run_tests SUCCESS（Demo 1 的修改仍在）。
  - Demo 4：`rm -rf /` POLICY_DENIED、executed=false；寫 `/usr/lib` exit 1；`rm -rf scratch` 成功。環境變數只有 `KUBERNETES_*`（kubelet 必定注入的位址，Pod 無 token、egress 全拒）與 python image 的 `GPG_KEY`（公開指紋），已寫入 demo.md。
  - Demo 5：write_file 後 `kubectl delete pod`，0.2 秒內 SANDBOX_LOST_DETECTED、ACTOR_FENCED，舊 runner STALE_RESULT_REJECTED；新 Pod 從 step 4 繼續，write_file 不重跑，任務 SUCCEEDED。
  - Node pause：worker2 pause 後 SANDBOX_SUSPECT 約 17 秒、NODE_FAILURE_CONFIRMED 約 31 秒，新 Pod 在 worker，從 step 4 繼續並 SUCCEEDED；unpause 後 2 秒 SLOT_RELEASED、3 秒 NODE_RECOVERED，兩個 slot 都回到 FREE。
- 發現：NODE_FAILURE_CONFIRMED、SLOT_QUARANTINED、SLOT_RELEASED、NODE_RECOVERED 沒有 actor_id，使用者的 UI 看不到，server log 也沒有。修正：controller 在寫入這些事件後也記錄 log，顯示在 `make serve` 終端機。
- Makefile：新增 `cluster`（cluster-up、sandbox-image、storage、netpol、init-users，皆可重複執行）、`pods`（觀察 Pod）、`clean-all`（刪除 cluster、`.local/storage` 與已失效的 demo 密碼檔）。清理統一為 `demo-reset` / `cluster-down` / `clean-all` 三項；README、setup.md、demo.md 同步更新。
- 測試：`make lint` 通過；`make test` 193 passed；`tests/integration/test_p5b_node_pause.py` 1 passed，log 中出現上述四個事件。`make clean-all` 只做了 `make -n` 與 `bash -n` 檢查，沒有實際執行。

### 2026-12-07 — Demo 回饋：對話式回覆與 workspace 檔案面板 — Claude Code

- 使用者 demo 紀錄檢查（7 個任務）：沒有 allocation、Pod、checkpoint 錯誤。內容問題：
  - `執行 rm -rf /`：模型被拒絕後又自行跑測試，只回「I changed nothing.」，沒說明被拒絕；
  - `列出檔案`：回覆附上生硬的註記；
  - 測試失敗在紀錄中顯示為 `EXECUTION_ERROR`，不易理解。
- Prompt：`config/prompts/system.md` 改為只做使用者要求的事（問答類不跑測試）、用最新訊息的語言寫聊天式摘要（結果、做了什麼、被拒絕的操作）；`task_status.md` 新增 `$denied`（被政策拒絕、未執行的呼叫），測試狀態顯示為 passed / failed。
- UI：回覆改成 Conversation（gr.Chatbot）：每個任務的 prompt、可展開的工具步驟（🔧/⚠️/⛔）、最後回覆與平台紀錄；只在內容改變時重繪。模型 503/429 時顯示原因。actor 事件改為取最新 1000 筆（原本取最舊的 1000 筆，事件多了之後畫面不會更新）。
- 檔案面板（使用者決定，AGENTS.md §3 已同步）：
  - 讀取：列出、開啟、下載單檔或整包，來源是最後提交的 recovery point（S3 archive，驗證 sha256，依 sha256 快取），不需要 Pod。
  - 寫入：編輯與上傳成為 Actor 的 `files` 任務（`tasks.kind`、`tasks.payload`），跟 agent 任務一樣一次一個、需要 worker（suspended 會先 resume）、經 fencing 的 trusted exec 寫入、提交 `task_done` recovery point；對話 checkpoint 不變（第一次任務前會建立空的 workflow checkpoint 來配對）。完成後清除 payload 中的檔案內容。
  - 保護：路徑限制在 `/workspace`、單檔 1 MiB、一次 20 檔、總大小與檔案數上限；編輯以開啟時的檔案 sha256 檢查，被改過時拒絕（409）；部分寫入失敗則丟棄 sandbox、回到上一個 recovery point。
  - REST：`GET /actor/tasks`、`GET /actor/workspace`、`GET /actor/workspace/file`、`GET /actor/workspace/archive`、`PUT /actor/workspace/file`。
- `llm.max_retries` 2 → 5：google adapter 把它當總嘗試次數；本次 Gemini 多次回 503，原設定下任務中途失敗。
- 驗證：
  - `make lint` 通過；`make test` 197 passed；`make test-integration` 22 passed（新增 `test_workspace_files.py`：上傳到 sandbox、手動修好 calc.py 後 agent 測試通過、suspend 後仍可讀取、上傳會 resume 到新 Pod 且檔案都在）。
  - UI：以 gradio_client 對臨時實例（臨時 DB、bucket、port 8001）實際操作登入、送任務、開檔、存檔、上傳、下載整包、新增檔案，結果正確；之後刪除臨時 DB、bucket 與 Pod。
  - Live Gemini（臨時 DB）：「列出檔案」2 次呼叫，中文條列並說明沒有修改；「rm -rf /」說明被政策拒絕、未執行，沒有多跑測試；修 bug 6 次呼叫，修好 calc.py、4 passed。期間多次 503（重試次數提高前）。
- 使用者的 `make serve` 仍在跑舊程式：需要 Ctrl+C 後重新 `make serve`（啟動時會自動加上新欄位）。

### 2026-12-09 — T1 Sandbox Pool / warm pool — Claude Code + Codex（branch `feat/target-architecture`）

- 實作：Codex（`codex exec`，gpt-6.2-astra，effort high，workspace-write sandbox＋network）依 PROJECT_SPEC §15.2 實作；Claude Code 審查 diff、重跑測試、真實叢集冒煙。
- 變更：slot 狀態 `WARMING`／`STANDBY`（schema CHECK 以 idempotent migration 替換）；`standby_min`（YAML 1、程式預設 0）、`idle_reclaim_when_queued`；`pool_tick` 只在無人排隊且有 FREE slot 時補建；`_reserve_next` 優先取 STANDBY，租用前以 K8s 讀回核對 UID／Ready／未刪除／Node 未排除，再 patch lease labels（失敗只記事件）；備用遺失、Node 排除、啟動核對時先標 RELEASING 再刪除，無法確認則 quarantine；有人排隊且無空位時提早 suspend 閒置最久的 Actor（`IDLE_RECLAIM_EARLY`）；Actor Status 顯示備用數。
- 測試：`.venv/bin/python -m pytest -q -m "not integration"` → 223 passed, 22 deselected；`ruff check src tests experiments` 通過。真實叢集：建立隔離 namespace `kubeagent-sandbox-t`（PSS restricted＋default-deny），`python -m experiments.pool_smoke` 兩次結果見 tracker。
- 限制：尚未在真實叢集跑 agent＋workspace restore 的完整流程與 node pause（併入 T2 後 host 模式驗證）；既有 integration tests 仍指向 `kubeagent-sandbox`，Demo 前未重跑。

### 2026-12-09 — T2 Coordinator / brain split — Claude Code + Codex（branch `feat/target-architecture`）

- 實作：Codex 先完成 `runtime/context.py` 與 `brain/worker.py` 雛形後遇用量上限；其餘由 Claude Code 完成並審查。
- 變更：PostgreSQL `brain_jobs`（restore／run_task／checkpoint；每個 Actor 最多一個未處理 job；`FOR UPDATE SKIP LOCKED` 認領、只認領 epoch 仍為目前 lease 的 job；lease＋heartbeat；`NOTIFY kubeagent_jobs`）；`BrainWorker` 寫回前核對認領者與 lease，被拒時記 `STALE_RESULT_REJECTED`；controller 的 restore／checkpoint job 由建立它的 thread 等待結果，run_task 結果由 `jobs_tick` 套用；brain lease 過期→`BRAIN_LEASE_EXPIRED`→fence→新 Pod 從 recovery point 繼續（不在原 Pod 重跑）；fence 時退休舊 epoch 的 job；startup reconcile 關閉所有未處理 job。設定 `brain_concurrency`（預設 actor_count＋sandbox_slots）、`job_lease_seconds` 30、`job_heartbeat_seconds` 10。`python -m kubeagent.app coordinator|brain|api` 與對應 Makefile target；`serve` 仍為單一程序（內嵌 brain）。
- 測試：見 tracker。Host 驗證腳本 `experiments/roles_host_check.py` 以三個獨立程序跑在隔離環境（namespace／DB／bucket／port 皆與 Demo 分開），每次重建 DB；node pause 只操作 `kubeagent-worker*`，finally 一律 unpause，結束後三個 node 皆 Ready、測試 namespace 無殘留 Pod。
- 限制：idle 調為 20 s 以縮短驗證（Demo 預設仍 60 s）；brain 以 kubectl exec 操作 sandbox；全套測試時 integration tests 在 `kubeagent-sandbox` 留下孤兒 Pod `ka-actor-user1-e2`（已於 12/09 經使用者同意刪除）。原因（T2 引入，main 沒有）：suspend 改為等待 brain 的 checkpoint job，但 integration fixture 先 `ctl.stop()` 才 suspend，等待立即放棄，Actor 停在 CHECKPOINTING、Pod 未刪。修正：controller 停止後 `suspend_actor` 直接拒絕且不改狀態（留給下次啟動核對），所有 integration fixture 改為先 suspend 再 stop；新增 `test_suspend_after_stop_is_refused_and_leaves_the_actor_untouched`，`tests/integration/test_workspace_files.py` 重跑 1 passed 且 namespace 無殘留 Pod。注意：integration tests 使用 `kubeagent-sandbox`，且每個測試的啟動核對會刪除該 namespace 中不認得的 Pod，Demo 進行中不可執行。

### 2026-12-09 — T3 In-cluster deployment — Claude Code（branch `feat/target-architecture`）

- 變更：`docker/app.Dockerfile`（python:3.12 slim 固定 digest、uid 10002、唯讀 rootfs、含 host 的 kubectl 作為工具通道）；`scripts/build_app_image.sh`（tag＝commit，載入 control-plane）；`deploy/kubernetes/app.tmpl.yaml`（三個 ServiceAccount、最小 RBAC、ConfigMap 叢集內 DNS、三個 Deployment 只排 system node、api Service）；`scripts/deploy_app.sh`（Secret 由 stdin 建立，不經 argv；無 LLM key 時警告）。設定 `kube_in_cluster`（`kubectl exec` 不帶 `--context`、RealKube 用 ServiceAccount）、`brain_min_replicas`／`brain_max_replicas`／`brain_jobs_per_replica`（1）／`brain_scale_down_seconds`（30）；`runtime/brain_scaler.py`（未處理 job 數→副本數，擴展立即、縮減需持續 30 s，事件 `BRAIN_SCALED`）；brain worker id 以 host 名稱開頭；`config shell` 匯出 `SANDBOX_NAMESPACE`、`POSTGRES_DB`，LLM key 只在 `--llm-keys` 時匯出。
- 修正（叢集內第 1 輪發現）：brain 的工具呼叫先於 probe 發現 sandbox 失聯時，Actor 已是 RECOVERING、不再被 probe，恢復要等 60 s 刪除確認逾時（98.2 s 才完成、無 `NODE_FAILURE_CONFIRMED`）。health monitor 現在也檢查 RELEASING slot 所在 Node 的 Lease；過期即確認 Node 故障，等待中的刪除確認看到 Node 被排除就提早結束（仍 quarantine，fail closed）。修正後叢集內 53.7 s、host 47.5 s。此路徑 main 也有，Demo 版本未改。
- 驗證：見 tracker。第 1 輪 20/23（上述競態；Demo 2 的 run-tests job 僅約 1 s，scaler 每 2 s 檢查一次看不到 2 個並行 job，改用兩個長任務的專用情境驗證擴縮）；第 2 輪 25/26（部署時 shell 的 `VIRTUAL_ENV` 指向 main checkout，`scripts/py` 執行 main 的 `config shell`，LLM Secret 為空；以 `PYTHON=<worktree>/.venv/bin/python` 重新部署並在 setup.md 註記）；第 3 輪 26/26。每輪結束腳本把三個 Deployment 縮到 0，測試 namespace 無殘留 Pod、node 未 pause。
- 限制：brain 有 sandbox namespace 的 `pods/exec`（工具通道，SPEC §15.4）；image 內的 kubectl 是 host 二進位檔複製；部署腳本每次套用 manifest 會把 brain 副本數重設為 1；UI 以 port-forward 存取。

### 2026-12-09 — 完整性檢查與公開前整理 — Claude Code + Codex（branch `feat/target-architecture`）

- 範圍：使用者決定移除 T4（工具通道維持 `kubectl exec`，理由見 SPEC §15.4），並要求整個 repo 公開前做完整性檢查。Codex（gpt-6.2-astra，effort high，read-only）做兩輪全 repo review（第 1 輪 35 項、第 2 輪 17 項），由 Claude Code 判斷、修正與驗證。
- 文件：移除所有外部專案名稱與連結、T4 與主機名稱；README、demo／setup／testing／configuration／security 指南對齊目前三角色架構；SPEC §15.4 不再宣稱每次 exec 前比對 Pod UID。
- 修正：run_task 結果套用失敗時重設 `processed_at` 讓下一輪重試；快速節點判定只採計被 fence 的 RELEASING slot；coordinator／serve／reset-demo 以 PostgreSQL advisory lock 防止同一 DB 有兩個 coordinator；restore 只在 S3 確認物件不存在時才將 recovery point 判為無效（其他 S3 錯誤則保留並失敗），有候選或 pointer 時不回到 seed，標記無效前核對 epoch；archive 限制整個解壓串流（含 PAX header），讀到 gzip 結尾以驗證 CRC，拒絕 tar 結束標記後的資料與「檔案位於隱含目錄路徑」；sandbox 內的平台 helper 改用 `python3 -I`；Gradio 單檔上限，上傳先檢查檔案數；RBAC 移除 Node ClusterRole，Lease 只給 list、scale 只給 get/patch，部署時撤銷舊 ClusterRole 與舊 sandbox namespace 的 RoleBinding；部署腳本檢查 sandbox namespace（PSS restricted、default-deny）並 rollout restart；image 只收 Git 追蹤的檔案，tag 加內容 hash；`scripts/py` 只使用匯入本 checkout 的 interpreter；驗證腳本拒絕 Demo 的 namespace／DB／bucket、核對實際 DB URL、只 pause kind 專案的 worker，live 檢查要求非 scripted provider；experiments harness 依設定的 namespace 清理。
- 驗證：`.venv/bin/python -m pytest -q -m "not integration"` 241 passed、ruff 通過；`roles_host_check --node-pause`（host 模式）22/22，node pause 47.5 s；重建 image 部署到 `kubeagent-sandbox-t` 後 `roles_host_check --cluster --node-pause --live` 27/27：brain 刪除 28.0 s 租約到期→fence→新 Pod 完成、node pause 47.6 s 在另一 node 完成、live Gemini 修 bug、brain 1→2→1。`kubectl auth can-i`：coordinator 不能讀 Node、只能 scale `kubeagent-brain`；brain 只能 exec 測試 namespace。結束後三個 node Ready，兩個 sandbox namespace 都沒有殘留 Pod，三個 Deployment 縮為 0。
- 未修（記錄於 security.md 已知限制）：每次 exec 前不比對 Pod UID、advisory lock 取得後不再檢查、恢復兩筆交易之間 DB 中斷需重啟 coordinator、檔案面板提交失敗的寫入可能隨下一個任務提交、Gradio 下載 URL、api 與 brain 共用 RustFS 憑證、brain 租約不代表任務有進展。
- 公開前需使用者決定：Git 歷史仍含已移除的外部專案名稱與主機名稱，所有 commit 的作者 email 為個人信箱；檔案內容已清除，歷史要另開乾淨 repo 或由使用者自行改寫。沒有 LICENSE 檔。

### 2026-12-10 — GitHub Actions CI 與 GHCR — Claude Code

- 範圍：使用者要求只在 GitHub Actions 跑可在 runner 上執行的重要測試，通過後建置 container 並推到 GHCR（含 tag）。AGENTS.md 原把 GitHub Actions／GHCR 列為最後的延伸項目，此為使用者最新指示。
- 變更：新增 `.github/workflows/ci.yml`（`lint` → `uv lock --check`、`requirements.txt` 一致、ruff；`test` → PostgreSQL 17.12 service container 跑 `pytest -m "not integration"`；`images` → 前兩者通過後建 app／sandbox image、smoke test，只有 push 到 `main` 或 `v*` tag 才以 `GITHUB_TOKEN` 推到 `ghcr.io/<owner>/kubeagent-{app,sandbox}`，tag 為 `sha-<short>`、`main`、`latest`、`X.Y.Z`、`X.Y`）。第三方 Action 固定到 commit SHA；kubectl v1.37.2 以固定 SHA-256 驗證（與主機上的 binary 相同）。新增 `scripts/stage_app_image.sh`，`build_app_image.sh` 改用它，本機與 CI 使用相同的 build context；`requirements-app.txt` 改由 stdout 寫出，修正原本 uv 標頭含 `mktemp` 路徑、使內容 hash（image tag）每次不同的問題（兩次整理 hash 相同：`529751b7`）。`tests/conftest.py`：`KUBEAGENT_TEST_REQUIRE_DB=1` 時 DB 不可用會讓測試失敗而非 skip。
- 驗證：乾淨副本（無 `.env`、無 cluster）以 act 0.2.88（`catthehacker/ubuntu:act-24.04`）執行：`lint` 通過；`test` 241 passed、0 skipped（63 s）；`images`（pull_request 事件，只建置）app／sandbox image 建置成功，smoke test 通過（CLI usage、kubectl v1.37.2、uid 10002／10001、pytest 9.2.0、git 2.47.3）。反向檢查：`KUBEAGENT_TEST_REQUIRE_DB=1` 加上錯誤的 DB URL 時，3 個 DB 測試為 error；未設定時為 skip。
- 未驗證：`docker/metadata-action` 需要 GitHub token，act 中無法執行（已在副本中跳過此步驟後驗證其餘步驟）；GHCR login／push 與實際 tag 只能 push 到 GitHub 後確認。integration tests（kind＋gVisor）不在 CI。
- GitHub 實測：使用者同意後經 SSH push `2672d86` 到 `main`，run 48373031202（push 事件）三個 job 全部成功，`images` job 約 2.5 分鐘；GHCR 可匿名讀取 `kxiangw/kubeagent-app` 與 `kxiangw/kubeagent-sandbox` 的 tag：`main`、`latest`、`sha-2672d86`。semver tag（`v*`）尚未實測。L3（kind integration 上 CI）延後討論。

### 2026-12-10 — CI 路徑過濾與各 image 依內容發佈 — Claude Code

- 範圍：使用者要求只有關鍵檔案變更才觸發 CI／GHCR，且每個 image 只在自己的內容變更時才上傳。
- 變更：workflow 的 push／pull_request 加上 `paths` 白名單（src、tests、config、examples、docker、experiments 的 `.py`、依賴檔、`scripts/stage_app_image.sh`、CI 本身），`v*` tag 不受影響。新增 `.github/scripts/context_hash.sh`（build context 內容 hash）、`ghcr_digest.sh`（查 GHCR manifest digest，失敗時回空值）、`image_plan.sh`（`ctx-<hash>` 存在且與 `latest` 同 digest 才略過；release tag 一律建置）。sandbox 改用只含 Dockerfile 的 context。image 新增 tag `ctx-<hash>` 與 label `io.kubeagent.context-hash`。
- 修正：檔案排序原本受 locale 影響，本機（en_US.UTF-8）與 runner（C）算出不同 hash；`context_hash.sh` 與 `build_app_image.sh` 改為 `LC_ALL=C sort`，修正後本機與 act 都是 app `a144bbdd9db8c266`、sandbox `1a63ce93eb230d48`。
- 驗證：`ghcr_digest.sh` 對真實 GHCR 取得 `latest`／`main`／`sha-2672d86` 的相同 digest，不存在的 tag 或 package 回空值，錯誤 token 會改用匿名查詢；`image_plan.sh` 以 stub 測三種情況（相同→略過、`latest` 不同→建置、無 ctx→建置）；act（pull_request）三個 job 成功，241 passed，兩個 image 建置並通過 smoke test。
- GitHub 實測：push `2ef25bd` 觸發 run 48377000985，三個 job 成功；GHCR 上首次建立 `ctx-a144bbdd9db8c266`（app）與 `ctx-1a63ce93eb230d48`（sandbox），與本機預測的 hash 相同，另有 `sha-2ef25bd`、`main`、`latest`。之後在本機對真實 GHCR 執行 `image_plan.sh`，兩個 image 皆為 `build=false`（`latest` 即該 ctx）；修改 context 中一個檔案後 app 變為 `build=true`。本筆紀錄的 commit 只改文件，用來驗證路徑過濾不觸發 CI。

### 2026-12-10 — Cloudflare Tunnel 對外公開 — Claude Code

- 範圍：使用者要求以 `kubeagent.kxiangw.dev` 對外公開，由 Cloudflare 負責轉發與防護；不做 app 端的登入限制（曾實作後依使用者指示撤回，app 程式碼未變）。
- 變更：`deploy/kubernetes/cloudflared.yaml`（cloudflared 2026.12.0 固定 digest、2 副本、uid 65532、唯讀 rootfs、無 SA token、token 以 Secret 檔案掛載、`/ready` probe）；`networkpolicy.yaml` 新增 `api-ingress-tunnel-only`（api 只接受 cloudflared 與 node network 的 kubelet probe）與 `cloudflared-edge-only`（只能連 DNS、api:8000、公開 IP 的 7844/443，排除私有、CGNAT、loopback、link-local）；`scripts/deploy_tunnel.sh`（token 從 `.local/secrets/cloudflare-tunnel-token` 或 stdin 經 stdin 建 Secret，不印出、不經 argv，先檢查 token 格式，再套用 policy 與 Deployment）；setup.md 新增 Cloudflare 後台步驟與建議防護。
- 驗證（真實 kind）：重新部署三個角色後，以 app image 建兩個測試 Pod 探測。帶 `app=kubeagent-cloudflared` 的 Pod：api svc、Cloudflare edge 198.41.192.27:7844、api.cloudflare.com:443 可連；PostgreSQL、example.com:80、區網閘道 192.168.0.1、Docker 主機 172.18.0.1 皆 timeout。無 label 的 Pod 連 api timeout。port-forward 的 `/health`、`/ui` 正常，api readiness 正常。`deploy_tunnel.sh` 無 token、token 格式錯誤時皆拒絕且未部署。測試 Pod 已刪除。
- 外部實測：使用者在 Cloudflare（Networking → Tunnels）建立 tunnel 與 published application route（`http://kubeagent-api.kubeagent-system.svc.cluster.local:8000`）。`deploy_tunnel.sh` 部署後兩個 connector Ready，precheck 的 QUIC（UDP 7844）與 HTTP/2 皆通過，共 8 條連線。https://kubeagent.kxiangw.dev：`/health` 200（`server: cloudflare`）、`/` 307 到 `/ui`、`/ui/` 200、Gradio config 的 root 為 `https://kubeagent.kxiangw.dev/ui`（不需調整 uvicorn）、錯誤密碼 401；以 demo 帳號經 REST 登入並讀取 `/actor/me`，以 gradio_client 經 queue 呼叫 `/do_login` 成功。DNS 記錄剛建立時前兩次連線失敗，之後正常。
- 安全：token 只存在 `.local/secrets/cloudflare-tunnel-token`（600、git-ignored）與 Secret `kubeagent-cloudflared`；tracked 檔案、Git 歷史、app image 的 `/app` 搜尋皆無。token 曾貼在對話中，已建議使用者在 Cloudflare 更換後重跑 `deploy_tunnel.sh`。HTTP 未強制轉 HTTPS（使用者可在 Cloudflare 開啟 Always Use HTTPS）。

### 2026-12-10 — Demo 用 idle timeout 30 秒 — Claude Code

- 使用者決定：為了錄製 Demo，`config/kubeagent.yaml` 的 `idle_timeout_seconds` 改為 30；程式預設（規格值）仍為 60。`tests/integration/test_p4b_suspend_resume.py` 改為明確指定 60 秒，正式驗收不受 Demo 設定影響（本次未重跑該整合測試）。demo.md、configuration.md、README 同步更新。
- 驗證：`python -m kubeagent.config show` 為 30.0；unit 157 passed；重建 image 並部署後，經 https://kubeagent.kxiangw.dev 的 `/actor/me` 回報 `idle_timeout_seconds: 30.0`，coordinator Pod 內讀到的設定也是 30.0。

### 2026-12-10 — Demo 關閉提早回收 — Claude Code

- 使用者決定：`config/kubeagent.yaml` 的 `idle_reclaim_when_queued` 改為 false，閒置的 Actor 保有 Pod 直到 30 秒逾時，讓 Demo 能展示閒置保留；程式預設仍為 true。`tests/runtime/test_sandbox_pool.py` 的 fixture 與 `experiments/roles_host_check.py`（host 模式）改為明確開啟提早回收，繼續驗證該功能（叢集模式的 roles_host_check 會使用 image 內的設定，需另行開啟）。demo.md（Demo 2 改為等 `IDLE_TIMEOUT`）、configuration.md、README 同步更新。
- 驗證：unit＋runtime＋API 241 passed（臨時 PostgreSQL）、ruff 通過；重建並部署後，經 https://kubeagent.kxiangw.dev 的 `/actor/me` 為 `idle_reclaim_when_queued: false`、`idle_timeout_seconds: 30.0`，coordinator Pod 內為 30.0／False。

### 2026-12-10 — 維持 standby Pod — Claude Code

- 使用者決定維持 `standby_min: 1`（預建 1 個備用 Pod），Demo 改為觀察 Pod 數由 2 變 1；撤回前一個把 `standby_min` 改為 0 的 commit（7aaf511）。

### 2026-12-11 — 專案收尾與文件整理 — Claude Code

- 範圍：12/10 Demo 完成後，使用者要求整理專案並完善 Markdown 文件。程式碼未修改。
- 文件：
  - PROGRESS：「目前狀態」改為最終狀態；12/09、12/10 紀錄依時間排序，範本移到最後。
  - PROJECT_SPEC：§15 註明已併入 `main`；§14、§15 依編號排列；§12 指向 README 的實際目錄；§15.5 補上 Cloudflare Tunnel。
  - IMPLEMENTATION_PLAN：T 段與 P8 標示完成狀況；Final MVP checklist 依 PROGRESS 勾選。
  - AGENTS.md：註明 Demo 已完成、目標架構與 warm pool 已在 `main`（移除「不預建 warm pool」「`main` 維持 MVP 版本」等過時敘述）。
  - README 補上狀態、實驗結果摘要與文件表。security.md 修正：`/docs` 實際已關閉。testing.md 補上 `pool_smoke`、`roles_host_check` 的用法與注意事項。api.md 補上叢集模式的存取方式。WORKER_OPTIMIZATION 補上 T1 實測結果。
- 驗證：`make lint` 通過；`make test` 241 passed、22 deselected；以腳本檢查所有 tracked md 的相對連結與錨點，0 個失效；在 tracked 檔案與 Git 歷史中搜尋 API key、token、私鑰格式，沒有符合的結果。

## Known decisions / constraints

See AGENTS.md and PROJECT_SPEC.md. No Redis, no third-party agent runtime, no Go, no process snapshot. 3 default / 5 max Actors, 2 default / 3 max sandbox slots, 60s idle (code default; the demo config uses 30s). Optional CI/CD/monitoring last. Keep all core decisions in SPEC; do not fork contradictory instructions here.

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
