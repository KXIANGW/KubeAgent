# Coding agent 交接

給使用 Codex 或 Claude Code 繼續開發的組員。Codex 讀根目錄的 `AGENTS.md`，Claude Code 讀 `CLAUDE.md`（內容引用 `AGENTS.md`）。兩者共用同一份規格、計畫與進度，不另外寫一套。

| 文件 | 用途 |
|---|---|
| [AGENTS.md](../../AGENTS.md) | 範圍、截止日、不可變更的技術決策、Git 與安全規則 |
| [CLAUDE.md](../../CLAUDE.md) | Claude Code 入口 |
| [PROJECT_SPEC.md](../design/PROJECT_SPEC.md) | 系統規格 |
| [IMPLEMENTATION_PLAN.md](../design/IMPLEMENTATION_PLAN.md) | 階段、驗收條件、commit 範例 |
| [PROGRESS.md](PROGRESS.md) | 實際進度、測試結果、blocker、下一步 |

同一時間只讓一個 agent 修改同一個工作目錄、操作同一個測試叢集。要平行開發，各自使用不同的 branch / worktree 與 cluster。

## 接手 prompt

```text
接續 KubeAgent 的現有實作。先閱讀 AGENTS.md、docs/design/PROJECT_SPEC.md、docs/design/IMPLEMENTATION_PLAN.md、docs/project/PROGRESS.md，再檢查 git branch、status、近期 commits 與既有測試。保留其他人未提交的修改，依 AGENTS.md 的截止日與優先序，從第一個尚未驗收的項目繼續，不重做已完成的工作。每完成一個主要方向並驗證通過後，更新 PROGRESS，以 add: 或 feat: 開頭的精簡英文 message 建立本地 commit（不得包含 AI 共編紀錄），不要 push。
```
