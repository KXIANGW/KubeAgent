# KubeAgent

在 Kubernetes 上執行 Coding Agent 的平台，提供 sandbox 隔離與故障恢復。這是虛擬化課程的專題。

每位使用者對應一個長期存在的 Actor，Agent 的工具在短期的 gVisor sandbox Pod 中執行。平台負責分配與回收 Pod、在閒置時保存狀態，並在 Pod 或節點故障後從最後提交的步驟繼續執行。

## 架構

```mermaid
flowchart LR
    B[瀏覽器 /ui] --> APP
    subgraph Host[主機（可信）]
        APP[Trusted App<br/>FastAPI + Gradio<br/>Runtime Controller<br/>LangGraph Agent]
    end
    APP --> LLM[LLM API<br/>Gemini / Claude]
    subgraph Kind[kind cluster: kubeagent]
        subgraph CP[control-plane]
            PG[(PostgreSQL<br/>Actor、佇列、checkpoint、事件)]
            S3[(RustFS<br/>workspace 封存檔)]
        end
        subgraph W[worker x2]
            SB[sandbox Pod<br/>gVisor，每個 Actor 一個]
        end
    end
    APP -- 127.0.0.1:15432 --> PG
    APP -- 127.0.0.1:19000 --> S3
    APP -- Kubernetes API / kubectl exec --> SB
```

| 機制 | 做法 |
|---|---|
| Actor / Worker 分離 | Actor 狀態存在 PostgreSQL；sandbox Pod 從 FIFO 佇列分配到有限的 slot（預設 2，最多 3） |
| Suspend / Resume | 任務結束後閒置 60 秒即刪除 Pod、釋放 slot；下次請求在新的 Pod 中還原 workspace 與對話 |
| 運算多工 | 3 個 Actor（最多 5）共用 2 個 slot（最多 3） |
| Recovery point | 每個工具步驟完成後，把 LangGraph checkpoint ID 與 workspace 封存檔放在同一個 transaction 中提交 |
| 故障恢復 | 以 Pod watch 偵測 Pod 消失，以 exec probe 加上 Node Lease 偵測節點停止回應；用 epoch fencing 拒絕舊 Pod 的結果，並在新 Pod 從最後提交的步驟繼續 |
| 隔離 | gVisor、non-root、唯讀 rootfs、drop ALL capabilities、不掛 SA token、預設拒絕所有網路，並以 allowlist 檢查指令 |
| UI | 對話式回覆（工具步驟可展開）、Tool Call Log、安全事件、Actor 狀態；檔案面板可開啟、編輯、上傳、下載自己 workspace 的檔案，寫入同樣由 Actor 執行並提交 recovery point |

技術：Python 3.12、LangChain/LangGraph、FastAPI、Gradio、PostgreSQL、RustFS、kind、gVisor。

## 目錄

前端、後端與 agent 在同一個 Python 套件、同一個 process 中，以子目錄區分：

| 角色 | 位置 | 內容 |
|---|---|---|
| 前端 | `src/kubeagent/ui/` | Gradio 單頁介面，直接呼叫 `api/service.py` |
| 後端 API | `src/kubeagent/api/` | FastAPI 路由、登入、service 層（UI 與 REST 共用） |
| Agent | `src/kubeagent/agent/` | LangGraph 流程、模型、sandbox 工具、指令政策 |
| Agent prompt | `config/prompts/` | system prompt 與每個任務的紀錄範本，不在程式中 |
| 控制層 | `src/kubeagent/runtime/` | Runtime Controller：排程、Pod 生命週期、故障偵測 |
| 狀態 | `src/kubeagent/checkpoint/`、`db/` | recovery point（PostgresSaver + RustFS）、schema |
| 進入點 | `src/kubeagent/app.py` | `serve`、`init-users`、`reset-demo`，把以上各部分組起來 |
| Sandbox | `docker/`、`deploy/kubernetes/` | sandbox image、Pod 範本、NetworkPolicy |

```text
src/kubeagent/  ui/ api/ agent/ runtime/ checkpoint/ db/ actor/、app.py、config.py
config/         共用設定 kubeagent.yaml、prompts/
scripts/        叢集建置、storage、網路政策、清理
deploy/         kind 與 Kubernetes manifests
docker/         sandbox image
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
| `make serve` | 啟動 API 與 UI；Ctrl+C 立即結束 |
| `make pods` | 每秒更新 sandbox Pod 與其 Actor、epoch |
| `make test` | unit、runtime、API 測試（runtime 與 API 需要 PostgreSQL） |
| `make test-integration` | 對 kind cluster 的整合測試 |
| `make lint` | ruff |

清理（由小到大，都要先停止 `make serve`）：

| 指令 | 清掉 | 保留 |
|---|---|---|
| `make demo-reset` | 任務、對話、workspace、sandbox Pod；重新產生 demo 密碼 | cluster、storage |
| `make cluster-down` | kind cluster | `.local/storage` 中的資料庫與 S3 資料 |
| `make clean-all` | kind cluster、`.local/storage`、demo 密碼檔 | `.env`、`.local/gvisor` |

Python 指令都透過 `scripts/py` 執行：依序使用 `$PYTHON`、已啟用且裝了 kubeagent 的 venv/conda、`uv run`，最後才是 `python3`。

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
| [docs/guide/demo.md](docs/guide/demo.md) | Demo 流程 |
| [docs/guide/api.md](docs/guide/api.md) | REST API |
| [docs/guide/testing.md](docs/guide/testing.md) | 測試與實驗 |
| [docs/guide/security.md](docs/guide/security.md) | 防護範圍與已知限制 |
| [docs/design/PROJECT_SPEC.md](docs/design/PROJECT_SPEC.md) | 系統規格 |
| [docs/design/IMPLEMENTATION_PLAN.md](docs/design/IMPLEMENTATION_PLAN.md) | 階段計畫與驗收條件 |
| [docs/project/PROGRESS.md](docs/project/PROGRESS.md) | 進度與測試紀錄 |
| [AGENTS.md](AGENTS.md)、[docs/project/agent-handoff.md](docs/project/agent-handoff.md) | Coding agent（Codex / Claude Code）的開發規則與交接 |

## 狀態

- 2026-12-06：P0–P7 核心功能與 P5b（worker node pause 恢復）已在 kind + gVisor 上驗證；以 `gemini-3.5-flash-lite` 實際完成過一次修 bug 任務。
- 未完成：50 MiB workspace 與重複實驗、OOM 測試、controller 重啟後的完整 reconcile、app 部署進 cluster。

實驗結果：[experiments/results/SUMMARY.md](experiments/results/SUMMARY.md)。
