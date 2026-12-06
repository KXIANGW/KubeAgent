# REST API

服務位於 `http://127.0.0.1:8000`，UI 與 API 共用同一個 port。除了 `/health` 與 `/auth/login` 之外，所有請求都要帶 `Authorization: Bearer <token>`。

| Method | 路徑 | 說明 |
|---|---|---|
| GET | `/health` | `{"status": "ok"\|"degraded", "database": bool}` |
| POST | `/auth/login` | body `{"username", "password"}`，回傳 `{"token", "token_type": "bearer"}`；帳密錯誤回 401 |
| GET | `/actor/me` | 自己 Actor 的狀態、Pod、佇列位置 |
| GET | `/actor/me/events?after=&limit=` | 自己 Actor 的事件 |
| POST | `/actor/tasks` | body `{"prompt"}`（1–8000 字元），回 202；Actor 正在執行時回 409，`detail.error` 為 `actor_busy` |
| GET | `/tasks/{id}` | 任務狀態與結果 |
| GET | `/tasks/{id}/events?after=&limit=` | 任務事件，用 `after`（事件 id）取後續事件 |

查詢其他使用者的任務或事件會回 404。`limit` 介於 1–1000，預設 500。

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

`TOOL_CALL` 的 payload 包含 `tool`、`args`、`status`（`SUCCESS`、`EXECUTION_ERROR`、`POLICY_DENIED`、`TIMEOUT`、`OOM_KILLED`）、`executed`、`exit_code`、`stdout`、`stderr`、`duration_ms`；`write_file` 只記錄路徑與大小，不記錄檔案內容。
