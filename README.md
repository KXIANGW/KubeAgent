# KubeAgent

在 Kubernetes 上執行 Coding Agent 的平台，提供 sandbox 隔離與故障恢復。這是虛擬化課程的專題，已於 2026-12-10 完成 Demo。

每位使用者對應一個長期存在的 Actor，Agent 的工具在短期的 gVisor sandbox Pod 中執行。平台負責分配與回收 Pod、在閒置時保存狀態，並在 Pod、節點或 Agent 程序故障後從最後提交的步驟繼續執行。

## 架構

可信的應用分成三個角色，透過 PostgreSQL 交接：**api**（UI 與 REST）、**coordinator**（排程、Pod 生命週期、故障偵測）、**brain**（執行 Agent 與工具、提交 recovery point）。三個角色可以在主機上以單一程序執行（`make serve`），也可以部署成叢集內的三個 Deployment。

```mermaid
flowchart LR
    B[瀏覽器 /ui] -->|"主機模式：127.0.0.1:8000<br/>叢集模式：Cloudflare Tunnel"| API
    subgraph Trusted[可信角色：主機上的 make serve，或 kubeagent-system 中的 Deployment]
        API[api<br/>FastAPI + Gradio]
        CO[coordinator<br/>FIFO 分配、Sandbox Pool<br/>閒置回收、故障偵測]
        BR[brain x1..2<br/>LangGraph Agent<br/>工具、recovery point]
    end
    BR --> LLM[LLM API<br/>Gemini / Claude]
    subgraph Kind[kind cluster: kubeagent]
        subgraph CP[control-plane]
            PG[(PostgreSQL<br/>Actor、佇列、job、checkpoint、事件)]
            S3[(RustFS<br/>workspace 封存檔)]
        end
        subgraph W[worker x2]
            SB[sandbox Pod<br/>gVisor，每次租用一個<br/>含預建的 standby Pod]
        end
    end
    API --> PG
    CO --> PG
    BR --> PG
    API -- 讀取已提交的 workspace --> S3
    BR --> S3
    CO -- 建立、刪除、watch、probe --> SB
    BR -- kubectl exec（固定 argv） --> SB
```

| 機制 | 做法 |
|---|---|
| Actor / Worker 分離 | Actor 狀態存在 PostgreSQL；sandbox Pod 從 FIFO 佇列分配到有限的 slot（預設 2，最多 3） |
| Sandbox Pool | 佇列無人等待時，用空的 slot 預建一次性 standby Pod，租用時省去建立 Pod 的等待；可選擇在有人排隊且沒有空位時提早回收閒置最久的 Actor（`idle_reclaim_when_queued`，目前的 Demo 設定為關閉） |
| 角色拆分 | coordinator 把 restore、run_task、checkpoint 寫成 PostgreSQL job，brain 以 `SKIP LOCKED` 認領並續約；brain 失聯時租約到期，由 coordinator fence 並在新 Pod 接續 |
| Suspend / Resume | 任務結束後閒置逾時（程式預設 60 秒，專案設定目前為 30 秒）即刪除 Pod、釋放 slot；下次請求在新的 Pod 中還原 workspace 與對話 |
| 運算多工 | 3 個 Actor（最多 5）共用 2 個 slot（最多 3） |
| Recovery point | 每個工具步驟完成後，把 LangGraph checkpoint ID 與 workspace 封存檔放在同一個 transaction 中提交 |
| 故障恢復 | 以 Pod watch 偵測 Pod 消失，以 exec probe 加上 Node Lease 偵測節點停止回應，以 job 租約偵測 brain 停止；用 epoch fencing 拒絕舊 Pod 或舊 brain 的結果，並在新 Pod 從最後提交的步驟繼續 |
| 隔離 | gVisor、non-root、唯讀 rootfs、drop ALL capabilities、不掛 SA token、預設拒絕所有網路，並以 allowlist 檢查指令 |
| UI | 對話式回覆（工具步驟可展開）、Tool Call Log、安全事件、Actor 狀態；檔案面板可開啟、編輯、上傳、下載自己 workspace 的檔案，寫入同樣由 Actor 執行並提交 recovery point |

技術：Python 3.12、LangChain/LangGraph、FastAPI、Gradio、PostgreSQL、RustFS、kind、gVisor；部署與對外：Cloudflare Tunnel、GitHub Actions＋GHCR。

## 目錄

所有角色在同一個 Python 套件、同一個 image 中，以子目錄區分，以子命令選擇角色：

| 角色 | 位置 | 內容 |
|---|---|---|
| 前端 | `src/kubeagent/ui/` | Gradio 單頁介面，直接呼叫 `api/service.py` |
| 後端 API | `src/kubeagent/api/` | FastAPI 路由、登入、service 層（UI 與 REST 共用） |
| Agent | `src/kubeagent/agent/` | LangGraph 流程、模型、sandbox 工具、指令政策 |
| Agent prompt | `config/prompts/` | system prompt 與每個任務的紀錄範本，不在程式中 |
| 控制層 | `src/kubeagent/runtime/` | coordinator：排程、Sandbox Pool、Pod 生命週期、故障偵測、brain 副本數 |
| Brain | `src/kubeagent/brain/` | 認領並執行 job（還原 workspace、執行任務、suspend 前的 checkpoint） |
| 狀態 | `src/kubeagent/checkpoint/`、`db/` | recovery point（PostgresSaver + RustFS）、schema |
| 進入點 | `src/kubeagent/app.py` | `serve`（三個角色同一程序）、`api`、`coordinator`、`brain`、`init-users`、`reset-demo` |
| 映像與部署 | `docker/`、`deploy/kubernetes/` | sandbox 與 app image、Pod 範本、NetworkPolicy、三個角色的 Deployment 與 RBAC |

```text
src/kubeagent/  ui/ api/ agent/ brain/ runtime/ checkpoint/ db/ actor/、app.py、config.py
config/         共用設定 kubeagent.yaml、prompts/
scripts/        叢集建置、storage、網路政策、app image 與部署、清理
deploy/         kind 與 Kubernetes manifests
docker/         sandbox image、app image
examples/       每個 Actor 的初始 workspace（含一個刻意的 bug）
experiments/    實驗腳本與結果
tests/          unit / runtime / api / integration
docs/           設計、操作指南、進度
```

## 快速開始

需要 Linux、Docker（目前使用者可存取 daemon）、kind、kubectl、Python 3.12。完整步驟見 [docs/guide/setup.md](docs/guide/setup.md)。

```bash
make preflight                          # 檢查環境（不會修改任何東西）
# 安裝 Python 依賴：uv、venv、conda 擇一，見 setup.md
cp .env.example .env && chmod 600 .env  # 填入 KUBEAGENT_GOOGLE_API_KEY
make cluster                            # cluster、sandbox image、storage、NetworkPolicy、demo 帳號
cat .local/secrets/demo-users.txt       # demo 帳號密碼
make serve                              # http://127.0.0.1:8000/ui
```

## 常用指令

| 指令 | 用途 |
|---|---|
| `make preflight` | 檢查工具、Docker 權限、資源、叢集是否存在 |
| `make cluster` | 依序執行 `cluster-up`、`sandbox-image`、`storage`、`netpol`、`init-users`；已存在的部分會跳過，也用來重建 |
| `make serve` | 在主機上以單一程序啟動三個角色（API 與 UI 在 port 8000）；Ctrl+C 立即結束 |
| `make coordinator`／`make brain`／`make api` | 在主機上分開執行三個角色 |
| `scripts/build_app_image.sh`、`scripts/deploy_app.sh` | 建立 app image，部署三個角色到 `kubeagent-system`（見 setup.md） |
| `make pods` | 每秒更新 sandbox Pod 與其 Actor、epoch |
| `make test` | unit、runtime、API 測試（runtime 與 API 需要 PostgreSQL） |
| `make test-integration` | 對 kind cluster 的整合測試 |
| `make lint` | ruff |

GitHub Actions 在程式、設定、測試或 image 相關檔案變更時，跑 lint 與 unit／runtime／API 測試；通過後只建置內容有變更的 image，push 到 `main` 或 `v*` tag 時推到 GHCR，見 [testing.md](docs/guide/testing.md#github-actionsci-與-ghcr)。

清理（由小到大，都要先停止 `make serve`）：

| 指令 | 清掉 | 保留 |
|---|---|---|
| `make demo-reset` | 任務、對話、workspace、sandbox Pod；重新產生 demo 密碼 | cluster、storage |
| `make cluster-down` | kind cluster | `.local/storage` 中的資料庫與 S3 資料 |
| `make clean-all` | kind cluster、`.local/storage`、demo 密碼檔 | `.env`、`.local/gvisor` |

Python 指令都透過 `scripts/py` 執行：依序使用 `$PYTHON`、已啟用且匯入本 checkout 之 kubeagent 的 venv/conda、`uv run`，最後才是 `python3`。

## 設定

| 檔案 | 是否提交 | 內容 |
|---|---|---|
| `config/kubeagent.yaml` | 是 | 模型選擇、步數與請求頻率上限、容量、timeout、storage port |
| `config/prompts/` | 是 | Agent 的 system prompt 與任務紀錄範本，每個任務開始時重新讀取 |
| `.env`（由 `.env.example` 複製） | 否 | API key、PostgreSQL 與 RustFS 密碼 |

優先順序：環境變數 `KUBEAGENT_*` > `.env` > YAML > 程式預設值。切換模型時修改 `llm.use`：

```yaml
llm:
  use: gemini-flash-lite   # gemini-3.1-flash-lite | gemini-flash | claude-opus | scripted
```

查看目前生效的設定：`scripts/py -m kubeagent.config show`。所有欄位說明見 [docs/guide/configuration.md](docs/guide/configuration.md)。

## 文件

| 文件 | 內容 |
|---|---|
| [docs/guide/setup.md](docs/guide/setup.md) | 環境需求、Python 環境、建立叢集、疑難排解 |
| [docs/guide/configuration.md](docs/guide/configuration.md) | YAML 與 `.env` 欄位 |
| [docs/guide/demo.md](docs/guide/demo.md) | Demo 流程（主機模式，含 node pause） |
| [docs/guide/demo-recording.md](docs/guide/demo-recording.md) | Demo 錄影腳本（叢集模式、公開網址） |
| [docs/guide/api.md](docs/guide/api.md) | REST API |
| [docs/guide/testing.md](docs/guide/testing.md) | 測試與實驗 |
| [docs/guide/security.md](docs/guide/security.md) | 防護範圍與已知限制 |
| [docs/design/PROJECT_SPEC.md](docs/design/PROJECT_SPEC.md) | 系統規格 |
| [docs/design/IMPLEMENTATION_PLAN.md](docs/design/IMPLEMENTATION_PLAN.md) | 階段計畫與驗收條件 |
| [docs/design/WORKER_OPTIMIZATION.md](docs/design/WORKER_OPTIMIZATION.md) | Warm Pool 與常駐 Worker 的評估 |
| [docs/project/PROGRESS.md](docs/project/PROGRESS.md) | 進度與測試紀錄 |
| [AGENTS.md](AGENTS.md)、[docs/project/agent-handoff.md](docs/project/agent-handoff.md) | Coding agent（Codex / Claude Code）的開發規則與交接 |

## 狀態

- 2026-12-06：P0–P7 核心功能與 P5b（worker node pause 恢復）已在 kind + gVisor 上驗證；以 `gemini-3.5-flash-lite` 實際完成修 bug 任務。
- 2026-12-09：Sandbox Pool、coordinator／brain 拆分、三個角色部署進叢集，已在主機模式與叢集內跑過 Demo 1–5、brain 故障、node pause 與 live LLM。
- 2026-12-10：GitHub Actions＋GHCR、Cloudflare Tunnel 對外公開；完成 Demo。
- 未完成：50 MiB workspace 與重複實驗矩陣、OOM 測試、coordinator 重啟後的完整 reconcile 與多副本、kind 整合測試上 CI。已知限制見 [security.md](docs/guide/security.md#已知限制)。

## 實驗結果

固定腳本的 agent，在真實 kind＋gVisor＋PostgreSQL＋RustFS 上量測。詳細數據與圖表見 [experiments/results/SUMMARY.md](experiments/results/SUMMARY.md)，故障恢復時間見 [PROGRESS.md](docs/project/PROGRESS.md)。

| 項目 | 結果 |
|---|---|
| 資源效率（3 Actor、同一 workload） | 常駐 3 slot 591 pod-seconds；動態 2 slot、閒置 60 秒回收 268 pod-seconds（−55%）；代價是第三位最長排隊 64 秒 |
| Suspend／Resume（3 次中位數） | 從 suspended 開始任務：1 MiB workspace 1.13 秒、10 MiB 1.91 秒；Actor 仍持有 Pod 時 0.008 秒 |
| Pod 故障（3 次中位數） | 故障前已提交耗時步驟：從頭重跑 53.8 秒，從 recovery point 恢復 40.9 秒，重複執行的工具 5 → 0；Pod watch 在 0.1 秒內偵測 |
| Worker node pause | probe 約 20 秒懷疑、Node Lease 約 27 秒確認，約 47–54 秒在另一個 node 完成任務 |
| brain 故障 | 程序被終止後約 28–29 秒由 job 租約到期偵測，fence 後在新 Pod 由另一個 brain 完成 |
| runc vs gVisor（3 Pod 中位數） | Pod ready 0.66 vs 0.77 秒；exec、CPU、檔案 I/O 相差 0.02 秒以內；pytest 0.28 vs 0.35 秒 |
| 安全 | 政策拒絕（未執行）與實際執行後被 gVisor／唯讀 rootfs／NetworkPolicy 擋下分開驗證，見 [security.md](docs/guide/security.md) |
