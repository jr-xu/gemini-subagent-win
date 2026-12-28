# gemini-bus · Windows 本机命令队列

在 Gemini Desktop Task Mode 中，用原生文件工具读取、搜索和编辑项目。需要执行测试、构建、Git 命令或脚本时，使用纯文件队列。后台以当前 Windows 用户的权限执行请求，只提交已获授权的操作。

以下示例使用项目通道。在中央通道中，将 `.gemini-bus/` 替换为本目录 `bus/`，例如写入 `in/<unique_id>.json`，读取 `out/<unique_id>.json`。`cwd` 必须是目标项目的本机绝对路径。

## 提交请求

1. 先检查 `.gemini-bus/state.json` 中的 `worker_alive` 和 `heartbeat_at`。新项目请先在安装目录运行 `gemini-bus.cmd attach <目录>`，等待后台接入。接入前已有的请求会被隔离，回执为 `preexisting_request_quarantined`。
2. 每次生成全局唯一的 `<unique_id>`，例如时间戳加随机后缀。ID 须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`，不能以点结尾或使用 Windows 保留设备名。文件名和 JSON 中的 `id` 要一致。
3. 用 `write_to_file` 将一个 UTF-8 JSON 对象写入 `.gemini-bus/in/<unique_id>.json`。替换示例中的占位符，`cmd` 和 `script` 二选一。

```json
{"id":"<unique_id>","cwd":"E:/my-project","cmd":"git status --short"}
```

```json
{"id":"<unique_id>","cwd":"E:/my-project","engine":"python","script":"print('你好')","timeout":120}
```

命令默认使用 PowerShell（`"shell":"pwsh"`），也可指定 `"shell":"cmd"`。脚本的 `engine` 可选 `python`、`node` 或 `powershell`。两种请求都可指定 `timeout`（整数秒）和 `env`（字符串键值对象）。

## 查看、取消与恢复

- 等待 1–2 秒，用 `view_file` 读取 `.gemini-bus/out/<unique_id>.json`。尚无结果、`pending` 或 `running` 时稍后再读同一文件。重连后先查 `.gemini-bus/state.json`。
- 出错或摘要截断时，按 `next_read` 读取 `.gemini-bus/logs/<unique_id>.log`。也可在安装目录运行 `gemini-bus.cmd logs <unique_id> --start 80 --end 140`，或用 `--cursor b:0:1 --json` 获取 `next_cursor` 续读。不要为了查看输出重跑命令。
- 取消时将 `{"action":"cancel","id":"<unique_id>"}` 写入 `.gemini-bus/in/cancel-<unique_id>.json`，再查原任务的结果文件。
- 仅在重试完全相同的请求时沿用原 ID。更改命令、脚本、目录、环境或超时会触发 `request_id_conflict`。冲突回执写入 `.gemini-bus/out/<unique_id>-conflict.json`，ID 超过 55 个字符时使用 `.gemini-bus/out/<unique_id前55字符>-conflict.json`。若该名称已被任务占用，改用 `out/err-<随机串>.json`。原结果保持不变，请换新 ID 提交。
- 收到 `workspace_quarantined` 时，请用户确认没有残留进程，再运行 `gemini-bus.cmd unlock "<目录>"`。
