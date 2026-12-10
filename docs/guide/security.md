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
| 憑證 | 不掛 ServiceAccount token、不注入 service 環境變數、不掛 hostPath；DB、S3、LLM key 只在可信的 app（主機模式的程序，或 `kubeagent-system` 中的角色 Pod） |
| 網路 | `kubeagent-sandbox` namespace 預設拒絕所有 ingress / egress |
| 資源 | CPU 1、記憶體 512Mi、ephemeral storage 160Mi |
| 生命週期 | 每個 Actor 一個 Pod，回收後刪除，不重複使用 |

驗證方式：`tests/integration/test_p6b_security.py`。網路限制先從可信 namespace 證明目標確實連得到，再證明 sandbox 內連不到；結果記錄在 [PROGRESS.md](../project/PROGRESS.md) 的 P6b 段落。

## 已知限制

- 主機模式（`make serve`）使用專案的 kube context，等於叢集管理員權限。部署進叢集時，三個角色各有最小 RBAC：api 沒有 K8s 權限；coordinator 只能管理 sandbox namespace 的 Pod、列出 Node Lease、調整 brain 的副本數；brain 只有 sandbox namespace 的 `pods get` 與 `pods/exec`（工具通道），並持有 PostgreSQL、RustFS 與 LLM 憑證。
- 登入只是 demo 等級：固定帳號、scrypt 雜湊、隨機 bearer token。
- 對外公開時（Cloudflare Tunnel，見 setup.md），任何人都能看到登入頁面（`/docs`、`/openapi.json` 已關閉）；只有持有帳號的人能執行程式碼。app 本身不限制登入嘗試次數，暴力破解與流量攻擊的防護交給 Cloudflare（WAF、Bot Fight Mode、rate limiting 規則）。api 只接受 cloudflared 的連線（NetworkPolicy），外部流量一定經過 Cloudflare。LLM 用量只有每分鐘請求數的限制，沒有總量上限。
- 只會還原已提交的 recovery point：最後一個工具步驟之後的工作需要重做；記憶體、process、背景程式不保存。
- 單一 coordinator，沒有 HA；啟動時的 reconcile 很簡化，遇到不明的 Pod 或 slot 會隔離（quarantine），不會重用。brain 可有 1 到 2 個副本，失聯時靠 job 租約（預設 30 秒）偵測。
- 節點故障有兩條判定路徑，都要求 Node Lease 過期且 API 可連線：一是 probe 連續失敗；二是該 Node 上有已被 fence 的 slot（sandbox 失聯或 brain 租約過期後）正等待刪除確認（kind worker 被 pause 時約 27 秒）。不處理任意的網路分割。被強制刪除的 Pod 物件，controller 會視為已經停止。
- Workspace 沒有「還原到之前某一步」的功能；誤刪的檔案無法從 UI 救回。
- 檔案面板讀取的是最後提交的 recovery point：agent 執行中看到的是上一個步驟的狀態。寫入（編輯、上傳）跟任務一樣由 Actor 在自己的 sandbox 執行，路徑限制在 `/workspace` 內，單檔最大 1 MiB、一次最多 20 個檔案，並受 workspace 總大小與檔案數上限限制。Actor 已 suspend 時，存檔會先取得 slot 並恢復 sandbox。下載的檔案會暫存在主機的暫存目錄，約 1 小時內清除。
- Live LLM 的回覆仍是模型產生的文字。每次呼叫都附上本任務的工具紀錄，實測後模型不再把之前任務的修改說成這次做的，但不保證每次都正確。判斷實際做了什麼，看回覆下方的「Recorded from this task's tool calls」或 Tool Call Log。`python3` 執行的程式也可能改檔案，紀錄只列出指令，不列出檔案。
- Gemini 免費方案送出的內容可能被 Google 用於改善產品，只能使用專案內建的範例程式。
- 同一個資料庫只允許一個 coordinator（`make serve`、`make coordinator` 或叢集內 Deployment），啟動時以 PostgreSQL advisory lock 檢查；`reset-demo` 也要取得同一把鎖。取得後不再檢查：PostgreSQL 重啟或鎖的連線中斷時鎖會釋放，此時若再啟動第二個 coordinator，它的啟動核對可能刪除第一個仍在使用的 Pod。PostgreSQL 重啟後請先停止再重啟 coordinator。
- sandbox 操作以 Pod 名稱加上 epoch fencing 識別，每次 exec 前不比對 Pod UID（UID 在建立、租用、刪除時核對）。Pod 名稱含 epoch 或隨機字尾，controller 不會建立同名的替代 Pod；若有人手動建立同名 Pod，在 monitor fence 之前，工具、檔案寫入與備份可能作用在該 Pod 上。
- brain 的 job 租約只代表程序仍在續約，不代表任務有進展：卡住的任務靠工具 timeout、LLM timeout 與步數上限結束。brain 租約到期後，要等 coordinator 下一輪掃描並取得 Actor 的鎖才會 fence；提交 recovery point 時只核對 epoch，所以舊 brain 在這段時間仍可能提交同一 epoch 的 recovery point（內容是該 Pod 的一致狀態）。
- 檔案面板的寫入若已寫進 sandbox，但提交 recovery point 時資料庫發生錯誤，存檔任務會失敗，Actor 回到 IDLE 並保留同一個 Pod。下一個在該 Pod 上成功的任務會把這些檔案一起提交，之後即可被恢復；UI 顯示「失敗」的存檔可能因此保留下來。
- UI 下載的檔案由 Gradio 暫存並以難以猜測的 URL 提供，任何能連到 UI 且取得 URL 的人都能下載，不再檢查登入。主機模式只監聽 127.0.0.1；叢集模式的 api 監聽 0.0.0.0，NetworkPolicy 只允許 cloudflared 與 kubelet probe 連線，經 port-forward 或 Cloudflare Tunnel 對外；對外公開時，取得 URL 的人即可下載。下載前的暫存檔在下一次下載時清除，Gradio 的快取約 1 小時清除，最後一次下載的檔案可能保留更久。
- 叢集模式下 api 與 brain 使用同一組 RustFS 憑證（可讀寫），api 啟動時也會執行 schema migration。
- 閒置逾時與新任務競爭時，Actor 可能在新任務剛結束後就被 suspend（狀態已提交，不會遺失，只是下一次要重新分配）。
- 恢復流程分成兩筆交易（先 fence，刪除舊 Pod 後再釋放 slot 並重新排隊）。若 PostgreSQL 恰好在兩者之間中斷，Actor 會停在 RECOVERING，要重啟 coordinator，由啟動核對接手。
- restore 會驗證 workspace archive（存在、checksum、格式），但不另外確認對應的 LangGraph checkpoint 仍在資料庫中；recovery point 與 checkpoint 在同一個資料庫，不會單獨刪除。
- 叢集部署前，部署腳本會檢查 sandbox namespace 是否為 Pod Security restricted，並有一條 default-deny NetworkPolicy。這只是基本檢查；實際的網路隔離以 `tests/integration/test_p6b_security.py` 的真實探測驗證。
