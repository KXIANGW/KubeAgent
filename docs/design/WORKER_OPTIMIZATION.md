# Worker 執行容量的後續設計

2026-12-09 使用者選定方案一（Warm Pool），併入目標架構於 branch `feat/target-architecture` 實作（[PROJECT_SPEC §15.2](PROJECT_SPEC.md#152-sandbox-poolwarm-pool)、IMPLEMENTATION_PLAN T1）；方案二不採用。以下為當初的評估。

這兩個方案屬於 P8 延後評估項目。等主要功能與 Demo 驗收穩定後，再依實測決定是否採納。比較基準是目前按需建立乾淨 gVisor Pod 的設計。KubeAgent 以 PostgreSQL 的 slot 限制執行容量，並從已提交的 LangGraph checkpoint 與 RustFS workspace archive 接續 Actor。[現行分配與容量規格](PROJECT_SPEC.md#6-persistence-and-scheduling-model)

## 方案一　預建乾淨 Pod（Warm Pool）

Controller 可先維持少量已 Ready、從未分配給 Actor 的 gVisor Pod。FIFO 隊首取得 slot 時，原子地認領一個備用 Pod，核對 Pod UID、assignment 與 epoch，再還原 workspace。Suspend 時驗證已提交的 recovery point，回收該 Actor 用過的 Pod。Controller 在有剩餘容量時補建備用 Pod，池空時走現行按需建立流程。

- 池中有可用 Pod 時，可把 **Pod 啟動移出請求路徑**，並沿用每個 Actor 獨占乾淨 Pod 的隔離與故障範圍。Workspace 的下載、驗證與還原，以及 FIFO 容量排隊仍會計入等待。
- **備用 Pod 要計入現行容量上限**，建立中、執行中、回收中及清理狀態未確認的 Pod 也要計入。同一個 Pod 在狀態轉換時只計一次。已達上限時等容量釋放再補池。啟動核對須能辨認從未分配的備用 Pod，對 ownership 或清理狀態不明的 Pod 採 fail closed。
- **優先做小型 PoC**，例如維持 1 個備用 Pod，評估首次分配與 Resume 的延遲改善。若備用池命中率低、閒置成本偏高，或等待主要來自 slot 排隊及 archive 還原，維持按需方案。

## 方案二　常駐 Worker＋獨立 Actor sandbox

保留常駐 Worker Pod 作為執行宿主。Actor 取得容量後，由 Worker 建立該次分配專用的 gVisor sandbox 與可寫工作區，再還原 workspace。Actor 在 Running 和 Idle 時持有使用權。Suspend 時驗證已提交的 recovery point，銷毀該 Actor 的 sandbox 並確認停止後釋放使用權。Worker Pod 繼續常駐，下一位 Actor 取得的是另一個獨立 sandbox。Workflow 仍由可信 Runner 接續。[Agent Substrate 架構參考](https://ate.dev/docs/concepts/architecture/)

- Worker 有可用容量時，Actor 的首次分配與 Resume 可以**省去建立 Kubernetes Pod 的等待**。如果一個 Worker 可承載多個獨立 sandbox，則有機會在大量 Actor 頻繁切換時降低 Pod 數量和啟動負擔。[Substrate Worker 容量](https://ate.dev/docs/reference/api-guide/#worker-capacity-spectemplateresources)
- **需建立管理個別 sandbox 的執行層**，並驗證 kind 上的 gVisor、檔案與網路隔離、每個 sandbox 的資源限制及最小權限。Pod UID 識別宿主，分配還須有獨立 sandbox 身分、assignment 與 epoch。Worker 或 Node 故障可能同時影響多個 Actor，且停止狀態未確認時須保留相關容量。[Substrate Worker 故障與驅逐](https://ate.dev/docs/reference/api-guide/#eviction)
- 當實測顯示 **Kubernetes Pod 建立量限制喚醒吞吐**，或暫態 sandbox 的數量已成為節點容量瓶頸，再評估此架構。先驗證同一 Worker 依序服務兩個 Actor 時具備獨立隔離，通過後才驗證同 Worker 並行、資源競爭與故障恢復。此方案沿用自製 Runtime Controller 與應用層 recovery point。[專案技術規格](PROJECT_SPEC.md#1-目標與非目標)

## 採納時的比較與驗收

目前在 kind + gVisor 的 deterministic workload 中，Suspend 後從任務接受到開始的中位數為 1 MiB workspace **1.13 秒**、10 MiB **1.91 秒**。兩組 Pod Ready 都約 **0.79 秒**，workspace 還原分別約 **0.32 秒**、**1.09 秒**。這是按需方案的基準，兩個候選方案的效能與資源成本仍待 PoC。[實驗結果](../../experiments/results/SUMMARY.md#2-warm-vs-suspended-actor-median-of-3-per-cell)

1. **效率與成本**。用同一叢集、image、workload、Actor 數與 slot 上限重測，涵蓋稀疏請求與集中喚醒。分開記錄 FIFO 排隊、Pod 或 sandbox 啟動、archive 還原，以及任務接受至開始的 p50 與 p95。另記錄任務吞吐量、成功率、Pod-seconds，以及可量到的 CPU、記憶體用量和資源 requests。Warm Pool 記錄備用命中率，常駐 Worker 記錄每個 Worker 的同時執行數與資源占用。
2. **一致性與隔離**。驗證跨 Actor 無法取得前一位的 workspace、暫存檔或程序。故障注入時驗證舊 assignment 無法執行或提交結果，且從配對的 recovery point 恢復後，workspace 雜湊、對話及確定性測試結果一致。FIFO、容量上限與未確認清理時的 quarantine 都須通過。[復原與 fencing 規格](PROJECT_SPEC.md#9-fault-detection-recovery-and-fencing)
3. **決策順序**。先以現行方案量出實際瓶頸。若目標是縮短小工作區的首次分配與 Resume，先做 Warm Pool。若目標是提高大量 Actor 的吞吐及密度，而且 Warm Pool 在相同資源預算下仍不足，再評估常駐 Worker。以實測效能、閒置成本與故障影響範圍決定是否採納。
