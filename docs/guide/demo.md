# Demo 流程

叢集模式＋公開網址的精簡錄影腳本：[demo-recording.md](demo-recording.md)。

## 準備

```bash
make preflight      # 工具、Docker、cluster；最後一行 kind:nodes 要 3 個 Ready
make cluster        # 只有 cluster 不存在時才需要（約 1 分鐘）
make demo-reset     # 清空之前的任務與 workspace，重新產生密碼（serve 必須先停止）
cat .local/secrets/demo-users.txt
make serve          # http://127.0.0.1:8000/ui
```

- 用最多三個瀏覽器視窗開啟 http://127.0.0.1:8000/ui，各登入一位使用者。
- 從其他電腦看時，用 SSH 或 VS Code 把 8000 port 轉到本機。
- 另開一個終端機執行 `make pods`，觀察 Pod、Actor 與 epoch。
- `make serve` 的終端機會顯示不屬於任何使用者的事件：`NODE_FAILURE_CONFIRMED`、`SLOT_QUARANTINED`、`SLOT_RELEASED`、`NODE_RECOVERED`。
- Sandbox Pool：沒有人排隊時，平台會用空的 slot 預建一個 standby Pod（`ka-standby-s<slot>-…`，`config/kubeagent.yaml` 的 `standby_min: 1`）。所以 `make pods` 在所有 Actor 都 suspend 時仍會看到 1 個 Pod；租用時 Actor 直接拿到這個 Pod，`ALLOCATION_RESERVED` 事件的 `source` 是 `standby`，Pod 名稱不會改成 `ka-actor-…`。

## 兩種 prompt

- **一般 prompt**：使用 `config/kubeagent.yaml` 選定的 live 模型，預設為 `gemini-3.5-flash-lite`。
- **以 `[trace:<name>]` 開頭**：使用固定腳本，結果可重現，不耗 LLM 額度。

兩種都會在 sandbox 中實際執行工具。每個任務的 `AGENT_MODEL` 事件會記錄實際使用的模型。

## 五個 Demo

| # | 項目 | 操作 | 觀察重點 | 對應測試 |
|---|---|---|---|---|
| 1 | 修 bug | 選一位 workspace 仍有原始 bug 的使用者，輸入 `The tests in this project fail. Find the bug, fix it, and make sure all tests pass.` | Tool Call Log：run_tests 失敗 → read_file → write_file → run_tests SUCCESS | `tests/integration/test_p3_agent.py` |
| 2 | 3 Actor / 2 slot | user1、user2、user3 同時送出 `[trace:run-tests] check` | user1 直接用原本的 Pod（不重新排隊）；user3 顯示 QUEUED（position 1），終端機只看到 2 個 Pod；任務結束後 user1、user2 變成 IDLE 但仍保有 Pod（30 秒內再送任務會直接在原 Pod 執行）；閒置滿 30 秒後出現 `IDLE_TIMEOUT` → SUSPENDED，slot 空出，user3 接著開始（`idle_reclaim_when_queued: false`） | `tests/api/test_api.py` |
| 3 | 30 秒 suspend / resume | 任務結束後等 30 秒（`config/kubeagent.yaml` 的 `idle_timeout_seconds`），再送出 `[trace:run-tests] check again` | IDLE → CHECKPOINTING → SUSPENDED，該 Actor 的 Pod 被刪除（之後會補建一個 standby Pod）；新請求 → QUEUED → RESTORING，Pod 名稱與 epoch 都不同，修改與對話仍在 | `tests/integration/test_p4b_suspend_resume.py` |
| 4 | 政策與隔離 | user2：`[trace:security-probe] run probes` | `rm -rf /` 顯示 POLICY_DENIED（沒有執行、沒有 exit code）；寫入 `/usr/lib` 實際執行後 exit 1；環境變數中沒有憑證；刪除 workspace 內的 `scratch` 成功 | `tests/integration/test_p6b_security.py` |
| 5 | Pod 故障恢復 | user1：`[trace:slow-bugfix] fix and benchmark`；Tool Call Log 出現 write_file 後，執行 `kubectl --context kind-kubeagent -n kubeagent-sandbox delete pod <user1 的 Pod> --wait=false`（Pod 名稱看 Actor Status 或 `make pods` 的 actor 欄） | SANDBOX_LOST_DETECTED、ACTOR_FENCED；RECOVERING → QUEUED → RESTORING；新 Pod 從 step 4 繼續（WORKFLOW_RESUMED），已提交的步驟不重跑；任務 SUCCEEDED | `tests/integration/test_p5a_pod_recovery.py` |

畫面說明：
- 左邊的 Conversation 像聊天一樣顯示每個任務：你的 prompt、可以展開的工具步驟（🔧 成功、⚠️ 失敗、⛔ 被政策拒絕），最後是 agent 的回覆。回覆下方的「Recorded from this task's tool calls」由平台依工具結果產生，不是模型寫的。
- 下方的 Tool Call Log 只列最新一個任務。
- Workspace files 顯示最後提交的檔案，可以開啟、編輯後按 Save、上傳、下載單一檔案或整個 workspace。存檔和上傳會在 Conversation 中顯示為 📁 項目。

Demo 1 的注意事項：
- 用 `make demo-reset` 之後還沒跑過修 bug 任務的使用者。已經修好的 workspace 再送一次，模型應該回答測試已通過、沒有修改；回覆下方的「Recorded from this task's tool calls」會列出這次實際寫入的檔案。
- 實測一次約 7–8 次 LLM 呼叫、約 50 秒（每分鐘 10 次的限速）。
- Demo 前先用一位使用者試跑一次，確認 Gemini 沒有回 429 或 503。不能用時，改送 `[trace:demo-bugfix] fix the bug`（固定腳本，結果相同，不耗額度）。
- 模型回 503（過載）或 429（額度用完）時，Conversation 會直接顯示原因。

Demo 4 的注意事項：
- 環境變數會看到 `KUBERNETES_SERVICE_HOST`、`KUBERNETES_PORT*`：這是 API server 的位址，kubelet 一定會注入（`enableServiceLinks: false` 只關掉其他 Service 的變數）。Pod 沒有 ServiceAccount token，egress 也全部被拒絕，所以拿到位址也連不上。`GPG_KEY` 是 python 官方 image 用來驗證 Python 原始碼的公開簽章指紋，不是密鑰。
- Demo 3 之後其他使用者可能還佔著 slot，user2 會先 QUEUED，等佔著 slot 的 Actor 閒置滿 30 秒被 suspend 後才開始。

Demo 5 的注意事項：
- 只用一般的 `kubectl delete pod`，不要加 `--force --grace-period=0`。強制刪除會在容器確定停止前就移除 API 物件，controller 會因此誤判舊 Pod 已停止。

## 選用：檔案面板

1. user1 在 Workspace files 選 `calc.py`，把 `len(values) - 1` 改成 `len(values)`，按 Save。Conversation 出現 `📁 Edit: calc.py`，接著是 `🔧 write_file (you)` 和新的 recovery point 編號。
2. 送出 `[trace:run-tests] check`，測試通過：代表剛才的修改已經寫進 sandbox。
3. 上傳一個小檔案到 `data` 資料夾，再按 Download workspace 下載整包檢查。
4. Actor 已 suspend 時也可以開啟與下載（不需要 Pod）；存檔會先恢復 sandbox。

對應測試：`tests/integration/test_workspace_files.py`。

## 選用：worker node pause

1. 等其他使用者都變成 SUSPENDED（`make pods` 只剩 user1 或沒有 Pod），留一個空 slot 給恢復用。
2. user1 送出 `[trace:slow-bugfix] node pause`。Tool Call Log 出現 write_file 後，從 `make pods` 的 NODE 欄找出 Pod 所在的節點，執行 `docker pause <該 kubeagent-worker>`。不要 pause control-plane。
3. 預期依序出現：
   - UI：SANDBOX_SUSPECT（約 17–20 秒）
   - `make serve` 終端機：NODE_FAILURE_CONFIRMED（約 27–31 秒，Node Lease 過期）、SLOT_QUARANTINED
   - UI：ACTOR_FENCED（原因寫 node failure confirmed）、新 Pod 建在另一個 worker、從 step 4 繼續，任務 SUCCEEDED
4. 結束後一定要執行 `docker unpause <node>`。幾秒內 `make serve` 終端機會出現 SLOT_RELEASED、NODE_RECOVERED。

自動化版本：`tests/integration/test_p5b_node_pause.py`（在 `finally` 中執行 unpause）。

## 結束與清理

在 `make serve` 的終端機按 Ctrl+C，服務會立即結束。最後的 `make: *** [...] Interrupt` 是 make 自己印的，可以忽略。執行中的任務不會遺失，下次啟動時會從最後提交的步驟繼續；留下的 sandbox Pod 也會在下次啟動時自動刪除。

清理都用 make，由小到大選一個（都要先停止 `make serve`）：

| 指令 | 清掉 | 保留 |
|---|---|---|
| `make demo-reset` | 任務、對話、workspace、sandbox Pod；重新產生密碼 | cluster、storage |
| `make cluster-down` | kind cluster | `.local/storage` 中的 PostgreSQL 與 RustFS 資料 |
| `make clean-all` | kind cluster、`.local/storage`、demo 密碼檔 | `.env`、`.local/gvisor` |

要重新建立時執行 `make cluster`。它會建立 cluster、sandbox image、storage、NetworkPolicy 與 demo 帳號，已存在的部分會跳過；`cluster-down` 後資料和密碼都還在，`clean-all` 後會產生新密碼。
