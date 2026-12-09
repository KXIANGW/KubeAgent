# 設定

## 來源與優先順序

由高到低：

1. 程式內明確傳入的 override（測試、實驗用）
2. 環境變數 `KUBEAGENT_<欄位名>`
3. `.env`（每位開發者各自一份，不提交，權限 600）
4. `config/kubeagent.yaml`（共用，提交進 repo）
5. 程式預設值（`src/kubeagent/config.py`）

想用個人設定又不改共用檔時，可以設定 `KUBEAGENT_CONFIG_FILE=/path/my.yaml`。

```bash
scripts/py -m kubeagent.config show             # 目前生效的值（密鑰顯示為 ***）
scripts/py -m kubeagent.config ensure-secrets   # 建立或補齊 .env 中的 storage 密碼
scripts/py -m kubeagent.config shell            # 給 scripts/ 用的 shell 變數
```

## config/kubeagent.yaml

YAML 中的 `group: {key: value}` 會對應到欄位 `group_key`，例如 `agent.max_steps` 對應 `agent_max_steps`；最上層的純量直接使用原名。

載入時會擋下兩類錯誤：
- 拼錯或不存在的 key。
- 密鑰（`*_api_key`、`*_password`、`*_secret_key`、`*_access_key`、`database_url`）出現在 YAML 中。

### 模型

```yaml
llm:
  use: gemini-flash-lite        # 選 models 底下的其中一個名稱
  models:
    gemini-flash-lite: {provider: google, model: gemini-3.5-flash-lite}
    ...
```

| `llm.use` | provider / model | 需要的 key |
|---|---|---|
| `gemini-flash-lite`（預設） | google / gemini-3.5-flash-lite | `KUBEAGENT_GOOGLE_API_KEY` |
| `gemini-3.1-flash-lite` | google / gemini-3.1-flash-lite | 同上 |
| `gemini-flash` | google / gemini-3.8-flash | 同上 |
| `claude-opus` | anthropic / claude-opus-5-5 | `KUBEAGENT_ANTHROPIC_API_KEY` |
| `scripted` | 固定腳本，不連網 | 不需要 |

`models` 底下的每一項可以覆寫同一組的其他欄位，例如 `claude-opus` 把 `max_tokens` 設成 16000。要新增模型，在 `models` 加一項即可；provider 目前只支援 `google`、`anthropic`、`scripted`。

### 主要欄位

| YAML | 預設 | 說明 |
|---|---|---|
| `llm.max_tokens` | 4096 | 每次 LLM 呼叫的輸出上限 |
| `llm.timeout_seconds` | 120 | 單次呼叫的 timeout |
| `llm.max_retries` | 5（程式預設 2） | 遇到 429 或 503 時的總嘗試次數，間隔指數增加 |
| `llm.requests_per_minute` | 10 | 每個 brain 程序的每分鐘請求上限（該程序內所有 Actor 合計），0 代表不限。叢集內 brain 擴到 2 個副本時，合計上限會變成兩倍 |
| `llm.scripted_traces` | true | 開頭為 `[trace:<name>]` 的 prompt 改用固定腳本 |
| `agent.max_steps` | 16 | 每個任務的 LLM 步數上限，不能小於最長的固定腳本（14 步） |
| `agent.system_prompt_file` | config/prompts/system.md | system prompt 檔案，相對路徑以 repo 根目錄為準 |
| `agent.task_status_prompt_file` | config/prompts/task_status.md | 每次 LLM 呼叫附加的任務紀錄範本 |
| `actor.count` | 3 | Actor 數量，上限 5 |
| `sandbox.slots` | 2 | 同時存在的 sandbox Pod 數，上限 3 |
| `standby_min` | 0（Demo 設定；之前為 1） | 佇列無人等待時，用空 slot 預建一次性 Pod。可設 0 到 `sandbox.slots`，設 0 後所有 Actor 暫停時 Pod 數可歸零 |
| `idle_reclaim_when_queued` | false（程式預設 true） | true：有任務等待且沒有 FREE、STANDBY 或 WARMING slot 時，提早回收閒置最久的 Actor，每次一個。false（目前的 Demo 設定）：閒置的 Actor 保有 Pod 直到閒置逾時，排隊的人要等到那時 |
| `sandbox.runtime` | gvisor | `gvisor`，或 `runc`（只用於比較） |
| `brain_concurrency` | `actor_count` + `sandbox.slots` | 每個 Brain 同時執行的 job 上限。被 fence 的 job 要等 runner 在下一步發現才會結束，所以多留恢復用的名額 |
| `job_lease_seconds` | 30 | Brain 租約秒數；到期後由 Coordinator 撤銷舊 Pod 的租用並恢復 Actor |
| `job_heartbeat_seconds` | 10 | 執行中的 job 續約間隔，必須小於租約的一半 |
| `brain_min_replicas`／`brain_max_replicas` | 1／2 | 叢集模式下 Brain Deployment 的副本數範圍 |
| `brain_jobs_per_replica` | 1 | Coordinator 以「未處理 job 數 ÷ 此值」（無條件進位）決定 Brain 副本數，再限制在上述範圍內 |
| `brain_scale_down_seconds` | 30 | 較低的副本數目標持續這麼久才縮減；增加則立即生效 |
| `kube_in_cluster` | false | 部署在叢集內時設 true（ConfigMap 已設定）：使用 ServiceAccount，`kubectl exec` 不帶 `--context` |
| `idle_timeout_seconds` | 30（程式預設 60） | 任務結束後閒置多久回收 Pod；目前為方便 Demo 設為 30 |
| `tool_timeout_seconds` | 60 | 單一工具呼叫的 timeout |
| `postgres.port` | 15432 | 主機連到 PostgreSQL 的 port |
| `s3.port` | 19000 | 主機連到 RustFS 的 port |
| `s3.bucket` | kubeagent-workspaces | workspace 封存檔使用的 bucket |

其他欄位（probe 間隔、Node Lease 判定時間、sandbox 資源、workspace 大小上限等）見 `src/kubeagent/config.py` 的 `Settings`，同樣可以寫進 YAML 或 `.env`。

Actor 最多 5 個、slot 最多 3 個、每個 Actor 一次只處理一個任務，這幾項上限寫死在程式中，設定無法超過。

`postgres.port` 與 `s3.port` 是 kind 的 port mapping，修改後必須重建 cluster。

### Prompt

| 檔案 | 用途 |
|---|---|
| `config/prompts/system.md` | Agent 的 system prompt |
| `config/prompts/task_status.md` | 任務紀錄範本。每次呼叫 LLM 時，平台依本任務的工具結果填入 `$tools`、`$files_written`、`$file_commands`、`$denied`、`$last_test`，接在 system prompt 後面 |

任務紀錄讓模型分得出哪些修改是這次做的、哪些是對話歷史中之前的任務做的。同一份紀錄也存進任務結果（`files_written`、`file_commands`、`tools_executed`、`last_test_status`），UI 在回覆下方另外顯示。

- 每個任務開始時重新讀取，修改後不用重啟 `make serve`，下一個任務就會套用。
- 檔案不存在或內容為空時，任務直接失敗，不會改用其他 prompt。
- 想試自己的版本又不改共用檔：複製一份，在 `.env` 設定 `KUBEAGENT_AGENT_SYSTEM_PROMPT_FILE=/path/my-prompt.md`（任務紀錄範本用 `KUBEAGENT_AGENT_TASK_STATUS_PROMPT_FILE`）。
- 固定腳本（`scripted` 或 `[trace:...]`）不讀 prompt 內容，所以修改 prompt 不影響測試結果；效果要用 live 模型確認。

## .env

| 變數 | 說明 |
|---|---|
| `KUBEAGENT_GOOGLE_API_KEY` | Gemini API key（https://aistudio.google.com/apikey） |
| `KUBEAGENT_ANTHROPIC_API_KEY` | 只有 `llm.use` 選 anthropic 模型時才需要 |
| `KUBEAGENT_POSTGRES_PASSWORD` | 留空時由 `make storage` 產生 |
| `KUBEAGENT_S3_ACCESS_KEY` / `KUBEAGENT_S3_SECRET_KEY` | 同上 |

- 值留空代表未設定。
- YAML 中的任何欄位都可以在 `.env` 用 `KUBEAGENT_<欄位名>` 覆寫，例如 `KUBEAGENT_SANDBOX_SLOTS=3`。
- `make storage` 會用 `.env` 中的密碼建立 Kubernetes Secret。PostgreSQL 資料目錄已用某組密碼初始化後，不要再改 `.env` 中的密碼；要換密碼必須連同 `.local/storage` 一起清除。
- 密鑰只留在主機上的 app，不會傳進 sandbox；工具輸出中若出現這些值，會被遮罩。

## 不提交的檔案

`.env`、`.local/`（gVisor bundle、storage 資料、`secrets/demo-users.txt`）、kubeconfig 都已列在 `.gitignore`。
