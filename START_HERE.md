# KubeAgent — 開發交接使用方式

本資料包提供 KubeAgent v2.1 的 Agent 開發規範、架構技術規格與實作階段計畫；不是已完成的程式專案。先放入你遠端的 KubeAgent repository 根目錄，保持相對路徑。

```text
KubeAgent/
├── AGENTS.md
├── CLAUDE.md
├── START_HERE.md
└── docs/
    ├── PROJECT_SPEC.md
    ├── IMPLEMENTATION_PLAN.md
    └── PROGRESS.md
```

若已有同名檔案，先比較再合併，避免覆蓋其他規則。Codex 使用根目錄 `AGENTS.md`，Claude Code 使用 `CLAUDE.md` 並讀取共同規範。兩者共用同一份實作計畫與進度文件，不需要各寫一套規格。

## 第一次啟動 Prompt（Codex / Claude Code 皆可）

```text
請在目前 KubeAgent repository 中開始實作本專題。先完整閱讀 AGENTS.md、CLAUDE.md、docs/PROJECT_SPEC.md、docs/IMPLEMENTATION_PLAN.md 與 docs/PROGRESS.md，並檢查 git status、git log 與遠端開發環境。

本專題以 Kubernetes Runtime、Actor lifecycle、Sandbox Isolation、State Management、Fault Recovery 為核心，不要擴張 Coding Agent 或前端。Demo 目標 2026-12-10，建議 12/09 功能凍結；先完成端到端 core MVP，再補 Node pause recovery 與其他強化。依實作計畫先驗證主機及 Docker 權限，gVisor 用專案目錄 bundle + kind extraMounts；若有權限 blocker，記錄並繼續獨立工作，不擅自修改 host。P4a exact-ID PoC 60 分鐘未通過可採 SPEC §8.4 JSONB 備案，仍需配對 committed workflow/workspace。

每完成一個主要方向，必須執行驗收與 regression tests、更新 docs/PROGRESS.md，然後使用 add: 或 feat: 開頭的精簡英文 commit message 建立一次本地 git commit。不准等所有功能完成才 commit，不要自動 push，也不要覆蓋既有修改或提交 secrets。請回報實際測試結果、commit、blocker 與下一步，並按階段繼續。不得將未驗證功能標成完成。
```

## 換另一個 Agent 接手時的 Prompt

```text
接續 KubeAgent 的現有實作。請先閱讀 AGENTS.md、docs/PROJECT_SPEC.md、docs/IMPLEMENTATION_PLAN.md、docs/PROGRESS.md，再檢查 Git branch、status、近期 commits 及既有測試。保留其他 Agent/使用者的未提交內容，依 Deadline 優先序從第一個尚未驗收的核心階段繼續，不要重複已完成的工作。每完成一個主要方向且驗證通過後，更新 PROGRESS，使用 add: 或 feat: 開頭的精簡英文 message 建立本地 commit，禁止自行 push。
```

## 文件分工

| File | Role |
|---|---|
| AGENTS.md | 核心約束、Git workflow、安全與交接規則 |
| CLAUDE.md | Claude Code 入口，引用共同規範 |
| docs/PROJECT_SPEC.md | 完整系統規格、架構圖、資料模型、接口、測試、安全與恢復設計 |
| docs/IMPLEMENTATION_PLAN.md | 階段順序、任務、驗收、commit message 範例 |
| docs/PROGRESS.md | 實際開發進度、測試、blockers、下一步 |

建議同一時間由一個 Agent 修改同一工作樹及測試叢集；若平行開發，需由組員另行規劃獨立 branch/worktree 與 cluster，不能直接共享未隔離的操作環境。
