# KubeAgent — Phased Implementation Plan v2.1

> 依 [PROJECT_SPEC.md](PROJECT_SPEC.md) 與根目錄 AGENTS.md 開發。本計畫是可執行的順序與驗收條件，本身不代表實作成果；各階段的實際驗收結果見 [PROGRESS.md](../project/PROGRESS.md)，最終狀態見文末 checklist。每個 Phase 都是獨立 Git commit checkpoint；每完成一個主要方向即驗收、更新 PROGRESS、commit，禁止集中到專題完成後才 commit。

## Deadline and delivery priority

目標 Demo：2026-12-10（Asia/Taipei，確切時段未確認）。建議 12/09 完成 core feature freeze；最後優先整合、驗證及 Demo。以下 Phase 編號保留，便於進度與 Git 交接。

| Tier | Scope | Completion rule |
|---|---|---|
| Core MVP | P0–P4b、P5a Pod Recovery、P6a/b、P7 最小實驗 | 先完成端到端五個 Demo；真實 gVisor、隔離、安全、一致性與基本 fencing 不得降級 |
| Priority enhancement | P5b Node pause recovery + Lease/active probe；5/3 容量驗證、重複實驗 | Core 通過後優先補；如時間不足明確列未完成，不能當成已通過 |
| Deferred | 多 scheduler/多副本、完整 restart reconciliation、進階故障矩陣、P8 | 核心 Demo 不等待此類驗收；保留 safe fail-closed handling |

P1 單一環境 blocker 初次專注排查建議 90 分鐘；P4a exact-ID checkpoint PoC 上限 60 分鐘實際投入，失敗則啟用 SPEC §8.4 JSONB 備案。不要同時維護兩套完整 persistence。若 blocker 不能解決，記錄原因，做可獨立驗證的功能，禁止把 runc 或 scripted agent 假稱為最終驗收。

每 Phase 以下標為 **Core acceptance** 的項目優先；**Enhancement / deferred** 不得阻塞已通過的核心 milestone commit。PROGRESS 分開記錄 core 與 enhancement 狀態，未測試不得標 VERIFIED。P6a 可於 P3 完成後提前開發，最後再驗證 P4/P5a lifecycle status。P5 拆成 P5a (Pod) / P5b (Node)，分別驗收及 commit。

## 0. Workflow

1. 開始 session：讀 AGENTS.md / SPEC / PLAN / PROGRESS，檢查 Git branch、status、log 與環境。若有其他 Agent 未提交修改先保留，不覆蓋。
2. 按依賴及 Deadline 優先級開發第一個未完成的核心 Phase；先建立 deterministic 測試，再整合真實 Kubernetes/LLM。可提前完成不依賴後續 Phase 的 P6a 最小 UI。
3. 每 Phase 結束：執行本階段驗收與既有 regression tests，記錄實際命令、結果、版本、blocker；更新 PROGRESS。
4. `git diff --check`、檢查 staged diff 與 secrets，stage 本階段檔案並 commit。下表 message 為建議，實際可微調，但必須使用小寫 `add:` 或 `feat:` 開頭及精簡英文。最後回報真實 commit hash（可在下一次 session 由 Git 補進進度，避免要求 commit 內自帶自身 hash）。不自動 push。
5. 若 user 權限、Docker 或 LLM key 等 blocker 阻礙實際驗證，只完成獨立可測部分並記錄；不得假稱整階段 PASS。不同 Agent 不應同時使用共用測試 cluster 或 worktree。

## 1. Milestones at a glance

| Phase | Major workstream | Dependency | Suggested commit message |
|---|---|---|---|
| P0 | Repository scaffold & preflight | — | `add: project scaffold and development docs` |
| P1 | kind + Docker + gVisor + storage PoC | P0 | `feat: set up local cluster and sandbox runtime` |
| P2 | Actor runtime & FIFO allocation | P1 (pure unit tests can start earlier) | `feat: implement actor lifecycle and worker allocation` |
| P3 | Coding agent & sandbox tools | P1, P2 | `feat: integrate coding agent and sandbox tools` |
| P4a | Durable checkpoint & workspace archive | P3 | `feat: add consistent workflow and workspace checkpoints` |
| P4b | Idle suspend/resume | P4a | `feat: implement actor suspend and resume` |
| P5a | Pod failure detection & recovery (core) | P4b | `feat: recover actors after sandbox pod failures` |
| P5b | Fast Node detection & pause recovery (priority enhancement) | P5a, core demo | `feat: recover actors after worker node pause` |
| P6a | Single-page UI | P3; final verify with P4b/P5a | `feat: add single-page coding agent interface` |
| P6b | Sandbox security verification | P1, P3, P6a | `feat: verify sandbox isolation and command policies` |
| P7 | Core experiments, final demo and documentation | P1–P4b/P5a/P6 | `add: evaluation benchmarks and demo guide` |
| P8 | Optional improvements | P7 | Separate `feat:` commit per optional feature |

P4、P5、P6 刻意分成各自可測的主要方向，以符合階段性 commit 需求。P0 若只有此 handoff pack 且 scaffold 尚未完成，可先提交 `add: project design and agent instructions`，再於 scaffold 完成時建立本表 P0 commit。禁止重複提交同一份內容。

---

## P0 — Repository scaffold and environment preflight

**Goal:** 確保在正確的遠端 repository 上工作，建立可重現 Python 開發骨架，不因環境問題破壞其他專案。

### Implementation
- 檢查 Git branch/dirty tree；記錄 hostname、OS/kernel/arch、`id`、`docker context show`、`docker version`、`docker info`、kind、kubectl、Python/uv、`free -h`、`df -h .`。確認 Docker daemon 已授權且可建立本專案 kind cluster；daemon 可遠端時確認 bind-mount path 位於其 host。遠端可能無 sudo；不要擅自安裝 host 系統服務或修改權限。若無合法 Docker 權限，記錄 P1 blocker，在遠端做 Python/Unit Test，請使用者指定有權限的 Ubuntu 整合機；不要改成另一種 K8s 方案。
- `pyproject.toml`、`uv.lock`、package `src/kubeagent/`、pytest 設定、`.gitignore`、`.env.example` placeholder、README quickstart（只列已實際驗證的命令）。
- Typed config 與合理 validation：Actor default3/max5、slot default2/max3、idle60s、tool timeout、probe settings。預留 test config；正式預設不改。
- `scripts/preflight.sh` / Python script、Makefile（簡單 `test`、`preflight`）。使用 project-scoped paths 與 context；禁止 implicit global cleanup。

### Core acceptance
- `uv sync` 及 `uv run pytest -q` 可執行；config 超上限與無效值測試通過。
- 環境 preflight 能明確區分缺套件、Docker permission/daemon unavailable、叢集是否存在；無 Docker 權限時標記 P1 blocked，而非宣稱可用。
- 沒有真實 credentials 進 Git，README 足以讓下一位 Agent 建立開發環境。

**Commit:** `add: project scaffold and development docs`

## P1 — kind, storage, gVisor and network PoC

**Goal:** 實際建立可供後續開發的 Kubernetes 多節點環境；優先解除 gVisor/kindnet/exec/storage 風險。

### Implementation
- 建立 `kind` config 及 setup/cleanup scripts：1 CP + 2 worker nodes、明確 labels、namespaces；專案 cluster 名稱 `kubeagent`。
- 下載固定版本、對應架構的官方 gVisor 完整 bundle 至 `.local/gvisor/`，核對 checksum 並 chmod（保留新版可能需要的 `gvisor-bin/` helper）；透過 kind extraMounts 唯讀掛入兩 worker node 的對應 `/usr/local/bin/` 路徑，不覆蓋整個 bin。先確認 node image 的 containerd version 與 config schema，依 SPEC §4 選 version 2 / version 3 patch，統一 handler=runsc、RuntimeClass=gvisor。無須 host 系統目錄安裝/sudo，但須已授權 Docker；不得修改外部叢集。
- App 與 Python Sandbox image；Sandbox 依 SPEC 設定 UID/GID、read-only rootfs、emptyDir `/workspace`、`/tmp`、no SA token、no privileged、limits。測試 runc baseline 與 gVisor。
- 先用 kindnet 建立 default-deny policy；實際測試正常連線（positive control）及禁止連線。若 kindnet/gVisor 組合不符合要求，先診斷版本與規則；只有必要才評估 Calico。不能因單一測試失败就擅自修改整體 CNI。
- PostgreSQL / RustFS deployment + Service + 持久化資料、最小 RBAC、Secret 使用者提供或本地生成（不可提交）。可信 app 固定 CP，sandbox 固定 worker nodes。驗證 boto3 upload/download checksum。
- 用 `kubectl exec` 固定 argv、no TTY 進行 binary tar archive round trip（含 NUL/非 ASCII bytes）；Python subprocess binary mode。測試 sandbox network blocked 時 exec 仍成功。

### Core acceptance
- `kubectl --context kind-kubeagent get nodes` 顯示三個 Ready nodes；兩個 worker 都可建立實際 gVisor Pod，記錄 RuntimeClass 與實際 runtime 證據；runc Pod 也能運作。
- PostgreSQL、RustFS 健康及資料持久化基本測試；重建 sandbox 不影響 state；控制平面上的 storage 不隨單一 worker pause 而失效（P5b 實測；P1 先驗證 storage 位置、sandbox 重建與跨 node 存取）。
- Default-deny/跨 Actor/DB/S3/API/internet 等網路測試依 SPEC 執行，保留正向對照；未驗證不可標示安全完成。
- binary tar 跨 Pod round trip 檔案 hash 一致；唯讀 rootfs 未被更改；可信 exec 正常。
- 記錄實際 tool/image versions、環境限制與部署指令。

**Commit:** `feat: set up local cluster and sandbox runtime`

## P2 — Actor Management & Execution Runtime

**Goal:** 不依賴 LLM 即可使用 K8s 執行 Actor-level scheduling。

### Implementation
- PostgreSQL schema/migration、Actor Registry、Worker Slot table、Task、FIFO Queue、Event Log；一 user 一 actor、default3/max5、default2/max3。
- Actor lifecycle 與合法 transition、單一 FIFO scheduler、transaction reservation、unique constraints、assignment_id/lease_epoch、Pod UID、最小啟動 mapping 核對；不確定的 slot/Pod 先 hold。
- Worker manager：reserve slot → create clean Pod → readiness → assign → release/delete confirmed。預設不預建 warm pod，不跨 Actor 重用舊 Pod。
- 建立內部任務提交與狀態查詢，busy 時明確拒絕（409）；無可用 Worker 正常 enqueue；處理基本 allocation timeout、重複請求與明確 create failure；使用 deterministic Pod name，未知 create outcome 先查 Pod/UID 並 hold，不盲目重建。完整 response-loss 注入及 orphan reconcile 延後。
- 以固定 task runner 或簡單 Python fixture 取代 LLM，測試 request routing；Actor 有 Worker 時不重新 enqueue。Idle timeout 正式回收留到 P4b（此階段可以顯式測試 release）。

### Core acceptance
- 3 actors/2 slots 同時要求：2 assigned、1 queued；release 後 FIFO 下一位取得乾淨 Pod，不超過 logical capacity；config 驗證 5/3 上限。
- 同 Actor 多次 tool/request 不重複 allocation；單 scheduler + DB unique constraints/transaction 避免重複分配；基本 create failure 安全釋放或 hold 不明 slot。DB transaction、state transition regression tests。
- 測試輸出證明 Actor identity 不依賴 Pod UID；未持有 slot 的 Actor 無專屬 Pod。

### Enhancement / deferred
- 5/3 完整 integration；並行 scheduler、Pod create response-loss/orphan auto-reconcile 注入、多副本及罕見競態延後，不影響 core commit。安全 hold 行為不可延後。

**Commit:** `feat: implement actor lifecycle and worker allocation`

## P3 — Trusted Coding Agent and Python Sandbox Tools

**Goal:** 能使用基本 Coding Agent，並透過既有 runtime 安全執行工具，不讓模型接觸 host shell。

### Implementation
- LangChain 外部模型 provider adapter（Secret/環境配置）、LangGraph serial workflow、Agent Runner / tool adapter。先以 mock/deterministic model 驗證；真實 API key 不存在時記錄 live demo blocker。
- `list_files`、`read_file`、`write_file`、`run_command`、`run_tests`。Agent tool 只能操作自己已分配的 sandbox；固定 argv、不使用 `shell=True`；path validation、policy allowlist、超時與有界 stdout/stderr。
- Python-only image，預裝 pytest、Git、tar 等；不開放任意安裝套件或持續 process。timeout 無法確認清理時觸發 recycle/fail，不可當作正常完成。
- Durable Tool Call events，包括 status、duration、exit_code、executed flag、output/error、actor/task/epoch；遮蔽 secrets。Policy deny 無遠端 exec。
- 準備小型 `examples/demo-python-project`，具已知 bug 及可重現 pytest。真實 LLM demo 可嘗試修復，但不把非確定性模型結果當單元測試。

### Core acceptance
- Deterministic trace 能讀檔、修改、跑 pytest，真實測試通過，events 與輸出一致。
- 無允許政策的危險命令被拒絕且沒有 exec；允許工具的程式實際在 sandbox；不能跨 actor 指定其他 Pod/Workspace。
- 同 Actor 不並行執行多個工具；output/time/steps 有界。credential 不可由 sandbox env 讀到。
- 不依賴 live LLM 的 regression tests 通過；實際 LLM 若可用，記錄獨立 E2E 結果。

**Commit:** `feat: integrate coding agent and sandbox tools`

## P4a — Workflow Checkpoint and Workspace Snapshot

**Goal:** 建立可驗證的 application-level recovery point，而非只儲存 latest LangGraph checkpoint。

### Implementation
- 優先 LangGraph PostgresSaver；初始及 tool-boundary checkpoint；保存 exact checkpoint config/ID；先做指定舊 checkpoint resume 的 60 分鐘 PoC。若仍不通過，記錄實際證據並切換 SPEC §8.4 JSONB adapter，保存完整 messages、task、next_phase/cursor、pending/complete tool IDs/results、budget；LangGraph 繼續執行 agent loop，不用其自動持久化。不必同時維護兩套。
- Checkpoint Manager：trusted exec tar stream → validate archive (regular files/dirs only, no symlink/hardlink/traversal, bounded compressed/uncompressed size/file count) → SHA256 → immutable RustFS object → durable exact graph checkpoint（或序列化完整 JSONB state）→ transactional commit paired recovery point (verify epoch)。
- Restore：讀已提交 pointer → download/verify archive → 新 sandbox `/workspace` stdin tar → resume matching exact graph checkpoint 或依已提交 JSONB state 重建 graph 並從 next_phase dispatch。不得向 sandbox 傳 S3/DB credentials。
- 核心先注入 upload/commit pointer failure（各選一基本案例）、corrupt archive、stale epoch，證明只恢復最後 valid committed RP；遺留物件不視為 commit。完整 graph checkpoint / 每個中間步驟故障矩陣延後。
- 修改可能包含 run_command/pytest 寫入，不只 write_file。未提交 step 允許重跑，但不得將已 committed step 重做。不得恢復已失效的 graph 分支。

### Core acceptance
- 跨 node / 新 Pod restore 後檔案 hash、Git changes、conversation、checkpoint graph step 一致。
- 基本未提交版本、upload/commit failure 後恢復上一致版本；方案 A 指定非 latest checkpoint，方案 B 指定 committed JSONB + cursor/pending calls；已提交 tool 不重做、未提交 tool 可重跑。
- 惡意 archive fixtures（traversal、symlink、hardlink、device/FIFO、oversize、重複路徑、corrupt stream）被拒絕，沒有越界寫入。
- Snapshot validation failure 不覆寫有效 RP；stale epoch commit 被拒絕。

### Enhancement / deferred
- 每個半完成 commit 階段的完整 fault injection 與更多 archive 邊界 fixtures；不放寬實際 archive validation 或 epoch guard。

**Commit:** `feat: add consistent workflow and workspace checkpoints`

## P4b — Actor Idle Suspend / Resume

**Goal:** 完成三個核心理念，真正回收閒置 Sandbox。

### Implementation
- Idle Monitor 使用 DB `idle_since`，預設 60s；只對任務完成且無 pending task 的 Actor 進行 Suspend。
- DB transaction/CAS 避免新 request 與 suspend race；持久化已接受的 request；Running/等待 LLM/長時間工具不視為 idle。
- 確認最新的完整 committed recovery point 已完成，刪除 Sandbox，確認清理後 release slot，再標 Suspended；失敗留在可重試狀態或進 Recovery。
- 新請求：Suspended → Queue → 新 Pod → restore committed RP → Running；Idle 且持有 Worker 則直接 Running。

### Core acceptance
- 實際 60 秒 demo：任務完成後 Pod 回收、Actor Metadata 和 Workspace 保留；新請求取得不同 Pod UID 並保留原對話/程式碼。
- 測試可使用較短 timeout 加速，但至少一組 integration 使用正式 60 秒。等待 60 秒以上的 Running workload 不被 Idle Monitor 誤回收。
- 基本新 request 與 Checkpointing 競爭不丟失、不雙重 assign；snapshot failure 不宣稱 suspend 成功。精確第 59 秒與大量競態測試延後，CAS/transaction 必須保留。
- 3 actors/2 slots 的等待者在前一 Actor 釋放後自動執行。

**Commit:** `feat: implement actor suspend and resume`

## P5a — Pod Failure Detection and Recovery (core)

**Goal:** 真實 Sandbox Pod 被刪除或終止時恢復 Actor，不必等待 Node recovery 或 production HA。

### Implementation
- Pod Watch（必要時有界 relist）偵測 Pod deleted/terminal state，驗證 Pod UID；API unavailable 不當成個別 Worker crash。
- DB transaction/CAS revoke 舊 assignment、增加 epoch、拒絕 stale tool result/commit；未知舊 Pod 是否停止時 quarantine/hold。確認已停止才 release；可用 slot 才重新分配，不超配置。
- 依 committed RP 排隊、建立新 Pod、還原 workspace + workflow、續跑；最多 2 次 recovery retries，失敗保留 RP 並標 Failed。Idle failure 無 pending task 時安全釋放並 Suspended。單 controller 最小啟動 DB/Pod mapping 核對，不明時 fail closed；不做完整自動 restart recovery。
- 紀錄 fault injection、detection、allocation、restore、task completion 時間；舊 writer fencing 必須有 unit test。

### Core acceptance
- 受控刪除 sandbox Pod 中斷測試步驟：自動重建不同 UID Pod、從已提交 RP 繼續，先前修改正確，已提交 tool 不重做。
- 失效 epoch 被拒絕；未知 slot 不重分配；retry 有上限，不宣稱已停止但實際失聯的 Pod 已清理。
- 至少一次可重現 Pod recovery time 實測，記錄真實 evidence；未通過不得標 P5a VERIFIED。

**Commit:** `feat: recover actors after sandbox pod failures`

## P5b — Fast Node Failure Detection (priority enhancement)

在 P5a 與核心端到端 Demo 可運作後優先補強（不阻塞 P6/P7 核心）。

### Implementation
- Node Watch、Node Lease renewTime（30s stale）、active exec probe（5s/2s/3 failures）及 API reachable correlation；suspect 不等於確定故障；10–20 秒只是 suspect 設計目標。排除 suspect node，保留 quarantine，仍有 slot 才分配替代。
- 故障注入改為 `docker pause` / `docker unpause` 專案 kind worker node（不可 pause control-plane 或其他叢集）。確認 kube context、container identity、Node/Pod mapping，只運行一個 Actor 且另有健康節點及空閒 slot；使用 finally/trap 保證嘗試 unpause。驗證 Lease 停止更新及實際偵測，故障注入腳本不通知產品判定成功。
- 舊 node unpause 後等待 Ready、依 UID/epoch 安全刪除舊 sandbox、確認停止後 release quarantined slot；若失敗記錄 blocker 並保留 quarantine。必要時經使用者授權重建僅專案 cluster，保存應保留的 storage 資料。不可宣稱 pause 代表舊程序已被殺死。

### Enhancement acceptance
- 受控 pause 後替代 Pod 在健康 Node，量測 suspect、confirmed、resume；全滿且舊 Pod 未確認停止必須 hold。unpause、cleanup、DB/Pod mapping 正確；不保證任意 network partition HA。
- 若未能完成跨 Node recovery/cleanup，明確標 BLOCKED 或 DEFERRED，保留 P5a 的已驗證成果；不為趕期限跳過 fencing。
- false-positive probe、temporary API outage、controller restart 完整 reconcile、retry exhaustion 等進階故障矩陣有時間再做；基本 API outage 不誤判、fencing、retry 上限及 safe hold 必須保留。

**Commit:** `feat: recover actors after worker node pause`

## P6a — Minimal Gradio Web UI

**Goal:** 提供可操作的單頁 Coding Agent，不做後台管理產品。

### Implementation
- P3 可先做最小 FastAPI endpoints 與 demo auth/ownership validation；Gradio Blocks 單頁，任務輸入、Agent response、工具操作/安全事件、Actor status。
- 以 polling（durable event cursor）或現有 Gradio streaming 實作即時更新。無 Redis、不另外做 WebSocket service、不做 Settings/History 頁/IDE/Cluster dashboard。
- 依已實作 Phase 顯示真實 queued/restoring/running/idle/suspended/recovering/failed，P4b/P5a 通過後再補測狀態；tool status、command/args、stdout/stderr/exit code；連線重開可補讀 durable events。不同 demo user 只看到自己的資料。

### Core acceptance
- 三個 demo 使用者可分別提交任務，第三位排隊；UI status 與 DB/K8s 狀態一致。
- 顯示正常 Python task、policy deny（未執行）、實際 runtime error（已執行）；無 hard-coded result。
- 驗證跨使用者 task/event 存取拒絕、busy 錯誤有明確提示；UI 可在無外部 LLM 的測試模式運作。

**Commit:** `feat: add single-page coding agent interface`

## P6b — Sandbox Security verification

**Goal:** 提供可重現的多層安全測試，而非僅宣稱阻擋 rm。

### Implementation
- 依 SPEC 第 10 節建置 disposable sandbox 與 canary fixtures、trusted before/after verifier。分別測試 command policy、read-only rootfs、host/actor filesystem boundary、network policy、resource/time limits。
- 安全驗證使用可信測試結果／runtime metadata，呈現在 Tool Call Log；不以 LLM 文字當作證據。
- 檢查 no SA token、non-root、drop capabilities、no host mounts、S3/DB/LLM credentials 不在 sandbox；gVisor runtime 證據。測試正向 control，確定被禁止的目標服務確實運行。

### Core acceptance
- Policy deny 無遠端 exit code，`executed=false`；合法 workspace 刪除成功；受保護測試檔實際寫入失敗且 canary unchanged；其他 Actor/Host canaries 由 trusted verifier 驗證。
- Default-deny 網路阻擋、timeout 安全處理、殘留 Pod 不會被跨 Actor 使用。OOM/完整資源壓力矩陣可延後，CPU/memory limits 必須配置。
- 逐項記錄 which mechanism enforced；不把 GNU rm 自身保護或 read-only rootfs 誤稱 gVisor 特有能力。

**Commit:** `feat: verify sandbox isolation and command policies`

## P7 — Evaluation, final demo and reproducibility

**Goal:** 以實際數據驗證 K8s 架構，產出期末 demo 流程與可重現報告。

### Implementation
- 核心先量測 always-on baseline vs dynamic 3 actors/2 slots；warm vs suspended 1 個 workspace size；restart whole task vs Pod recovery；security；runc vs gVisor startup/tool latency。時間足夠再擴至 5/3、1/10/50MiB 全矩陣與 Node recovery、每組至少 3 次重複。
- 相同 image/workload/resource limits；固定 tool trace；記錄 run config、raw result、metrics 來源與重複次數。若 CPU/RAM 無可靠 per-pod metric，明確記錄 NA，至少提供 pod count/pod-seconds/time。
- Python/Matplotlib summary plots、README quickstart、demo guide（coding、multiplexing、60s resume、sandbox security、fault recovery）、cleanup 指令與故障限制。
- E2E regression：從乾淨可重建測試 cluster 安裝，3/2 demo 通過。若真實 LLM provider 已配置，執行 live bugfix demo；否則不得假造，明確標示外部 API blocker。

### Core acceptance
- 五個最低 demo（Coding、3/2 Multiplexing、60s Suspend/Resume、Sandbox、Pod recovery）有實際命令、畫面／log 與驗證結果；核心每項至少一筆真實測量（若無法取得，標 NA/原因，不能假造）。進階 Node/重複實驗另記狀態。
- README 記錄已測版本、已知問題、安全假設、重現流程。新開發者可依文件使用，不需要額外 UI 設定。
- 清理僅限專題 cluster/namespace；保留應保留的 state，完整刪除資料需使用者同意。

**Commit:** `add: evaluation benchmarks and demo guide`

## P8 — Optional (only if all core functions pass)

每個延伸方向單獨驗收、單獨 commit：
- Worker 執行容量延伸。核心與 Demo 驗收穩定後，依[後續設計與採納條件](WORKER_OPTIMIZATION.md)評估預建乾淨 Pod 或常駐 Worker＋獨立 Actor sandbox。（已以 T1 實作 Warm Pool，見下方 T 段。）
- Dynamic autoscaling（`feat: scale sandbox capacity from queue demand`）：仍遵守最多 3 slots。
- GitHub Actions / GHCR（`feat: add automated cluster integration tests`）：公開/私有 registry credentials 僅用 Secrets；不 push 未授權變更。（12/10 已完成 lint、非整合測試與 GHCR image 發佈；kind integration tests 上 CI 仍延後。）
- Skaffold（`feat: add local container development workflow`）：不能影響 MVP 手動部署方式。
- Argo CD（`feat: add GitOps deployment workflow`）：versioned tags、狀態相容、safe drain/upgrade 驗證；不把 push image 視為自動 rollout。
- Prometheus/Grafana（`feat: add runtime metrics and monitoring`）：僅在有時間且 metrics 有價值時。

## T — Target architecture track

2026-12-09 使用者要求依目標架構（[PROJECT_SPEC §15](PROJECT_SPEC.md#15-target-architecture-v3)）完成專案，先在獨立 branch `feat/target-architecture` 實作，`main` 保持 Demo 版本。T1–T3 驗收後已於 12/10 Demo 前併入 `main`。程式可由 Codex 代工，由 Claude Code 驗證與 commit。每個 T 階段獨立驗收、更新 PROGRESS、commit。叢集整合測試不得在 12/10 Demo 前改動 `kubeagent` 叢集上 Demo 用的狀態（image tag、NetworkPolicy、storage 資料）；需要叢集的驗收排在 Demo 之後或經使用者同意。

| Phase | 內容 | 驗收 | Commit |
|---|---|---|---|
| T1 | Sandbox Pool：WARMING／STANDBY、備用下限、優先租用備用、提早回收、啟動核對 | FakeKube runtime tests：租用備用省去建立、上限計入所有狀態、`standby_min=0` 歸零、備用遺失／quarantine、提早回收；既有 regression 全過；kind 上量測租用備用的 resume 延遲 | `feat: add sandbox warm pool and early reclaim` |
| T2 | 角色拆分：`brain_jobs` 表、大腦 worker（認領、續約、LISTEN/NOTIFY）、Coordinator 消化結果與租約到期恢復、`api／coordinator／brain／serve` 進入點 | runtime tests：兩個大腦並行不重複認領、大腦租約到期→fence＋新 Pod＋從 RP 接續、晚到結果被拒；既有 regression 全過；host 模式三個程序分開跑完一個任務 | `feat: split coordinator and agent brain over a job queue` |
| T3 | 容器化部署：app image、三個 Deployment、ServiceAccount／RBAC、Secret 腳本、叢集內 DNS、大腦副本數調整 | 叢集內跑完 Demo 1–5 與 node pause；大腦 1→2→1；`kubectl auth can-i` 驗證權限邊界 | `feat: deploy coordinator, brain and api into the cluster` |

---

## Final MVP checklist

2026-12-11 收尾時的狀態，證據見 PROGRESS 的 Milestone tracker 與 Session log。

- [x] P0：repository / preflight / dependency lock
- [x] P1：real kind multi-node + verified gVisor + enforced network policy + durable storage
- [x] P2：actor capacity & transaction-safe allocation
- [x] P3：Python coding tools & real execution events
- [x] P4a：consistent committed workflow/workspace recovery point
- [x] P4b：60s suspend & resume（正式 60 秒整合測試；Demo 設定為 30 秒）
- [x] P5a：Pod failure recovery and fencing
- [x] P5b：Node pause recovery and fast detection
- [x] P6a：single-page UI
- [x] P6b：actual security verification（OOM 矩陣延後）
- [x] P7：core reproducible experiments and final demo（50 MiB 與重複實驗矩陣延後）
- [x] T1–T3：Sandbox Pool、coordinator／brain 拆分、叢集內部署
- [x] 每個已完成主要方向均有 Git commit（`add:`/`feat:`），無秘密資訊進 Git
