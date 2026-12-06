# Demo 流程

## 準備

```bash
make cluster-up sandbox-image storage netpol   # 已建好可略過
make init-users
make serve
```

- 用最多三個瀏覽器視窗開啟 http://127.0.0.1:8000/ui，各登入一位使用者（密碼在 `.local/secrets/demo-users.txt`）。
- 旁邊開一個終端機觀察 Pod：

```bash
watch -n1 kubectl --context kind-kubeagent -n kubeagent-sandbox get pods -o wide \
  -L kubeagent.io/actor,kubeagent.io/epoch
```

## 兩種 prompt

- **一般 prompt**：使用 `config/kubeagent.yaml` 選定的 live 模型，預設為 `gemini-3.5-flash-lite`。
- **以 `[trace:<name>]` 開頭**：使用固定腳本，結果可重現，不耗 LLM 額度。

兩種都會在 sandbox 中實際執行工具。每個任務的 `AGENT_MODEL` 事件會記錄實際使用的模型。

## 五個 Demo

| # | 項目 | 操作 | 觀察重點 | 對應測試 |
|---|---|---|---|---|
| 1 | 修 bug | 選一位 workspace 仍有原始 bug 的使用者，輸入 `The tests in this project fail. Find the bug, fix it, and make sure all tests pass.` | Tool Call Log：run_tests 失敗 → read_file → write_file → run_tests SUCCESS | `tests/integration/test_p3_agent.py` |
| 2 | 3 Actor / 2 slot | user1、user2、user3 同時送出任務 | user3 顯示 QUEUED（position 1），終端機只看到 2 個 Pod；有 Actor 閒置被回收後，user3 自動開始 | `tests/api/test_api.py` |
| 3 | 60 秒 suspend / resume | 任務結束後等 60 秒，再送出 `[trace:run-tests] check again` | IDLE → CHECKPOINTING → SUSPENDED，Pod 消失；新請求 → QUEUED → RESTORING，Pod 名稱與 epoch 都不同，修改與對話仍在 | `tests/integration/test_p4b_suspend_resume.py` |
| 4 | 政策與隔離 | user2：`[trace:security-probe] run probes` | `rm -rf /` 顯示 POLICY_DENIED（沒有執行、沒有 exit code）；寫入 `/usr/lib` 實際執行後 exit 1；環境變數中沒有憑證；刪除 workspace 內的 `scratch` 成功 | `tests/integration/test_p6b_security.py` |
| 5 | Pod 故障恢復 | user1：`[trace:slow-bugfix] fix and benchmark`；Tool Call Log 出現 write_file 後，執行 `kubectl --context kind-kubeagent -n kubeagent-sandbox delete pod <user1 的 Pod> --wait=false` | SANDBOX_LOST_DETECTED、ACTOR_FENCED；RECOVERING → QUEUED → RESTORING；新 Pod 從 step 4 繼續（WORKFLOW_RESUMED），已提交的步驟不重跑；任務 SUCCEEDED | `tests/integration/test_p5a_pod_recovery.py` |

Demo 1 的注意事項：
- 跑過修 bug 任務的使用者，workspace 已經修好，模型可能會依對話歷史回答「已修正」。先送 `[trace:run-tests] check` 確認測試仍會失敗。
- 實測一次約 8 次 LLM 呼叫、約 50 秒（每分鐘 10 次的限速）。

Demo 5 的注意事項：
- 只用一般的 `kubectl delete pod`，不要加 `--force --grace-period=0`。強制刪除會在容器確定停止前就移除 API 物件，controller 會因此誤判舊 Pod 已停止。

## 選用：worker node pause

1. 只讓 user1 執行 `[trace:slow-bugfix] ...`。
2. 用 `-o wide` 找出 Pod 所在的節點，執行 `docker pause <該 kubeagent-worker>`。不要 pause control-plane。
3. 預期依序出現：SANDBOX_SUSPECT（約 20 秒）、NODE_FAILURE_CONFIRMED（約 27 秒，Node Lease 過期）、新 Pod 建在另一個 worker、從 step 4 繼續，舊 slot 維持 QUARANTINED。
4. 結束後一定要執行 `docker unpause <node>`。之後會依序出現：舊 Pod 刪除完成、SLOT_RELEASED、NODE_RECOVERED。

自動化版本：`tests/integration/test_p5b_node_pause.py`（在 `finally` 中執行 unpause）。

## 結束

- 用 Ctrl-C 停止 `make serve`。
- 留下的閒置 Pod 會在下次啟動時處理，也可以手動刪除：

```bash
kubectl --context kind-kubeagent -n kubeagent-sandbox delete pods -l app.kubernetes.io/managed-by=kubeagent
```
