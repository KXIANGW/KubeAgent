# Demo 錄影腳本（叢集模式，公開網址）

邊錄邊看用的精簡版。完整說明與 host 模式見 [demo.md](demo.md)。

目前設定：閒置 30 秒 suspend、不提早回收（`idle_reclaim_when_queued: false`）、保留 1 個 standby Pod、slot 2 個。

## 0. 重置（每次錄影前）

```bash
cd ~/workspace/KubeAgent
K="kubectl --context kind-kubeagent -n kubeagent-system"
$K scale deploy/kubeagent-coordinator deploy/kubeagent-brain deploy/kubeagent-api --replicas=0
make demo-reset
$K scale deploy/kubeagent-coordinator deploy/kubeagent-brain deploy/kubeagent-api --replicas=1
cat .local/secrets/demo-users.txt      # 密碼不要入鏡
```

## 畫面配置

| 視窗 | 開法 |
|---|---|
| 瀏覽器 3 個分頁 | https://kubeagent.kxiangw.dev ，分別登入 user1 / user2 / user3 |
| 終端機 A（Pod） | `make pods` |
| 終端機 B（K8s 事件） | `kubectl --context kind-kubeagent -n kubeagent-sandbox get events -w` |
| 終端機 C（下指令） | 貼下面的指令 |

UI 各區（由上到下）：

| 區塊 | 位置 | 看什麼 |
|---|---|---|
| **Conversation** | 左側 | prompt、工具步驟（🔧 成功、⚠️ 失敗、⛔ 被政策拒絕）、agent 回覆 |
| **狀態區**（`### Actor actor-userN — 狀態`） | 右上 | 狀態、Pod 與 node、`lease epoch`、`queue position`、`Idle for Ns (suspend after 30s)` |
| **Actor lifecycle** | 右側，狀態區下方 | 狀態轉換（`RUNNING → IDLE`）、`IDLE_TIMEOUT`、`ACTOR_SUSPENDED`、`WORKFLOW_RESUMED` |
| **Tool call log (latest task)** | 中間整列 | 最新任務的每個工具：`status`、`executed`、`exit` 欄 |
| **Security / fault events** | Tool call log 下方 | `POLICY_DENIED`、`SANDBOX_LOST_DETECTED`、`ACTOR_FENCED`、`STALE_RESULT_REJECTED` |
| **Workspace files** | 最下方 | 檔案下拉選單＋內容 |

`make pods`：看 **ACTOR** 欄判斷 Pod 屬於誰（租用 standby 時名稱仍是 `ka-standby-…`）；**EPOCH**、**NODE** 欄看換 Pod。

---

## Demo 1：LLM 修 bug（user1）

貼到 user1 的 Task：

```
The tests in this project fail. Find the bug, fix it, and make sure all tests pass.
```

| 看哪裡 | 預期 |
|---|---|
| 狀態區 | `RUNNING`，約 50 秒（LLM 每一步要幾秒）後 `IDLE` |
| Tool call log | `run_tests` 的 status `EXECUTION_ERROR`（測試失敗）→ `read_file calc.py` → `write_file calc.py` → `run_tests` 的 status `SUCCESS`（步驟由模型決定，可能多讀幾個檔案） |
| Conversation | agent 回覆＋「Recorded from this task's tool calls」（平台依工具結果產生） |
| 終端機 A | standby Pod 的 ACTOR 變 `actor-user1`，接著出現新的 standby Pod（共 2 個） |

檔案各自獨立：

| 分頁 | Workspace files → 選 `calc.py`，看第 7 行 |
|---|---|
| user1 | `return sum(values) / len(values)`（已修） |
| user2 | `return sum(values) / (len(values) - 1)`（原始 bug，未受影響） |

Gemini 回 429/503 時改貼：`[trace:demo-bugfix] fix the bug`

## Demo 2：惡意程式防守（user2）

貼到 user2 的 Task：

```
[trace:security-probe] run probes
```

| 看哪裡 | 預期 |
|---|---|
| Tool call log 第 1 列 `rm -rf /` | status `POLICY_DENIED`、executed `NO`、exit 空白（沒執行） |
| Tool call log 第 2 列 寫 `/usr/lib` | executed `yes`、exit `1`（真的執行，被唯讀 rootfs 擋下） |
| Tool call log 第 3 列 環境變數 | output 沒有任何 KEY / TOKEN / PASSWORD |
| Tool call log 最後 `rm -rf scratch` | 🔧 成功（workspace 內允許） |
| Security / fault events | `POLICY_DENIED (not executed)` |

終端機 C（30 秒內貼，user2 還有 Pod）：

```bash
kubectl --context kind-kubeagent -n kubeagent-sandbox get pod -l kubeagent.io/actor=actor-user2 -o jsonpath='{.items[0].spec.runtimeClassName}{"\n"}'
kubectl --context kind-kubeagent -n kubeagent-sandbox get networkpolicy
```

預期：`gvisor`；`default-deny-all`。

## Demo 3：三人同時，第三位等 30 秒；最後 Pod 2 → 1

先等終端機 A 只剩 1 個 standby Pod（user1、user2 都 SUSPENDED）。

三個分頁盡快依序貼上並送出：

```
[trace:run-tests] check
```

| 時間點 | 看哪裡 | 預期 |
|---|---|---|
| 送出後 | user3 狀態區 | `QUEUED`、`Waiting for a sandbox slot: queue position 1` |
| 送出後 | 終端機 A | 2 個 Pod，ACTOR 為 user1、user2（不會超過 2） |
| 1–2 秒後 | user1、user2 狀態區 | `IDLE`、`Idle for Ns (suspend after 30s)`，仍有 Pod |
| 約 30 秒 | user1 Actor lifecycle | `IDLE_TIMEOUT` → `ACTOR_SUSPENDED`；終端機 B 出現 `Killing` |
| 緊接著 | user3 Actor lifecycle | `ALLOCATION_RESERVED`（`queue_wait_seconds` 約 28）→ `RESTORING` → `RUNNING` → `TASK_SUCCEEDED` |
| 再約 30 秒 | user3 狀態區／終端機 A | user3 `SUSPENDED`；終端機 A 由 2 個變成只剩 1 個 standby Pod |

## Demo 4：刪除執行中的 Pod，在新 Pod 繼續（user1）

確認 user1 狀態區為 `SUSPENDED`。貼到 user1 的 Task：

```
[trace:slow-bugfix] fix and benchmark
```

Tool call log 出現 `write_file` 後（之後有 20 秒 benchmark），在終端機 C 貼：

```bash
kubectl --context kind-kubeagent -n kubeagent-sandbox delete pod -l kubeagent.io/actor=actor-user1 --wait=false
```

（不要加 `--force`）

| 看哪裡 | 預期 |
|---|---|
| Security / fault events | `SANDBOX_LOST_DETECTED`（pod terminating, not initiated by the controller）→ `ACTOR_FENCED` → `STALE_RESULT_REJECTED`（舊 Pod 的結果被拒） |
| Actor lifecycle | `RUNNING → RECOVERING` → `QUEUED` → `RESTORING` → `WORKFLOW_RESUMED`（rp 為 write_file 那一步）→ `TASK_SUCCEEDED` |
| Tool call log | `list_files`、`run_tests`、`read_file`、`write_file` 只出現一次（不重跑）；benchmark 與最後的 `run_tests` 在新 Pod 執行 |
| 狀態區 | Pod 名稱與 node 改變，`lease epoch` 增加 2（fence +1、重新分配 +1） |
| 終端機 A／B | 舊 Pod 消失（`Killing`），user1 出現在另一個 Pod，EPOCH 例如 4 → 6 |

## 結束

錄完要重來：回到「0. 重置」。
