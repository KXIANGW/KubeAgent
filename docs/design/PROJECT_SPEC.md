# KubeAgent — Project Specification v2.1 / Deadline-driven handoff

**KubeAgent: A Fault-Tolerant and Sandboxed Coding Agent Execution Platform on Kubernetes**  
基於 Kubernetes 的容錯式 Coding Agent 沙箱執行平台

本文件承接計畫書 v2.0，經 v2.1 時程及技術審核修訂。Demo 目標 2026-12-10（確切時段未確認），建議 12/09 功能凍結。先依 AGENTS.md 的 MVP 優先級驗收，完整強化項目仍保留為後續目標。§1–§13 是原始規劃與驗收目標；§15 是 2026-12-09 決定的目標架構，已實作並併入 `main`，與前面章節不同之處以 §15 為準。實際完成項目與量測結果見 [PROGRESS.md](../project/PROGRESS.md)。

## 1. 目標與非目標

傳統 One Actor per Pod 可能因間歇性 coding tasks 長期占用 Sandbox；Kubernetes 重建 Pod 亦不會自動恢復 Agent workflow 或修改過的程式碼。本專題自主設計 Actor-aware runtime，利用 K8s 調度與隔離建立可重現的多使用者執行平台。

必做五項：Actor/Worker Lifecycle Separation、Stateful Suspend/Resume、Actor-level Compute Multiplexing（分時共享執行容量）、Sandbox Isolation、Application-level Fault Recovery。Coding Agent 及 UI 僅為驗證 workload，不做模型訓練或推理能力 benchmark。本專題在應用層實作這些理念，不做 runtime-level multiplexing 或 process snapshot。

不做：Go、現成的 agent runtime、Agent Sandbox Controller、Redis、任意語言環境、Process/RAM/Rootfs Snapshot、transparent migration、tool-level scheduling、persistent REPL/background services、完整 IDE 或 K8s dashboard、跨實體機高可用、exactly-once arbitrary external side effects。

## 2. Technology stack

| 層級 | 技術與用途 |
|---|---|
| Host/Cluster | Ubuntu 24.04 LTS（建議）、Docker、kind、kubectl；1 control-plane + 2 worker nodes |
| Language | Python 3.12、uv、pyproject.toml、uv.lock |
| API/UI | FastAPI、單頁 Gradio Blocks；簡單定期查詢 durable event log 或串流 |
| Agent | LangChain + LangGraph、外部支援 tool calling 的 LLM API；固定 deterministic workload 供測試 |
| Runtime | 自製 Python controller + Kubernetes Python Client；kubectl subprocess 僅供二進位 archive 傳輸等固定內部操作 |
| Sandbox | containerd + gVisor/runsc；runc baseline；Python 3.12 slim、pytest、Git、tar/gzip |
| Networking | kindnet 先實測 NetworkPolicy；不預裝 Calico，僅不符合隔離需求時另行驗證 |
| Database | PostgreSQL、psycopg 3、LangGraph PostgresSaver（優先）或核准 JSONB adapter（§8.4）；Actor/Worker/Queue/Workflow/Events |
| Object Storage | RustFS S3-compatible、boto3；immutable workspace archives |
| Testing | pytest、Python 測量腳本、K8s API、Matplotlib；可用 metrics-server 或可驗證之 cgroup 指標（選用） |
| Optional | Warm pool、autoscaling、GitHub Actions/GHCR、Skaffold、Argo CD、Prometheus/Grafana；MVP 完成後才評估 |

LLM provider/model 由使用者以 Secret 選擇，不假設 API 額度或金鑰已存在。PoC 後固定 kind/node image、K8s/containerd、gVisor、Python dependencies 與 storage image 的版本；文件記錄實際版本，不使用浮動 latest 作為重現配置。

## 3. Logical architecture / Trust boundary

```mermaid
flowchart TD
    U[Users A–E] --> UI[Single-page Gradio]
    UI --> API[FastAPI / Actor ownership]
    subgraph TRUSTED[Trusted KubeAgent application]
        API --> AM[Actor Manager]
        AM --> Q[Allocation Queue / FIFO Scheduler]
        Q --> WP[Worker Pool Manager]
        AM --> ID[Idle Monitor / 60s]
        WP --> K[Kubernetes API / Exec Adapter]
        AM --> R[Shared Agent Runner / LangChain + LangGraph]
        R --> POL[Tool and Command Policy]
        POL --> K
        FD[Failure Detector] --> RC[Recovery Controller]
        RC --> Q
        R --> CK[Checkpoint Manager]
        CK --> K
    end
    R --> LLM[External LLM API]
    subgraph SB[Untrusted sandbox namespace]
        P1[Clean Sandbox Pod / Actor A]
        P2[Clean Sandbox Pod / Actor B]
        P3[Optional 3rd slot]
    end
    K --> P1
    K --> P2
    K -.-> P3
    CK --> S3[RustFS / Workspace archive]
    CK --> PG[(PostgreSQL / committed recovery point)]
    AM --> PG
    Q --> PG
    FD --> K
    API --> PG
```

Trusted Agent Runner 執行 LLM/Graph 與工具 dispatch；Sandbox 僅執行不可信 Python、檔案操作與受限命令。Agent Runner 不需要一個 Actor 一個服務 Pod。LLM key、K8s RBAC、PostgreSQL、S3 credentials 僅在可信服務。Sandbox 與可信服務之間以 K8s Exec 為主要通道，沒有通往 DB/S3 的必要 Pod 網路。API、Runner、Controller 模組可由同一 Application Image 提供；MVP 可用單一 application replica/process（FastAPI async + 有界 I/O worker）運作，避免多 Controller 競爭與部署複雜度，但不可省略 DB transaction、epoch 檢查及最小啟動核對（DB/Pod mapping 不明時 fail closed）；完整 restart reconciliation 延後。長時間同步 I/O 不可阻塞 API 或 health detection。

## 4. Cluster topology and parameters

```mermaid
flowchart TB
    subgraph HOST[Single Ubuntu host / Docker]
        subgraph CLUSTER[kind cluster: kubeagent]
            CP[Control plane / API etcd scheduler / trusted app PostgreSQL RustFS]
            W1[Worker Node 1 / containerd runsc / sandbox pods]
            W2[Worker Node 2 / containerd runsc / sandbox pods]
            CP --> W1
            CP --> W2
        end
        VOL[Dedicated host-backed DB / object storage dirs]
        CP --- VOL
    end
```

- 可信服務及 stateful storage 固定於 Control Plane（配置 toleration + affinity）；兩個 worker nodes 供 sandbox 使用（label + affinity，必要時 preferred anti-affinity 便於故障 demo）。DB/RustFS 使用專案獨立的持久化資料目錄，重建 Node/Cluster 的資料保留條件須記錄及驗證；不得將 hostPath 掛載到 sandbox。預設單實體機故障不在保證範圍。
- namespaces：`kubeagent-system`、`kubeagent-storage`、`kubeagent-sandbox`。可配置的 local host port 使用 loopback 為預設。不要為外部 LLM 而開放 sandbox egress。
- gVisor：優先將固定版本、對應 CPU architecture 的官方完整 runtime bundle 下載至 repo `.local/gvisor/`（加入 .gitignore），驗證官方 checksum、執行權限及檔案組合；包含 `runsc`、`containerd-shim-runsc-v1`，新版若含 `gvisor-bin/` 等 helper，必須依原相對位置保留。透過 kind `extraMounts` 將各檔案/目錄唯讀掛載至每個 sandbox worker node 內的 `/usr/local/bin/` 對應位置（不要覆蓋整個 bin 目錄），確認 shim/runsc 在 Node 的 PATH 且可執行。無須 host 系統目錄安裝或 sudo；前提仍是 Docker daemon 已授權、bind mount 路徑位於 Docker host，且 host kernel 相容。control-plane 不跑 sandbox 不必掛載。使用 `containerdConfigPatches` 及 RuntimeClass，驗證兩 worker 的實際 gVisor runtime，而非只看 Pod YAML。
- 先用已選定 kind node image 查 `containerd --version` 及 `/etc/containerd/config.toml` 的 schema（可從專案臨時測試 node `docker exec` 或 image 取得；再確認 `containerd config dump`）。containerd 2.x 也能讀取/轉換舊 schema；按實際 schema 選擇一種 patch，不需兩套都維護。統一 handler 為 `runsc`：

```toml
# config version 2 (典型 containerd 1.x)
[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc]
  runtime_type = "io.containerd.runsc.v1"
```

```toml
# config version 3 (containerd 2.x)
[plugins."io.containerd.cri.v1.runtime".containerd.runtimes.runsc]
  runtime_type = "io.containerd.runsc.v1"
```

```yaml
apiVersion: node.k8s.io/v1
kind: RuntimeClass
metadata:
  name: gvisor
handler: runsc
```

以上是配置範例，須依選定版本及實際 Node 設定驗證；PoC 通過後固定 node image digest / runtime version / bundle checksum。若失敗記錄錯誤，runc 只能作為開發與 baseline，不可當作 gVisor 驗收。
- kindnet：實測 default-deny ingress/egress、隔離跨 Sandbox/DB/S3/API/Internet 的連線以及 trusted exec。Policy enforcement 若未驗證，禁止將環境標為安全完成；必要才評估 Calico。

| Parameter | Default | Limit / note |
|---|---:|---|
| Users/Actors | 3 | 5；one user = one actor，預設建立 3 個 demo users |
| Sandbox worker slots | 2 | 3；與 Kubernetes nodes 分開 |
| Idle timeout | 60 s | deployment config；預設維持 60 |
| Max concurrent tasks per Actor | 1 | 1；新任務 busy 時回 409（MVP，不丟失已接受任務） |
| CPU request/limit | 250m / 1 CPU | initial config |
| Memory request/limit | 256Mi / 512Mi | initial config |
| Tool execution timeout | 60 s | bounded; deterministic tests 可調 |
| Workspace limit | 50 MiB | 初始建議：壓縮檔及解壓總容量均限制；檔案數上限另設定 |
| Probe period / timeout | 5 s / 2 s | 3 consecutive failures；初始配置 |
| Node Lease stale threshold | 30 s | 初始配置，不是硬保證 |
| Recovery retry limit | 2 | 限制重試次數；明確定義一次 initial attempt + 最多 2 次 recovery retries |

設定集中於一處（例如 typed config + env），API 與 Controller 都必須驗證 actor/slot 上限；不要在 UI 加 Settings。

## 5. Actor model and lifecycle

Actor 是一個使用者持久存在的 Coding Agent，具有固定 `actor_id`、`user_id`、`thread_id`、歷史與 Workspace，不永久佔用 Worker。Actor Idle 時暫留 pod 60 秒。若收到新 task 直接回 Running；如果已 Suspended 或未分配，才進 Allocation Queue。等待 LLM 或 tool response 不算 Idle。

```mermaid
stateDiagram-v2
    [*] --> Created
    Created --> Queued: first request
    Queued --> Restoring: reserve slot
    Restoring --> Running: workspace ready
    Running --> Idle: task complete
    Idle --> Running: new task before timeout
    Idle --> Checkpointing: idle >= 60s
    Checkpointing --> Suspended: commit then delete confirmed
    Suspended --> Queued: next request
    Running --> Recovering: failure
    Restoring --> Recovering: failure
    Idle --> Recovering: failure
    Checkpointing --> Recovering: failure
    Recovering --> Queued: pending task and safe retry
    Recovering --> Suspended: no active task and safe release
    Recovering --> Failed: retry limit or unrecoverable
```

對新任務與 Idle→Checkpointing race 採 row lock/CAS，Suspend 已開始則將請求持久記錄且完成 suspend 後重新 enqueue（每 Actor 最多一個有效待處理任務）；Running/已有待處理任務時則明確拒絕並由 UI 告知重試。若 checkpoint failure，不可標記為 Suspended 或丟失仍可用的舊工作狀態。Task 成功與 Actor Idle 是不同狀態；API response 不宣稱已保存，除非有效 recovery point 完成。

## 6. Persistence and scheduling model

PostgreSQL 是 Actor/queue/ownership/commit pointer 的唯一可信來源；Kubernetes API 則提供真實 Pod/Node observation，二者需 reconcile。RustFS 保存 snapshot bytes，不保存 authoritative lifecycle。Redis 不使用。

建議最低資料表（欄位名稱可依實作調整）：

| Table | Key fields / invariants |
|---|---|
| users | user_id PK；demo credential hash；禁止跨 user actor 存取 |
| actors | actor_id PK；user_id UNIQUE；status、thread_id UNIQUE、worker_id、pod_uid、lease_epoch、idle_since、last_health_check、current_recovery_point_id、image_version、updated_at |
| tasks | task_id PK；actor_id FK；prompt、status、attempt、created_at、completed_at；限制每 Actor 只一個 pending/running task |
| allocation_queue | queue_id、actor_id、task_id、reason、enqueued_at、status、attempt；一個 Actor 只一筆 active allocation，FIFO 以 timestamp + ID 決定 |
| worker_slots | slot_id PK；state、actor_id、pod_name、pod_uid、node_name、lease_epoch/assignment_id、probe_state；同一 Actor 至多一合法 slot；slot state FREE/RESERVED/ASSIGNED/RELEASING/QUARANTINED |
| recovery_points | rp_id PK、actor_id、task_id、state_backend、graph thread/namespace/checkpoint_id（方案 A）或 workflow_state JSONB（方案 B）、workspace_version/key/hash、image_version、workflow_schema_version、step_id、epoch、committed_at |
| events | event_id monotonically ordered、actor_id、task_id、event_type、payload、timestamp、epoch；敏感資料遮蔽、output truncation |
| LangGraph tables | 僅方案 A：由 PostgresSaver 管理，不能任意修改其 schema |

MVP 以 PostgreSQL FIFO queue table + transaction + row lock/CAS 分配，固定鎖順序，必要使用 `FOR UPDATE SKIP LOCKED`；若並行 dispatcher，SKIP LOCKED 不保證嚴格全域 FIFO，因此單一 scheduler 即可。先在 DB 原子 reserve slot + actor/epoch，再執行 K8s API（不可跨網路 I/O 長時間持有 DB lock），完成後以同 epoch 更新。Pod name/labels 帶 actor/assignment identity 以便 restart reconcile。API 建立失敗或 Pod 超時先查確定性 Pod name/labels 及 UID；不明時 hold slot，不可雙重分配。MVP 單一 scheduler，進階 response-loss fault injection、完整 orphan auto-reconcile、多 scheduler 壓力測試延後。

Worker pool 是固定上限的 logical execution slots：沒有 actor 需要時可為零實體 sandbox；建立乾淨 Pod、還原、持有直到 Suspend 或失敗、刪除/確認清理後才可復用 slot。不同 Actor 不直接重用同一 Pod。Warm pool 不必做。容量上限必須包含初始化及回收中的預留 slot；失聯 Pod 額外追蹤，見第 9 節。

## 7. Coding agent and API

工具：`list_files`、`read_file`、`write_file`、`run_command`（結構化 argv）、`run_tests`。全部檔案/程式操作在 sandbox；可信服務只處理工具參數、dispatch、結果和 snapshot validation。路徑限制 `/workspace`；sandbox 不提供 host shell。工具逐一執行；若模型一次回多 tool calls，明確序列化並逐步保存，或先限制一次一個，不能平行修改檔案。輸出有界，執行時長、steps 數及檔案容量有限。依賴預裝於固定 image；不支援任意 pip/apt 網路安裝。

```mermaid
flowchart TD
    A[Task / resume from committed state] --> B[LangGraph LLM node]
    B --> C{Tool requested?}
    C -->|No| I[Persist final response / task complete]
    C -->|Yes| D[Policy / validate args]
    D -->|Denied| E[Durable denial event]
    D -->|Allowed| F[Execute in sandbox / timeout]
    F --> G[Save output and matching workspace recovery point]
    E --> G
    G --> B
    I --> J[Actor Idle]
```

| API | Function |
|---|---|
| POST /auth/login | 選擇經身分驗證的 demo account，不接受任意 actor id 作身分證明 |
| GET /actor/me | Actor status |
| POST /actor/tasks | 提交一個 task；busy 時 409，成功則回 task id；allocation waiting 不是失敗 |
| GET /tasks/{task_id} | task progress / final result |
| GET /tasks/{task_id}/events | ordered durable events（cursor/after id，簡單 polling 即可） |
| GET /health | 服務健康檢查，不洩漏 credential |

所有 task/actor API 執行 ownership check；demo auth 採簡單固定帳號＋不可猜測的 session/token（本地 demo only），不可只是用下拉選單宣稱具有安全登入。UI 一頁：task input、reply、tool log（name/argv or safe summary、status、stdout/stderr、exit code、duration）、Actor Status；不做 Settings、History 獨立頁、Workspace Explorer、Code Editor、Pod 操作按鈕。安全事件必須取自實際紀錄。

## 8. Checkpoint and workspace transfer

### 8.1 Three kinds of state

Actor Metadata（PostgreSQL）、Workflow State（LangGraph PostgresSaver 或 §8.4 JSONB adapter）、Workspace（RustFS immutable archive）。Process memory、rootfs、background processes 不保存。未提交工具可能重跑；工作目錄之外的變更不恢復。使用固定 image/schema version；不相容時明確 fail，不能盲目 restore。

### 8.2 Backup/restore protocol

Trusted Runtime 以固定 argv 及 Pod UID/epoch 驗證後發起 exec：

```sh
kubectl --context kind-kubeagent exec -n kubeagent-sandbox POD -- tar -czf - -C /workspace .
# restore: stream a validated archive through stdin, no TTY
kubectl --context kind-kubeagent exec -i -n kubeagent-sandbox POD -- tar -xzf - -C /workspace --no-same-owner --no-same-permissions
```

此為方案示意，實際須確認 kubectl/context（in-cluster 以受限 SA 配置）與 tar 選項相容。使用 `subprocess` argv list、binary mode、無 `-t`、分開 stderr、stream/spool 並限制 bytes；不得不受限地把任意 sandbox output 載入 RAM。tar 不在唯讀 rootfs 產生檔案。可信服務持有 RustFS 憑證，sandbox 不持有。先確認 tool 已退出且沒有未受控的背景寫入（不能確認則不提交該 checkpoint，回收 sandbox）。

Archive 在 trusted service 中僅解析驗證、不 extract 到 host。拒絕 absolute path、`..` 越界、所有 symlink/hardlink、device/FIFO/其他非 regular file 或 directory、重複/衝突路徑、超限 file count 或解壓容量、無效/截斷 archive；接受正常 `.` 及 `./file` 形式，先正規化 POSIX path。限制 compressed bytes、uncompressed bytes、member count、path length、timeout；用 SHA-256 與 object metadata 檢查。忽略不受信任的 ownership/mode，restore 僅至乾淨 workspace；不得授予 setuid/setgid 等權限。若不能保證 tar 驗證與解壓語意一致，重建只含驗證通過 regular files/directories 的 canonical archive 再 restore。設定 file count 初始建議 2000；確切限額 PoC 後固定。

### 8.3 Consistent recovery point

```mermaid
flowchart TD
    A[Tool completed / quiesce workspace] --> B[Fetch and validate archive if workspace may have changed]
    B --> C[Upload immutable archive with SHA256]
    C --> D[Obtain exact graph checkpoint or serialize workflow state]
    D --> E[Transaction: validate current lease epoch and commit paired recovery point]
    E --> F[Mark step completed / continue or release]
    B -->|Fail| X[Keep previous committed pointer]
    C -->|Fail| X
    D -->|Fail| X
    E -->|Fail| X
```

LangGraph Checkpointer 可能自動生成額外 checkpoint；不能靠「latest」或假設兩個 storage 同交易。實作以 serial graph step boundary（一次一個工具），取實際 graph checkpoint config/ID（包括 thread_id、checkpoint_ns 等必要欄位），與相符的 immutable workspace version 配對；upload 成功、graph state durable 且 epoch 仍合法後，才以 PostgreSQL transaction 更新 recovery pointer，並紀錄 durable completed event。任一半完成皆不算 committed；恢復時以指定 checkpoint ID 重建/從下一步繼續，未提交分支不應被恢復或成為新任務起點。先做小型 PoC 驗證指定 ID 的 resume API/graph replay 語意（至少驗證未提交版本不被採用；完整 commit 故障矩陣延後）；若 exact-ID PoC 在 60 分鐘實際投入後仍未通過，採 §8.4 核准備案；禁止降級成 latest recovery。

初始 workspace、每次可能修改 workspace 的 tool（包含 `run_command`/pytest，不能只靠工具名稱判斷是否有寫入）及 task completion 必須保存匹配版本。只讀操作且能證明未修改時可沿用上一版 archive；首次實作也可每個 tool boundary 都 snapshot（資料量小、較簡單）。Suspend 時確認最新完整 commit，成功後才回收。未使用的 immutable snapshot 可晚些清理，但不要刪除有效 recovery point 引用的物件；MVP 不需複雜 GC。

### 8.4 Approved fallback — explicit JSONB workflow state

方案 A 為 PostgresSaver + exact checkpoint ID，優先驗證。若 PoC 超過 60 分鐘仍失敗，記錄實際錯誤、測試與決策後，切換單一方案 B（不必維護兩套 production backend；不要混用未遷移的 state）。LangChain/LangGraph 仍負責 agent loop，以可序列化明確狀態、step dispatch 執行；不依賴 LangGraph 自動 persistence。以 `recovery_points.workflow_state` JSONB 保存與 workspace URI/hash 同一 transaction 提交的狀態，不只 messages：

- messages（含 AI tool calls / ToolMessage IDs、results）；task_id、prompt、task status。
- step_id / next_phase（LLM、pending tool、finalize、idle 等）、pending tool name/argv/call_id、已完成 tool IDs/results 或其 durable event refs、step budget；任何影響下一步決策的必要 state。
- schema/image version、actor/thread identity、epoch 與 archive metadata；只存可驗證 JSON，無 secrets、live object、process state 或不可信 pickle。

每一安全邊界先 quiesce、驗證與上傳 immutable archive，再在 DB transaction 中驗證 epoch、提交完整 JSONB + workspace 指標 + completed event。恢復讀指定 committed RP，先還原 Workspace，再重建 graph input，依 next_phase 從正確邊界 dispatch；新 task 從已提交歷史啟動，不是重新送出整個舊 prompt。未提交的 tool 可能重跑，但已提交的 tool 不可重跑；保留 tool-call/result 的配對，不盲目把 messages 當作完整 workflow。方案 B 必須通過非最新/未提交版本不被採用、Workspace hash、messages、cursor、已完成步驟不重跑與 stale epoch 的測試。禁止把備案描述為 LangGraph 原生 checkpoint 功能已完成。

## 9. Fault detection, recovery and fencing

```mermaid
flowchart TD
    W[Pod Watch / UID + Node Watch] --> D[Failure Detector]
    L[Node Lease / renewTime] --> D
    H[Active Exec probe / timeout] --> D
    D --> C{Failure confirmed or suspect?}
    C -->|Healthy| W
    C -->|Confirmed or controlled fault| F[Fence old assignment / quarantine]
    C -->|Ambiguous| Q[Hold slot / recheck / fail closed]
    F --> R[Choose committed recovery point]
    R --> A[Queue for healthy node]
    A --> S[Create new clean sandbox / restore]
    S --> T[Resume pending task]
```

MVP 先完成 Pod deleted/terminal container state via Watch（watch 失效可有界 relist）；Node conditions + Lease renewal 與 active probe 是 Pod Recovery 通過後的優先強化：trusted service 每 5 秒輕量 exec probe，timeout 2 秒，連續 3 次失敗後 suspect，結合 Node Lease（初始 stale 30 秒）與 API 可達性判斷，不能單次 timeout 就認定 node dead。Watch 斷線、resourceVersion expired、API timeout 時重新 list/reconcile；控制平面或 DB outage 不當成個別 Worker crash。

不等待預設 Pod eviction 作為唯一偵測。10–20 秒只是 Active Probe 早期 suspect 的設計目標，Node failure confirmation 與真正 recovery time 另量測；若需要 Lease threshold 的證據，可能更長。對可控制的 kind node pause，故障注入工具可提供獨立確認證據（不把測試腳本的知識偽裝成產品自動偵測能力）。分別記錄 fault injection 時間、suspect、confirmed、allocation、restore、task resumed/completed。

Recovery：以 transaction/CAS 撤銷舊 assignment、更新 epoch、停止接受舊 tool result/commit、排除可疑 node、保留最近已提交 RP；若有活躍任務且可重試，進 allocation queue。新 Sandbox restore archive 並 resume 指定 checkpoint 或已提交 JSONB workflow state。已完成且持久化的工具不重做，未完成的操作可能重跑；限制工具不具外部不可逆副作用。對 idle failure 無待執行任務，安全釋放後改 Suspended。超過 2 次 recovery retries 則 Failed，保留有效狀態。

**故障隔離與容量：** DB epoch fencing 只能拒絕舊 writer，不會殺死失聯 Node 上的 process。若舊 Pod 未確認停止，不可把其 slot 當成已清理並宣稱實體執行容量嚴格受控。MVP 遇不確定分割時採 fail closed：保留 quarantined slot，不在同一 slot 新建 Pod，只有仍有可用 slot（且可保證不超最大容量）或獨立確認舊 node/pod 已停止才重排。Node pause demo 只執行一個 Actor，保留第二 slot；全滿時必須 hold，不可超上限，額外故障矩陣測試可延後。若使用確認舊 Pod 停止的方式，記錄證據；不能以 force delete API object 當成實際程序已停止的證據。舊 node 回復後清理舊 sandbox，驗證 UID/epoch。不能承諾任意 network partition 下 HA。Pod failure 是最低 Demo 驗收；受控 Node pause recovery 是優先強化，未完成須明示。Node pause/unpause 僅針對已核對的專案 worker，暫停不等於死亡；結束在 finally/trap 中 unpause、確認 Node Ready、清理舊 Pod 並核對 mapping。若清理失敗維持 quarantine、記錄 blocker；必要時經使用者授權重建僅本專題的 cluster，保護 DB/S3 資料。完整 controller restart reconcile 延後，不追求多 replica HA。

## 10. Sandbox/security and demo assertions

RuntimeClass gvisor；non-root、readOnlyRootFilesystem、allowPrivilegeEscalation=false、drop ALL、必要時 RuntimeDefault seccomp（PoC 驗證相容）、無 host namespace/hostPath/privileged、automountServiceAccountToken=false。workspace 與 /tmp 為獨立可寫、有大小限制的 volumes，固定 UID/GID 及 permissions；CPU/memory、ephemeral storage 及 timeout 限制；pod image 內預裝所需 Python libs。

Command policy 是應用層防護，不等於隔離：不允許任意 shell pipeline、sudo/mount/docker/kubectl/apt、任意遞迴刪除；允許固定 python/pytest、受限 Git read-only 與必要檔案操作；以 argv list 及每種工具的參數約束，不以字串黑名單當安全邊界。拒絕未驗證路徑與敏感參數，不在 trusted host 執行 agent 產生的 command。即使 Python 被允許仍可自行做 syscall，因此 gVisor、K8s security 與 network policy 是真正安全邊界。

Tool timeout：終止 local exec 並不保證 remote process 終止；MVP 若無法驗證程序完全停止，標記該次操作未提交，刪除/確認 sandbox 清理，再從上一個 recovery point 恢復；不使用有殘留 process 的 workspace。

| Test | Expected / evidence |
|---|---|
| Python normal bugfix / pytest | 真實 stdout、exit 0、測試正確 |
| 不受限制的遞迴刪除（例如 rm -rf / 的 policy 測試） | `POLICY_DENIED`，未執行；不以 GNU rm 自保機制宣稱 gVisor 成效 |
| 合法刪除自己測試目錄 | 允許並證明檔案變更；保護資料不受影響 |
| 在允許的 Python 工具中嘗試寫入受保護測試路徑 | 實際執行，stderr/exit code/檔案前後 hash；證明 read-only 或權限效果 |
| 其他 actor / host canary 檔案 | 不可取得；trusted verifier 確認兩邊 canary unchanged，無 hostPath |
| DB/S3/K8s API/其他 sandbox/internet | 受限連線失敗；需 positive control（合法網路）排除目標服務沒運行的假陽性 |
| Memory/timeout | disposable sandbox 中受控測試；記錄 OOM 或 timeout，清理可驗證 |

UI event：`SUCCESS`、`POLICY_DENIED`（executed=false、exit code null）、`EXECUTION_ERROR`（實際返回）、`TIMEOUT`、`OOM_KILLED`；可增加 `QUEUED`、`RESTORING`、`RECOVERING` 等 lifecycle events。工具紀錄來自 Runtime 而非 LLM 敘述，不顯示私密 internal reasoning。安全測試只針對本地 disposable sandbox/專用 canaries，不接觸其他資料、不測真實第三方。

## 11. Tests, experiments and evaluation

| Experiment | Baseline vs KubeAgent | Metrics |
|---|---|---|
| Resource efficiency | 3/5 actors always-on vs dynamic 2/3 slots；相同 image/runtime/limits/trace | Pod count、pod-seconds、CPU/RAM（若可用）、wait time、throughput |
| Suspend/resume | already warm actor vs suspended actor；60s；workspace 1/10/50MiB | checkpoint/upload/restore/resume duration；hash、conversation、test parity |
| Fault recovery | restart whole task vs committed-point recovery；Pod delete、container crash、controlled node pause | detection、recovery、repeated tools、lost progress、total completion |
| Sandbox security | normal vs denied/isolated tests | actual results、exit code、canary hashes、runtime evidence |
| Sandbox overhead | runc vs gVisor；相同配置/trace | Pod startup、tool execution time、CPU/RAM（若可取得一致指標） |

使用固定 workload/trace、相同版本與條件。MVP 先量測 3 actors/2 slots、至少一個 workspace size、Pod failure、實際 security tests 與 runc/gVisor startup/tool latency；先保存每項至少一筆真實可重現結果，時間足夠再完成 5/3、全部尺寸及 Node recovery 等矩陣、每組建議至少 3 次獨立重複並記錄次數、原始結果、計算方式、異常；樣本少時不要誇大 p95。Kubernetes API events / monotonic `perf_counter`（跨程序以 UTC timestamps 關聯，不混用 monotonic origins）、PostgreSQL durable event log 與可信驗證腳本。無 Metrics Server 或不能取得可信 per-pod 指標時，明確標為不可用，不以 host Docker node stats 冒充 Pod usage。Prometheus/Grafana 非必要。Demo 使用真實 LLM + 簡易 Python 修復，效能測試不依賴 LLM API。

五個最低 demo：coding bugfix、3 actors/2 slots、60 秒 suspend/resume、policy vs isolation 測試、Pod fault recovery；再優先補 5/3 與 Node fault recovery；Web UI 與 kubectl terminal 同時展示。

## 12. Proposed repository layout

```text
KubeAgent/
├── AGENTS.md / CLAUDE.md / README.md
├── docs/design/ (PROJECT_SPEC, IMPLEMENTATION_PLAN) / docs/project/PROGRESS.md / docs/guide/
├── src/kubeagent/
│   ├── api/ ui/ agent/ actor/ runtime/
│   ├── sandbox/ checkpoint/ recovery/ storage/
│   └── config.py
├── docker/app.Dockerfile / sandbox.Dockerfile
├── deploy/kind/cluster.yaml
├── deploy/kubernetes/ (namespaces, app, postgres, rustfs, runtimeclass, networkpolicy, rbac, sandbox template)
├── scripts/ (preflight, setup, install_gvisor, deploy, cleanup)
├── tests/ (unit, integration, recovery, security)
├── experiments/ (resource_efficiency, suspend_resume, fault_recovery, sandbox)
├── examples/demo-python-project/
├── pyproject.toml / uv.lock / Makefile / .gitignore
└── .env.example (placeholder keys only)
```

以上是規劃時的提案；實際目錄見 [README](../../README.md#目錄)。

第一版兩個自行建置 image（app、sandbox）；PG/RustFS 使用固定既有 images。以實際模組需要逐步建立檔案，避免先產生大量空目錄。開發用 `docker build` → `kind load docker-image` → `kubectl apply/set image`，使用唯一版本 tag；最後有時間才建 GitOps pipeline。

## 13. Open issues and handoff refinements

已確定的核心決策維持 v2.0；以下為本交接文件補充的保守實作預設，不是使用者已逐項指定或驗證的成果：single trusted application replica/process、busy API 409、demo auth/session、archive member count 2000、quarantined slot fail closed、node pause demo 預留一 slot、實驗每組建議三次、初始版本化 schema 及 durable event cursor。可在不違反核心要求的前提下調整並記錄理由。

PoC gates：remote Docker/kind permissions；node image/containerd/runsc 相容；kindnet policy enforcement；binary exec tar 傳輸與安全還原；LangGraph explicit checkpoint ID restore 或 §8.4 核准 JSONB recovery；health probe latency/false positive；storage persistence across sandbox node failure。（原始提案時的待驗證項目，皆已於 P0–P6 驗證，結果見 PROGRESS。）無法滿足時先回報，不偷偷替換安全或容錯目標。P0 記錄實際開發機器及 Docker 權限。

## 14. References (from proposal)

- kind: https://kind.sigs.k8s.io/ ; v0.24.0 release: https://github.com/kubernetes-sigs/kind/releases/tag/v0.24.0
- Kubernetes docs / leases / network policy: https://kubernetes.io/docs/ ; https://kubernetes.io/docs/concepts/architecture/leases/ ; https://kubernetes.io/docs/concepts/services-networking/network-policies/
- gVisor: https://gvisor.dev/docs/ ; Agent Sandbox setup reference: https://github.com/kubernetes-sigs/agent-sandbox
- Kubernetes Python client: https://github.com/kubernetes-client/python
- kubectl cp reference: https://kubernetes.io/docs/reference/kubectl/generated/kubectl_cp/
- Python tarfile: https://docs.python.org/3.12/library/tarfile.html
- LangChain / LangGraph: https://docs.langchain.com/oss/python/langchain/overview ; https://docs.langchain.com/oss/python/langgraph/overview
- PostgreSQL: https://www.postgresql.org/docs/ ; RustFS: https://github.com/rustfs/rustfs
- FastAPI / Gradio: https://fastapi.tiangolo.com/ ; https://www.gradio.app/

### v2.1 Technical references

- gVisor bundle installation (including newer helper layout): https://gvisor.dev/docs/user_guide/install/
- containerd CRI configuration schemas: https://github.com/containerd/containerd/blob/main/docs/cri/config.md
- kind gVisor configuration reference: https://github.com/kubernetes-sigs/agent-sandbox/blob/main/examples/quickstart/gvisor.md
- Docker pause/unpause: https://docs.docker.com/reference/cli/docker/container/pause/ ; https://docs.docker.com/reference/cli/docker/container/unpause/
- Docker permissions: https://docs.docker.com/engine/install/linux-postinstall/
- Kubernetes Node Status: https://kubernetes.io/docs/reference/node/node-status/
- LangGraph persistence and replay: https://docs.langchain.com/oss/python/langgraph/persistence

## 15. Target architecture v3

2026-12-09 使用者決定：以「共用大腦＋每個 session 一個 Sandbox Pod＋warm pool」為目標架構，先在 branch `feat/target-architecture` 實作（IMPLEMENTATION_PLAN T1–T3），驗收後於 12/10 Demo 前併入 `main`，即目前的實作。Node 維持 1 control-plane＋2 worker。與前面章節衝突時以本節為準。名詞對照：Session＝Actor；Agent 大腦＝AgentRunner；控制（Coordinator）＝RuntimeController；Sandbox Pod＝slot 上的 Pod；租用＝Worker assignment（epoch）。程式識別字沿用 actor/slot，不為改名而改名。

### 15.1 角色與程序

| 角色 | 副本 | 職責 | 權限 |
|---|---|---|---|
| 前端／API | 1..N | FastAPI＋Gradio：登入、送任務、對話、檔案面板、事件 | 只有 PG；無 K8s 權限 |
| 控制 Coordinator | 1 | FIFO 分配、Sandbox Pool、idle 回收、Pod watch、Node Lease/probe、quarantine、啟動核對、處理大腦回報的 job 結果、大腦副本數 | sandbox namespace Pod 建刪查 watch patch、Node/Lease 唯讀、大腦 Deployment scale；有 PG，沒有 S3 與 LLM 憑證 |
| Agent 大腦 Brain | 1..2 | 從 PG 認領 job（restore／run_task／checkpoint），還原 workspace、驅動 LangGraph、派送工具、提交 recovery point | PG、S3、LLM；sandbox namespace 的 `pods get`＋`pods/exec`（工具通道，見 15.4） |
| Sandbox Pod | 0..上限 | 不可信 Python 工作區，一個 Pod 只有一個 gVisor sandbox、一次只租給一個 session | 無 SA token、無憑證、PSS restricted |

同一個 image 提供 `python -m kubeagent.app {api,coordinator,brain,serve}`。`serve` 在單一程序內同時跑三個角色（開發與 host 模式），但仍經 PG job 表交接，與分開部署走同一條程式路徑。所有 Actor／slot 狀態轉換只由 Coordinator 執行；大腦只執行 job 並回報結果。

### 15.2 Sandbox Pool（warm pool）

- `sandbox_slots` 是總上限（≤3）；slot state 新增 `WARMING`（備用 Pod 建立中）、`STANDBY`（備用 Pod Ready、從未租用）。FREE 以外的所有狀態都計入上限，同一個 Pod 只計一次。
- `standby_min`（預設 1，可設 0 讓 Pod 數歸零）：沒有 WAITING 的 allocation 且有 FREE slot 時，補建備用直到達到下限。佇列優先於補建。
- 分配時優先取 `STANDBY`：在同一個 DB transaction 內把 slot 轉成 RESERVED 並寫入 actor、epoch、assignment；再以 K8s 讀回核對 Pod UID、Ready 與未在刪除中，通過後 patch actor/epoch/assignment labels（僅供觀察；DB 是唯一可信來源），接著照常還原 workspace。核對失敗則刪除該 Pod、走既有 allocation failed／retry。沒有 STANDBY 時沿用按需建立。
- 備用 Pod 名稱 `ka-standby-s<slot>-<8 hex>`，不帶 session 身分；`/workspace` 必須為空（還原前既有的 EMPTY_CHECK 仍要通過）。Pod 只用一次：租用結束後刪除，不回到備用。
- 備用 Pod 遺失或 Node 被排除：確認刪除後釋放 slot，無法確認則 quarantine。啟動核對時刪除所有備用 Pod 再依下限重建（fail closed）。
- 提早回收：有 WAITING allocation 且沒有 FREE／STANDBY slot 時，idle monitor 立即 suspend 閒置最久的 IDLE session（事件 `IDLE_RECLAIM_EARLY`），不等 60 秒。
- 擺放：沿用 preferred podAntiAffinity 分散與 `excluded_nodes`。兩台 worker 時備用只能和某個租用 Pod 同一台；Demo pause 沒有備用的那台。

### 15.3 Job 表與大腦

- 新表 `brain_jobs`：`job_id` bigserial、`actor_id`、`task_id`、`epoch`、`kind`（restore｜run_task｜checkpoint）、`status`（READY｜CLAIMED｜DONE）、`outcome`（ok｜failed｜sandbox_lost｜stale｜error）、`result` jsonb、`error`、`claimed_by`、`lease_expires_at`、`processed_at`、時間戳。同一 actor＋epoch 同時至多一個未完成 job。
- 大腦以 `FOR UPDATE SKIP LOCKED` 依 job_id 認領 READY job，設定 `lease_expires_at = now() + job_lease_seconds`（預設 30），每 `job_heartbeat_seconds`（預設 10）續約；`LISTEN kubeagent_jobs` 喚醒，另以 1 秒輪詢備援。
- 大腦執行前後都做 epoch 檢查（既有 `ctx.is_current`）；結果寫回同一列（status DONE＋outcome），由 Coordinator 消化後設 `processed_at`，再做對應狀態轉換：restore→ASSIGNED 並開始 pending task；run_task→完成任務；checkpoint→刪 Pod 完成 suspend；sandbox_lost→`on_sandbox_lost`；stale→忽略。
- 大腦失聯：CLAIMED job 的租約到期時，Coordinator 不在同一個 Pod 上重跑（Pod 內可能有未提交的變更或仍在跑的程序），而是當成 sandbox 不可信：`on_sandbox_lost(reason="brain lease expired")` → fence（epoch＋1）→ 新 Pod → 從 recovery point 接續。舊大腦晚到的寫入一律被 epoch 拒絕。
- Job 粒度是「一個任務」，恢復粒度仍是「一個工具步驟」（每步提交 recovery point），多個大腦副本以任務為單位分攤。
- 大腦副本數（只在叢集模式）：Coordinator 依未完成 job 數算出 `clamp(ceil(active/brain_jobs_per_replica), brain_min, brain_max)`（預設 1..2），patch 大腦 Deployment 的 scale；縮減時大腦收到 SIGTERM 停止認領、在 grace period 內跑完手上的 job，否則由租約到期接手。

### 15.4 工具通道

- 大腦以可信 `kubectl exec`（固定 argv、binary stdin/stdout、無 TTY）操作 sandbox，host 模式與叢集模式相同。叢集模式下大腦只有 sandbox namespace 的 `pods get`＋`pods/exec`，不能建立、刪除 Pod，也不能讀 Secret。每個工具步驟前後都做 epoch fencing；Pod UID 在建立、租用與刪除時核對，exec 本身以 Pod 名稱定位（名稱含 epoch 或隨機字尾，controller 不重用名稱）。
- 2026-12-09 使用者決定不另做 sandbox 內的 HTTP 執行通道：目前規模（≤5 Actor、≤3 sandbox）下 apiserver 不是瓶頸，大腦本來就持有 PG／S3 憑證，移除 `pods/exec` 的增益有限，且 host 模式無法直連 Pod IP。

### 15.5 部署（T3）

- namespace `kubeagent-system`：三個 Deployment（api、coordinator、brain），各自 ServiceAccount 與最小 RBAC；設定與憑證由腳本從 `.env` 建立 Secret（不進 Git）；PG／RustFS 改用叢集內 Service DNS。UI 以 `kubectl port-forward` 存取。
- 對外公開（12/10 使用者要求，延伸項目）：叢集內的 cloudflared（2 副本）以 Cloudflare Tunnel 轉發到 api Service；NetworkPolicy 讓 api 只接受 cloudflared 與 kubelet probe，cloudflared 只能連 DNS、api 與 Cloudflare 公開 IP。
- 主機上的 `make serve`（單一程序三角色）保留為開發模式。
