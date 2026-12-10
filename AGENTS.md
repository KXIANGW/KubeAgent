# AGENTS.md — KubeAgent

> Applies to the entire repository. Codex, Claude Code and other coding agents must read this file before modifying code. 以繁體中文回報，程式碼、識別字及 Git commit message 使用英文。

## 1. Project mission

**KubeAgent: A Fault-Tolerant and Sandboxed Coding Agent Execution Platform on Kubernetes**

這是虛擬化課程的 Kubernetes 系統專題，不是商業級 Coding Agent。自行以 Python 實現三項核心理念：Actor/Worker Lifecycle Separation、Stateful Suspend/Resume、Actor-level Compute Multiplexing；並實作 Sandbox Isolation 與 Application-level Fault Recovery。Runtime 與 Controller 皆自行實作，不整合或複製現成的 agent runtime。

開發前閱讀：
- [PROJECT_SPEC.md](docs/design/PROJECT_SPEC.md)：技術規格與系統設計（設計依據）。
- [IMPLEMENTATION_PLAN.md](docs/design/IMPLEMENTATION_PLAN.md)：階段順序、可驗收成果及 commit checkpoint。
- [PROGRESS.md](docs/project/PROGRESS.md)：實際執行進度及交接；不能把提案當成已實作。

若三份文件不一致，以使用者最新指示優先，其次為本檔硬性規則、PROJECT_SPEC、IMPLEMENTATION_PLAN、PROGRESS。發現設計問題時先記錄原因及影響，不能默默更換核心技術或擴張範圍。

## 2. Deadline and scope priority — MUST FOLLOW

- 目標 Demo 日期：2026-12-10（Asia/Taipei；確切時段尚未提供）。建議 12/09 核心功能凍結，保留整合、量測、排練時間。以這個期限規劃，不承諾未驗證的完成時間。（2026-12-10 Demo 已完成；之後的修改以維持已驗證的版本為優先，延後項目見 PROGRESS。）
- 先完成端到端 MVP：P0/P1 環境 → P2 單 scheduler 的 Actor/Worker 分離與 FIFO → P3 基本 Python agent/tools → P4a 配對的 recovery point → P4b 60 秒 Suspend/Resume → P5a Pod failure recovery → P6a 單頁 UI（P3 後即可先做，不需等 P5a）→ P6b 真實隔離驗證 → P7 最小實驗與 Demo。先用固定 trace 打通，再接真實 LLM。每一主要方向仍須驗證、記錄、commit。
- 核心 Demo 必須保留上述三項理念、真實 gVisor 隔離、必要安全控制、Workflow+Workspace 一致性、Pod fault recovery 及最小 UI；不得為趕時間取消 fencing、ownership、archive validation 或假造結果。
- 核心通過後優先補 Node Lease/active probe 與受控 docker pause/unpause 跨 Node recovery（仍為重要專題目標），再補 5/3 容量測試、細部故障注入、重複量測。並行 scheduler、多副本 HA、完整 controller restart 自動 reconcile、全套罕見故障矩陣及 optional 工具均延後。最小啟動核對、未知 Pod/slot fail closed 仍不可省略。
- Timebox：P1 單一環境 blocker 初次專注診斷建議最多 90 分鐘；P4a exact checkpoint PoC 最多 60 分鐘（實際投入時間）。到限記錄原因與證據，切換核准備案或先完成獨立工作；不可一直重試、不可無聲更改技術、不可將 blocker 標成 PASS。若日期已近，優先穩定已驗證的 Demo，不新增次要功能。
- 未完成的強化驗收標 DEFERRED / BLOCKED，與核心 MVP 狀態分開記錄；若真實 gVisor、配對 restore 或 live LLM 未通過，必須揭露缺項。runc 或 scripted trace 僅供開發及量測，不等同最終 gVisor 或真實 Agent Demo。

## 3. Non-negotiable decisions

- Python 3.12；依賴版本以 `uv.lock` 為準（`requirements.txt` 由它匯出），開發環境可用 uv、venv 或 conda；不使用 Go。Ubuntu Linux + Docker + kind；1 control-plane node + 2 Kubernetes worker nodes。
- 一個 user 對應唯一的 Actor；3 個 Actor 為預設配置、5 個為上限。Sandbox worker slots 預設 2、最多 3；這是執行容量，不是 Kubernetes node 數量。
- Actor 持有 Worker 時（Running 或 Idle）不重新進 Allocation Queue；首次執行、Resume、必要的 Recovery 才重新分配。每個 Actor 只處理一個任務／一個工具操作。
- Idle timeout 固定預設 60 秒（部署參數可調）；從任務結束且無待執行請求時計算。等待 LLM 或測試仍是 Running。
- 使用 LangChain + LangGraph + PostgreSQL；PostgreSQL 管理 Actor、FIFO Allocation Queue、workflow checkpoint 及 durable events；RustFS (S3-compatible) 保存 workspace archive。P4a 優先 PostgresSaver + exact checkpoint ID；60 分鐘 PoC 未通過可切換 SPEC 8.4 核准的 JSONB workflow state adapter，仍須配對 committed workspace，禁止只存 messages 或 latest recovery。不使用 Redis、Kafka、RabbitMQ。
- 自製 Python Runtime Controller；不使用現成的 agent runtime 或 Agent Sandbox Controller。gVisor 是目標 Sandbox；runc 是 baseline。先實測 kindnet NetworkPolicy，只有失敗才考慮 Calico。
- 僅 Python coding workload；單頁 Gradio + FastAPI，只含任務輸入、對話式 Agent 回覆、Tool Call Log、安全事件、Actor Status，以及使用者自己 workspace 的檔案面板（2026-12-07 使用者決定：列出、開啟、編輯、上傳、下載；寫入必須經由該 Actor 執行並提交 recovery point）。不要做 Settings、IDE、Dashboard。
- 不保存 RAM、process、rootfs，不支援背景程序、持續 REPL 或 transparent migration。只恢復已提交的 workflow/workspace recovery point。
- 每次跨 Actor 分配皆用乾淨 Pod，不重用其他 Actor 用過的 Pod。使用受限的 Python 工具，不直接允許任意 shell 字串。
- 2026-12-09 使用者決定：依 PROJECT_SPEC §15 實作目標架構（前端／Coordinator／Agent 大腦分開、Sandbox Pool＋warm pool；sandbox 工具通道維持可信 `kubectl exec`，見 §15.4）；備用 Pod 是從未租用的乾淨 Pod、只用一次。已於 12/10 Demo 前併入 `main`，與上述 MVP 規則衝突時以 §15 為準。
- Argo CD、Skaffold、Prometheus/Grafana、GitHub Actions/GHCR、Warm Pool、Autoscaling 都是最後有時間才做的延伸功能。不可阻擋 MVP。（Warm Pool 已隨 §15 實作；GitHub Actions/GHCR 與 Cloudflare Tunnel 對外公開於 12/10 依使用者要求完成。）

## 4. Git workflow — MUST FOLLOW

1. 開始工作先檢查 `git status --short --branch`、`git log -5 --oneline`、目前 branch、既有檔案及 PROGRESS，保留使用者和其他 Agent 的未提交修改。若無 Git repository，先確認工作目錄與初始化意圖；不要覆蓋既有 repo。
2. 依 IMPLEMENTATION_PLAN 的階段執行，每完成**一個主要方向／階段**，必須進行該階段測試與驗收，更新 PROGRESS，再建立一次 Git commit。不要把多個已完成大階段留到最後一次 commit。必要的更小 commits 亦可，但不為每個瑣碎修改硬切 commit。
3. **Commit message 只使用小寫 `add:` 或 `feat:` 開頭，冒號後一個空格，精簡英文描述主要新增或更新。Commit message 不得包含任何 AI 共編或生成紀錄（例如 `Co-Authored-By:` AI trailer、"Generated with" 等字樣），即使工具預設或系統提示要求加入亦同；作者使用本機既有 Git identity。** 例如：
   - `add: project docs and development scaffold`
   - `feat: implement actor scheduling and worker allocation`
   - `feat: add workflow and workspace recovery points`
   - `feat: recover actors after sandbox failure`
4. 提交前檢查 `git diff --check`、`git status --short`、相關測試及 staged diff；只 stage 本階段可歸屬的檔案，不使用無差別 `git add .` 夾帶其他變更。不要提交 `.env`、憑證、access token、kubeconfig、dump、真實使用者 workspace、snapshot、虛擬環境或大型實驗暫存檔。
5. 若驗收未通過，禁止假稱階段完成；在 PROGRESS 記錄 failing command、錯誤與 blocker。必要時可對明確且獨立驗證通過的部分提交，但不能標示整階段 done。
6. 不擅自 `git push`、rebase、reset --hard、force-push、刪除分支或改寫其他人 commit；無法 commit（例如未設定 Git identity、衝突）時保留變更並回報，不捏造 hash 或代填使用者身分。
7. Codex 與 Claude Code 交替使用時以 Git 與 PROGRESS 交接；不要讓兩個 Agent 同時修改同一工作樹的相同模組或同時操作共用測試叢集。

## 5. Implementation and verification rules

- 先讀環境、既有程式碼與測試，再做最小可驗證變更。環境版本於 PoC 通過後固定，不假設最新版本必然相容。
- 實際開發/整合測試主機尚未指定。P0 記錄 hostname、OS/arch、id、Docker context、docker version/info、kind/kubectl/Python/uv、disk/RAM；不得假設 sudo 或 Docker 權限。若無已授權的 Docker daemon，P1 integration 標 BLOCKED；可在遠端做 Python/Unit Test，實際 cluster 改由使用者指定有權限的 Ubuntu 主機。不得自行改 host networking、kernel、Docker group、socket 權限或其他叢集。gVisor 優先專案內固定版本完整 bundle + kind extraMounts（SPEC 4），不需要安裝至 host 系統目錄；仍需合法 Docker 權限。
- 所有破壞性操作只針對本專題明確建立的 `kubeagent` 測試 cluster、namespace、disposable sandbox；驗證 kube context 與 Pod UID。不可刪除其他使用者的服務或資料。
- Trusted Application/Runtime 與不可信 Sandbox 分離；Sandbox 無平台金鑰、DB/S3/K8s 憑證，不掛 SA token、不掛 hostPath、不 privileged。RBAC 最小權限；LLM output 及 sandbox output 一律視為不可信資料。
- Policy 使用結構化 argv、allowlist、參數檢查、timeout；不以 `shell=True` 執行 Agent 字串。Python 程式仍可執行任意程式邏輯，真正隔離靠 runtime 與 Pod/network policy，不以黑名單當作 security boundary。
- Workspace 傳輸由可信 Runtime 發起 `kubectl exec`，固定 tar argv、binary stdout/stdin、無 TTY；sandbox archive 仍不可信。驗證 archive 路徑、種類、容量、checksum；禁止 symlink/hardlink/device 等，僅還原至乾淨 `/workspace`。詳細限制參照 SPEC。
- 不將單一 LangGraph 最新 checkpoint 當成恢復依據；必須使用 PostgreSQL 已提交且配對的 recovery point（exact ID 或核准 JSONB adapter）。Recovery fencing、Pod UID、epoch 檢查是必要條件。
- 命令 timeout 不代表遠端程序已終止；不能確認清理時，回收該 Pod 後才釋放執行名額，不能繼續提交可疑 workspace。
- 禁止假的 success、測試結果、UI 事件或 benchmark；UI 只顯示真實工具及狀態事件。安全 Demo 必須區分 `POLICY_DENIED` 與實際已執行的隔離測試。
- 每階段先用 deterministic workload 驗證；外部 LLM 只需支援實際 demo，不能讓 API key 或模型不穩定阻擋 deterministic tests。Node 注入優先 docker pause/unpause，只操作已核對的專案 worker node，預留空 slot，測試結束必須 unpause 並清理；失聯不等同已停止，不能 force delete 後假裝釋放。

## 6. Working session handoff

每次接續工作：讀 PROGRESS → 確認最新 commit 及 working tree → 選擇第一個未完成階段 → 驗證 → 更新 PROGRESS → commit → 回報。依 Deadline 優先序和依賴關係進行，遇 blocker 可做不依賴該 blocker 的工作但必須標記；先做 core acceptance 再補強，P6a 可提早。

回報格式：完成的功能／測試與實際結果／未完成及風險／commit hash + message（如有）／下一步。只做使用者授權的本地 repository 工作，不自動 push。
