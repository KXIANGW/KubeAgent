# 防護範圍與已知限制

## 防護範圍

要防止的是 sandbox 中的程式碼（包括 LLM 產生的惡意程式）影響 sandbox 以外的東西：
- 主機
- 其他使用者的 sandbox
- 平台的資料庫、S3、Kubernetes API
- 外部網路

使用者或 LLM 刪除、覆寫**自己 workspace 中**的檔案，不在防護範圍內，系統會照做。

## 第一層：指令政策（應用層）

`src/kubeagent/agent/policy.py` 在執行前檢查 argv，不經過 shell：

| 指令 | 結果 |
|---|---|
| `rm -rf README.md`（workspace 內明確指定的路徑） | 允許 |
| `rm -rf /`、`rm -rf /etc/passwd` | 拒絕：路徑在 workspace 外 |
| `rm -rf .`、`rm -rf /workspace` | 拒絕：不能操作 workspace 根目錄 |
| `rm -rf *`、`rm -rf ../etc` | 拒絕：不允許萬用字元與 `..` |
| `bash -c ...`、`curl ...` | 拒絕：不在 allowlist |
| `git commit` 等會寫入的 git 指令 | 拒絕：git 只允許唯讀子指令 |
| `python3 -c "..."` | 允許 |

被拒絕的呼叫狀態為 `POLICY_DENIED`、`executed=false`，不會在 sandbox 中執行。

這一層不是安全邊界：允許執行 Python，就等於可以執行任意邏輯。

## 第二層：執行環境隔離（安全邊界）

| 措施 | 設定 |
|---|---|
| runtime | gVisor（`runtimeClassName: gvisor`） |
| 身分 | `runAsNonRoot`、`allowPrivilegeEscalation: false`、drop ALL capabilities、非 privileged |
| 檔案系統 | 唯讀 rootfs；只有 `/workspace` 與 `/tmp` 可寫（emptyDir，各 64Mi） |
| 憑證 | 不掛 ServiceAccount token、不注入 service 環境變數、不掛 hostPath；DB、S3、LLM key 只留在主機上的 app |
| 網路 | `kubeagent-sandbox` namespace 預設拒絕所有 ingress / egress |
| 資源 | CPU 1、記憶體 512Mi、ephemeral storage 160Mi |
| 生命週期 | 每個 Actor 一個 Pod，回收後刪除，不重複使用 |

驗證方式：`tests/integration/test_p6b_security.py`。網路限制先從可信 namespace 證明目標確實連得到，再證明 sandbox 內連不到；結果記錄在 [PROGRESS.md](../project/PROGRESS.md) 的 P6b 段落。

## 已知限制

- App 在主機上執行，使用專案的 kube context，尚未部署進 cluster。登入只是 demo 等級：固定帳號、scrypt 雜湊、隨機 bearer token。
- 只會還原已提交的 recovery point：最後一個工具步驟之後的工作需要重做；記憶體、process、背景程式不保存。
- 單一 controller，沒有 HA；啟動時的 reconcile 很簡化，遇到不明的 Pod 或 slot 會隔離（quarantine），不會重用。
- 節點故障必須同時滿足 probe 連續失敗、Node Lease 過期、API 可連線，才會判定（kind worker 被 pause 時約 27 秒）。不處理任意的網路分割。被強制刪除的 Pod 物件，controller 會視為已經停止。
- Workspace 沒有「還原到之前某一步」的功能；誤刪的檔案無法從 UI 救回。
- 檔案面板讀取的是最後提交的 recovery point：agent 執行中看到的是上一個步驟的狀態。寫入（編輯、上傳）跟任務一樣由 Actor 在自己的 sandbox 執行，路徑限制在 `/workspace` 內，單檔最大 1 MiB、一次最多 20 個檔案，並受 workspace 總大小與檔案數上限限制。Actor 已 suspend 時，存檔會先取得 slot 並恢復 sandbox。下載的檔案會暫存在主機的暫存目錄，約 1 小時內清除。
- Live LLM 的回覆仍是模型產生的文字。每次呼叫都附上本任務的工具紀錄，實測後模型不再把之前任務的修改說成這次做的，但不保證每次都正確。判斷實際做了什麼，看回覆下方的「Recorded from this task's tool calls」或 Tool Call Log。`python3` 執行的程式也可能改檔案，紀錄只列出指令，不列出檔案。
- Gemini 免費方案送出的內容可能被 Google 用於改善產品，只能使用專案內建的範例程式。
