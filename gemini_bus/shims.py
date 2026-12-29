"""Initialize file queue channels and publish their instructions."""
from __future__ import annotations

from contextlib import ExitStack, suppress
import os
from pathlib import Path
import re
import secrets
import stat

from . import config as _config_mod
from .config import (
    CHANNEL_SUBDIR,
    _check_reparse_targets_safe,
    _denied_roots,
    _is_local_nonroot_path,
    _is_real_dir,
    _strip_extended_prefix,
    atomic_write_pinned,
    ensure_real_dir,
    is_inbound_request_filename,
    is_name_surrogate_reparse,
    is_valid_task_id,
    load_config,
    pin_dir_handles,
    read_small_file,
    retry_fs,
    utc_now,
)


def render_instructions(is_project_channel: bool = False) -> str:
    location = (
        '以下路径相对项目根目录。`cwd` 必须是本项目根目录或其子目录的本机绝对路径。'
        if is_project_channel else
        '以下示例使用项目通道。在中央通道中，将 `.gemini-bus/` 替换为本目录 `bus/`，'
        '例如写入 `in/<unique_id>.json`，读取 `out/<unique_id>.json`。`cwd` 必须是目标项目的本机绝对路径。'
    )
    return f"""# gemini-bus · Windows 本机命令队列

在 Gemini Desktop Task Mode 中，用原生文件工具读取、搜索和编辑项目。需要执行测试、构建、Git 命令或脚本时，使用纯文件队列。后台以当前 Windows 用户的权限执行请求，只提交已获授权的操作。

{location}

## 提交请求

1. 先检查 `.gemini-bus/state.json` 中的 `worker_alive` 和 `heartbeat_at`。新项目请先在安装目录运行 `gemini-bus.cmd attach <目录>`，等待后台接入。接入前已有的请求会被隔离，回执为 `preexisting_request_quarantined`。
2. 每次生成全局唯一的 `<unique_id>`，例如时间戳加随机后缀。ID 须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$`，不能以点结尾或使用 Windows 保留设备名。文件名和 JSON 中的 `id` 要一致。
3. 用 `write_to_file` 将一个 UTF-8 JSON 对象写入 `.gemini-bus/in/<unique_id>.json`。替换示例中的占位符，`cmd` 和 `script` 二选一。

```json
{{"id":"<unique_id>","cwd":"<project-dir>","cmd":"git status --short"}}
```

```json
{{"id":"<unique_id>","cwd":"<project-dir>","engine":"python","script":"print('你好')","timeout":120}}
```

命令默认使用 PowerShell（`"shell":"pwsh"`），也可指定 `"shell":"cmd"`。脚本的 `engine` 可选 `python`、`node` 或 `powershell`。两种请求都可指定 `timeout`（整数秒）和 `env`（字符串键值对象）。

## 查看、取消与恢复

- 等待 1–2 秒，用 `view_file` 读取 `.gemini-bus/out/<unique_id>.json`。尚无结果、`pending` 或 `running` 时稍后再读同一文件。重连后先查 `.gemini-bus/state.json`。
- 出错或摘要截断时，按 `next_read` 读取 `.gemini-bus/logs/<unique_id>.log`。也可在安装目录运行 `gemini-bus.cmd logs <unique_id> --start 80 --end 140`，或用 `--cursor b:0:1 --json` 获取 `next_cursor` 续读。不要为了查看输出重跑命令。
- 取消时将 `{{"action":"cancel","id":"<unique_id>"}}` 写入 `.gemini-bus/in/cancel-<unique_id>.json`，再查原任务的结果文件。
- 仅在重试完全相同的请求时沿用原 ID。更改命令、脚本、目录、环境或超时会触发 `request_id_conflict`。冲突回执写入 `.gemini-bus/out/<unique_id>-conflict.json`，ID 超过 55 个字符时使用 `.gemini-bus/out/<unique_id前55字符>-conflict.json`。若该名称已被任务占用，改用 `out/err-<随机串>.json`。原结果保持不变，请换新 ID 提交。
- 收到 `workspace_quarantined` 时，请用户确认没有残留进程，再运行 `gemini-bus.cmd unlock "<目录>"`。
"""


def _is_project_channel(channel_dir: Path) -> bool:
    if channel_dir.name.casefold() != CHANNEL_SUBDIR.casefold():
        return False
    central = _strip_extended_prefix(_config_mod.CENTRAL_BUS_DIR.resolve(strict=False))
    return _strip_extended_prefix(channel_dir.resolve(strict=False)).casefold() != central.casefold()


def quarantine_preexisting_requests(channel_dir: Path, *, write_receipts: bool = True) -> int:
    """Remove requests present before a project channel was attached, without executing them."""
    if not _is_project_channel(channel_dir):
        return 0
    in_dir = channel_dir / 'in'
    for directory in (channel_dir, in_dir):
        if not os.path.lexists(directory):
            return 0
        st = directory.lstat()
        if is_name_surrogate_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise ValueError(f'目录不能是符号链接或重解析点: {directory}')

    quarantined = 0
    quarantine_dir = None
    with ExitStack() as pins:
        if not pin_dir_handles((channel_dir, in_dir), pins):
            raise ValueError(f'请求目录不安全: {in_dir}')
        for p in in_dir.iterdir():
            if not is_inbound_request_filename(p.name):
                continue
            try:
                st = p.lstat()
            except FileNotFoundError:
                continue
            if is_name_surrogate_reparse(st):
                if stat.S_ISDIR(st.st_mode):
                    try:
                        retry_fs(p.rmdir)  # Remove a junction itself, never its contents.
                    except FileNotFoundError:
                        continue
                else:
                    retry_fs(p.unlink, missing_ok=True)
            elif stat.S_ISDIR(st.st_mode):
                continue
            else:
                if quarantine_dir is None:
                    quarantine_dir = ensure_real_dir(channel_dir / 'quarantined-in')
                    if not pin_dir_handles((quarantine_dir,), pins):
                        raise ValueError(f'隔离目录不安全: {quarantine_dir}')
                if getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_READONLY:
                    with suppress(OSError):
                        os.chmod(p, stat.S_IWRITE)
                try:
                    retry_fs(os.replace, p, quarantine_dir / f'{p.stem}-{secrets.token_hex(4)}.json')
                except FileNotFoundError:
                    continue
                except OSError:
                    retry_fs(p.unlink, missing_ok=True)
            if write_receipts:
                with suppress(OSError, ValueError):
                    out_dir = ensure_real_dir(channel_dir / 'out')
                    reply_id = p.stem if is_valid_task_id(p.stem) else f'err-{secrets.token_hex(6)}'
                    receipt = {
                        'id': reply_id,
                        'status': 'rejected',
                        'error': 'preexisting_request_quarantined',
                        'message': '首次接入项目通道时已隔离预存请求文件，拒绝自动执行，请重新提交新任务。',
                        'updated_at': utc_now(),
                    }
                    candidates = [reply_id, f'{reply_id[:52]}-quarantined']
                    written = False
                    for cand_id in candidates:
                        target = out_dir / f'{cand_id}.json'
                        if os.path.lexists(target):
                            continue
                        receipt['id'] = cand_id
                        try:
                            atomic_write_pinned(target, receipt, pin_dirs=(channel_dir, out_dir), replace=False)
                            written = True
                            break
                        except FileExistsError:
                            continue
                    if not written:
                        for _ in range(5):
                            cand_id = f'{reply_id[:43]}-quarantined-{secrets.token_hex(4)}'
                            target = out_dir / f'{cand_id}.json'
                            receipt['id'] = cand_id
                            try:
                                atomic_write_pinned(target, receipt, pin_dirs=(channel_dir, out_dir), replace=False)
                                break
                            except FileExistsError:
                                continue
            quarantined += 1
    return quarantined


def _is_channel_file(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return not is_name_surrogate_reparse(st) and stat.S_ISREG(st.st_mode)


def sync_channel(channel_dir: Path, *, quarantine_preexisting: bool | None = None) -> Path:
    """Initialize a file queue and refresh its instructions."""
    channel_dir = ensure_real_dir(channel_dir)
    for sub in ('in', 'out', 'logs'):
        ensure_real_dir(channel_dir / sub)
    was_uninitialized = not all(_is_channel_file(channel_dir / name) for name in ('INSTRUCTIONS.md', 'state.json'))
    is_local = _is_project_channel(channel_dir)
    if is_local and (quarantine_preexisting is True or (quarantine_preexisting is None and was_uninitialized)):
        quarantine_preexisting_requests(channel_dir)
    atomic_write_pinned(channel_dir / 'INSTRUCTIONS.md', render_instructions(is_local), pin_dirs=(channel_dir,))
    return channel_dir


def _git_pointer_path(base_dir: Path, raw_pointer: str) -> Path | None:
    raw_pointer = raw_pointer.strip()
    if not raw_pointer or '\0' in raw_pointer or raw_pointer.startswith(('\\', '/')):
        return None
    pointer = Path(raw_pointer)
    if pointer.drive and not pointer.is_absolute():
        return None
    cand = Path(os.path.abspath(base_dir / pointer))
    if not _is_local_nonroot_path(cand) or not _check_reparse_targets_safe(cand)[0]:
        return None
    return cand


def _resolve_safe_git_dir(base_dir: Path, raw_pointer: str) -> Path | None:
    try:
        cand = _git_pointer_path(base_dir, raw_pointer)
        if cand is None or not _is_real_dir(cand):
            return None
        real = Path(_strip_extended_prefix(cand.resolve(strict=True)))
        if not _is_local_nonroot_path(real) or any(real.is_relative_to(p) for p in _denied_roots()):
            return None
        return real
    except (OSError, RuntimeError, ValueError):
        return None


def _owns_linked_git_dir(real_project: Path, linked_git_dir: Path) -> bool:
    if linked_git_dir.is_relative_to(real_project):
        return True

    def points_to(value: str, expected: Path) -> bool:
        path = _git_pointer_path(linked_git_dir, value)
        return path is not None and Path(_strip_extended_prefix(path.resolve(strict=True))) == expected

    with suppress(OSError, RuntimeError, ValueError):
        pointer = read_small_file(linked_git_dir / 'gitdir', 16384).decode('utf-8-sig')
        if points_to(pointer, real_project / '.git'):
            return True
    with suppress(OSError, RuntimeError, ValueError):
        config = read_small_file(linked_git_dir / 'config', 256 * 1024).decode('utf-8-sig')
        in_core = False
        for line in config.splitlines():
            line = line.strip()
            if line.startswith('['):
                in_core = line.casefold() == '[core]'
            elif in_core and (match := re.fullmatch(r'worktree\s*=\s*(.+)', line, re.I)):
                value = match[1]
                if value.startswith('"') and value.endswith('"'):
                    value = value[1:-1]
                return points_to(value, real_project)
    return False


def add_git_exclude(project_dir: Path) -> bool:
    """Add the channel to info/exclude, shared by linked Git worktrees."""
    if not _is_local_nonroot_path(project_dir) or not _check_reparse_targets_safe(project_dir)[0]:
        return False
    git_entry = project_dir / '.git'
    try:
        st = git_entry.lstat()
        if is_name_surrogate_reparse(st):
            return False
        real_project = Path(_strip_extended_prefix(project_dir.resolve(strict=True)))
        if stat.S_ISDIR(st.st_mode):
            git_dir = _resolve_safe_git_dir(project_dir, '.git')
        elif stat.S_ISREG(st.st_mode):
            pointer = read_small_file(git_entry, 16384).decode('utf-8-sig').strip()
            if not pointer.startswith('gitdir:'):
                return False
            linked_git_dir = _resolve_safe_git_dir(project_dir, pointer[len('gitdir:'):])
            if linked_git_dir is None or not _owns_linked_git_dir(real_project, linked_git_dir):
                return False
            git_dir = linked_git_dir
        else:
            return False
        if git_dir is None:
            return False
        common_file = git_dir / 'commondir'
        if os.path.lexists(common_file):
            raw_common = read_small_file(common_file, 16384).decode('utf-8-sig')
            common_dir = _resolve_safe_git_dir(git_dir, raw_common)
            if common_dir is None:
                return False
            if git_dir.is_relative_to(real_project):
                if not common_dir.is_relative_to(real_project):
                    return False
            elif not git_dir.is_relative_to(common_dir):
                return False
            git_dir = common_dir

        cfg = load_config(read_only=True)
        if cfg.get('_config_error'):
            return False
        if cfg.get('allowed_roots'):
            for root in cfg['allowed_roots']:
                with suppress(OSError, RuntimeError, ValueError):
                    root_path = Path(_strip_extended_prefix(root))
                    if not _check_reparse_targets_safe(root_path)[0]:
                        continue
                    if git_dir.is_relative_to(Path(_strip_extended_prefix(root_path.resolve(strict=True)))):
                        break
            else:
                return False

        head = (git_dir / 'HEAD').lstat()
        if is_name_surrogate_reparse(head) or not stat.S_ISREG(head.st_mode):
            return False
        if not _is_real_dir(git_dir / 'objects'):
            return False
        info_dir = ensure_real_dir(git_dir / 'info')
        with ExitStack() as pins:
            if not pin_dir_handles((git_dir, info_dir), pins):
                return False
            exclude = info_dir / 'exclude'
            existing = read_small_file(exclude, limit=256 * 1024) if os.path.lexists(exclude) else b''
            entry = f'{CHANNEL_SUBDIR}/'
            lines = [line.strip() for line in existing.decode('utf-8-sig', errors='replace').splitlines()]
            if entry in lines or CHANNEL_SUBDIR in lines:
                return False
            newline = b'\r\n' if b'\r\n' in existing else b'\n'
            sep = newline if existing and not existing.endswith(b'\n') else b''
            atomic_write_pinned(exclude, existing + sep + entry.encode('utf-8') + newline, pin_dirs=(git_dir, info_dir))
            return True
    except (OSError, RuntimeError, ValueError):
        return False
