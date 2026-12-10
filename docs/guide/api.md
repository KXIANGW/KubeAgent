# REST API

主機模式（`make serve`）的服務位於 `http://127.0.0.1:8000`；叢集模式經 `kubectl port-forward` 或 Cloudflare Tunnel 的網址存取，路徑相同。UI 與 API 共用同一個 port。除了 `/health` 與 `/auth/login` 之外，所有請求都要帶 `Authorization: Bearer <token>`。

| Method | 路徑 | 說明 |
|---|---|---|
| GET | `/health` | `{"status": "ok"\|"degraded", "database": bool}` |
| POST | `/auth/login` | body `{"username", "password"}`，回傳 `{"token", "token_type": "bearer"}`；帳密錯誤回 401 |
| GET | `/actor/me` | 自己 Actor 的狀態、Pod、佇列位置 |
| GET | `/actor/me/events?after=&limit=` | 自己 Actor 的事件 |
| POST | `/actor/tasks` | body `{"prompt"}`（1–8000 字元），回 202；Actor 正在執行時回 409，`detail.error` 為 `actor_busy` |
| GET | `/tasks/{id}` | 任務狀態與結果 |
| GET | `/tasks/{id}/events?after=&limit=` | 任務事件，用 `after`（事件 id）取後續事件 |
| GET | `/actor/tasks?limit=` | 自己最近的任務（舊到新，預設 20 筆）；`kind` 為 `agent` 或 `files` |
| GET | `/actor/workspace` | 最後提交的 workspace 檔案清單與 recovery point；不需要 sandbox |
| GET | `/actor/workspace/file?path=` | 下載一個檔案（最後提交的版本） |
| GET | `/actor/workspace/archive` | 下載整個 workspace（`.tar.gz`） |
| PUT | `/actor/workspace/file?path=&base_sha256=` | body 為檔案內容（最大 1 MiB），回 202 與 task；由 Actor 寫入 sandbox 並提交 recovery point。`base_sha256` 是你修改的版本的 sha256（新檔案填 `none`），檔案已被改過時回 409；Actor 正在執行時回 409 `actor_busy` |

查詢其他使用者的任務或事件會回 404。路徑一律相對於 `/workspace`，不能含 `..` 或指向 workspace 以外。`limit` 介於 1–1000，預設 500。

範例：

```bash
TOKEN=$(curl -s -X POST http://127.0.0.1:8000/auth/login \
  -H 'content-type: application/json' \
  -d '{"username":"user1","password":"<密碼>"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')

curl -s -X POST http://127.0.0.1:8000/actor/tasks -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"prompt":"[trace:run-tests] check"}'

curl -s http://127.0.0.1:8000/actor/me -H "Authorization: Bearer $TOKEN"
```

常見事件類型：`TOOL_CALL`、`AGENT_MODEL`、`RECOVERY_POINT_COMMITTED`、`WORKFLOW_RESUMED`、`ACTOR_SUSPENDED`、`SANDBOX_LOST_DETECTED`、`ACTOR_FENCED`、`NODE_FAILURE_CONFIRMED`、`TASK_SUCCEEDED`、`TASK_FAILED`。

`TOOL_CALL` 的 payload 包含 `tool`、`args`、`status`（`SUCCESS`、`EXECUTION_ERROR`、`POLICY_DENIED`、`TIMEOUT`、`OOM_KILLED`）、`executed`、`exit_code`、`stdout`、`stderr`、`duration_ms`；`write_file` 只記錄路徑與大小，不記錄檔案內容；使用者從檔案面板寫入的會帶 `extra.by = "user"`。
