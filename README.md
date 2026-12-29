# gemini-subagent-win · Windows Gemini 子代理与本机命令总线

CLI 和 MCP 仅通过已登录的 **Gemini Desktop 主实例** 使用 **Task Mode**。`dock run` 必须传 `--cwd`，MCP 工具 `gemini_run_task` 必须传 `cwd`，两者都需要本机项目的绝对路径。

`gemini-bus` 提供纯文件命令队列。Gemini 用原生文件工具读写项目，需要运行测试、构建或 Git 命令时，再把 JSON 请求写入项目的 `.gemini-bus/`。总线用当前 Windows 用户的权限运行命令，只挂载可信项目。

## 快速开始

1. 准备 Windows、Python 3.11+ 和 Gemini Desktop。无需安装第三方 Python 包。打开 Gemini Desktop 主窗口并登录。
2. 双击 [一键启用.cmd](./一键启用.cmd)，安装当前用户的登录自启项、启动命令总线并执行体检。
3. 在安装目录的 PowerShell 中执行以下命令。把 `<project-dir>` 换成实际项目绝对路径。

```powershell
.\gemini-bus.cmd attach "<project-dir>"
.\gemini-bus.cmd dock status --json
.\gemini-bus.cmd dock run "阅读 README，列出测试步骤和依赖" --cwd "<project-dir>" --json
```

4. 若返回 `needs_approval`，打开 `conversation_url` 对应的对话，核对目录后手动点击「允许」。若返回 `needs_login`，请在主窗口完成登录。窗口最小化或仍在加载时，先展开窗口再查状态。 若错误码为 `window_blocked_by_approval`，请先打开 `blocked_url` 处理另一个标签页的授权请求，再重试当前任务。

**项目接入和桌面授权是两个步骤。** `gemini-bus.cmd attach <dir>` 会登记项目、创建 `.gemini-bus/` 并报告当前授权状态。也可以把一个或多个文件夹拖到 [一键启用.cmd](./一键启用.cmd) 上。后台只监听中央通道和已登记项目，不扫描其他目录。`mounted_folders` 列出 Gemini Desktop 已授权的目录，`bus_worker_alive` 表示命令总线是否运行。

`dock run` 会自动启动未运行的命令总线后台并接入项目。Gemini Desktop 安装在其他位置时，可将 `GEMINI_DESKTOP_EXE` 设为 `Gemini.exe` 的完整路径。

运行 `.\gemini-bus.cmd doctor` 可检查 Python 等工具、后台、数据库、目录权限、主实例、MCP 注册与 Gemini Desktop 本地 skill 防递归扫描。双击 [一键停用.cmd](./一键停用.cmd) 可停止总线并移除登录自启项，Gemini Desktop 保持打开。

## Task Mode 与会话

提交任务时，程序通过 Windows UI 自动化操作主窗口。每个任务的指令和答复分别放在 `<cwd>/.gemini-bus/dock/<task_id>/prompt.md` 和 `result.md`。新会话对已授权目录会自动通过 `folder-chip` 绑定工作区；超过 6,000 字符的提示词在确认绑定后发送轻量指针令 Gemini 直接读取 `prompt.md`（未绑定时自动回退发送完整正文）。不同对话可以并发等待结果，默认模型 `neon`，默认等待 300 秒。`result.md` 支持增量追加，严格仅在连续两次轮询内容稳定且末行为独立 `DONE` 时判定完成（无 UIA 聊天文本兜底）；若尚未创建 `result.md` 或已写入非空内容但尚未写 `DONE` 且界面空闲，程序会自动在同一会话中催促落盘/续写（连续无进展最多 2 次、有字节增长时累计最多 8 次，且对持续产出 `result.md` 或 `.gemini-bus/out/` 回执的活跃任务在不超 `max_timeout` 前提下自动有界顺延；仍缺失则标记 `missing_done_marker` 并支持后续迟到 `DONE` 自动对账且标记 `reconciled: true`）。已绑定目录按 75 秒/90 秒低频巡检并结合 `.gemini-bus/out/` 新回执及 `result.md` 活跃增长做有上限节流（未绑定仍按 15 秒/25 秒快速探查授权）。

```powershell
.\gemini-bus.cmd dock run "检查构建失败的原因" --cwd "<project-dir>" --timeout 300 --json
.\gemini-bus.cmd dock sessions --limit 10
.\gemini-bus.cmd dock followup "<session_id>" "给出最小修复方案" --json
.\gemini-bus.cmd dock task-status "<task_id>" --json
.\gemini-bus.cmd dock wait "<task_id_1>" "<task_id_2>" --timeout 900 --json
.\gemini-bus.cmd dock cancel "<task_id>"
.\gemini-bus.cmd dock diagnose-uia --json
.\gemini-bus.cmd dock smoke --json
```

`dock run` 默认新建会话，`--new-chat` 强制新开独立对话，`--session-id` 可继续已有会话，均需提供 `--cwd`。`followup` 沿用会话的项目目录和模型。两者都支持按次指定模型、`--timeout`（秒）、`--omit-reply`（省略 `reply_text` 仅返摘要与 `result_path`）、`--detach`（拉起单任务短命后台子进程约 5 秒快返 `task_id`，供无 MCP 代理配合 `dock wait` 并发扇出）和 `--json`。运行 `.\gemini-bus.cmd dock run --help` 查看完整选项。 `dock task-status <task_id>` 查询进度和结果；`dock wait <task_id...> [--any] [--timeout 900] --json` 用于零 token 后台等待异步任务到达终态并自动对账（省略 `reply_text`），`--interval` 设置本地轮询间隔（秒，默认 5）。省略 `dock cancel` 的任务 ID 只会列出活动任务。`dock diagnose-uia --json` 用于只读诊断主窗口的 UIA 文档与控件地标结构，不修改界面，也不输出对话或草稿正文；`dock smoke --json` 执行非破坏性真机冒烟体检（汇总状态与地标，不新建或发送对话；附加 `--test-cloak` 可额外验证一次无损隐身借用/恢复往返）。

`dock run` 和 `dock followup` 都支持用 `--prompt-file <path>` 读取 UTF-8 文件，或用 `--prompt-file -` 从标准输入读取 UTF-8 文本。使用该选项时，省略命令行中的提示词。

```powershell
.\gemini-bus.cmd dock run --prompt-file .\prompt.md --cwd "<project-dir>" --json
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
'解释 "a & b" 的含义' | .\gemini-bus.cmd dock followup "<session_id>" --prompt-file -
```

提示词含引号、多行代码或 `&`、`|`、`<`、`>`、`^`、`%VAR%` 等特殊字符时，请用 `--prompt-file` 文件或标准输入，避免 `gemini-bus.cmd` 再次解析原文。同理，向 `attach`、`detach`、`unlock` 或 `logs --search` 传入含 `&`、`|`、`<`、`>`、`^`、`%VAR%` 或引号的路径（例如 `<path-with-&>`）和搜索词时，`attach` 可改用 `GEMINI_BUS_ATTACH_DIR` 配合 `--from-env`（或将目录拖放到 [一键启用.cmd](./一键启用.cmd)），其余子命令及自动化调用请直接运行 `python.exe -I -B -X utf8 gemini_bus\run.py ...` 绕过 `cmd.exe` 解析。

## MCP 接入

运行 `.\gemini-bus.cmd setup-agent`（支持 `--client antigravity|claude|cursor`、`--mcp-config`、`--skill-dir`、`--dry-run`）可安全合并客户端 MCP 配置并同步 `SKILL.md`（保留其他服务并拒绝写入 Gemini Desktop 本地 skill 目录）；也可手动将以下配置合并到 Antigravity 的 `mcp_config.json`，按实际安装位置替换 `<install-dir>`，保存后刷新 MCP。`doctor` 输出中的 `mcp_config_file` 指出配置文件位置。

```json
{
  "mcpServers": {
    "gemini-subagent": {
      "command": "<install-dir>/gemini-subagent-mcp.cmd",
      "args": []
    }
  }
}
```

[gemini-subagent-mcp.cmd](./gemini-subagent-mcp.cmd) 调用 [gemini-bus.cmd](./gemini-bus.cmd) 的 `mcp` 子命令。启动器从 uv 和 PATH 查找 Python 3.11+，解释器探测不读取 MCP 输入，标准输出仅传输协议消息。

如需固定解释器版本，可将 `command` 改为本机 `python.exe` 的绝对路径，`args` 改为 `["-I", "-B", "-u", "-X", "utf8", "<install-dir>/gemini_bus/run.py", "mcp"]`，并按实际位置调整入口路径。

调用 `gemini_run_task` 与 `gemini_followup` 均为快速返回（提交后立即返回 `status: "running"`、`task_id`、`session_id`、`conversation_url`、`result_path`，由当前 MCP 服务后台监听，轮询期间需保持 MCP 服务运行）。需要等待时通过 `gemini_task_status` 传入 `wait_seconds`（0–165 秒）长轮询，或使用 CLI `dock wait` 零 token 等待。示例参数如下。

```json
{"prompt":"检查构建失败的原因","cwd":"<project-dir>","timeout":300,"model":"neon"}
```

| 工具 | 用途 |
| --- | --- |
| `gemini_run_task` | 在指定项目提交任务并快速返回，模型可选 `neon`、`carbon`、`helium` 或 `auto`，支持 `host_commands` 与 `request_id` 幂等重放 |
| `gemini_followup` | 给出 `session_id` 和 `prompt`，在同一会话中追问并快速返回 |
| `gemini_task_status` | 按 `task_id` 查询状态、`stop_confirmed`、进度（活跃态 `result_bytes`，非成功终态 `result_bytes` + `result_has_done`）与会话信息，支持 `wait_seconds`（0–165 秒）单次有界长轮询，并自动对账 `queued`/`running`/`needs_approval`/`timed_out`、未确认 `cancelled`、疑似发送失败/`missing_done_marker` 及被回收的 `interrupted` 任务的 `result.md`。默认省略 `reply_text`（保留摘要和字符数 `reply_chars`），无 shell 需读短结果时可传 `include_reply: true` |
| `gemini_list_sessions` | 列出会话、对话 ID 和 URL |
| `gemini_dock_info` | 检查主实例、登录、目录授权、后台和活动任务 |
| `gemini_cancel_task` | 按 `task_id` 取消任务；省略 `task_id` 不会误杀，仅显式传 `cancel_all: true` 时取消**当前 MCP 服务中的全部活动任务**。CLI 的 `dock cancel` 省略 ID 时只列出活动任务 |

## 纯文件命令队列

也可直接在 Gemini Desktop 的 Task Mode 中使用 [Gemini提示词.txt](./Gemini提示词.txt)。下面的路径相对项目根目录。每条本机命令使用自己的 `<unique_id>`，与上面的 Gemini `task_id` 分开。

1. 显式挂载项目后，先检查 `.gemini-bus/state.json` 中的 `worker_alive` 和 `heartbeat_at`。接入前已有的请求会被隔离，收到 `preexisting_request_quarantined` 后应检查内容并用新 ID 提交。
2. 为每个请求生成全局唯一 ID，例如时间戳加随机后缀，须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`。不能以点结尾或使用 Windows 保留设备名。替换占位符后，用 `write_to_file` 把一个 UTF-8 JSON 对象写入 `.gemini-bus/in/<unique_id>.json`。文件名与 `id` 保持一致，`cwd` 限于本项目或其子目录的绝对路径。
3. 命令和脚本二选一。命令默认使用 PowerShell（`"shell":"pwsh"`），也可指定 `"shell":"cmd"`。脚本的 `engine` 可选 `python`、`node` 或 `powershell`。两者都支持 `timeout`（整数秒）和字符串键值的 `env`。

```json
{"id":"<unique_id>","cwd":"<project-dir>","cmd":"git status --short"}
```

```json
{"id":"<unique_id>","cwd":"<project-dir>","engine":"python","script":"print('你好')","timeout":120}
```

4. 等待 1–2 秒，用 `view_file` 读取 `.gemini-bus/out/<unique_id>.json`。尚未出现或仍在排队、运行时，稍后再读。出错或摘要截断时，按 `next_read` 查看 `.gemini-bus/logs/<unique_id>.log`。日志默认最多落盘 10 MiB。
5. 如需取消，将 `{"action":"cancel","id":"<unique_id>"}` 写入 `.gemini-bus/in/cancel-<unique_id>.json`，再查原任务的结果文件。

仅在重试完全相同的请求时沿用原 ID。更改请求内容会触发 `request_id_conflict`，原回执保持不变。冲突回执通常在 `.gemini-bus/out/<unique_id>-conflict.json`，ID 超过 55 个字符时只取前 55 个字符。请换新 ID 提交。

中央通道使用相同的文件协议，命令总线首次启动时会自动生成 `bus/INSTRUCTIONS.md`。项目通道会尝试在 Git 的 `info/exclude` 中加入 `.gemini-bus/`。取消监听可用 `gemini-bus.cmd detach <dir>`，加 `--remove-files` 会一并删除该项目的通道目录。

## 配置与维护

`state/config.json` 的默认配置如下。用 `attach` 和 `detach` 维护 `attached_projects`。如需限制执行范围，在 `allowed_roots` 中列出可信的本机绝对路径。空列表仍会拒绝系统目录、助手内部目录、网络共享和盘符根目录。

```json
{
  "enabled": true,
  "max_workers": 2,
  "default_timeout": 120,
  "max_timeout": 3600,
  "queue_ttl": 300,
  "max_log_bytes": 10485760,
  "retention_days": 14,
  "retention_min": 50,
  "heartbeat_interval": 15.0,
  "notify": true,
  "notify_min_seconds": 25.0,
  "allowed_roots": [],
  "attached_projects": [],
  "dock_task_timeout": 300
}
```

`dock_task_timeout` 控制 Gemini 任务的默认等待时间，范围为 10–3600 秒。实际等待时间（包括 `--timeout` 指定的值）受 `max_timeout` 限制。`default_timeout` 和 `max_timeout` 控制本机命令的执行时间。`GEMINI_BUS_STATE_DIR` 和 `GEMINI_BUS_CENTRAL_DIR` 可分别覆盖状态目录和中央通道目录。

本机命令通过 SQLite WAL 持久化。同一 Git 工作区串行执行，不同工作区默认最多并行两条命令。重启后，先前仍在运行的任务会标记为 `interrupted`，不会自动重跑。超时或取消时后台使用 Windows Job Object 终止进程树。如果无法确认进程已退出，后台会隔离该工作区。先用 `unlock` 查看隔离列表，确认没有残留进程后再指定目录解锁。

```powershell
.\gemini-bus.cmd doctor --strict --json
.\gemini-bus.cmd status --limit 10
.\gemini-bus.cmd logs "<unique_id>" --start 80 --end 140
.\gemini-bus.cmd logs "<unique_id>" --cursor b:0:1 --json
.\gemini-bus.cmd cancel "<unique_id>"
.\gemini-bus.cmd unlock
.\gemini-bus.cmd unlock "<project-dir>"
.\gemini-bus.cmd refresh-env
.\gemini-bus.cmd clean --dry-run
```

`start`、`stop` 和 `restart` 管理命令总线进程。`install-startup` 和 `uninstall-startup` 通过当前用户注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`（直接静默调用 `pythonw.exe`，不依赖 VBScript/WSH）管理登录自启；若安装目录或 `pythonw.exe`（及其所在目录）ACL 过宽，`install-startup` 默认拒绝安装并输出修复建议（确认仅单用户使用时可附加 `--force` 强制覆盖）。使用 `.\gemini-bus.cmd --help` 查看全部命令。

在项目根目录运行 `python -B -m unittest discover -s tests` 执行单元测试，或运行 `python -B -X utf8 scripts/verify.py` 一键执行仓库规范检查、`py_compile`、64 位 C# Helper 编译与全量测试；提交前可执行 `maxwell check --strict` 检查文档、磁盘与 Python AST/DAG 防熵增门禁（规则见 [maxwell.toml](./maxwell.toml) 与 [doc/ARCHITECTURE.md](./doc/ARCHITECTURE.md)）。
