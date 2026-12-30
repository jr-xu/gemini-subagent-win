# 架构

`gemini-subagent-win` 零第三方 Python 依赖（仅 Python 3.11+ 标准库 + Windows 内置 64 位 `.NET csc.exe` UIA Helper）。仓内模块严格按有向无环图自底向上依赖，具体边受 `maxwell.toml` 的 `[code.dag]` 约束。

| 层 | 模块 | 直接仓内依赖 | 职责 |
|---|---|---|---|
| L0 | `gemini_bus`, `config` | 无 | 版本元数据、配置/原子 IO、Windows 工具链探测、ACL 与路径守卫 |
| L1 | `db`, `logs`, `notify`, `shims`, `startup`, `dock_uia_win32` | `config` | SQLite WAL 状态库、日志清洗与游标读取、桌面通知、队列通道同步、HKCU 自启、Win32 窗口与 Helper 缓存 |
| L2 | `executor`, `dock_uia`（含 `dock_uia_*.cs`） | `config`, `logs` / `dock_uia_win32` | Job Object 进程树执行与流式日志；主实例 UIA 驱动与无损隐身借用 |
| L3 | `dock`, `worker`, `mcp_server` | L0–L2（`mcp_server` 经 `dock`） | Task Mode 任务调度与文件交接；单实例多通道后台总线；stdio JSON-RPC 2.0 MCP 服务 |
| L4 | `cli`, `run`, `__main__` | L0–L3（入口层委托 `cli`） | 统一 CLI、诊断/体检与隔离入口（`gemini-bus.cmd`、`gemini-subagent-mcp.cmd`） |

## 主链路与数据流

1. **Task Mode 子代理链路**：`cli` 或 `mcp_server` 调用 `dock`，确保命令总线存活并同步项目 `.gemini-bus/` 通道，写入 `dock/<task_id>/prompt.md` 后经 `dock_uia` 短暂借用主实例提交并恢复原界面，再并发轮询 `result.md` 直到稳定且以独立 `DONE` 结尾（空闲缺失时自动续推）。
2. **纯文件命令总线链路**：`worker` 轮询中央 `bus/in/` 与各已接入项目 `.gemini-bus/in/`，经 `db` 按工作区串行排队持久化，交由 `executor` 在 Job Object 中执行并流式写日志，最后原子发布 `out/<id>.json` 与 `state.json`。
3. **验证与防熵增闸门**：`scripts/verify.py` 负责编码规范、`py_compile`、`csc.exe /warnaserror+` 与全量 `unittest`；`maxwell` 通过 `maxwell.toml`、`.maxwell_baseline.json` 与 `reference-transaction` 钩子守护文档、磁盘、AST/DAG 与主分支变更。
