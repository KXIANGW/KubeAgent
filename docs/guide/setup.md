# 環境建置

## 需求

| 項目 | 需求 | 開發主機實測版本 |
|---|---|---|
| OS | Linux x86_64 | Ubuntu 24.04 |
| Docker | 目前使用者可存取 daemon（例如屬於 `docker` group） | 28.5.1 |
| kind | | v0.33.0 |
| kubectl | | v1.37.2 |
| Python | 3.12 | 3.12.3 |
| 其他工具 | git、tar、curl、zstd | |
| uv | 選用 | 0.13.13 |
| 記憶體 / 磁碟 | 至少 8 GiB / 20 GiB 可用空間 | 31 GiB / 196 GiB |

不需要 sudo。gVisor 不安裝到主機，而是下載到 `.local/gvisor/` 後以 kind extraMounts 掛進 worker。

kind 建議 inotify 上限至少 `max_user_instances=512`、`max_user_watches=524288`。preflight 只會回報，不會修改主機設定，需要時請主機管理者調整。

## 1. 檢查環境

```bash
git clone <repo-url> KubeAgent && cd KubeAgent
make preflight
```

preflight 只使用 Python 標準函式庫，所以可以在安裝依賴之前執行；它不會建立、刪除或切換任何 cluster。結果為 FAIL 時會附上代碼：

| 代碼 | 意思 |
|---|---|
| `TOOL_MISSING` | 缺少必要工具 |
| `DOCKER_PERMISSION_DENIED` | 沒有 Docker socket 權限 |
| `DOCKER_DAEMON_UNAVAILABLE` | Docker daemon 沒有啟動 |
| `INOTIFY_LOW` | inotify 上限偏低（警告） |
| `CLUSTER_PRESENT` / `CLUSTER_ABSENT` | `kubeagent` cluster 是否已存在 |

加上 `--json` 可以輸出機器可讀格式：`PYTHONPATH=src python3 -m kubeagent.preflight --json`。

## 2. Python 環境

三種方式擇一。依賴版本固定在 `uv.lock`；`requirements.txt` 是由它匯出的同一組版本，給 pip 使用。

### uv

```bash
uv sync --all-groups        # 依 uv.lock 建立 .venv
source .venv/bin/activate   # 可選；不啟用時 scripts/py 會改用 uv run
```

### venv

```bash
python3.12 -m venv .venv    # Ubuntu 需要 python3.12-venv 套件
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
pip install -e . --no-deps
```

### conda

```bash
conda create -n kubeagent python=3.12 -y
conda activate kubeagent
pip install -r requirements.txt
pip install -e . --no-deps
```

`make` 與 `scripts/` 都透過 `scripts/py` 執行 Python，選擇順序如下：

1. 環境變數 `PYTHON`，例如 `make test PYTHON=python3.12`
2. 目前啟用、而且裝了 kubeagent 的 venv 或 conda 環境
3. `uv run python`
4. `python3`

用 uv 修改依賴後，執行 `make requirements` 重新產生 `requirements.txt`，兩個檔案要一起提交。

## 3. 設定

```bash
cp .env.example .env && chmod 600 .env
```

在 `.env` 填入 `KUBEAGENT_GOOGLE_API_KEY`。PostgreSQL 與 RustFS 的密碼留空即可，`make storage` 會自動產生。各欄位見 [configuration.md](configuration.md)。

## 4. 建立叢集

```bash
make cluster
```

`make cluster` 依序執行以下步驟，已存在的部分會跳過。某一步失敗時，可以單獨重跑那一步：

| 步驟 | 內容 |
|---|---|
| `make cluster-up` | 下載並驗證 gVisor bundle，建立 1 control-plane + 2 worker |
| `make sandbox-image` | 建置 kubeagent-sandbox:0.1.0 並載入 kind |
| `make storage` | PostgreSQL、RustFS（資料存在 `.local/storage/`） |
| `make netpol` | sandbox 預設拒絕所有網路；storage 只接受可信來源 |
| `make init-users` | 依 `actor.count` 建立 user1..userN，密碼寫入 `.local/secrets/demo-users.txt`；已有帳號時不變 |

驗證：

```bash
kubectl --context kind-kubeagent get nodes      # 3 個 Ready
make test-integration
```

所有腳本都只操作名為 `kubeagent` 的 cluster，並固定使用 `--context kind-kubeagent`。

## 5. 啟動

```bash
cat .local/secrets/demo-users.txt   # demo 帳號密碼
make serve                          # http://127.0.0.1:8000/ui
```

服務只監聽 `127.0.0.1:8000`。從其他電腦存取時用 SSH 或 VS Code 的 port forwarding，開啟 `http://127.0.0.1:<本機 port>/ui/`。

Demo 流程見 [demo.md](demo.md)。

### 分開的角色

`make serve` 在一個程序內跑 api、coordinator、brain 三個角色（內嵌 brain）。要分開執行時，各開一個終端機（三者都讀同一份 `.env` 與 `config/kubeagent.yaml`）：

```bash
make coordinator    # 分配、Sandbox Pool、閒置回收、Pod 與 Node 故障處理；不需要 S3 與 LLM 金鑰
make brain          # 認領 job、還原 workspace、執行 agent、提交 recovery point
make api            # FastAPI + UI，port 8000；只連 PostgreSQL 與 RustFS
```

### 部署到叢集

把三個角色以 Deployment 部署到 `kubeagent-system`。每個角色有自己的 ServiceAccount 和最小權限，憑證由腳本從 `.env` 建立成 Secret，不會進 Git。

```bash
scripts/build_app_image.sh                     # 建 image 並載入 control-plane，最後一行是 image 名稱
scripts/deploy_app.sh kubeagent-app:<tag>      # 建立 Secret、套用 manifest、等待 rollout
kubectl --context kind-kubeagent -n kubeagent-system port-forward svc/kubeagent-api 8001:8000
```

- 要和 host 模式的 Demo 並存時，用 `APP_SANDBOX_NS`、`APP_POSTGRES_DB`、`APP_S3_BUCKET` 指定另一組 namespace、資料庫與 bucket。namespace 必須已存在，並和 `kubeagent-sandbox` 一樣設定 PSS restricted 與 default-deny NetworkPolicy。
- Coordinator 依未處理的 job 數，把 brain 的副本數調整在 1 到 2 之間（見 [configuration.md](configuration.md) 的 `brain_*`）。
- 腳本透過 `scripts/py` 執行專案的 Python；啟用中的 venv 若匯入的是另一份 checkout（例如 git worktree）的 kubeagent，會改用 `uv run`。缺少 LLM 金鑰時腳本會警告。
- 部署腳本只接受設定了 Pod Security `restricted` 與 default-deny NetworkPolicy 的 sandbox namespace，並在套用後重新啟動三個 Deployment，讓更新的 Secret 生效。
- 停止：`kubectl --context kind-kubeagent -n kubeagent-system scale deploy/kubeagent-coordinator deploy/kubeagent-brain deploy/kubeagent-api --replicas=0`。Coordinator 停止後，它的 sandbox Pod 會留在 namespace 中，下次啟動時的核對會刪除。

### 對外公開（Cloudflare Tunnel）

讓 `https://kubeagent.kxiangw.dev` 連到叢集內的 api（UI 與 REST API）。叢集內的 cloudflared 主動連線到 Cloudflare，主機不需要公開 IP，路由器也不用開 port；HTTPS 憑證由 Cloudflare 處理。先完成上一節的「部署到叢集」。

Cloudflare 後台（只需做一次）：

1. Zero Trust → Networks → Tunnels → Create a tunnel → 選 **Cloudflared**，名稱例如 `kubeagent`。
2. 安裝說明頁面中，複製 `--token` 之後那一長串 token。**不要**在主機上執行安裝指令；connector 由叢集內的 Deployment 執行。
3. Public hostname（或 Published application routes）：Subdomain `kubeagent`、Domain `kxiangw.dev`、Path 留空；Service Type `HTTP`、URL `kubeagent-api.kubeagent-system.svc.cluster.local:8000`。儲存時 Cloudflare 會自動建立 DNS 記錄。

把 token 存成只有自己可讀的檔案（`.local/` 不進 Git），再部署 connector：

```bash
mkdir -p .local/secrets
( umask 077; read -rsp "tunnel token: " t; echo; printf '%s' "$t" > .local/secrets/cloudflare-tunnel-token )
scripts/deploy_tunnel.sh       # 建立 Secret、套用 NetworkPolicy 與兩個 cloudflared 副本
curl -sS https://kubeagent.kxiangw.dev/health
```

- token 經 stdin 寫入 Secret `kubeagent-cloudflared`，不會出現在 argv 或輸出中；換 token 時更新檔案後重跑腳本。token 外洩等於別人可以接手這個 tunnel，請在 Cloudflare 後台重新產生。
- NetworkPolicy：api 只接受 cloudflared 與 kubelet probe 的連線；cloudflared 只能連到 DNS、api 以及 Cloudflare 的公開 IP（port 7844、443），連不到 PostgreSQL、RustFS、sandbox、主機與區網。`kubectl port-forward` 不經過 Pod 網路，仍可使用。
- 防護由 Cloudflare 負責（免費方案）：DDoS 防護與 WAF 預設啟用，主機 IP 不公開。建議另外開啟：SSL/TLS → Edge Certificates → **Always Use HTTPS**；Security → Bots → **Bot Fight Mode**；Security → WAF → Rate limiting rules 新增一條規則，例如 URI Path 等於 `/auth/login` 時，同一 IP 每 10 秒超過 5 次就封鎖 10 秒。
- 停止對外：`kubectl --context kind-kubeagent -n kubeagent-system scale deploy/kubeagent-cloudflared --replicas=0`。主機或叢集關閉時網站無法連線。

## 清理

先停止 `make serve`，再由小到大選一個：

```bash
make demo-reset     # 只清 demo 資料（任務、對話、workspace、sandbox Pod），重新產生密碼
make cluster-down   # 刪除 cluster，保留 .local/storage 中的資料
make clean-all      # 連同 PostgreSQL、RustFS 資料與 demo 密碼檔一起刪除
```

重建：`make cluster`。

## 疑難排解

| 狀況 | 處理 |
|---|---|
| `/ui` 打開是空白 | 確認 `make serve` 仍在執行：`curl http://127.0.0.1:8000/health` |
| port 15432 或 19000 被占用 | 修改 `config/kubeagent.yaml` 的 `postgres.port`、`s3.port`，然後執行 `make cluster-down cluster` |
| `scripts/py` 用錯 Python | 用 `PYTHON=` 指定，例如 `PYTHON=.venv/bin/python make test` |
| `KUBEAGENT_GOOGLE_API_KEY is not set` | 確認 `.env` 位於 repo 根目錄，或把 `llm.use` 改成 `scripted` |
| Gemini 回 429 或 503 | 429：額度用完（每日額度在太平洋時間午夜重置）；503：模型過載。可以稍後再試，或改用其他模型 |
| sandbox Pod 殘留 | 下次 `make serve` 啟動時會自動刪除；要立即清掉用 `make demo-reset` |
