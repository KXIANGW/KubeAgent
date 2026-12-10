# 測試與實驗

## 測試分層

| 目錄 | 依賴 | 內容 |
|---|---|---|
| `tests/unit` | 無 | 設定、指令政策、工具、模型、封存檔驗證、preflight |
| `tests/runtime` | PostgreSQL | 用 FakeKube 測 controller：配置、suspend、故障偵測、recovery point |
| `tests/api` | PostgreSQL | REST API、登入、權限 |
| `tests/integration` | kind cluster + storage | 真實 gVisor sandbox：P1–P6 各階段驗收、5 Actor / 3 slot 容量、node pause |

PostgreSQL 或 cluster 不存在時，相關測試會自動 skip。每個測試使用獨立的臨時 database 與 bucket，結束後刪除，不會影響 demo 的資料庫與 workspace。

注意：integration tests 與 demo 共用 sandbox namespace `kubeagent-sandbox`，而每個測試啟動時的核對會刪除該 namespace 中它不認得的 Pod。**`make serve` 或叢集內的角色正在使用這個 namespace 時，不要執行 integration tests。**主機模式與叢集內三個角色的完整驗證改用 `experiments/roles_host_check.py`，它使用自己的 namespace、database 與 bucket，並拒絕指向 demo 的設定。

測試一律使用固定腳本的 agent，不會呼叫 live LLM，也不需要 API key。

```bash
make test               # unit + runtime + api
make test-integration   # 需要 cluster，約 6 分鐘
make test-all
make lint
scripts/py -m pytest -q tests/unit/test_policy.py -k rm   # 跑單一檔案或篩選
```

`tests/integration/test_p5b_node_pause.py` 會對 Pod 所在的 kind worker 執行 `docker pause`，並在 `finally` 中 unpause。執行前會核對 container label，只會 pause `kubeagent` cluster 的 worker。

## GitHub Actions（CI 與 GHCR）

[`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) 的觸發條件：

- push 到 `main`、對 `main` 的 pull request：只有以下路徑有變更時才執行：`src/`、`tests/`、`config/`、`examples/`、`docker/`、`experiments/**/*.py`、`pyproject.toml`、`uv.lock`、`requirements.txt`、`scripts/stage_app_image.sh`、`.github/workflows/ci.yml`、`.github/scripts/`。只改文件（`docs/`、`README.md`、`AGENTS.md`、實驗結果等）時不執行。
- push `v*` tag：一定執行（路徑過濾對 tag 無效）。
- 手動觸發（workflow_dispatch）。

| Job | 內容 |
|---|---|
| `lint` | `uv lock --check`、`requirements.txt` 與 `uv.lock` 一致、`ruff check` |
| `test` | `pytest -m "not integration"`（unit + runtime + API），使用與 `deploy/kubernetes/storage.yaml` 相同 image 的 PostgreSQL service container。設定 `KUBEAGENT_TEST_REQUIRE_DB=1`，DB 連不上時測試會失敗，不會被 skip |
| `images` | 前兩個 job 通過後才執行。兩個 image 分開判斷（見下方）；有變更的 image 才會建置並做 smoke test（模組可匯入、CLI 可啟動、內含 kubectl、非 root uid），且只有 push 到 `main` 或 `v*` tag 時才推到 GHCR |

各 image 是否重新建置與上傳：

1. 整理 build context：app 使用 `scripts/stage_app_image.sh`（Dockerfile、Git 追蹤的 `src`／`config`／`examples`、`requirements-app.txt`、固定版本的 kubectl）；sandbox 只有 `docker/sandbox.Dockerfile`。
2. `.github/scripts/context_hash.sh` 計算 context 的內容 hash（16 碼）。
3. `.github/scripts/image_plan.sh` 查詢 GHCR：如果 `ctx-<hash>` 已存在，而且 `latest` 指向同一個 manifest，代表最新發佈的 image 就是用這份內容建的，就不建置也不上傳；否則建置。查不到或 registry 錯誤時一律建置（fail safe）。`v*` tag 一律建置並上傳。

例如只改 `tests/`：CI 會跑測試，兩個 image 都略過；只改 `src/`：只有 app image 重新上傳，sandbox 不動。

| Image | Tag（每次上傳） |
|---|---|
| `ghcr.io/<owner>/kubeagent-app`、`ghcr.io/<owner>/kubeagent-sandbox` | `ctx-<內容 hash>`、`sha-<短 commit>`；`main` 上再加 `main`、`latest`；tag `v1.2.3` 再加 `1.2.3`、`1.2` |

內容沒變的 commit 不會得到 `sha-<commit>` tag；要找某個 commit 對應的 image，請在該 commit 依上述步驟計算 `ctx-<hash>`。

- CI 下載固定版本的 kubectl，並以寫在 workflow 中的 SHA-256 驗證。第三方 Action 都固定到 commit SHA。CI 不需要任何 secret；GHCR 只用內建的 `GITHUB_TOKEN`（該 job 有 `packages: write`）。
- `tests/integration` 不在 CI 執行，必須在有 kind cluster 的主機上以 `make test-integration` 執行。kind 叢集內的部署仍使用本機載入的 image（`imagePullPolicy: Never`），不會從 GHCR 拉取。
- 本機可用 [act](https://github.com/nektos/act) 執行 `lint`、`test` 與 `images` 的建置部分；`docker/metadata-action` 需要 GitHub token，在 act 中會失敗。

## 實驗

每個實驗都會建立臨時 database 與 bucket，使用固定腳本的 agent、真實的 controller 與 gVisor，原始結果寫入 `experiments/results/<name>.json`。

```bash
scripts/py -m experiments.resource_efficiency   # always-on 3 slot vs 動態 2 slot
scripts/py -m experiments.suspend_resume        # warm vs suspended，1 MiB / 10 MiB workspace
scripts/py -m experiments.fault_recovery        # 從頭重跑 vs 從 recovery point 恢復
scripts/py -m experiments.sandbox_overhead      # runc vs gVisor
scripts/py -m experiments.report                # 產生圖表與 results/SUMMARY.md（需要 matplotlib）
```

目標架構（Sandbox Pool、三個角色）的驗證腳本使用另一個 sandbox namespace（預設 `kubeagent-sandbox-t`，需先建立並設定 PSS restricted 與 default-deny）、另一個 database 與 bucket：

```bash
KUBEAGENT_T1_NAMESPACE=kubeagent-sandbox-t scripts/py -m experiments.pool_smoke   # 備用 Pod 建立、租用、補建
scripts/py -m experiments.roles_host_check --node-pause --live                    # 主機上三個角色分開跑 Demo 1–5、brain 故障、node pause
scripts/py -m experiments.roles_host_check --cluster --node-pause --live          # 同上，對象為叢集內的三個 Deployment
```

- `roles_host_check` 會拒絕指向 Demo 的 namespace、database 與 bucket，每次重建自己的 database；`--live` 需要非 scripted 的模型與 API key。
- `--cluster` 要求 `kubeagent-system` 已用同一組 namespace、database、bucket 部署（`APP_SANDBOX_NS` 等變數，見 [setup.md](setup.md#部署到叢集)），結束時把三個 Deployment 縮到 0。叢集內一次只有一組部署，所以會取代 Demo 的部署；之後要重新以 Demo 設定部署。

`roles_host_check` 的實測結果記錄在 PROGRESS 的 T2、T3 與 12/09 完整性檢查。

實驗執行期間不要同時跑 `make serve` 或整合測試：兩個 controller 會同時操作同一個 sandbox namespace。

結果：[experiments/results/SUMMARY.md](../../experiments/results/SUMMARY.md)。
