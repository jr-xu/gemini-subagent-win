"""Gemini Desktop dispatch, concurrent file handoffs, and session tracking."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import subprocess
import threading
import time

from . import config as _config_mod
from .config import (
    CHANNEL_SUBDIR,
    DB_FILE,
    DOCK_LOGS_SUBDIR,
    BusBusy,
    _extract_conversation_id,
    _same_conv_id,
    all_channels,
    atomic_write,
    check_recursion_guard,
    config_lock,
    discover_pythonw,
    ensure_real_dir,
    is_name_surrogate_reparse,
    is_valid_task_id,
    load_config,
    normalize_config,
    pin_dir_handles,
    read_small_file,
    retry_fs,
    save_config,
    single_instance_lock,
    utc_now,
    validate_cwd,
    worker_is_alive,
)
from .db import DOCK_STOP_STATUSES, DOCK_TERMINAL_STATUSES, BusDB
from .dock_uia_win32 import _spawn_detached_win32
from .shims import add_git_exclude, quarantine_preexisting_requests, sync_channel

_LOGIN_HINT = '请在 Gemini Desktop 主实例中登录 Google 账号。'
_CANCEL_NO_ID = '已按请求取消任务，但提交后未获取到对话 ID，无法向 Gemini 发送停止指令。'
MAX_RESULT_BYTES = 2 * 1024 * 1024
_MAX_DOCK_EVENT_LOG_BYTES = 1024 * 1024
_INLINE_PROMPT_MAX_CHARS = 6000
_MAX_REQUEST_ID_LEN = 128
_DONE_TRIM = '`*_ \t\r'
_DONE_TAIL_BYTES = 4096
_MAX_NO_PROGRESS_NUDGES = 2
_MAX_TOTAL_NUDGES = 8
_PROGRESS_EXTEND_WINDOW = 60.0
_PROGRESS_EXTEND_STEP = 180.0
DEFAULT_STATUS_WAIT_CAP = 165.0
DEFAULT_DOCK_MODEL = 'neon'
SUPPORTED_DOCK_MODELS = ('auto', 'helium', 'neon', 'carbon')


class _RequestIdRace(Exception):
    pass
_WORKER_START_LOCK = threading.Lock()


def _worker_signature(meta: object) -> tuple[int, str, str] | None:
    if not isinstance(meta, dict):
        return None
    pid = meta.get('pid')
    if type(pid) is not int or pid <= 0:
        return None
    return pid, str(meta.get('token') or ''), str(meta.get('started_at') or '')


def _try_spawn_bus_worker(interrupted: Callable[[], str]) -> tuple[bool, str]:
    try:
        with single_instance_lock(_config_mod.LOCK_FILE, exclusive=True, retry_timeout=0.0):
            with suppress(OSError, ValueError):
                _config_mod.safe_unlink_real_file(_config_mod.PID_FILE, expected_dir=_config_mod.STATE_DIR)
    except BusBusy:
        return False, ''
    except (OSError, ValueError) as exc:
        return False, f'检查后台守护进程锁失败: {exc}'
    try:
        sync_channel(_config_mod.CENTRAL_BUS_DIR)
    except Exception as exc:
        return False, f'初始化中央命令总线通道失败: {exc}'
    pyw = discover_pythonw()
    if pyw is None:
        return False, '未找到可用的 Python 运行时。'
    entry = _config_mod.APP_ROOT / 'gemini_bus' / 'run.py'
    if not entry.is_file():
        return False, f'未找到后台守护进程入口脚本: {entry}'
    argv = [str(pyw), '-I', '-B', '-X', 'utf8', str(entry), 'worker']
    if reason := interrupted():
        return False, reason
    try:
        if os.name == 'nt':
            _spawn_detached_win32(argv, _config_mod.APP_ROOT, show_window=0, create_no_window=True)
        else:
            process = subprocess.Popen(
                argv, cwd=str(_config_mod.APP_ROOT), close_fds=True, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            threading.Thread(target=process.wait, daemon=True).start()
    except OSError as exc:
        return False, f'启动后台进程失败: {exc}'
    return True, ''


def ensure_bus_worker_running(
    wait_seconds: float = 3.5, *, cancel_event: threading.Event | _CombinedCancelEvent | None = None,
    deadline: float | None = None,
) -> tuple[bool, str]:
    def interrupted() -> str:
        if cancel_event is not None and cancel_event.is_set():
            return 'cancelled'
        if deadline is not None and time.monotonic() >= deadline:
            return 'timed_out'
        return ''

    while True:
        if reason := interrupted():
            return False, reason
        wait = 0.05 if deadline is None else max(0.0, min(0.05, deadline - time.monotonic()))
        if _WORKER_START_LOCK.acquire(timeout=wait):
            break
    try:
        with ExitStack() as locks:
            claimed = spawned = False
            stale_sig = None
            ready_by = None
            while True:
                if reason := interrupted():
                    return False, reason
                # Probe once without the start lock. Subsequent probes recheck readiness
                # after acquiring it, and only the starter may attempt a spawn.
                if ready_by is not None and not claimed:
                    try:
                        locks.enter_context(single_instance_lock(
                            _config_mod.STATE_DIR / 'worker_start.lock', exclusive=True, retry_timeout=0.0,
                        ))
                        claimed = True
                    except BusBusy:
                        pass
                alive, meta = worker_is_alive()
                if reason := interrupted():
                    return False, reason
                signature = _worker_signature(meta)
                if alive and signature and signature != stale_sig:
                    return True, ''
                if not alive:
                    stale_sig = stale_sig or signature
                if claimed and not spawned:
                    spawned, spawn_err = _try_spawn_bus_worker(interrupted)
                    if spawn_err:
                        return False, spawn_err
                if ready_by is None:
                    ready_by = time.monotonic() + wait_seconds
                    if deadline is not None:
                        ready_by = min(ready_by, deadline)
                    if not alive:
                        continue
                remaining = ready_by - time.monotonic()
                if remaining <= 0:
                    return False, interrupted() or '后台守护进程未在等待时间内就绪。'
                if cancel_event is None:
                    time.sleep(min(0.1, remaining))
                elif cancel_event.wait(min(0.1, remaining)):
                    return False, 'cancelled'
    except (OSError, ValueError) as exc:
        return False, f'检查后台守护进程状态失败: {exc}'
    finally:
        _WORKER_START_LOCK.release()


def _config_error_message(cfg: dict) -> str:
    message = str(cfg.get('_config_error') or '')
    if message and 'state/config.json' not in message:
        return f'请检查并修复 state/config.json 后重试。{message}'
    return message


def _format_timeout_message(timeout: float, conversation_url: str = '') -> str:
    message = (f'等待 Gemini 回复已超过 {timeout:.1f} 秒。请延长本次超时时间，'
               '或调高 state/config.json 中的 dock_task_timeout。')
    return f'{message} {conversation_url}' if conversation_url else message


def _session_busy_message(busy_task: str) -> str:
    return f'此会话正在处理任务 {busy_task}。请等待完成、取消该任务或新建会话。'


def normalize_dock_model(raw: str | None, *, default: str = DEFAULT_DOCK_MODEL) -> str:
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValueError(f'不支持模型 {raw!r}，可选模型为 {", ".join(SUPPORTED_DOCK_MODELS)}。')
    token = raw.strip().lower()
    if not token:
        return default
    if token == '自动':
        return 'auto'
    if token in SUPPORTED_DOCK_MODELS:
        return token
    raise ValueError(f'不支持模型 {raw!r}，可选模型为 {", ".join(SUPPORTED_DOCK_MODELS)}。')


def _fn_accepts_kwarg(fn, name: str) -> bool:
    wrapped = getattr(fn, '_mock_wraps', None)
    if callable(wrapped):
        fn = wrapped
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or (
            param.name == name and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ):
            return True
    return False


class _CombinedCancelEvent:
    """Read both cancellation sources without setting or clearing either one."""

    def __init__(self, primary: threading.Event, secondary: threading.Event | None):
        self.primary = primary
        self.secondary = secondary

    def is_set(self) -> bool:
        return self.primary.is_set() or (self.secondary is not None and self.secondary.is_set())

    def wait(self, timeout: float | None = None) -> bool:
        if self.secondary is None:
            return self.primary.wait(timeout)
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while not self.is_set():
            remaining = 0.05 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                return self.is_set()
            if self.primary.wait(min(0.05, remaining)):
                return True
        return True


def _matches_session_cwd(saved: str, resolved: Path) -> bool:
    expected = Path(_config_mod._strip_extended_prefix(saved)).resolve(strict=False)
    return _config_mod._strip_extended_prefix(expected).casefold() == str(resolved).casefold()


def _is_channel_watched(project_dir: Path, cfg: dict) -> bool:
    target_ch = str((project_dir / CHANNEL_SUBDIR).resolve(strict=False)).casefold()
    watched = {str(Path(c).resolve(strict=False)).casefold() for c in all_channels(cfg)}
    return target_ch in watched


def _wait_for_project_attach(project_dir: Path, attach_ns: int, cancel_event, deadline: float | None) -> None:
    def project_key(path: str | Path) -> str:
        return os.path.normpath(_config_mod._strip_extended_prefix(path)).casefold()

    ready_by = time.monotonic() + 2.5
    if deadline is not None:
        ready_by = min(ready_by, deadline)
    target = project_key(project_dir)
    channel_state = project_dir / CHANNEL_SUBDIR / 'state.json'
    while time.monotonic() < ready_by:
        if cancel_event is not None and cancel_event.is_set():
            return
        with suppress(OSError, ValueError):
            if not worker_is_alive()[0]:
                return
        with suppress(OSError, ValueError, RecursionError):
            state = _config_mod.load_json(_config_mod.CENTRAL_BUS_DIR / 'state.json')
            projects = state.get('attached_projects') if isinstance(state, dict) else None
            if isinstance(projects, list) and any(isinstance(p, str) and project_key(p) == target for p in projects):
                return
        with suppress(OSError, ValueError, RecursionError):
            if channel_state.lstat().st_mtime_ns >= attach_ns:
                state = _config_mod.load_json(channel_state)
                if isinstance(state, dict) and state.get('worker_alive') is True:
                    return
        delay = min(0.05, ready_by - time.monotonic())
        if delay <= 0:
            return
        if cancel_event is None:
            time.sleep(delay)
        elif cancel_event.wait(delay):
            return


_TITLE_PREFIX_RE = re.compile(r'^(?:goal|task|objective|目标|任务)\s*[:：]\s*', re.IGNORECASE)


def extract_task_title(brief: str, *, max_chars: int = 60) -> str:
    """Extract a clean single-line title so fresh Gemini Desktop chats get distinct names."""
    if not isinstance(brief, str):
        return ''
    in_fence = False
    for raw in brief.splitlines():
        line = ''.join(ch for ch in raw.replace('\t', ' ') if ord(ch) >= 32 and ord(ch) != 127).strip()
        if line.startswith('```'):
            in_fence = not in_fence
            continue
        if in_fence or not line:
            continue
        cleaned = line.lstrip('#*-+> `').strip().strip('*_`')
        cleaned = _TITLE_PREFIX_RE.sub('', cleaned).strip()
        cleaned = ' '.join(cleaned.split())
        if not cleaned:
            continue
        return cleaned[:max_chars].rstrip()
    return ''


def _opening_header(user_prompt: str, *, task_id: str = '', is_followup: bool = False) -> str:
    if is_followup:
        return "[Follow-up] Continue with this conversation's context.\n"
    title = extract_task_title(user_prompt) or task_id
    return f'Task: {title}\n' if title else ''


def _make_title(prompt: str, limit: int = 80) -> str:
    collapsed = ' '.join((prompt or '').split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3].rstrip() + '...'


def _summarize_reply(text: str, limit: int = 280) -> str:
    clean = (text or '').strip()
    if not clean:
        return ''
    collapsed = ' '.join(clean.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3].rstrip() + '...'


def _validate_request_id(raw: object) -> tuple[str, str]:
    if raw in (None, ''):
        return '', ''
    if not isinstance(raw, str):
        return '', 'request_id 必须是非空字符串。'
    cleaned = raw.strip()
    if not cleaned:
        return '', 'request_id 不能为空白字符串。'
    if len(cleaned) > _MAX_REQUEST_ID_LEN or any(ord(ch) < 32 for ch in cleaned):
        return '', f'request_id 长度不能超过 {_MAX_REQUEST_ID_LEN} 个字符，且不能包含控制字符。'
    return cleaned, ''


def _compute_request_sha(
    *, is_followup: bool, session_id: str, new_chat: bool, cwd: Path,
    model: str, host_commands: bool, prompt: str,
) -> str:
    payload = {
        'is_followup': bool(is_followup),
        'session_id': '' if new_chat else session_id,
        'new_chat': bool(new_chat),
        'cwd': str(cwd).casefold(),
        'model': model,
        'host_commands': bool(host_commands),
        'prompt': prompt,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _bus_instructions(cwd: Path, result_path: Path, *, host_commands: bool = True) -> str:
    final_step = (
        f'**REQUIRED OUTPUT CONTRACT**: Create `{result_path}` early and append progress incrementally '
        f'as you work (using `write_to_file` / file edits). Only when completely finished, append a '
        f'standalone `DONE` on the final line of `{result_path}`. The orchestrator detects completion '
        f'only after `{result_path}` is stable and ends with a standalone `DONE` line.'
    )
    header = (
        f'You are running in Gemini Desktop **Task Mode** with workspace `{cwd}`. '
        f'Use your native file read/edit/write tools directly in `{cwd}`.\n'
    )
    if not host_commands:
        return (
            f'{header}'
            'Host commands are DISABLED for this task: do NOT queue commands via `.gemini-bus/in/`; '
            'use native file read/search/edit tools only.\n'
            f'{final_step}'
        )
    request = json.dumps({'id': '<unique_id>', 'cwd': str(cwd), 'cmd': '<command>'},
                         ensure_ascii=False, separators=(',', ':'))
    bus = cwd / CHANNEL_SUBDIR
    return (
        f'{header}'
        '**Only when the task requires running host commands** (tests, builds, Python, Node, Git, scripts), '
        'use `write_to_file` '
        f'to write `{request}` to `{bus}\\in\\<unique_id>.json`. Replace the placeholders. '
        'Use a fresh globally unique ID (`1-64` chars `[A-Za-z0-9._-]`, no trailing dot or reserved device name) '
        'for each request. Commands default to PowerShell (`"shell":"pwsh"`) and also accept `"shell":"cmd"`; '
        'for inline scripts replace `"cmd"` with `"engine":"python"` (or `"node"` or `"powershell"`) and '
        '`"script":"..."`. Optional fields include `"timeout"` and `"env"`. '
        f'Wait 1-2 seconds, then use `view_file` to read `{bus}\\out\\<unique_id>.json`. '
        f'Poll until finished and read `{bus}\\logs\\<unique_id>.log` if needed. '
        f'To cancel, write `{{"action":"cancel","id":"<unique_id>"}}` to `{bus}\\in\\cancel-<unique_id>.json`. '
        f'See `{bus}\\INSTRUCTIONS.md` for conflict, quarantine, and cursor log details.\n'
        f'{final_step}'
    )


def _render_handoff_prompt(
    *,
    task_id: str,
    session_id: str,
    cwd: Path,
    prompt_path: Path,
    result_path: Path,
    user_prompt: str,
    host_commands: bool = True,
) -> str:
    return (
        f'# Gemini Subagent Task ({task_id})\n\n'
        f'- Session: `{session_id}`\n'
        f'- Project CWD: `{cwd}`\n'
        f'- Host commands: `{"enabled" if host_commands else "disabled"}`\n'
        f'- Prompt file: `{prompt_path}`\n'
        f'- Result file: `{result_path}`\n\n'
        f'## Execution Notes\n'
        f'{_bus_instructions(cwd, result_path, host_commands=host_commands)}\n\n'
        f'## Task Prompt\n\n'
        f'{user_prompt.rstrip()}\n'
    )


def _render_inline_bus_message(
    cwd: Path, prompt_path: Path, result_path: Path, user_prompt: str,
    *, host_commands: bool = True, task_id: str = '', is_followup: bool = False,
) -> str:
    """Include the full prompt so the task can begin before folder access is granted."""
    header = _opening_header(user_prompt, task_id=task_id, is_followup=is_followup)
    return (
        f'{header}'
        f'Prompt archive: `{prompt_path}`\n'
        f'{_bus_instructions(cwd, result_path, host_commands=host_commands)}\n\n'
        f'{user_prompt.strip()}'
    )


def _render_pointer_bus_message(
    cwd: Path, prompt_path: Path, result_path: Path, user_prompt: str,
    *, host_commands: bool = True, task_id: str = '', is_followup: bool = False,
) -> str:
    header = _opening_header(user_prompt, task_id=task_id, is_followup=is_followup)
    return (
        f'{header}'
        f'Immediately use `view_file` on `{prompt_path}` to read the full task instructions before acting.\n'
        f'Task preview: {_make_title(user_prompt, limit=160)}\n\n'
        f'{_bus_instructions(cwd, result_path, host_commands=host_commands)}'
    )


def _latest_receipt_mtime(channel_dir: Path) -> int | None:
    out = channel_dir / 'out'
    latest = 0
    try:
        with ExitStack() as pins:
            if not pin_dir_handles((channel_dir, out), pins):
                return None
            with os.scandir(out) as entries:
                for entry in entries:
                    if not entry.name.casefold().endswith('.json'):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except (FileNotFoundError, PermissionError):
                        continue
                    if stat.S_ISREG(info.st_mode) and not is_name_surrogate_reparse(info):
                        latest = max(latest, info.st_mtime_ns)
    except FileNotFoundError:
        return 0
    except OSError:
        return None
    return latest


def _validate_handoff_ancestors(root_dir: Path, target_path: Path) -> None:
    strip = _config_mod._strip_extended_prefix
    root = Path(strip(root_dir))
    parent = Path(strip(target_path.parent))
    relative = parent.relative_to(root)
    if '..' in relative.parts:
        raise ValueError(f'任务文件路径超出项目目录范围。{target_path}')
    current = root
    for part in ('', *relative.parts):
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if is_name_surrogate_reparse(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f'任务文件目录不安全。{current}')
    if not Path(strip(parent.resolve(strict=False))).is_relative_to(Path(strip(root.resolve(strict=False)))):
        raise ValueError(f'任务文件路径超出项目目录范围。{target_path}')


def _pin_handoff_path(root_dir: Path | None, path: Path, stack: ExitStack) -> None:
    dirs = [path.parent]
    if root_dir is not None:
        _validate_handoff_ancestors(root_dir, path)
        strip = _config_mod._strip_extended_prefix
        dirs = [root_dir]
        for part in Path(strip(path.parent)).relative_to(Path(strip(root_dir))).parts:
            dirs.append(dirs[-1] / part)
    if pin_dir_handles(dirs, stack) is False:
        raise ValueError(f'无法锁定任务文件的上级目录。{path}')
    if root_dir is not None:
        _validate_handoff_ancestors(root_dir, path)


def _dock_task_metadata(
    task_id: str, session: dict, model: str, cwd: Path | str | None, prompt_path: Path | None, result_path: Path | None,
    *, host_commands: bool = True, request_id: str = '',
) -> dict:
    out = {
        'task_id': task_id,
        'session_id': session['session_id'],
        'conversation_id': str(session.get('conversation_id') or ''),
        'conversation_url': str(session.get('conversation_url') or ''),
        'model': model,
        'mode': 'task',
        'host_commands': bool(host_commands),
        'turns': int(session.get('turns') or 0),
        'cwd': str(cwd or session.get('cwd') or ''),
        'prompt_path': str(prompt_path or ''),
        'result_path': str(result_path or ''),
    }
    if request_id:
        out['request_id'] = request_id
    return out


def _dock_task_finalized(row: dict | None) -> bool:
    """A reaped lease releases the session even if generation might still be running."""
    return bool(row and row.get('status') in DOCK_TERMINAL_STATUSES and (
        row['status'] not in DOCK_STOP_STATUSES or row.get('finished_at')
    ))


def _dock_stop_confirmed(row: dict) -> bool:
    return _dock_task_finalized(row) and (
        row['status'] != 'interrupted' or row.get('error_code') == 'interrupted_stopped'
    )


def _is_task_wait_terminal(res: dict) -> bool:
    status = str(res.get('status') or '')
    if status not in DOCK_TERMINAL_STATUSES:
        return False
    return status != 'cancelled' or bool(res.get('stop_confirmed'))


def _can_reconcile_result_row(row: dict) -> bool:
    return bool(row.get('result_path')) and (
        row['status'] in ('queued', 'running', 'needs_approval', 'timed_out')
        or (row['status'] == 'cancelled' and not row.get('finished_at'))
        or (row['status'] == 'failed' and (bool(row.get('ambiguous')) or row.get('error_code') == 'missing_done_marker'))
        or (row['status'] == 'interrupted' and row.get('error_code') in ('owner_exited', 'stale_lease_expired'))
    )


def _done_start(text: str) -> int | None:
    stripped = text.rstrip()
    if not stripped:
        return None
    start = max(stripped.rfind('\n'), stripped.rfind('\r')) + 1
    return start if stripped[start:].strip(_DONE_TRIM) == 'DONE' else None


def _has_done_marker(text: str, *, truncated_prefix: bool = False) -> bool:
    marker = _done_start(text)
    if marker is None:
        return False
    # A truncated tail slice starting mid-line could end in "DONE" without a visible line boundary.
    return not (truncated_prefix and marker == 0)


def _dock_event_log_path(db_dir: Path, task_id: str) -> Path | None:
    if not is_valid_task_id(task_id):
        return None
    return db_dir / DOCK_LOGS_SUBDIR / f'{task_id}.log'


def _append_dock_event(db_dir: Path, task_id: str, event: str, **fields) -> None:
    log_path = _dock_event_log_path(db_dir, task_id)
    if log_path is None:
        return
    with suppress(OSError, ValueError, TypeError):
        ensure_real_dir(log_path.parent)
        try:
            st = log_path.lstat()
            if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode) or st.st_size >= _MAX_DOCK_EVENT_LOG_BYTES:
                return
        except FileNotFoundError:
            pass
        payload = {'ts': utc_now(), 'task_id': task_id, 'event': event}
        for k, v in fields.items():
            if v is not None and v != '':
                payload[k] = v
        line = (json.dumps(payload, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(log_path, flags, 0o600)
        try:
            fs = os.fstat(fd)
            if not stat.S_ISREG(fs.st_mode) or fs.st_size + len(line) > _MAX_DOCK_EVENT_LOG_BYTES:
                return
            os.write(fd, line)
        finally:
            os.close(fd)


def _attach_event_log_path(out: dict, db_dir: Path) -> None:
    log_path = _dock_event_log_path(db_dir, str(out.get('task_id') or ''))
    if log_path is None:
        return
    with suppress(OSError, ValueError):
        parent_st = log_path.parent.lstat()
        if is_name_surrogate_reparse(parent_st) or not stat.S_ISDIR(parent_st.st_mode):
            return
        st = log_path.lstat()
        if not is_name_surrogate_reparse(st) and stat.S_ISREG(st.st_mode):
            out['event_log_path'] = str(log_path)


def _open_regular_readonly(path: Path):
    if os.name != 'nt':
        return path.open('rb')
    import ctypes
    import msvcrt

    k32 = _config_mod._win_dll('kernel32')
    # OPEN_REPARSE_POINT keeps a swapped leaf from redirecting the open.
    handle = k32.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x00200000 | 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = _config_mod._FILE_ATTRIBUTE_TAG_INFO()
        if not k32.GetFileInformationByHandleEx(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.FileAttributes & stat.FILE_ATTRIBUTE_DIRECTORY or (
            info.FileAttributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and _config_mod.is_name_surrogate_reparse_tag(info.ReparseTag)
        ):
            raise ValueError('拒绝读取链接或非普通文件')
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except BaseException:
        k32.CloseHandle(handle)
        raise
    return os.fdopen(fd, 'rb')


def _read_result_file_checked(
    path: Path, *, root_dir: Path | None = None, expected_signature: tuple[int, int] | None = None,
) -> tuple[str, str, str, bool]:
    def check_stat(info: os.stat_result) -> tuple[int, int]:
        if is_name_surrogate_reparse(info) or not stat.S_ISREG(info.st_mode):
            raise ValueError('拒绝读取链接或非普通文件')
        if info.st_size > MAX_RESULT_BYTES:
            raise ValueError(f'文件超过体积上限 ({MAX_RESULT_BYTES} B)')
        return info.st_size, info.st_mtime_ns

    try:
        with ExitStack() as stack:
            _pin_handoff_path(root_dir, path, stack)
            st = path.lstat()
            signature = check_stat(st)
            if expected_signature is not None and signature != expected_signature:
                return '', '', '', False
            if os.name == 'nt':
                with _open_regular_readonly(path) as f:
                    fs1 = os.fstat(f.fileno())
                    if not os.path.samestat(st, fs1) or check_stat(fs1) != signature:
                        return '', '', '', False
                    raw = f.read(MAX_RESULT_BYTES + 1)
                    fs2 = os.fstat(f.fileno())
            else:
                raw = retry_fs(read_small_file, path, limit=MAX_RESULT_BYTES)
                fs2 = path.lstat()
            if len(raw) > MAX_RESULT_BYTES:
                raise ValueError(f'文件超过体积上限 ({MAX_RESULT_BYTES} B)')
            if check_stat(fs2) != signature or not os.path.samestat(st, fs2) or len(raw) != fs2.st_size:
                return '', '', '', False
    except PermissionError as exc:
        if getattr(exc, 'winerror', None) in (5, 32, 33):
            return '', '', '', False
        return '', 'invalid_result_file', f'{path}: {exc.strerror or exc}', False
    except ValueError as exc:
        message = str(exc).removesuffix(f': {path.name}')
        if '超过体积上限' in message:
            return '', 'result_too_large', f'{message}: {path}', False
        if '在读取时发生变化' in message:
            return '', '', '', False
        return '', 'invalid_result_file', f'{message}: {path}', False
    except OSError:
        return '', '', '', False
    return raw.decode('utf-8-sig', errors='replace').replace('\r\n', '\n').replace('\r', '\n').strip(), '', '', True


def _inspect_result_tail(path: Path, *, root_dir: Path | None = None, check_done: bool = True) -> tuple[int, bool, bool]:
    """O(1) inspection of result.md returning (size_bytes, capped, has_done_marker).

    When check_done is False, performs a safe stat-only probe without reading file bytes.
    """
    try:
        with ExitStack() as stack:
            _pin_handoff_path(root_dir, path, stack)
            st = path.lstat()
            if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                return 0, False, False
            with _open_regular_readonly(path) as f:
                fs = os.fstat(f.fileno())
                if not os.path.samestat(st, fs) or fs.st_size <= 0:
                    return 0, False, False
                if fs.st_size > MAX_RESULT_BYTES:
                    return int(fs.st_size), True, False
                if not check_done:
                    return int(fs.st_size), False, False
                start = max(0, fs.st_size - _DONE_TAIL_BYTES)
                f.seek(start)
                tail = f.read(_DONE_TAIL_BYTES)
            text = tail.decode('utf-8-sig' if start == 0 else 'utf-8', errors='replace')
            return int(fs.st_size), False, _has_done_marker(text, truncated_prefix=start > 0)
    except (OSError, ValueError):
        return 0, False, False


def _attach_result_progress(out: dict) -> None:
    status = out.get('status')
    if status == 'completed':
        return
    raw_result = str(out.get('result_path') or '').strip()
    if not raw_result:
        return
    root = Path(str(out['cwd']).strip()) if str(out.get('cwd') or '').strip() else None
    active = status in ('queued', 'running')
    size, capped, has_done = _inspect_result_tail(Path(raw_result), root_dir=root, check_done=not active)
    if capped:
        out['file_truncated'] = True
        if not active:
            out['result_has_done'] = False
    elif size > 0:
        out['result_bytes'] = size
        if not active:
            out['result_has_done'] = has_done


def _redact_dock_url(raw_url: str) -> str:
    from .dock_uia import _redact_diagnostic_url

    return _redact_diagnostic_url(raw_url)


def _sanitize_dock_doc_candidates(raw_candidates) -> list[dict]:
    from .dock_uia import _sanitize_doc_candidates

    return _sanitize_doc_candidates(raw_candidates)


def _sanitize_controls_summary(raw: object) -> dict:
    from .dock_uia import _sanitize_controls_summary as _sanitize

    return _sanitize(raw)


def _is_blocked_state(res: dict) -> bool:
    return bool(
        res.get('needs_login')
        or res.get('status') == 'needs_login'
        or res.get('error') == 'window_blocked_by_approval'
        or res.get('needs_approval')
        or res.get('status') == 'needs_approval'
    )


def _create_default_driver(*, recover_on_init: bool = True):
    from .dock_uia import GeminiDockDriver

    return GeminiDockDriver(recover_on_init=recover_on_init)


class GeminiDockService:
    """Serialize driver interaction while independent Task Mode results arrive on disk."""

    _DISK_POLL_INTERVAL = 0.35
    _RESULT_STABILITY_DELAY = 0.15
    _STOP_TIMEOUT = 20.0
    _MAX_STOP_LOCK_WAIT = 75.0
    _BORROW_PROBE_TIMEOUT = 0.25
    _UNMOUNTED_APPROVAL_CHECK_AFTER = 15.0
    _UNMOUNTED_APPROVAL_RECHECK_INTERVAL = 25.0
    _MOUNTED_HEALTH_CHECK_AFTER = 75.0
    _MOUNTED_HEALTH_RECHECK_INTERVAL = 90.0

    def __init__(self, db: BusDB | None = None, driver=None, cfg: dict | None = None):
        self._cfg_explicit = cfg is not None
        self.cfg = normalize_config(cfg) if cfg is not None else load_config()
        if isinstance(cfg, dict) and cfg.get('_config_error'):
            self.cfg['_config_error'] = cfg['_config_error']
        self.db = db if db is not None else BusDB(DB_FILE)
        self._driver = driver
        self._dispatch_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._init_recover_lock = threading.Lock()
        self._init_recover_done = driver is not None
        self._stop_condition = threading.Condition(self._state_lock)
        self._stop_waiters = 0
        self._active_tasks: dict[str, dict] = {}
        self._watchers: dict[str, threading.Thread] = {}
        self._explicit_watched: set[str] = set()
        self._owner_token = _config_mod._process_token_win32(os.getpid()) or ''
        self._reap_stale_dock_tasks()

    def _reap_stale_dock_tasks(self) -> None:
        fn = getattr(self.db, 'reap_stale_dock_tasks', None)
        if callable(fn):
            with suppress(Exception):
                fn()

    def _log_event(self, task_id: str, event: str, **fields) -> None:
        if not self.db.read_only:
            _append_dock_event(self.db.path.parent, task_id, event, **fields)

    def _touch_task_heartbeat(self, task_id: str) -> bool:
        fn = getattr(self.db, 'touch_dock_task_heartbeat', None)
        if callable(fn):
            with suppress(Exception):
                return fn(task_id)
        return True

    def _refresh_cfg(self) -> dict:
        if self._cfg_explicit:
            return self.cfg
        fresh_cfg = load_config()
        if fresh_cfg.get('_config_error'):
            return fresh_cfg
        with self._state_lock:
            self.cfg = fresh_cfg
            return self.cfg

    def _dock_lock_path(self) -> Path:
        return self.db.path.parent / 'dock.lock'

    def _check_lock_cancelled(self, task_id, cancel_event, heartbeat, next_db_check) -> float:
        if heartbeat is not None and heartbeat() is False:
            raise RuntimeError('task_cancelled_while_queued')
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError('task_cancelled_while_queued')
        if task_id and time.monotonic() >= next_db_check:
            if self._task_ended_in_db(task_id):
                raise RuntimeError('task_cancelled_while_queued')
            return time.monotonic() + 0.35
        return next_db_check

    @contextmanager
    def _acquire_dispatch_lock(
        self,
        *,
        task_id: str = '',
        cancel_event: threading.Event | None = None,
        heartbeat: Callable[[], bool] | None = None,
        timeout: float | None = None,
    ):
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        next_db_check = 0.0
        while True:
            next_db_check = self._check_lock_cancelled(
                task_id, cancel_event, heartbeat, next_db_check,
            )
            wait = 0.05 if deadline is None else min(0.05, max(0.0, deadline - time.monotonic()))
            if self._dispatch_lock.acquire(timeout=wait):
                break
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError('dispatch_lock_timeout')
        try:
            yield
        finally:
            self._dispatch_lock.release()

    @contextmanager
    def _acquire_cross_process_lock(
        self,
        *,
        task_id: str = '',
        timeout: float = 300.0,
        cancel_event: threading.Event | None = None,
        heartbeat: Callable[[], bool] | None = None,
    ):
        lock_path = self._dock_lock_path()
        deadline = time.monotonic() + max(0.0, float(timeout))
        with ExitStack() as stack:
            next_db_check = 0.0
            while True:
                next_db_check = self._check_lock_cancelled(
                    task_id, cancel_event, heartbeat, next_db_check,
                )
                try:
                    stack.enter_context(single_instance_lock(lock_path))
                    break
                except BusBusy:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise
                    if cancel_event is not None:
                        cancel_event.wait(min(0.08, remaining))
                    else:
                        time.sleep(min(0.08, remaining))
            yield

    def _task_ended_in_db(self, task_id: str) -> bool:
        if not task_id:
            return False
        row = self.db.get_dock_task(task_id)
        return bool(row and row.get('status') in DOCK_TERMINAL_STATUSES)

    def _ensure_project_watched(self, project_dir: Path, *, cancel_event=None, deadline: float | None = None) -> None:
        """Attach the project channel for BusWorker under the configuration lock."""
        channel = project_dir / CHANNEL_SUBDIR
        if self._cfg_explicit:
            key = str(_config_mod._strip_extended_prefix(channel.resolve(strict=False))).casefold()
            with self._state_lock:
                if key not in self._explicit_watched and not _is_channel_watched(project_dir, self.cfg):
                    quarantine_preexisting_requests(channel)
                sync_channel(channel, quarantine_preexisting=False)
                self._explicit_watched.add(key)
            return
        with config_lock(timeout=5.0):
            cfg = load_config()
            if cfg.get('_config_error'):
                raise ValueError(_config_error_message(cfg))
            attach = not _is_channel_watched(project_dir, cfg)
            if attach:
                quarantine_preexisting_requests(channel)
            sync_channel(channel, quarantine_preexisting=False)
            if attach:
                # Requests arriving during initialization also predate publication.
                quarantine_preexisting_requests(channel)
                cfg['attached_projects'] = [*cfg.get('attached_projects', []), str(project_dir)]
                attach_ns = time.time_ns()
                cfg = save_config(cfg)
            with self._state_lock:
                self.cfg = {**self.cfg, 'attached_projects': cfg.get('attached_projects', [])}
        if attach:
            # Let the worker finish its first quarantine before Gemini can send requests.
            _wait_for_project_attach(project_dir, attach_ns, cancel_event, deadline)

    @property
    def driver(self):
        with self._state_lock:
            if self._driver is None:
                kwargs = {'recover_on_init': False} if _fn_accepts_kwarg(_create_default_driver, 'recover_on_init') else {}
                self._driver = _create_default_driver(**kwargs)
                if 'recover_on_init' not in kwargs:
                    self._init_recover_done = True
            drv = self._driver
        if not self._init_recover_done:
            with self._init_recover_lock:
                if not self._init_recover_done:
                    recover = getattr(drv, '_recover_stale_cloak_if_present', None)
                    if callable(recover):
                        with suppress(Exception):
                            rec = recover()
                            if rec is not None:
                                with self._state_lock:
                                    drv._init_cloak_recovery = rec
                    self._init_recover_done = True
        return drv

    def has_active_primary_cloak(self) -> bool:
        return bool(getattr(self._driver, 'is_primary_cloaked', False))

    def has_active_tasks(self) -> bool:
        with self._state_lock:
            return bool(self._active_tasks)

    def join_watchers(self, *, timeout: float, task_ids: set[str] | None = None) -> None:
        deadline = time.monotonic() + timeout
        with self._state_lock:
            watchers = [t for tid, t in self._watchers.items() if task_ids is None or tid in task_ids]
        for watcher in watchers:
            if watcher is not threading.current_thread():
                watcher.join(max(0.0, deadline - time.monotonic()))

    def emergency_uncloak(self) -> dict:
        with self._state_lock:
            created = self._driver is None and os.path.lexists(_config_mod.STATE_DIR / 'primary_cloak.json')
            if created:
                kwargs = {'recover_on_init': False} if _fn_accepts_kwarg(_create_default_driver, 'recover_on_init') else {}
                self._driver = _create_default_driver(**kwargs)
                self._init_recover_done = True
            drv = self._driver
            initial = getattr(drv, '_init_cloak_recovery', None)
            recovered_on_init = isinstance(initial, dict) and initial.get('recovered')
            if recovered_on_init:
                drv._init_cloak_recovery = None
                if created:
                    return initial
        recover = getattr(drv, 'emergency_uncloak_primary', None)
        if callable(recover):
            result = recover(force=True)
            if recovered_on_init and result.get('reason') == 'no_state_file':
                return initial
            return result
        return {'ok': True, 'recovered': False, 'skipped': True}

    def _ensure_driver_running(self, *, visible: bool = False, cancel_event=None, deadline=None) -> dict:
        driver = self.driver
        kwargs = {'visible': visible}
        if cancel_event is not None and _fn_accepts_kwarg(driver.ensure_running, 'cancel_event'):
            kwargs['cancel_event'] = cancel_event
        if deadline is not None and _fn_accepts_kwarg(driver.ensure_running, 'deadline'):
            kwargs['deadline'] = deadline
        res = driver.ensure_running(**kwargs)
        return res if isinstance(res, dict) else {}

    def _inspect_driver(self) -> dict:
        fn = getattr(self.driver, 'inspect_state', None)
        if fn is None:
            return {'alive': False}
        try:
            res = fn()
            return res if isinstance(res, dict) else {'alive': False}
        except Exception as exc:
            return {'alive': False, 'error': 'inspect_failed', 'message': f'{type(exc).__name__}: {exc}'}

    def _diagnose_driver_uia(self, *, timeout: float = 15.0) -> dict:
        try:
            fn = getattr(self.driver, 'diagnose_uia', None)
            if not callable(fn):
                return {
                    'ok': False, 'alive': False, 'has_doc': False, 'iconic': False,
                    'error': 'diagnose_not_supported', 'message': '当前驱动不支持只读 UIA 诊断。',
                }
            res = fn(timeout=timeout) if _fn_accepts_kwarg(fn, 'timeout') else fn()
            if isinstance(res, dict):
                return res
            return {
                'ok': False, 'alive': False, 'has_doc': False, 'iconic': False,
                'error': 'diagnose_failed', 'message': 'UIA 诊断返回格式异常。',
            }
        except Exception as exc:
            return {
                'ok': False, 'alive': False, 'has_doc': False, 'iconic': False,
                'error': 'diagnose_failed', 'message': f'{type(exc).__name__}: {exc}',
            }

    def _discover_exe(self) -> str:
        fn = getattr(self.driver, 'discover_gemini_exe', None)
        if fn is None:
            return ''
        try:
            exe = fn()
            return str(exe) if exe else ''
        except Exception:
            return ''

    def _mounted_folders(self) -> list[str]:
        with suppress(Exception):
            fn = getattr(self.driver, 'list_mounted_folders', None)
            if callable(fn):
                return [str(folder) for folder in fn()]
        return []

    def dock_info(self) -> dict:
        self._reap_stale_dock_tasks()
        cfg = self._refresh_cfg()
        cfg_err = _config_error_message(cfg)
        default_task_timeout = min(int(cfg.get('dock_task_timeout', 300)), int(cfg.get('max_timeout', 3600)))
        bus_worker_alive = False
        with suppress(Exception):
            bus_worker_alive = worker_is_alive()[0]
        if cfg_err:
            return {
                'ok': False, 'alive': False,
                'bus_worker_alive': bus_worker_alive, 'mounted_folders': [], 'has_doc': False, 'iconic': False,
                'default_task_timeout': default_task_timeout,
                'error_code': 'config_error', 'error_message': cfg_err,
            }
        probe_timeout = float(self._BORROW_PROBE_TIMEOUT)
        lock_deadline = time.monotonic() + probe_timeout
        borrow_in_progress = not self._dispatch_lock.acquire(timeout=probe_timeout)
        if borrow_in_progress:
            state = {'alive': True, 'busy': True}
        else:
            try:
                try:
                    with self._acquire_cross_process_lock(timeout=max(0.0, lock_deadline - time.monotonic())):
                        state = self._inspect_driver()
                except BusBusy:
                    borrow_in_progress = True
                    state = {'alive': True, 'busy': True}
            finally:
                self._dispatch_lock.release()
        with self._state_lock:
            active_task_ids = list(self._active_tasks)
        db_active = self.db.list_active_dock_tasks(include_unconfirmed_cancelled=True, limit=50)
        db_active_task_ids = [r['task_id'] for r in db_active]
        active_task_ids = list(dict.fromkeys(active_task_ids + db_active_task_ids))
        sessions = self.db.list_dock_sessions(limit=5)
        raw_url = str(state.get('url') or '')
        conv_id = str(state.get('conversation_id') or _extract_conversation_id(raw_url))
        url = _redact_dock_url(raw_url)
        needs_login = bool(state.get('needs_login'))
        out = {
            'ok': True,
            'alive': bool(state.get('alive', False)),
            'pid': state.get('pid'),
            'gemini_exe': self._discover_exe(),
            'bus_worker_alive': bus_worker_alive,
            'mounted_folders': self._mounted_folders(),
            'ui_mode': str(state.get('ui_mode') or ''),
            'logged_in': bool(state.get('logged_in', False)),
            'needs_login': needs_login,
            'busy': bool(state.get('busy', False)),
            'needs_approval': bool(state.get('needs_approval', False)),
            'has_doc': bool(state['has_doc']) if 'has_doc' in state else bool(state.get('has_input') or raw_url),
            'iconic': bool(state.get('iconic', False)),
            'has_input': bool(state.get('has_input', False)),
            'has_send': bool(state.get('has_send', False)),
            'url': url,
            'conversation_id': conv_id,
            'current_model': str(state.get('current_model') or ''),
            'default_model': DEFAULT_DOCK_MODEL,
            'active_task_ids': active_task_ids,
            'db_active_task_ids': db_active_task_ids,
            'default_task_timeout': default_task_timeout,
            'recent_sessions': len(sessions),
        }
        if state.get('modal_blocked'):
            out['modal_blocked'] = True
        if isinstance(state.get('modal_buttons'), list) and state['modal_buttons']:
            out['modal_buttons'] = [s for s in state['modal_buttons'] if isinstance(s, str)]
        if borrow_in_progress:
            out['borrow_in_progress'] = True
        elif out['alive']:
            if out['iconic']:
                out['warnings'] = ['window_minimized_may_suspend']
            elif out.get('modal_blocked') or (not out['has_input'] and not needs_login):
                out['warnings'] = ['window_modal_or_unloaded']
        if state.get('ok') is False or state.get('error'):
            out.update(ok=False, error_code=str(state.get('error') or 'inspect_failed'),
                       error_message=str(state.get('message') or ''))
        if 'approval_buttons' in state:
            out['approval_buttons'] = state['approval_buttons']
        clean_summary = _sanitize_controls_summary(state.get('controls_summary'))
        if clean_summary:
            out['controls_summary'] = clean_summary
        if needs_login:
            out['message'] = _LOGIN_HINT
        return out

    def diagnose_uia(self, *, timeout: float = 15.0) -> dict:
        base = {
            'ok': True,
            'alive': False,
            'pid': None,
            'has_doc': False,
            'url': '',
            'window_visible': False,
            'iconic': False,
            'logged_in': False,
            'needs_login': False,
            'needs_approval': False,
            'ui_mode': '',
            'model_label': '',
            'doc_candidates': [],
            'landmarks': {},
        }
        cfg = self._refresh_cfg()
        cfg_err = _config_error_message(cfg)
        if cfg_err:
            return {**base, 'ok': False, 'error_code': 'config_error', 'error_message': cfg_err}
        probe_timeout = float(self._BORROW_PROBE_TIMEOUT)
        lock_deadline = time.monotonic() + probe_timeout
        borrow_in_progress = not self._dispatch_lock.acquire(timeout=probe_timeout)
        if borrow_in_progress:
            return {
                **base,
                'alive': True,
                'borrow_in_progress': True,
                'message': '当前正有其他任务借用 Gemini Desktop 窗口，请稍后重试 UIA 诊断。',
            }
        try:
            try:
                with self._acquire_cross_process_lock(timeout=max(0.0, lock_deadline - time.monotonic())):
                    raw = self._diagnose_driver_uia(timeout=timeout)
            except BusBusy:
                return {
                    **base,
                    'alive': True,
                    'borrow_in_progress': True,
                    'message': '当前正有其他任务借用 Gemini Desktop 窗口，请稍后重试 UIA 诊断。',
                }
        finally:
            self._dispatch_lock.release()

        err_code = str(raw.get('error_code') or raw.get('error') or '')
        if 'alive' in raw:
            alive = bool(raw['alive'])
        elif err_code == 'dock_not_running':
            alive = False
        else:
            alive = bool(raw.get('ok') or raw.get('has_doc') or raw.get('iconic') or raw.get('window_visible'))
        out = {
            **base,
            'alive': alive,
            'pid': raw.get('pid'),
            'has_doc': bool(raw.get('has_doc', False)),
            'url': _redact_dock_url(str(raw.get('url') or '')),
            'window_visible': bool(raw.get('window_visible', False)),
            'iconic': bool(raw.get('iconic', False)),
            'logged_in': bool(raw.get('logged_in', False)),
            'needs_login': bool(raw.get('needs_login', False)),
            'needs_approval': bool(raw.get('needs_approval', False)),
            'ui_mode': str(raw.get('ui_mode') or ''),
            'model_label': str(raw.get('model_label') or ''),
            'doc_candidates': _sanitize_dock_doc_candidates(raw.get('doc_candidates')),
            'landmarks': raw.get('landmarks') if isinstance(raw.get('landmarks'), dict) else {},
        }
        if raw.get('modal_blocked'):
            out['modal_blocked'] = True
        if isinstance(raw.get('modal_buttons'), list) and raw['modal_buttons']:
            out['modal_buttons'] = [s for s in raw['modal_buttons'] if isinstance(s, str)]
        if err_code or (raw.get('ok') is False and raw.get('has_doc') is not False):
            out.update(
                ok=False,
                error_code=err_code or 'diagnose_failed',
                error_message=str(raw.get('error_message') or raw.get('message') or ''),
            )
        elif raw.get('message'):
            out['message'] = str(raw['message'])
        if out['needs_login'] and 'message' not in out:
            out['message'] = _LOGIN_HINT
        return out

    def _smoke_diagnosis(self, checks: dict, info: dict) -> dict:
        info_ok = bool(info.get('ok'))
        borrow_in_progress = bool(info.get('borrow_in_progress'))
        diag: dict = {}
        if not info_ok and info.get('error_code') == 'config_error':
            checks['diagnose_uia'] = {'ok': True, 'skipped': True, 'reason': 'config_error'}
        elif borrow_in_progress:
            checks['diagnose_uia'] = {'ok': True, 'skipped': True, 'reason': 'borrow_in_progress'}
        else:
            diag = self.diagnose_uia()
            landmarks = diag.get('landmarks') if isinstance(diag.get('landmarks'), dict) else {}
            found_landmarks = {
                name: {'found': bool(entry.get('found')), 'count': int(entry.get('count') or 0)}
                for name, entry in landmarks.items() if isinstance(entry, dict)
            }
            checks['diagnose_uia'] = {
                'ok': bool(diag.get('ok')),
                'alive': bool(diag.get('alive')),
                'has_doc': bool(diag.get('has_doc')),
                'iconic': bool(diag.get('iconic')),
                'ui_mode': str(diag.get('ui_mode') or ''),
                'model_label': str(diag.get('model_label') or ''),
                'doc_candidate_count': len(diag.get('doc_candidates') or []),
                'landmarks': found_landmarks,
                **({'borrow_in_progress': True} if diag.get('borrow_in_progress') else {}),
                **({'error_code': str(diag['error_code'])} if diag.get('error_code') else {}),
                **({'error_message': str(diag['error_message'])} if diag.get('error_message') else {}),
            }
        return diag

    def _cloak_roundtrip(self) -> dict:
        cloak_fn = getattr(self.driver, 'temporary_primary_cloak', None)
        if not callable(cloak_fn):
            return {'ok': False, 'error_code': 'cloak_not_supported', 'error_message': '当前驱动不支持隐身借用测试。'}
        kwargs = {'lease_seconds': 30} if _fn_accepts_kwarg(cloak_fn, 'lease_seconds') else {}
        try:
            with cloak_fn(**kwargs) as opened:
                opened_dict = opened if isinstance(opened, dict) else {}
                already_fg = bool(opened_dict.get('already_foreground'))
                cloaked = bool(opened_dict.get('cloaked')) or (not already_fg and self.has_active_primary_cloak())
                watchdog_started = opened_dict.get('watchdog_started')
                watchdog_error = str(opened_dict.get('watchdog_error') or '')
            cloak_path_fn = getattr(self.driver, '_cloak_state_path', None)
            path = cloak_path_fn() if callable(cloak_path_fn) else _config_mod.STATE_DIR / 'primary_cloak.json'
            remaining = bool(cloaked and os.path.lexists(path))
            still_cloaked = self.has_active_primary_cloak() or remaining
            watchdog_ok = not (cloaked and watchdog_started is False)
            out = {
                'ok': opened_dict.get('ok') is not False and not still_cloaked and watchdog_ok,
                'cloaked': cloaked,
                'already_foreground': already_fg,
                'is_primary_cloaked_after': still_cloaked,
            }
            if remaining:
                out['cloak_state_remaining'] = True
            if 'watchdog_started' in opened_dict:
                out['watchdog_started'] = watchdog_started
            if watchdog_error:
                out['watchdog_error'] = watchdog_error
            if not out['ok']:
                if not watchdog_ok:
                    code, message = 'cloak_watchdog_failed', watchdog_error or '隐身借用看门狗启动失败。'
                elif still_cloaked:
                    code, message = 'cloak_not_released', '退出隐身借用后仍处于隐身状态。'
                else:
                    code, message = 'cloak_failed', '隐身借用测试失败。'
                out.update(error_code=str(opened_dict.get('error') or code),
                           error_message=str(opened_dict.get('message') or message))
            return out
        except Exception as exc:
            return {
                'ok': False, 'is_primary_cloaked_after': self.has_active_primary_cloak(),
                'error_code': 'cloak_exception', 'error_message': f'{type(exc).__name__}: {exc}',
            }

    def _smoke_cloak(self, test_cloak: bool, config_error: bool, borrow_in_progress: bool, alive: bool) -> dict:
        if not test_cloak:
            return {'ok': True, 'skipped': True, 'reason': 'not_requested'}
        if config_error:
            return {'ok': True, 'skipped': True, 'reason': 'config_error'}
        if borrow_in_progress:
            return {'ok': True, 'skipped': True, 'reason': 'borrow_in_progress'}
        if not alive:
            return {'ok': True, 'skipped': True, 'reason': 'not_running'}
        probe_timeout = float(self._BORROW_PROBE_TIMEOUT)
        lock_deadline = time.monotonic() + probe_timeout
        if self._dispatch_lock.acquire(timeout=probe_timeout):
            try:
                with self._acquire_cross_process_lock(timeout=max(0.0, lock_deadline - time.monotonic())):
                    return self._cloak_roundtrip()
            except BusBusy:
                pass
            finally:
                self._dispatch_lock.release()
        return {'ok': True, 'skipped': True, 'reason': 'borrow_in_progress'}

    def smoke_check(self, *, test_cloak: bool = False) -> dict:
        """Run a strictly non-destructive health check (no chat creation, tab switch, or send)."""
        t0 = time.monotonic()
        checks: dict[str, dict] = {}
        warnings: list[str] = []

        info = self.dock_info()
        info_ok = bool(info.get('ok'))
        borrow_in_progress = bool(info.get('borrow_in_progress'))
        checks['dock_info'] = {
            'ok': info_ok,
            'alive': bool(info.get('alive')),
            'pid': info.get('pid'),
            'bus_worker_alive': bool(info.get('bus_worker_alive')),
            'logged_in': bool(info.get('logged_in')),
            'needs_login': bool(info.get('needs_login')),
            'needs_approval': bool(info.get('needs_approval')),
            'has_doc': bool(info.get('has_doc')),
            'iconic': bool(info.get('iconic')),
            'ui_mode': str(info.get('ui_mode') or ''),
            'current_model': str(info.get('current_model') or ''),
            'borrow_in_progress': borrow_in_progress,
            **{key: str(info[key]) for key in ('error_code', 'error_message') if info.get(key)},
        }

        diag = self._smoke_diagnosis(checks, info)
        borrow_in_progress |= bool(diag.get('borrow_in_progress'))
        alive = bool(info.get('alive') or diag.get('alive'))
        logged_in = bool(info.get('logged_in') or diag.get('logged_in'))
        needs_login = bool(info.get('needs_login') or diag.get('needs_login'))
        needs_approval = bool(info.get('needs_approval') or diag.get('needs_approval'))
        has_doc = bool(diag.get('has_doc') if 'has_doc' in diag else info.get('has_doc'))
        iconic = bool(diag.get('iconic') if 'iconic' in diag else info.get('iconic'))
        ui_mode = str(diag.get('ui_mode') or info.get('ui_mode') or '')
        current_model = str(info.get('current_model') or diag.get('model_label') or '')

        checks['cloak_roundtrip'] = self._smoke_cloak(
            test_cloak, not info_ok and info.get('error_code') == 'config_error', borrow_in_progress, alive,
        )
        borrow_in_progress |= checks['cloak_roundtrip'].get('reason') == 'borrow_in_progress'

        if borrow_in_progress:
            warnings.append('borrow_in_progress: 当前有任务正在借用 Gemini 窗口，已跳过可能冲突的探测。')
        if not info.get('bus_worker_alive'):
            warnings.append('bus_worker_not_running: 后台命令总线守护进程未运行。')
        if not alive and not borrow_in_progress:
            warnings.append('gemini_not_running: 未检测到运行中的 Gemini Desktop 主实例。')
        if needs_login:
            warnings.append(f'needs_login: {_LOGIN_HINT}')
        if needs_approval:
            warnings.append('needs_approval: Gemini Desktop 当前存在待处理的授权请求。')
        if info.get('modal_blocked') or diag.get('modal_blocked'):
            warnings.append('modal_blocked: Gemini Desktop 当前存在阻塞模态对话框，请先处理后重试。')
        if alive and not borrow_in_progress and (iconic or not has_doc):
            warnings.append('window_minimized_or_no_doc: Gemini 窗口当前处于最小化或未加载主文档状态。')
        if has_doc and logged_in:
            for key, landmark in checks['diagnose_uia'].get('landmarks', {}).items():
                if key in ('input_edit', 'send_button') and not landmark.get('found'):
                    warnings.append(f'landmark_missing: {key}')

        overall_ok = all(bool(item.get('ok')) for item in checks.values())
        out = {
            'ok': overall_ok,
            'alive': alive,
            'pid': info.get('pid') if info.get('pid') is not None else diag.get('pid'),
            'bus_worker_alive': bool(info.get('bus_worker_alive')),
            'logged_in': logged_in,
            'needs_login': needs_login,
            'needs_approval': needs_approval,
            'has_doc': has_doc,
            'iconic': iconic,
            'ui_mode': ui_mode,
            'current_model': current_model,
            'borrow_in_progress': borrow_in_progress,
            'test_cloak': bool(test_cloak),
            'checks': checks,
            'warnings': warnings,
            'elapsed_ms': round((time.monotonic() - t0) * 1000.0, 1),
        }
        if not overall_ok:
            first_err = next((item for item in checks.values() if not item.get('ok')), {})
            out['error_code'] = str(first_err.get('error_code') or 'smoke_check_failed')
            out['error_message'] = str(first_err.get('error_message') or 'Gemini Dock 冒烟体检未通过。')
        return out

    def list_sessions(self, *, limit: int = 20, cwd: str = '') -> dict:
        rows = self.db.list_dock_sessions(limit=limit, cwd=cwd)
        return {
            'ok': True,
            'count': len(rows),
            'sessions': rows,
        }

    def _commit_reply(
        self, task_id: str, *, reply_text: str, reply_source: str, summary: str, finished_at: str,
        model: str = '', reconcile: bool = False,
    ) -> tuple[bool, int | None]:
        return self.db.commit_dock_reply(
            task_id, reply_text=reply_text, reply_source=reply_source, summary=summary,
            finished_at=finished_at, model=model, reconcile=reconcile,
        )

    def _reconcile_result(self, row: dict) -> bool:
        if not row.get('cwd') or not row.get('result_path') or self.db.read_only:
            return False
        root, path = Path(row['cwd']), Path(row['result_path'])

        def result_signature() -> tuple[int, int] | None:
            _validate_handoff_ancestors(root, path)
            st = path.lstat()
            if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_RESULT_BYTES:
                return None
            return st.st_size, st.st_mtime_ns

        try:
            signature = result_signature()
            if signature is None:
                return False
            time.sleep(self._RESULT_STABILITY_DELAY)
            if result_signature() != signature:
                return False
            reply, error, _, read = _read_result_file_checked(path, root_dir=root, expected_signature=signature)
        except (OSError, ValueError):
            return False
        if error or not read or not reply or not _has_done_marker(reply):
            return False
        with self._state_lock:
            saved, _ = self._commit_reply(
                row['task_id'], reply_text=reply, reply_source='result_file', summary=_summarize_reply(reply),
                finished_at=utc_now(), reconcile=True,
            )
        if saved:
            prev = str(row.get('status') or '')
            self._log_event(row['task_id'], 'reconciled', previous_status=prev, reply_chars=len(reply))
            return prev not in ('queued', 'running')
        return False

    def get_task_status(self, task_id: str) -> dict:
        if not isinstance(task_id, str) or not task_id.strip():
            return {
                'ok': False,
                'found': False,
                'error_code': 'invalid_task_id',
                'error_message': '请提供非空的任务 ID。',
            }
        reconciled = False
        row = self.db.get_dock_task(task_id.strip())
        if row:
            reconcile = _can_reconcile_result_row(row)
            live = row['status'] in ('queued', 'running') or (
                row['status'] == 'cancelled' and not row.get('finished_at')
            )
            if reconcile:
                reconciled = self._reconcile_result(row)
            if live:
                self._reap_stale_dock_tasks()
            if reconcile or live:
                row = self.db.get_dock_task(task_id.strip())
        if row is None:
            return {
                'ok': False,
                'found': False,
                'task_id': task_id.strip(),
                'error_code': 'task_not_found',
                'error_message': f'未找到 Dock 任务 {task_id.strip()}',
            }
        if _dock_task_finalized(row):
            with self._state_lock:
                entry = self._active_tasks.pop(row['task_id'], None)
                if entry:
                    if isinstance(entry.get('done_event'), threading.Event):
                        entry['done_event'].set()
                    if row['status'] == 'completed':
                        # Only wake completed tasks. A reaped task may still be generating a result.
                        entry['cancel_event'].set()
        out = dict(row)
        out.pop('request_sha', None)
        if not out.get('request_id'):
            out.pop('request_id', None)
        if not out.get('send_invoked_at'):
            out.pop('send_invoked_at', None)
        if out.get('ambiguous'):
            out['ambiguous'] = True
        else:
            out.pop('ambiguous', None)
        out['host_commands'] = bool(out.get('host_commands', 1))
        out['found'] = True
        if reconciled and row['status'] == 'completed':
            out['reconciled'] = True
        out['stop_confirmed'] = _dock_stop_confirmed(row)
        _attach_result_progress(out)
        _attach_event_log_path(out, self.db.path.parent)
        out['ok'] = row['status'] not in ('failed', 'timed_out', 'needs_login', 'needs_approval', 'cancelled', 'interrupted')
        sess = self.db.get_dock_session(row['session_id']) if row['session_id'] else None
        if sess:
            out['conversation_id'] = sess['conversation_id']
            out['conversation_url'] = sess['conversation_url']
            out['turns'] = sess['turns']
            if not out.get('model'):
                out['model'] = str(sess.get('model') or DEFAULT_DOCK_MODEL)
        out['mode'] = row.get('mode') or 'task'
        if row['status'] == 'needs_login':
            out['needs_login'] = True
        if row['status'] == 'needs_approval':
            out['needs_approval'] = True
        return out

    def wait_task_status(
        self,
        task_id: str,
        *,
        wait_seconds: float = 0.0,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        """Bounded long-poll status query; cancelling only ends waiting without stopping the task."""
        wait = max(0.0, float(wait_seconds or 0.0))
        res = self.get_task_status(task_id)
        if wait <= 0.0 or not res.get('found') or _is_task_wait_terminal(res):
            return res
        deadline = time.monotonic() + wait
        interval = 0.25
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return res
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return res
            with self._state_lock:
                entry = self._active_tasks.get(res['task_id'])
                done_event = entry.get('done_event') if entry else None
            step = min(interval, remaining)
            if isinstance(done_event, threading.Event) and cancel_event is not None:
                _CombinedCancelEvent(done_event, cancel_event).wait(step)
            elif isinstance(done_event, threading.Event):
                done_event.wait(step)
            elif cancel_event is not None:
                cancel_event.wait(step)
            else:
                time.sleep(step)
            interval = min(1.0, interval * 2.0)
            res = self.get_task_status(task_id)
            if not res.get('found') or _is_task_wait_terminal(res):
                return res

    def _find_local_session_task(
        self, session_id: str, conversation_id: str, *, exclude_task_id: str, include_queued: bool,
    ) -> str:
        get_task = getattr(self.db, 'get_dock_task', None)
        with self._state_lock:
            for tid, entry in list(self._active_tasks.items()):
                if tid == exclude_task_id or (not include_queued and entry.get('status') == 'queued'):
                    continue
                if (session_id and entry.get('session_id') == session_id) or (
                    conversation_id and _same_conv_id(entry.get('conversation_id'), conversation_id)
                ):
                    if callable(get_task) and _dock_task_finalized(get_task(tid)):
                        self._active_tasks.pop(tid, None)
                        continue
                    return tid
        return ''

    def _has_newer_active_task_for_conv(
        self, *, task_id: str, session_id: str, conversation_id: str,
    ) -> bool:
        if self._find_local_session_task(session_id, conversation_id, exclude_task_id=task_id, include_queued=False):
            return True
        if session_id or conversation_id:
            rows = self.db.list_active_dock_tasks(
                session_id=session_id,
                conversation_id=conversation_id,
                exclude_task_id=task_id,
                statuses=('running',),
                include_unconfirmed_cancelled=True,
                limit=1,
            )
            if rows:
                return True
        return False

    def _stop_driver_locked(self, conversation_id: str) -> dict:
        if not conversation_id:
            return {'ok': False, 'stopped': False, 'error': 'missing_conversation_id'}
        try:
            stop = self.driver.stop_conversation
            kwargs = {}
            if _fn_accepts_kwarg(stop, 'deadline'):
                kwargs['deadline'] = time.monotonic() + self._STOP_TIMEOUT
            res = stop(conversation_id, return_to_original=True, **kwargs)
        except Exception as exc:
            return {'ok': False, 'stopped': False, 'error': 'stop_exception', 'message': f'停止生成时出错。{exc}'}
        if isinstance(res, dict):
            return {**res, 'ok': bool(res.get('ok', True))}
        return {'ok': True, 'stopped': bool(res)}

    def _confirm_cancelled_stop(self, task_id: str) -> str:
        """Stamp a pending stop or report a competing terminal state."""
        if self.db.confirm_dock_stop(task_id):
            return ''
        row = self.db.get_dock_task(task_id)
        if row and row['status'] in DOCK_TERMINAL_STATUSES and row['status'] not in DOCK_STOP_STATUSES:
            return row['status']
        return ''

    def _stop_task_under_lock(self, *, task_id: str, fallback_conv_id: str = '') -> dict:
        """Re-verify task DB state under _dispatch_lock + dock.lock before stopping Gemini."""
        self._reap_stale_dock_tasks()
        fresh_row = self.db.get_dock_task(task_id)
        if fresh_row is None:
            return {'ok': True, 'stopped': True, 'already_finalized': True, 'status': 'cancelled'}
        fresh_status = fresh_row['status']
        if _dock_stop_confirmed(fresh_row):
            return {'ok': True, 'stopped': True, 'already_finalized': True, 'status': fresh_status}
        fresh_sess_id = str(fresh_row.get('session_id') or '')
        fresh_sess = (self.db.get_dock_session(fresh_sess_id) if fresh_sess_id else None) or {}
        conv_id = str(
            fresh_sess.get('conversation_id')
            or _extract_conversation_id(str(fresh_sess.get('conversation_url') or ''))
            or fallback_conv_id
        )
        if self._has_newer_active_task_for_conv(
            task_id=task_id, session_id=fresh_sess_id, conversation_id=conv_id,
        ):
            return {
                'ok': False, 'stopped': False, 'error': 'superseded_by_new_task',
                'message': '该对话已由新任务接管，无法确认旧任务已停止。',
                'status': fresh_status,
            }
        if not conv_id:
            return {
                'ok': False, 'stopped': False, 'error': 'missing_conversation_id',
                'message': '缺少对话 ID，无法确认 Gemini 已停止生成。',
                'status': fresh_status,
            }
        stop_res = self._stop_driver_locked(conv_id)
        if stop_res.get('ok'):
            if finalized := self._confirm_cancelled_stop(task_id):
                return {**stop_res, 'already_finalized': True, 'status': finalized}
        if fresh_status in DOCK_STOP_STATUSES:
            stop_res = {**stop_res, 'status': fresh_status}
        return stop_res

    def _stop_driver(self, conversation_id: str, *, task_id: str = '', timeout: float | None = None) -> dict:
        if not conversation_id and not task_id:
            return {'ok': False, 'stopped': False, 'error': 'missing_conversation_id'}
        with self._state_lock:
            self._stop_waiters += 1
            if timeout is None:
                timeout = min(self._MAX_STOP_LOCK_WAIT, self._STOP_TIMEOUT * self._stop_waiters)
        try:
            deadline = time.monotonic() + timeout
            with (
                self._acquire_dispatch_lock(timeout=timeout),
                self._acquire_cross_process_lock(timeout=max(0.0, deadline - time.monotonic())),
            ):
                if task_id:
                    return self._stop_task_under_lock(task_id=task_id, fallback_conv_id=conversation_id)
                return self._stop_driver_locked(conversation_id)
        except Exception as exc:
            if isinstance(exc, (TimeoutError, BusBusy)):
                return {'ok': False, 'stopped': False, 'error': 'stop_lock_timeout', 'message': '等待停止操作的窗口锁超时，请重试取消。'}
            return {'ok': False, 'stopped': False, 'error': 'stop_exception', 'message': f'停止生成时出错。{exc}'}
        finally:
            with self._state_lock:
                self._stop_waiters -= 1

    def _claim_stop_locked(self, entry: dict) -> str | None:
        conv_id = entry.get('conversation_id')
        if not conv_id or entry.get('stop_dispatched') or entry.get('stop_in_progress'):
            return None
        entry['stop_in_progress'] = True
        return conv_id

    def _release_stop_claim(self, entry: dict, *, confirmed: bool) -> None:
        with self._stop_condition:
            entry['stop_in_progress'] = False
            if confirmed:
                entry['stop_dispatched'] = True
            self._stop_condition.notify_all()

    def _run_claimed_stop(self, entry: dict, conv_id: str) -> dict:
        result = {}
        try:
            result = self._stop_driver(conv_id, task_id=str(entry.get('task_id') or ''))
            return result
        finally:
            self._release_stop_claim(entry, confirmed=bool(result.get('ok')))

    def _stop_once(self, entry: dict) -> bool:
        # Let an in-flight cancellation finish before deciding whether this waiter must retry.
        with self._stop_condition:
            if not self._stop_condition.wait_for(
                lambda: not entry.get('stop_in_progress'), timeout=self._MAX_STOP_LOCK_WAIT + self._STOP_TIMEOUT,
            ):
                return False
            row = self.db.get_dock_task(entry['task_id'])
            if _dock_task_finalized(row) or entry.get('stop_dispatched'):
                return True
            conv_id = self._claim_stop_locked(entry)
        return conv_id is not None and bool(self._run_claimed_stop(entry, conv_id).get('ok'))

    def _ensure_cancelled_stopped(self, active_entry: dict, out: dict | None) -> dict | None:
        if out and out.get('status') == 'cancelled' and not out.get('finished_at'):
            self._stop_once(active_entry)
            refreshed = self.db.get_dock_task(active_entry['task_id'])
            if refreshed is not None:
                out['finished_at'] = refreshed['finished_at']
                out['stop_confirmed'] = _dock_stop_confirmed(refreshed)
        return out

    @staticmethod
    def _cancel_unconfirmed(task_id: str, stop_res: dict) -> dict:
        clean_driver = dict(stop_res) if isinstance(stop_res, dict) else {}
        for key in ('url', 'blocked_url'):
            if clean_driver.get(key):
                clean_driver[key] = _redact_dock_url(str(clean_driver[key]))
        blocked_url = str(clean_driver.get('blocked_url') or '')
        return {
            'ok': False, 'cancelled': True, 'stop_confirmed': False,
            'task_id': task_id, 'status': 'cancel_unconfirmed', 'driver': clean_driver,
            'error_code': str(clean_driver.get('error') or 'stop_unconfirmed'),
            'error_message': str(clean_driver.get('message') or '无法确认 Gemini 是否已停止生成，请重试取消。'),
            **({'blocked_url': blocked_url} if clean_driver.get('error') == 'window_blocked_by_approval' else {}),
        }

    @staticmethod
    def _cancel_already_finished(task_id: str, status: str) -> dict:
        return {
            'ok': True, 'cancelled': False, 'stop_confirmed': True,
            'task_id': task_id, 'status': status, 'message': f'任务已结束，当前状态为 {status}。',
        }

    def _cancel_active_tasks(self, target_id: str) -> dict | None:
        with self._state_lock:
            matches = [entry for key, entry in self._active_tasks.items() if not target_id or key == target_id]
            pending = []
            finalized = {}
            for entry in matches:
                entry['cancel_event'].set()
                tid = entry['task_id']
                needs_stop = bool(
                    entry.get('submitted') or entry.get('submitting')
                    or (entry.get('status', 'running') == 'running' and entry.get('conversation_id')
                        and 'submitted' not in entry)
                )
                if entry.get('status') == 'queued' and self.db.update_dock_task(
                    tid, expected_status='queued', status='cancelled', finished_at=utc_now(),
                    error_code='cancelled', error_message='已按请求取消任务。',
                ):
                    continue
                updated = self.db.update_dock_task(
                    tid, expected_status='running', status='cancelled', finished_at='' if needs_stop else utc_now(),
                    error_code='cancelled', error_message='已按请求取消任务。',
                )
                if not updated:
                    row = self.db.get_dock_task(tid)
                    if not row:
                        continue
                    if _dock_stop_confirmed(row):
                        finalized[tid] = row['status']
                        continue
                    if row['status'] not in DOCK_STOP_STATUSES:
                        continue
                    needs_stop = True
                if needs_stop:
                    pending.append(entry)

        if matches:
            stop_res = {}
            failure = None
            for entry in pending:
                tid = entry['task_id']
                with self._stop_condition:
                    ready = self._stop_condition.wait_for(
                        lambda: not entry.get('submitting') and not entry.get('stop_in_progress'),
                        timeout=self._MAX_STOP_LOCK_WAIT + self._STOP_TIMEOUT,
                    )
                    if entry.get('stop_dispatched') or (ready and not entry.get('submitted', True)):
                        if status := self._confirm_cancelled_stop(tid):
                            finalized[tid] = status
                        continue
                    conv_id = self._claim_stop_locked(entry) if ready else None
                if conv_id is None:
                    stop_res = {'ok': False, 'error': 'stop_in_progress' if not ready else 'missing_conversation_id'}
                else:
                    stop_res = self._run_claimed_stop(entry, conv_id)
                if stop_res.get('ok'):
                    status = (stop_res.get('status') if stop_res.get('already_finalized')
                              else self._confirm_cancelled_stop(tid))
                    if status:
                        finalized[tid] = status
                elif failure is None:
                    failure = self._cancel_unconfirmed(tid, stop_res)
            return self._finish_active_cancel(matches, finalized, failure, stop_res)
        return None

    def _finish_active_cancel(
        self, matches: list[dict], finalized: dict[str, str], failure: dict | None, stop_res: dict,
    ) -> dict:
        task_ids = [entry['task_id'] for entry in matches if entry['task_id'] not in finalized]
        if not failure:
            self.join_watchers(timeout=2.0, task_ids={entry['task_id'] for entry in matches})
        if not task_ids:
            tid = matches[0]['task_id']
            out = self._cancel_already_finished(tid, finalized[tid])
        elif failure:
            out = failure
        else:
            with self._state_lock:
                draining = any(tid in self._active_tasks for tid in task_ids)
            out = {
                'ok': True, 'cancelled': True, 'stop_confirmed': True,
                'task_id': task_ids[0], 'status': 'cancelling' if draining else 'cancelled', 'driver': stop_res,
            }
        if len(task_ids) > 1:
            out['task_ids'] = task_ids
        if finalized and len(matches) > 1:
            out['finalized_task_ids'] = list(finalized)
        return out

    def cancel_task(self, task_id: str = '') -> dict:
        self._reap_stale_dock_tasks()
        target_id = (task_id or '').strip()
        local = self._cancel_active_tasks(target_id)
        if local is not None:
            if target_id:
                self._log_event(
                    target_id, 'cancel_requested', status=local.get('status', ''),
                    stop_confirmed=local.get('stop_confirmed'), error_code=local.get('error_code', ''),
                )
            return local
        if target_id:
            for _ in range(4):
                row = self.db.get_dock_task(target_id)
                if row is None:
                    return {
                        'ok': False,
                        'cancelled': False,
                        'task_id': target_id,
                        'error_code': 'task_not_found',
                        'error_message': f'未找到 Dock 任务 {target_id}',
                    }
                if _dock_stop_confirmed(row):
                    return self._cancel_already_finished(target_id, row['status'])
                retry_stop = row['status'] in DOCK_STOP_STATUSES
                was_running = row['status'] == 'running' or retry_stop
                if not retry_stop and not self.db.update_dock_task(
                    target_id, expected_status=row['status'], status='cancelled',
                    finished_at='' if was_running else utc_now(),
                    error_code='cancelled', error_message='已按请求取消任务。',
                ):
                    continue
                out = {
                    'ok': True, 'cancelled': True, 'task_id': target_id,
                    'status': row['status'] if retry_stop else 'cancelled',
                }
                if was_running:
                    stop_res = self._stop_driver('', task_id=target_id)
                    if not stop_res.get('ok'):
                        return self._cancel_unconfirmed(target_id, stop_res)
                    if stop_res.get('already_finalized'):
                        return self._cancel_already_finished(target_id, stop_res['status'])
                    if stop_res.get('status') in DOCK_STOP_STATUSES:
                        out['status'] = stop_res['status']
                    out['driver'] = stop_res
                self._log_event(target_id, 'cancel_requested', status=out.get('status', ''), stop_confirmed=True)
                return {**out, 'stop_confirmed': True}
            return {
                'ok': False, 'cancelled': False, 'task_id': target_id,
                'error_code': 'cancel_conflict', 'error_message': '任务状态已变化，请重试取消。',
            }

        return {
            'ok': True,
            'cancelled': False,
            'status': 'idle',
            'message': '当前没有活动的 Dock 任务。',
            'driver': {},
        }

    def _find_busy_session_task(
        self, session_id: str, conversation_id: str = '', *, exclude_task_id: str = '', include_queued: bool = True,
    ) -> str:
        self._reap_stale_dock_tasks()
        local = self._find_local_session_task(
            session_id, conversation_id, exclude_task_id=exclude_task_id, include_queued=include_queued,
        )
        if local:
            return local
        rows = self.db.list_active_dock_tasks(
            session_id=session_id, conversation_id=conversation_id, exclude_task_id=exclude_task_id,
            statuses=('queued', 'running') if include_queued else ('running',),
            include_unconfirmed_cancelled=True, limit=1,
        )
        return rows[0]['task_id'] if rows else ''

    def followup(
        self,
        session_id: str,
        prompt: str,
        *,
        timeout: float | None = None,
        model: str = '',
        wait: bool = True,
        host_commands: bool = True,
        request_id: str = '',
        cancel_event: threading.Event | None = None,
        on_task_created: Callable[[str], None] | None = None,
    ) -> dict:
        if not isinstance(session_id, str) or not session_id.strip():
            return {
                'ok': False,
                'status': 'failed',
                'error_code': 'invalid_session_id',
                'error_message': '请提供非空的会话 ID。',
            }
        return self.run_task(
            prompt=prompt,
            session_id=session_id.strip(),
            new_chat=False,
            timeout=timeout,
            model=model,
            wait=wait,
            host_commands=host_commands,
            request_id=request_id,
            cancel_event=cancel_event,
            on_task_created=on_task_created,
        )

    def _replay_request_id(self, request_id: str, request_sha: str) -> dict | None:
        if not request_id:
            return None
        existing = self.db.get_dock_task_by_request_id(request_id)
        if existing is None:
            return None
        if str(existing.get('request_sha') or '') != request_sha:
            return {
                'ok': False,
                'status': 'failed',
                'request_id': request_id,
                'existing_task_id': existing['task_id'],
                'error_code': 'request_id_conflict',
                'error_message': f'request_id {request_id} 已被不同参数占用 ({existing["task_id"]})。',
            }
        status = self.get_task_status(existing['task_id'])
        status['idempotent_replay'] = True
        return status

    @staticmethod
    def _validate_task_inputs(
        prompt: str, model: str, timeout: float | None, *, host_commands: bool = True, request_id: str = '',
    ) -> tuple[str, float, str] | dict:
        if not isinstance(prompt, str) or not prompt.strip():
            return {
                'ok': False,
                'status': 'failed',
                'error_code': 'invalid_prompt',
                'error_message': '请输入非空的任务内容。',
            }
        try:
            explicit_model = normalize_dock_model(model, default='')
        except ValueError as exc:
            return {'ok': False, 'status': 'failed', 'error_code': 'invalid_model', 'error_message': str(exc)}
        eff_timeout = 0.0
        if timeout is not None:
            if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
                with suppress(OverflowError):
                    eff_timeout = float(timeout)
            if not math.isfinite(eff_timeout) or eff_timeout <= 0:
                return {
                    'ok': False, 'status': 'failed', 'error_code': 'invalid_timeout',
                    'error_message': '超时时间必须是大于零的有限数值。',
                }
        clean_req_id, req_err = _validate_request_id(request_id)
        if req_err:
            return {'ok': False, 'status': 'failed', 'error_code': 'invalid_request_id', 'error_message': req_err}
        if not isinstance(host_commands, bool):
            return {
                'ok': False, 'status': 'failed', 'error_code': 'invalid_host_commands',
                'error_message': 'host_commands 必须是布尔值。',
            }
        return explicit_model, eff_timeout, clean_req_id

    def _prepare_task_outbound(
        self, task: _DockTask, prompt: str, eff_timeout: float,
    ) -> tuple[str, str, dict | None]:
        if task.combined_cancel.is_set():
            return '', '', None
        if task.host_commands and not self._cfg_explicit:
            error = self._start_task_worker(task.cwd, task.combined_cancel, task.deadline, eff_timeout)
            if error:
                return '', '', error
        try:
            prompt_path, result_path = self._prepare_handoff(
                task.cwd, task.task_id, task.entry['session_id'], prompt, host_commands=task.host_commands,
                cancel_event=task.combined_cancel, deadline=task.deadline,
            )
            task.prompt_path, task.result_path = prompt_path, result_path
            outbound = _render_inline_bus_message(
                task.cwd, prompt_path, result_path, prompt,
                host_commands=task.host_commands, task_id=task.task_id, is_followup=not task.is_new_session,
            )
            pointer = _render_pointer_bus_message(
                task.cwd, prompt_path, result_path, prompt,
                host_commands=task.host_commands, task_id=task.task_id, is_followup=not task.is_new_session,
            ) if len(prompt) > _INLINE_PROMPT_MAX_CHARS else ''
            return outbound, pointer, None
        except (BusBusy, OSError, ValueError) as exc:
            return '', '', {
                'ok': False, 'status': 'failed', 'cwd': str(task.cwd),
                'error_code': 'handoff_prepare_failed',
                'error_message': f'无法在 {task.cwd} 中准备 {CHANNEL_SUBDIR} 任务文件。{exc}',
            }

    def _preflight_task(
        self,
        prompt: str,
        *,
        cwd: str = '',
        session_id: str = '',
        new_chat: bool = False,
        timeout: float | None = None,
        model: str = '',
        host_commands: bool = True,
        request_id: str = '',
    ) -> tuple[dict | None, dict | None]:
        inputs = self._validate_task_inputs(
            prompt, model, timeout, host_commands=host_commands, request_id=request_id,
        )
        if isinstance(inputs, dict):
            return inputs, None
        blocked, block_reason = check_recursion_guard(cwd)
        if blocked:
            return {'ok': False, 'status': 'failed', 'error_code': 'recursion_blocked', 'error_message': block_reason}, None
        explicit_model, eff_timeout, clean_req_id = inputs
        cfg = self._refresh_cfg()
        if cfg_err := _config_error_message(cfg):
            return {'ok': False, 'status': 'failed', 'error_code': 'config_error', 'error_message': cfg_err}, None
        max_timeout = float(cfg.get('max_timeout', 3600))

        raw_session_id = (session_id or '').strip()
        is_new_session = bool(new_chat) or not raw_session_id
        existing_session: dict | None = None
        if not is_new_session:
            existing_session = self.db.get_dock_session(raw_session_id)
            if existing_session is None:
                return {
                    'ok': False, 'status': 'failed', 'session_id': raw_session_id,
                    'error_code': 'session_not_found', 'error_message': f'未找到 Dock 会话 {raw_session_id}',
                }, None

        try:
            eff_model = explicit_model or normalize_dock_model((existing_session or {}).get('model'))
        except ValueError:
            eff_model = DEFAULT_DOCK_MODEL

        resolved_cwd, err = self._resolve_task_cwd(cwd, existing_session, cfg)
        if resolved_cwd is None:
            return {'ok': False, 'status': 'failed', 'cwd': cwd, 'error_code': 'invalid_cwd', 'error_message': err}, None
        blocked, block_reason = check_recursion_guard(resolved_cwd)
        if blocked:
            return {'ok': False, 'status': 'failed', 'error_code': 'recursion_blocked', 'error_message': block_reason}, None

        request_sha = _compute_request_sha(
            is_followup=not is_new_session, session_id=raw_session_id, new_chat=bool(new_chat),
            cwd=resolved_cwd, model=eff_model, host_commands=host_commands, prompt=prompt,
        ) if clean_req_id else ''
        if replay := self._replay_request_id(clean_req_id, request_sha):
            return replay, None

        eff_timeout = (
            min(float(cfg.get('dock_task_timeout', 300)), max_timeout)
            if timeout is None else max(0.1, min(eff_timeout, max_timeout))
        )
        if existing_session is not None:
            existing_url = str(existing_session.get('conversation_url') or '')
            existing_conv_id = str(existing_session.get('conversation_id') or _extract_conversation_id(existing_url))
            if busy_task := self._find_busy_session_task(
                existing_session['session_id'], existing_conv_id, include_queued=True,
            ):
                return {
                    'ok': False, 'status': 'failed', 'session_id': existing_session['session_id'],
                    'conversation_id': existing_conv_id, 'conversation_url': existing_url,
                    'error_code': 'session_busy', 'error_message': _session_busy_message(busy_task),
                }, None

        return None, {
            'explicit_model': explicit_model, 'eff_model': eff_model, 'eff_timeout': eff_timeout,
            'max_timeout': max_timeout,
            'clean_req_id': clean_req_id, 'request_sha': request_sha, 'resolved_cwd': resolved_cwd,
            'is_new_session': is_new_session, 'existing_session': existing_session,
        }

    def preflight_detached_task(
        self,
        prompt: str,
        *,
        cwd: str = '',
        session_id: str = '',
        new_chat: bool = False,
        timeout: float | None = None,
        model: str = '',
        host_commands: bool = True,
        request_id: str = '',
    ) -> dict | None:
        """Validate inputs and check idempotent replay/conflict before spawning a detached CLI watcher."""
        if not new_chat and session_id is not None and not isinstance(session_id, str):
            return {'ok': False, 'status': 'failed', 'error_code': 'invalid_session_id', 'error_message': '请提供非空的会话 ID。'}
        early, _ = self._preflight_task(
            prompt, cwd=cwd, session_id=session_id, new_chat=new_chat, timeout=timeout,
            model=model, host_commands=host_commands, request_id=request_id,
        )
        return early

    def run_task(
        self,
        prompt: str,
        *,
        cwd: str = '',
        session_id: str = '',
        new_chat: bool = False,
        timeout: float | None = None,
        model: str = '',
        wait: bool = True,
        host_commands: bool = True,
        request_id: str = '',
        cancel_event: threading.Event | None = None,
        on_task_created: Callable[[str], None] | None = None,
    ) -> dict:
        early, pre = self._preflight_task(
            prompt, cwd=cwd, session_id=session_id, new_chat=new_chat, timeout=timeout,
            model=model, host_commands=host_commands, request_id=request_id,
        )
        if early is not None or pre is None:
            return early or {'ok': False, 'status': 'failed', 'error_code': 'preflight_failed', 'error_message': '任务预检失败。'}

        now_epoch = int(time.time())
        task_id = f'dock_{now_epoch}_{secrets.token_hex(4)}'
        is_new_session = pre['is_new_session']
        existing_session = pre['existing_session']
        cur_session_id = f'sess_{now_epoch}_{secrets.token_hex(4)}' if is_new_session else existing_session['session_id']
        resolved_cwd = pre['resolved_cwd']
        eff_model = pre['eff_model']
        eff_timeout = pre['eff_timeout']

        task = _DockTask(
            self, task_id, resolved_cwd, session_id=cur_session_id, existing_session=existing_session,
            model=eff_model, explicit_model=pre['explicit_model'], timeout=eff_timeout,
            max_timeout=pre['max_timeout'], cancel_event=cancel_event,
            host_commands=host_commands, request_id=pre['clean_req_id'], request_sha=pre['request_sha'],
        )
        outbound_text, pointer_text, prep_err = self._prepare_task_outbound(task, prompt, eff_timeout)
        if prep_err is not None:
            return prep_err

        if is_new_session:
            task.session = self.db.create_dock_session({
                'session_id': cur_session_id, 'conversation_id': '', 'conversation_url': '',
                'title': extract_task_title(prompt) or task_id, 'cwd': str(resolved_cwd), 'model': eff_model,
                'mode': 'task', 'turns': 0, 'status': 'active',
            })
        return task.run(outbound_text, pointer_text, on_task_created, wait=wait)

    @staticmethod
    def _resolve_task_cwd(cwd: str, existing_session: dict | None, cfg: dict) -> tuple[Path | None, str]:
        raw_cwd = cwd.strip() if isinstance(cwd, str) else cwd
        saved = str((existing_session or {}).get('cwd') or '').strip()
        if raw_cwd in ('', None):
            raw_cwd = saved
        if not isinstance(raw_cwd, str) or not raw_cwd:
            return None, '请在 cwd 中指定项目目录的绝对路径。'
        try:
            resolved, err = validate_cwd(raw_cwd, cfg)
            if resolved is not None and saved and not _matches_session_cwd(saved, resolved):
                return None, '续聊的工作目录必须与已保存的会话目录一致。'
            return resolved, err
        except (OSError, RuntimeError, ValueError) as exc:
            return None, str(exc)

    @staticmethod
    def _start_task_worker(
        resolved_cwd: Path, combined_cancel: threading.Event | _CombinedCancelEvent, deadline: float, timeout: float,
    ) -> dict | None:
        try:
            worker_ok, worker_err = ensure_bus_worker_running(cancel_event=combined_cancel, deadline=deadline)
        except (OSError, ValueError) as exc:
            worker_ok, worker_err = False, str(exc)
        if worker_ok:
            return None
        if worker_err in ('cancelled', 'timed_out'):
            return {
                'ok': False, 'status': worker_err, 'cwd': str(resolved_cwd), 'error_code': worker_err,
                'error_message': '任务已取消。' if worker_err == 'cancelled' else _format_timeout_message(timeout),
            }
        base_msg = '后台命令总线守护进程未运行且自动启动失败，请先运行 gemini-bus.cmd start。'
        return {
            'ok': False, 'status': 'failed', 'cwd': str(resolved_cwd),
            'error_code': 'worker_not_running',
            'error_message': f'{base_msg} ({worker_err})' if worker_err else base_msg,
        }

    def _prepare_handoff(
        self, resolved_cwd: Path, task_id: str, cur_session_id: str, prompt: str,
        *, host_commands: bool = True, cancel_event=None, deadline: float | None = None,
    ) -> tuple[Path, Path]:
        channel_dir = resolved_cwd / CHANNEL_SUBDIR
        if host_commands:
            self._ensure_project_watched(resolved_cwd, cancel_event=cancel_event, deadline=deadline)
        add_git_exclude(resolved_cwd)
        handoff_dir = channel_dir / 'dock' / task_id
        prompt_path = handoff_dir / 'prompt.md'
        result_path = handoff_dir / 'result.md'
        _validate_handoff_ancestors(resolved_cwd, prompt_path)
        ensure_real_dir(prompt_path.parent)
        with ExitStack() as stack:
            _pin_handoff_path(resolved_cwd, prompt_path, stack)
            with suppress(FileNotFoundError):
                info = prompt_path.lstat()
                if is_name_surrogate_reparse(info) or not stat.S_ISREG(info.st_mode):
                    raise ValueError(f'任务提示文件不安全。{prompt_path}')
            atomic_write(
                prompt_path,
                _render_handoff_prompt(
                    task_id=task_id, session_id=cur_session_id, cwd=resolved_cwd,
                    prompt_path=prompt_path, result_path=result_path, user_prompt=prompt,
                    host_commands=host_commands,
                ),
            )
        return prompt_path, result_path

    def _end_wait(self, entry: dict, finish: Callable, *, lease_lost: bool = False) -> dict:
        # Reaped leases end observation without stopping a potential late reply.
        row = self.db.get_dock_task(entry['task_id'])
        if _dock_task_finalized(row):
            return finish(row['status'])
        if lease_lost and (not row or row['status'] not in DOCK_STOP_STATUSES):
            return finish('interrupted', error_code='stale_lease_expired', error_message='Dock 任务心跳超时，任务中断。')
        return finish('cancelled', error_code='cancelled', error_message='任务已取消。',
                      stop_confirmed=self._stop_once(entry))

    def _resolve_wait_mounted(self, is_followup: bool, folder_bound: bool | None, resolved_cwd: Path) -> bool:
        if not is_followup and folder_bound is not None:
            return folder_bound
        with suppress(Exception):
            return bool(getattr(self.driver, 'is_folder_mounted', lambda _: True)(resolved_cwd))
        return True

    @staticmethod
    def _poll_receipt_progress(
        channel: Path, watch_state: dict, *, host_commands: bool, max_age_ns: int, now: float | None = None,
    ) -> bool:
        receipt = _latest_receipt_mtime(channel)
        if receipt is None:
            return False
        previous = watch_state['last_receipt']
        watch_state['last_receipt'] = receipt
        fresh = previous is not None and receipt > previous and 0 <= time.time_ns() - receipt <= max_age_ns
        if fresh and host_commands:
            watch_state['last_receipt_activity'] = time.monotonic() if now is None else now
        return fresh

    def _try_extend_deadline(
        self, *, active_entry: dict, mounted: bool, host_commands: bool, channel: Path, watch_state: dict,
        now: float, start_mono: float, timeout: float, deadline: float, max_deadline: float, extended_count: int,
    ) -> tuple[float, int, bool]:
        if deadline >= max_deadline:
            return deadline, extended_count, False
        window = min(_PROGRESS_EXTEND_WINDOW, timeout * 0.5)
        reason = ''
        last_size_growth = float(watch_state.get('last_size_growth') or 0.0)
        if last_size_growth > 0.0 and 0.0 <= now - last_size_growth <= window:
            reason = 'result_growth'
            watch_state['receipt_extensions'] = 0
        elif (
            mounted and host_commands
            and int(watch_state.get('max_size') or 0) > 0
            and int(watch_state.get('receipt_extensions') or 0) < 1
        ):
            self._poll_receipt_progress(
                channel, watch_state, host_commands=True,
                max_age_ns=int(_PROGRESS_EXTEND_WINDOW * 1_000_000_000), now=now,
            )
            last_rcpt = float(watch_state.get('last_receipt_activity') or 0.0)
            if last_rcpt > 0.0 and 0.0 <= now - last_rcpt <= window:
                reason = 'host_receipt'
                watch_state['receipt_extensions'] = int(watch_state.get('receipt_extensions') or 0) + 1
        if not reason:
            return deadline, extended_count, False
        new_deadline = min(max_deadline, deadline + min(_PROGRESS_EXTEND_STEP, timeout))
        if new_deadline <= deadline:
            return deadline, extended_count, False
        extended_count += 1
        self._log_event(
            active_entry['task_id'], 'deadline_extended',
            reason=reason, extended_count=extended_count,
            new_timeout=round(new_deadline - start_mono, 1),
            result_bytes=watch_state.get('size') or None,
        )
        return new_deadline, extended_count, True

    def _wait_for_result(
        self, *, active_entry: dict, resolved_cwd: Path, result_path: Path, session: dict,
        timeout: float, deadline: float, heartbeat: Callable[[], bool], is_followup: bool,
        combined_cancel: threading.Event | _CombinedCancelEvent, cancelled: Callable[[], bool],
        finish: Callable[..., dict], folder_bound: bool | None = None, max_deadline: float | None = None,
        host_commands: bool = True,
    ) -> dict:
        """Wait for a stable result.md ending with DONE without keeping the UI reserved."""
        mounted = self._resolve_wait_mounted(is_followup, folder_bound, resolved_cwd)
        channel = resolved_cwd / CHANNEL_SUBDIR
        deferred_checks = 0
        start_mono = deadline - timeout
        eff_max_deadline = max(deadline, max_deadline) if max_deadline is not None else deadline
        extended_count = 0
        watch_state = {
            'has_partial': False, 'last_growth': 0.0, 'last_size_growth': 0.0,
            'last_receipt': _latest_receipt_mtime(channel) if mounted else None,
            'last_receipt_activity': 0.0, 'size': 0, 'max_size': 0, 'receipt_extensions': 0,
        }
        nudge_state = {'total': 0, 'no_progress': 0, 'last_size': 0}

        def defer_check() -> bool:
            nonlocal deferred_checks
            if not mounted or deferred_checks >= 1:
                return False
            if watch_state['has_partial'] and 0.0 <= time.monotonic() - watch_state['last_growth'] <= 30.0:
                deferred_checks += 1
                return True
            if self._poll_receipt_progress(channel, watch_state, host_commands=host_commands, max_age_ns=30_000_000_000):
                deferred_checks += 1
                return True
            return False

        def run_inspection(visit_deadline: float | None) -> tuple[dict, dict | None, dict | None]:
            nonlocal deferred_checks
            inspected = self._inspect_result(active_entry, combined_cancel, heartbeat, cancelled, visit_deadline)
            deferred_checks = 0
            if mounted and visit_deadline is not None:
                self._poll_receipt_progress(channel, watch_state, host_commands=host_commands, max_age_ns=60_000_000_000)
            if inspected.get('cancelled') or inspected.get('error') == 'cancelled' or cancelled():
                return {}, None, self._end_wait(active_entry, finish)
            if inspected.get('error') == 'window_blocked_by_approval':
                return {}, inspected, None
            blocked = self._finish_if_blocked(
                session, inspected, finish, approval_dir=None if mounted else resolved_cwd,
            )
            return inspected, None, self._ensure_cancelled_stopped(active_entry, blocked)

        def completed(text: str, source: str) -> dict:
            out = finish('completed', reply_text=text, reply_source=source, increment_turn=True)
            return self._ensure_cancelled_stopped(active_entry, out)

        check_file = self._watch_result_file(
            active_entry, resolved_cwd, result_path, combined_cancel, finish, completed, watch_state,
        )
        first_check = self._MOUNTED_HEALTH_CHECK_AFTER if mounted else self._UNMOUNTED_APPROVAL_CHECK_AFTER
        recheck = self._MOUNTED_HEALTH_RECHECK_INTERVAL if mounted else self._UNMOUNTED_APPROVAL_RECHECK_INTERVAL
        next_check = time.monotonic() + first_check
        while True:
            lease_lost = heartbeat() is False
            if lease_lost or cancelled():
                return self._end_wait(active_entry, finish, lease_lost=lease_lost)
            now = time.monotonic()
            expired = now >= deadline
            result, no_usable_file, _ = check_file(expired)
            if result:
                return result
            if expired:
                deadline, extended_count, extended = self._try_extend_deadline(
                    active_entry=active_entry, mounted=mounted, host_commands=host_commands, channel=channel,
                    watch_state=watch_state, now=now, start_mono=start_mono,
                    timeout=timeout, deadline=deadline, max_deadline=eff_max_deadline, extended_count=extended_count,
                )
                expired = not extended
            check_due = no_usable_file and now >= next_check
            if not expired and check_due and defer_check():
                next_check = now + recheck
                check_due = False
            if expired or check_due:
                state, other_tab, early, expired, _ = self._inspect_and_recheck(
                    run_inspection, check_file, expired, deadline,
                )
                if early:
                    return early
                if expired:
                    if other_tab:
                        if cancelled():
                            return self._end_wait(active_entry, finish)
                        return self._ensure_cancelled_stopped(
                            active_entry, self._finish_if_blocked(session, other_tab, finish),
                        )
                    stopped = self._stop_once(active_entry)
                    if state.get('url'):
                        self._sync_session_identity(
                            session, conv_id=active_entry['conversation_id'], conv_url=str(state['url']),
                        )
                    return finish(
                        'timed_out', error_code='timed_out', stop_confirmed=stopped,
                        error_message=_format_timeout_message(deadline - start_mono, session.get('conversation_url', '')),
                    )
                nudge_out = self._maybe_nudge_incomplete_result(
                    state=state, active_entry=active_entry, resolved_cwd=resolved_cwd, result_path=result_path,
                    session=session, nudge_state=nudge_state, current_size=watch_state['size'],
                    has_partial=watch_state['has_partial'], combined_cancel=combined_cancel, heartbeat=heartbeat,
                    cancelled=cancelled, deadline=deadline, finish=finish,
                )
                if nudge_out:
                    return nudge_out
                next_check = time.monotonic() + recheck
            combined_cancel.wait(max(0.0, min(self._DISK_POLL_INTERVAL, deadline - time.monotonic())))

    def _maybe_nudge_incomplete_result(
        self, *, state: dict, active_entry: dict, resolved_cwd: Path, result_path: Path, session: dict,
        nudge_state: dict, current_size: int, has_partial: bool, combined_cancel: threading.Event | _CombinedCancelEvent,
        heartbeat: Callable[[], bool], cancelled: Callable[[], bool], deadline: float, finish: Callable[..., dict],
    ) -> dict | None:
        idle = state.get('ok') is not False and not state.get('error') and state.get('busy') is False
        action_count = state.get('response_action_count')
        has_actions = bool(state.get('has_response_actions')) or (type(action_count) is int and action_count > 0)
        if not (idle and has_actions):
            return None
        if current_size > nudge_state['last_size']:
            nudge_state['no_progress'] = 0
        if nudge_state['no_progress'] >= _MAX_NO_PROGRESS_NUDGES or nudge_state['total'] >= _MAX_TOTAL_NUDGES:
            detail = '仍未在 result.md 末尾写入独立 DONE' if has_partial else '仍未创建并写入带独立 DONE 的 result.md'
            return finish(
                'failed', error_code='missing_done_marker', stop_confirmed=True,
                error_message=(
                    f'任务已停止生成且经 {nudge_state["total"]} 次续推'
                    f'（连续无进展 {nudge_state["no_progress"]} 次）后{detail}，'
                    f'请检查 {result_path}。'
                ),
            )
        nudge_res = self._send_continue_nudge(
            active_entry, resolved_cwd, result_path, session, has_partial,
            combined_cancel, heartbeat, cancelled, deadline,
        )
        if nudge_res.get('cancelled') or nudge_res.get('error') == 'cancelled' or cancelled():
            return self._end_wait(active_entry, finish)
        if _is_blocked_state(nudge_res):
            blocked = self._finish_if_blocked(session, nudge_res, finish)
            return self._ensure_cancelled_stopped(active_entry, blocked)
        if nudge_res.get('ok'):
            nudge_state['total'] += 1
            nudge_state['no_progress'] += 1
            nudge_state['last_size'] = current_size
            self._log_event(
                active_entry['task_id'], 'continue_nudge',
                nudge=nudge_state['total'], no_progress=nudge_state['no_progress'], result_bytes=current_size,
            )
        return None

    def _send_continue_nudge(
        self, active_entry: dict, resolved_cwd: Path, result_path: Path, session: dict, has_partial: bool,
        combined_cancel: threading.Event | _CombinedCancelEvent, heartbeat: Callable[[], bool],
        cancelled: Callable[[], bool], deadline: float,
    ) -> dict:
        conv_id = active_entry.get('conversation_id') or ''
        submit_fn = getattr(self.driver, 'fast_submit_task', None)
        if not conv_id or not callable(submit_fn):
            return {}
        remaining = deadline - time.monotonic()
        if remaining <= 1.0:
            return {}
        nudge_text = (
            f'[Continue] Continue completing any remaining items, preserve existing progress in `{result_path}`, '
            'and append a standalone `DONE` on the final line only when completely finished.'
            if has_partial else
            f'[Continue] Write the complete task result to `{result_path}` '
            'and append a standalone `DONE` on the final line only when completely finished.'
        )
        lock_timeout = min(25.0, remaining)
        lock_args = {'task_id': active_entry['task_id'], 'cancel_event': combined_cancel, 'heartbeat': heartbeat}
        with suppress(Exception):
            lock_deadline = time.monotonic() + lock_timeout
            with (
                self._acquire_dispatch_lock(timeout=lock_timeout, **lock_args),
                self._acquire_cross_process_lock(timeout=max(0.0, lock_deadline - time.monotonic()), **lock_args),
            ):
                if cancelled() or time.monotonic() >= deadline:
                    return {'cancelled': cancelled()}
                kwargs: dict = {}
                if _fn_accepts_kwarg(submit_fn, 'cwd'):
                    kwargs['cwd'] = str(resolved_cwd)
                if _fn_accepts_kwarg(submit_fn, 'cancel_event'):
                    kwargs['cancel_event'] = combined_cancel
                if _fn_accepts_kwarg(submit_fn, 'deadline'):
                    kwargs['deadline'] = deadline
                res = submit_fn(
                    nudge_text, new_conversation=False, conversation_id=conv_id,
                    model=str(session.get('model') or DEFAULT_DOCK_MODEL), return_to_original=True, **kwargs,
                )
                return res if isinstance(res, dict) else {}
        return {}

    def _inspect_result(
        self, active_entry: dict, combined_cancel: threading.Event | _CombinedCancelEvent,
        heartbeat: Callable[[], bool], cancelled: Callable[[], bool], visit_deadline: float | None,
    ) -> dict:
        conv_id = active_entry['conversation_id']
        lock_timeout = 15.0 if visit_deadline is None else min(15.0, max(0.0, visit_deadline - time.monotonic()))
        inspect_fn = getattr(self.driver, 'inspect_conversation', None)
        if conv_id and callable(inspect_fn):
            lock_args = {
                'task_id': active_entry['task_id'], 'cancel_event': combined_cancel,
                'heartbeat': heartbeat,
            }
            with suppress(Exception):
                lock_deadline = time.monotonic() + lock_timeout
                with (
                    self._acquire_dispatch_lock(timeout=lock_timeout, **lock_args),
                    self._acquire_cross_process_lock(timeout=max(0.0, lock_deadline - time.monotonic()), **lock_args),
                ):
                    if cancelled() or (visit_deadline is not None and time.monotonic() >= visit_deadline):
                        return {}
                    inspect_kwargs = {}
                    if _fn_accepts_kwarg(inspect_fn, 'cancel_event'):
                        inspect_kwargs['cancel_event'] = combined_cancel
                    if visit_deadline is not None and _fn_accepts_kwarg(inspect_fn, 'deadline'):
                        inspect_kwargs['deadline'] = visit_deadline
                    res = inspect_fn(conv_id, return_to_original=True, **inspect_kwargs)
                if isinstance(res, dict):
                    return res
        return {}

    @staticmethod
    def _inspect_and_recheck(
        run_inspection: Callable, check_file: Callable, expired: bool, deadline: float,
    ) -> tuple[dict, dict | None, dict | None, bool, bool]:
        state, other_tab, early = run_inspection(None if expired else deadline)
        if early:
            return state, other_tab, early, expired, False
        # A reply may have arrived while the UI was being inspected.
        was_expired = expired
        expired = time.monotonic() >= deadline
        result, _, file_missing = check_file(expired)
        if not result and expired and not was_expired and not other_tab and (not state or state.get('error') == 'timed_out'):
            state, other_tab, result = run_inspection(None)
            if not result:
                result, _, file_missing = check_file(True)
        return state, other_tab, result, expired, file_missing

    def _watch_result_file(
        self, active_entry: dict, resolved_cwd: Path, result_path: Path, combined_cancel: threading.Event | _CombinedCancelEvent,
        finish: Callable, completed: Callable, watch_state: dict | None = None,
    ) -> Callable[[bool], tuple[dict | None, bool, bool]]:
        def file_error(code: str, message: str) -> dict:
            return finish('failed', error_code=code, error_message=message, stop_confirmed=self._stop_once(active_entry))

        incomplete_signature: tuple[int, int] | None = None
        last_signature: tuple[int, int] | None = None
        unchanged = 0
        file_missing = False

        def result_signature() -> tuple[tuple[int, int] | None, dict | None]:
            nonlocal incomplete_signature, file_missing
            file_missing = False
            try:
                _validate_handoff_ancestors(resolved_cwd, result_path)
                st = result_path.lstat()
            except ValueError as exc:
                return None, file_error('invalid_result_file', str(exc))
            except PermissionError as exc:
                if getattr(exc, 'winerror', None) not in (5, 32, 33):
                    return None, file_error('invalid_result_file', f'{result_path}: {exc.strerror or exc}')
                st = None
            except FileNotFoundError:
                file_missing = True
                st = None
            except OSError:
                st = None
            if st is not None:
                if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
                    return None, file_error('invalid_result_file', f'拒绝读取链接或非普通文件: {result_path}')
                if st.st_size > MAX_RESULT_BYTES:
                    return None, file_error('result_too_large', f'文件超过体积上限 ({MAX_RESULT_BYTES} B): {result_path}')
            signature = (st.st_size, st.st_mtime_ns) if st and st.st_size > 0 else None
            if signature != incomplete_signature:
                incomplete_signature = None
            return signature, None

        def check_result(*, expired: bool) -> dict | None:
            nonlocal incomplete_signature, last_signature, unchanged
            signature, error = result_signature()
            if error:
                return error
            if signature is not None and signature != last_signature and watch_state is not None:
                now_growth = time.monotonic()
                watch_state['last_growth'] = now_growth
                if signature[0] > int(watch_state.get('max_size') or 0):
                    watch_state['max_size'] = signature[0]
                    watch_state['last_size_growth'] = now_growth
                    watch_state['receipt_extensions'] = 0
            unchanged = unchanged + 1 if signature is not None and signature == last_signature else 0
            last_signature = signature
            if signature is None or signature == incomplete_signature:
                return None
            if unchanged < 2:
                if not expired:
                    return None
                # A file first seen at the deadline still needs a matching second stat.
                if combined_cancel.wait(self._RESULT_STABILITY_DELAY):
                    return self._end_wait(active_entry, finish)
                confirmed, error = result_signature()
                if error or confirmed != signature:
                    return error
            reply, err_code, err_msg, was_read = _read_result_file_checked(
                result_path, root_dir=resolved_cwd, expected_signature=signature,
            )
            if err_code:
                return file_error(err_code, err_msg)
            if reply and _has_done_marker(reply):
                return completed(reply, 'result_file')
            if was_read:
                incomplete_signature = signature
            return None

        def check(expired: bool) -> tuple[dict | None, bool, bool]:
            result = check_result(expired=expired)
            if watch_state is not None:
                watch_state['has_partial'] = (not file_missing) and (last_signature is not None)
                watch_state['size'] = last_signature[0] if watch_state['has_partial'] and last_signature else 0
            no_usable_file = last_signature is None or last_signature == incomplete_signature
            return result, no_usable_file, file_missing

        return check

    def _finish_if_blocked(
        self, session: dict, res: dict, finish: Callable[..., dict], *, sync_identity: bool = True,
        approval_dir: Path | None = None,
    ) -> dict | None:
        login = res.get('needs_login') or res.get('status') == 'needs_login'
        other_tab = res.get('error') == 'window_blocked_by_approval'
        # Readiness checks can see a blocking card before the driver gets to borrow the tab.
        if not sync_identity and not other_tab and res.get('needs_approval'):
            current_id = str(res.get('conversation_id') or _extract_conversation_id(str(res.get('url') or '')))
            sess_conv_id = str(session.get('conversation_id') or '')
            if not sess_conv_id or not _same_conv_id(current_id, sess_conv_id):
                other_tab = True
                res = {**res, 'blocked_url': res.get('url')}
        if not (login or other_tab or res.get('needs_approval') or res.get('status') == 'needs_approval'):
            return None
        if sync_identity and not other_tab:
            url = str(res.get('url') or session.get('conversation_url') or '')
            conv_id = str(res.get('conversation_id') or _extract_conversation_id(url) or session.get('conversation_id') or '')
            self._sync_session_identity(session, conv_id=conv_id, conv_url=url)
        if login:
            return finish('needs_login', error_code='needs_login', error_message=_LOGIN_HINT)
        buttons = res.get('approval_buttons')
        url = _redact_dock_url(str(session.get('conversation_url') or res.get('url') or '').strip())
        if other_tab:
            blocked_url = _redact_dock_url(str(res.get('blocked_url') or res.get('url') or ''))
            return finish('needs_approval', error_code='window_blocked_by_approval', blocked_url=blocked_url,
                          error_message='请先在 Gemini Desktop 的另一个标签页处理授权请求。',
                          approval_buttons=buttons)
        if approval_dir is not None:
            message = f'请在 {url or "Gemini Desktop"} 核对目录 {approval_dir} 的授权请求，确认后点击「允许」。'
        else:
            message = f'请在 {url or "Gemini Desktop"} 核对授权请求，确认后点击「允许」。'
        return finish('needs_approval', error_code='needs_approval', error_message=message, approval_buttons=buttons)

    def _sync_session_identity(self, session: dict, *, conv_id: str, conv_url: str) -> None:
        """Persist only real conversation IDs/URLs (never bare /app or login pages)."""
        resolved_id = conv_id or _extract_conversation_id(conv_url)
        if not resolved_id or (session.get('conversation_id') and not _same_conv_id(resolved_id, session['conversation_id'])):
            return
        upd: dict = {}
        if not session.get('conversation_id'):
            session['conversation_id'] = resolved_id
            upd['conversation_id'] = resolved_id
        redacted_url = _redact_dock_url(conv_url) if conv_url else ''
        clean_url = (
            redacted_url
            if _same_conv_id(_extract_conversation_id(redacted_url), resolved_id)
            else f'https://gemini.google.com/app/{resolved_id}'
        )
        if clean_url != session.get('conversation_url'):
            session['conversation_url'] = clean_url
            upd['conversation_url'] = clean_url
        if upd:
            self.db.update_dock_session(session['session_id'], **upd)

    @staticmethod
    def _pending_stop(entry: dict | None, session: dict, stop_confirmed: bool) -> tuple[bool, bool]:
        """Return whether a stop is pending and whether a submitted task lacks a safe target."""
        if stop_confirmed or not entry or entry.get('submitted') is not True:
            return False, False
        has_target = not entry.get('conversation_mismatch') and bool(
            entry.get('conversation_id') or entry.get('submitting') or session.get('conversation_id')
        )
        return has_target, not has_target

    def _resolve_finish_conflict(
        self, task_id: str, pending_stop: bool, missing_target: bool, finished_at: str,
    ) -> dict | None:
        committed = self.db.get_dock_task(task_id)
        if pending_stop or not committed or committed['status'] != 'cancelled' or committed.get('finished_at'):
            return committed
        fields = {'finished_at': finished_at}
        if missing_target:
            fields.update(summary=_CANCEL_NO_ID, error_message=_CANCEL_NO_ID)
        if self.db.update_dock_task(task_id, expected_status='cancelled', expected_finished_at='', **fields):
            return {**committed, **fields}
        return self.db.get_dock_task(task_id) or committed

    def _commit_completed_reply(
        self, task_id: str, *, reply_text: str, reply_source: str, summary: str, finished_at: str, model: str,
    ) -> tuple[bool, int | None]:
        saved, new_turns = self._commit_reply(
            task_id, reply_text=reply_text, reply_source=reply_source, summary=summary,
            finished_at=finished_at, model=model,
        )
        if not saved and reply_source == 'result_file':
            existing = self.db.get_dock_task(task_id)
            if existing and (existing['status'], existing.get('error_code')) in (
                ('interrupted', 'owner_exited'), ('interrupted', 'stale_lease_expired'),
            ):
                return self._commit_reply(
                    task_id, reply_text=reply_text, reply_source=reply_source, summary=summary,
                    finished_at=finished_at, model=model, reconcile=True,
                )
        return saved, new_turns

    def _finish_task(
        self,
        *,
        task_id: str,
        session: dict,
        status: str,
        reply_text: str = '',
        reply_source: str = '',
        error_code: str = '',
        error_message: str = '',
        increment_turn: bool = False,
        prompt_path: Path | None = None,
        result_path: Path | None = None,
        model: str = '',
        borrow_seconds: float | None = None,
        approval_buttons: list | None = None,
        blocked_url: str = '',
        task_cancel: threading.Event | _CombinedCancelEvent | None = None,
        cwd: Path | str | None = None,
        stop_confirmed: bool = False,
        host_commands: bool = True,
        request_id: str = '',
        send_invoked_at: str = '',
        ambiguous: bool = False,
    ) -> dict:
        finished_at = utc_now()
        eff_model = model or str(session.get('model') or DEFAULT_DOCK_MODEL)
        eff_ambiguous = bool(ambiguous) and status != 'completed'
        with self._state_lock:
            if status not in ('completed', 'cancelled', 'interrupted') and task_cancel is not None and task_cancel.is_set():
                status = error_code = 'cancelled'
                error_message = '已按请求取消任务。'
                increment_turn = False
                reply_text = reply_source = ''
            if error_code == 'dock_busy':
                error_message = 'Gemini 正在前台生成回复。请等待完成、切离当前对话或取消当前任务。'
            entry = self._active_tasks.get(task_id)
            stop_confirmed = stop_confirmed or bool(entry and entry.get('stop_dispatched'))
            pending_stop, missing_target = self._pending_stop(entry, session, stop_confirmed)
            db_finished_at = '' if status in DOCK_STOP_STATUSES and pending_stop else finished_at
            if status == 'cancelled' and missing_target:
                error_message = _CANCEL_NO_ID
            if status == 'interrupted' and stop_confirmed:
                error_code = 'interrupted_stopped'
            summary = _summarize_reply(reply_text) if reply_text else error_message
            if status == 'completed' and increment_turn:
                saved, new_turns = self._commit_completed_reply(
                    task_id, reply_text=reply_text, reply_source=reply_source, summary=summary,
                    finished_at=db_finished_at, model=eff_model,
                )
            else:
                saved, new_turns = self.db.finish_dock_task(
                    task_id, session_id=session['session_id'], increment_turn=increment_turn,
                    expected_statuses=('queued', 'running'), status=status, model=eff_model, mode='task',
                    summary=summary, reply_text=reply_text, reply_source=reply_source, error_code=error_code,
                    error_message=error_message, finished_at=db_finished_at,
                    send_invoked_at=send_invoked_at, ambiguous=int(eff_ambiguous),
                )
            popped = self._active_tasks.pop(task_id, None)
            if popped and isinstance(popped.get('done_event'), threading.Event):
                popped['done_event'].set()
        if saved:
            finished_at = db_finished_at
            if increment_turn and new_turns is not None:
                session['turns'] = new_turns
        else:
            committed = self._resolve_finish_conflict(task_id, pending_stop, missing_target, finished_at)
            if committed is not None:
                status = committed['status']
                error_code = committed['error_code']
                error_message = committed['error_message']
                summary = committed['summary']
                reply_text = committed['reply_text']
                finished_at = committed['finished_at']
                reply_source = committed.get('reply_source', '')
                send_invoked_at = str(committed.get('send_invoked_at') or send_invoked_at)
                eff_ambiguous = bool(committed.get('ambiguous')) and status != 'completed'
                latest = self.db.get_dock_session(session['session_id'])
                if latest is not None:
                    session['turns'] = latest['turns']
            else:
                status = error_code = 'cancelled'
                summary = error_message = '已按请求取消任务。'
                reply_text = reply_source = ''

        return self._build_finish_output(
            task_id=task_id, session=session, eff_model=eff_model, cwd=cwd, prompt_path=prompt_path,
            result_path=result_path, host_commands=host_commands, request_id=request_id, status=status,
            reply_source=reply_source, summary=summary, reply_text=reply_text, finished_at=finished_at,
            send_invoked_at=send_invoked_at, ambiguous=eff_ambiguous,
            borrow_seconds=borrow_seconds, blocked_url=blocked_url, approval_buttons=approval_buttons,
            error_code=error_code, error_message=error_message,
        )

    def _build_finish_output(
        self, *, task_id: str, session: dict, eff_model: str, cwd: Path | str | None, prompt_path: Path | None,
        result_path: Path | None, host_commands: bool, request_id: str, status: str, reply_source: str,
        summary: str, reply_text: str, finished_at: str, send_invoked_at: str, ambiguous: bool,
        borrow_seconds: float | None, blocked_url: str, approval_buttons: list | None,
        error_code: str, error_message: str,
    ) -> dict:
        ok = status == 'completed'
        out = {
            'ok': ok,
            **_dock_task_metadata(
                task_id, session, eff_model, cwd, prompt_path, result_path,
                host_commands=host_commands, request_id=request_id,
            ),
            'status': status, 'reply_source': reply_source, 'summary': summary,
            'reply_text': reply_text, 'finished_at': finished_at,
        }
        if send_invoked_at:
            out['send_invoked_at'] = send_invoked_at
        if ambiguous and not ok:
            out['ambiguous'] = True
        if borrow_seconds is not None:
            out['borrow_seconds'] = borrow_seconds
        if error_code == 'window_blocked_by_approval':
            out['blocked_url'] = blocked_url
        if status == 'needs_approval' and approval_buttons is not None:
            out['approval_buttons'] = approval_buttons
        if error_code:
            out['error_code'] = error_code
        if error_message:
            out['error_message'] = error_message
        if status in ('needs_login', 'needs_approval'):
            out[status] = True
        if status in DOCK_STOP_STATUSES:
            out['stop_confirmed'] = _dock_stop_confirmed(out)
        _attach_result_progress(out)
        self._log_event(
            task_id, 'task_finished', status=status, error_code=error_code, reply_source=reply_source,
            reply_chars=len(reply_text) if reply_text else None, ambiguous=ambiguous or None,
            stop_confirmed=out.get('stop_confirmed'),
        )
        _attach_event_log_path(out, self.db.path.parent)
        return out


class _DockTask:
    """Per-call state shared by queueing, locked submission and finalization."""

    def __init__(
        self, service: GeminiDockService, task_id: str, cwd: Path, *, session_id: str, existing_session: dict | None,
        model: str, explicit_model: str, timeout: float, cancel_event: threading.Event | None,
        host_commands: bool = True, request_id: str = '', request_sha: str = '', max_timeout: float | None = None,
    ):
        self.service = service
        self.task_id = task_id
        self.session = dict(existing_session or {})
        self.cwd = cwd
        self.is_new_session = existing_session is None
        self.model = model
        self.explicit_model = explicit_model
        self.host_commands = bool(host_commands)
        self.request_id = request_id
        self.request_sha = request_sha
        self.timeout = timeout
        now_mono = time.monotonic()
        self.deadline = now_mono + timeout
        eff_max = max(timeout, float(max_timeout)) if max_timeout is not None else timeout
        self.max_deadline = now_mono + eff_max
        self.caller_cancel = cancel_event
        self.task_cancel = threading.Event()
        self.combined_cancel = _CombinedCancelEvent(self.task_cancel, cancel_event) if cancel_event is not None else self.task_cancel
        self.prompt_path: Path | None = None
        self.result_path: Path | None = None
        self.borrow_seconds = None
        self.finalized = False
        self.created = False
        self.submit_invoked = False
        self.send_invoked_at = ''
        self.ambiguous = False
        self.next_heartbeat = now_mono + 15.0
        known_conv_id = self.session.get('conversation_id') or _extract_conversation_id(
            str(self.session.get('conversation_url') or '')
        )
        self.entry = {
            'task_id': task_id,
            'session_id': session_id,
            'conversation_id': known_conv_id,
            'status': 'queued',
            'submitting': False,
            'submitted': False,
            'cancel_event': self.task_cancel,
            'done_event': threading.Event(),
            'stop_dispatched': False,
            'stop_in_progress': False,
        }

    def _metadata(self) -> dict:
        return _dock_task_metadata(
            self.task_id, self.session, self.model, self.cwd, self.prompt_path, self.result_path,
            host_commands=self.host_commands, request_id=self.request_id,
        )

    def finish(self, status: str, **kwargs) -> dict:
        if not self.created:
            self.finalized = True
            err_code = str(kwargs.get('error_code') or '')
            err_msg = str(kwargs.get('error_message') or '')
            reply_text = str(kwargs.get('reply_text') or '')
            out = {
                'ok': False,
                **self._metadata(),
                'status': status,
                'reply_source': '',
                'summary': _summarize_reply(reply_text) if reply_text else err_msg,
                'reply_text': reply_text,
                'finished_at': utc_now(),
            }
            if err_code:
                out['error_code'] = err_code
            if err_msg:
                out['error_message'] = err_msg
            return out
        result = self.service._finish_task(
            task_id=self.task_id, session=self.session, status=status, model=self.model,
            prompt_path=self.prompt_path, result_path=self.result_path, borrow_seconds=self.borrow_seconds,
            task_cancel=self.combined_cancel, cwd=self.cwd,
            host_commands=self.host_commands, request_id=self.request_id,
            send_invoked_at=self.send_invoked_at, ambiguous=self.ambiguous, **kwargs,
        )
        self.finalized = True
        return result

    def cancelled(self) -> bool:
        return self.combined_cancel.is_set() or self.service._task_ended_in_db(self.task_id)

    def heartbeat(self) -> bool:
        now = time.monotonic()
        if now >= self.next_heartbeat:
            self.next_heartbeat = now + 15.0
            return self.service._touch_task_heartbeat(self.task_id)
        return True

    def approval_dir_for(self, state: dict) -> Path | None:
        if state.get('needs_approval') or state.get('status') == 'needs_approval':
            with suppress(Exception):
                if not self.service.driver.is_folder_mounted(self.cwd):
                    return self.cwd
        return None

    def _register(self, on_task_created: Callable[[str], None] | None) -> None:
        svc = self.service
        with svc._state_lock:
            try:
                svc.db.create_dock_task({
                    'task_id': self.task_id, 'session_id': self.session['session_id'], 'status': 'queued',
                    'owner_pid': os.getpid(), 'owner_token': svc._owner_token, 'heartbeat_at': utc_now(),
                    'cwd': str(self.cwd), 'model': self.model, 'mode': 'task',
                    'host_commands': self.host_commands, 'request_id': self.request_id, 'request_sha': self.request_sha,
                    'prompt_path': str(self.prompt_path) if self.prompt_path else '',
                    'result_path': str(self.result_path) if self.result_path else '',
                })
            except sqlite3.IntegrityError:
                if self.request_id:
                    raise _RequestIdRace() from None
                raise
            self.created = True
            svc._active_tasks[self.task_id] = self.entry
        svc._log_event(
            self.task_id, 'task_created', session_id=self.session['session_id'], model=self.model,
            host_commands=self.host_commands, request_id=self.request_id, timeout=self.timeout,
        )
        if on_task_created is not None:
            with suppress(Exception):
                on_task_created(self.task_id)

    def run(
        self, outbound_text: str, pointer_text: str, on_task_created: Callable[[str], None] | None, *, wait: bool = True,
    ) -> dict:
        def submit() -> dict:
            try:
                self._register(on_task_created)
            except _RequestIdRace:
                if self.is_new_session and self.session.get('session_id'):
                    with suppress(Exception):
                        self.service.db.delete_dock_session_if_unused(self.session['session_id'])
                replay = self.service._replay_request_id(self.request_id, self.request_sha)
                if replay is not None:
                    return replay
                raise
            if self.prompt_path is None or self.combined_cancel.is_set():
                return self.finish('cancelled', error_code='cancelled', error_message='任务已在排队时取消。')
            return self._dispatch(outbound_text, pointer_text, wait=wait)

        return self._run_guarded(submit)

    def _run_guarded(self, action: Callable[[], dict]) -> dict:
        svc = self.service
        try:
            return action()
        except Exception as exc:
            with svc._state_lock:
                should_stop = not self.finalized and bool(
                    self.entry.get('submitted') or (self.submit_invoked and self.entry.get('conversation_id'))
                )
            if self.submit_invoked:
                self.ambiguous = True
                self.send_invoked_at = self.send_invoked_at or utc_now()
            stopped = False
            if should_stop:
                with suppress(Exception):
                    stopped = svc._stop_once(self.entry)
            if isinstance(exc, BusBusy) or (isinstance(exc, TimeoutError) and str(exc) == 'dispatch_lock_timeout'):
                return self.finish('timed_out', error_code='dock_lock_timeout', stop_confirmed=stopped,
                                   error_message='等待 Gemini Dock 解锁超时。')
            if isinstance(exc, RuntimeError) and str(exc) == 'task_cancelled_while_queued':
                return self.finish('cancelled', error_code='cancelled', error_message='任务已在排队时取消。')
            return self.finish('failed', error_code='driver_exception', stop_confirmed=stopped,
                               error_message=f'操作 Gemini Desktop 时出错。{exc}')
        except BaseException as exc:
            if not self.finalized:
                self.task_cancel.set()
                with svc._state_lock:
                    should_stop = bool(
                        self.entry.get('submitted')
                        or (self.submit_invoked and self.entry.get('conversation_id'))
                    )
                stopped = not should_stop
                if should_stop:
                    with suppress(BaseException):
                        stopped = svc._stop_once(self.entry)
                with suppress(Exception):
                    self.finish('interrupted', error_code='interrupted', stop_confirmed=stopped,
                                error_message=f'任务因 {type(exc).__name__} 中断。')
            raise
        finally:
            with svc._state_lock:
                watcher = svc._watchers.get(self.task_id)
                if watcher is None or watcher is threading.current_thread():
                    svc._watchers.pop(self.task_id, None)
                    svc._active_tasks.pop(self.task_id, None)
                    if isinstance(self.entry.get('done_event'), threading.Event):
                        self.entry['done_event'].set()

    def _start_watcher(self, watch: Callable[[], dict]) -> dict:
        svc = self.service
        with svc._state_lock:
            if not self.cancelled():
                # From here on only task cancellation and shutdown own the watcher.
                self.combined_cancel = self.task_cancel
                running = {**self._metadata(), 'ok': True, 'status': 'running', 'wait': False}
                thread = threading.Thread(
                    target=self._run_guarded, args=(watch,), name=f'gemini-watch-{self.task_id}', daemon=True,
                )
                thread.start()
                svc._watchers[self.task_id] = thread
                return running
        return svc._end_wait(self.entry, self.finish)

    def _dispatch(self, outbound_text: str, pointer_text: str, *, wait: bool) -> dict:
        svc = self.service
        lock_args = {'task_id': self.task_id, 'cancel_event': self.combined_cancel, 'heartbeat': self.heartbeat}
        with (
            svc._acquire_dispatch_lock(timeout=max(0.0, self.deadline - time.monotonic()), **lock_args),
            svc._acquire_cross_process_lock(timeout=max(0.0, self.deadline - time.monotonic()), **lock_args),
            ExitStack() as borrow,
        ):
            if time.monotonic() >= self.deadline:
                raise TimeoutError('dispatch_lock_timeout')
            if error := self._begin_dispatch():
                return error
            open_target = self.entry['conversation_id']
            need_new_conv = self.is_new_session or (not open_target and int(self.session.get('turns') or 0) == 0)
            if not need_new_conv and not open_target:
                return self.finish('failed', error_code='missing_conversation_id',
                                   error_message=f"会话 {self.session['session_id']} 缺少已保存的对话 ID，无法继续。")
            # A legacy session without a saved directory has no verified folder for this turn.
            if not need_new_conv and not str(self.session.get('cwd') or '').strip():
                pointer_text = ''
            self._update_session()
            if error := self._ensure_ready(borrow):
                return error
            submit_res = self._submit(outbound_text, pointer_text, need_new_conv, open_target)
            if error := self._check_submission(submit_res, open_target):
                return error
            self.borrow_seconds = submit_res.get('borrow_seconds')

        # Both UI locks are now free, including for any targeted stop.
        if self.cancelled():
            return svc._end_wait(self.entry, self.finish)
        if submit_res.get('error') == 'timed_out':
            return self.finish('timed_out', error_code='timed_out', stop_confirmed=svc._stop_once(self.entry),
                               error_message=_format_timeout_message(self.timeout, self.session.get('conversation_url', '')))
        if _is_blocked_state(submit_res):
            blocked = svc._finish_if_blocked(
                self.session, submit_res, self.finish, approval_dir=self.approval_dir_for(submit_res),
            )
            if blocked:
                return svc._ensure_cancelled_stopped(self.entry, blocked)
        if submit_res.get('ok') is False:
            return self._send_failed(submit_res, stop_confirmed=svc._stop_once(self.entry))

        def watch() -> dict:
            return svc._wait_for_result(
                active_entry=self.entry, resolved_cwd=self.cwd, result_path=self.result_path, session=self.session,
                timeout=self.timeout, deadline=self.deadline, max_deadline=self.max_deadline,
                heartbeat=self.heartbeat, is_followup=not need_new_conv,
                combined_cancel=self.combined_cancel, cancelled=self.cancelled, finish=self.finish,
                folder_bound=submit_res.get('folder_bound'), host_commands=self.host_commands,
            )

        if not wait:
            return self._start_watcher(watch)
        return watch()

    def _begin_dispatch(self) -> dict | None:
        svc = self.service
        cur_session_id = self.session['session_id']
        # A queued follow-up may have waited for an earlier submit to save its identity.
        fresh_sess = svc.db.get_dock_session(cur_session_id)
        if fresh_sess is not None:
            self.session = fresh_sess
        session = self.session
        if self.cancelled():
            return self.finish('cancelled', error_code='cancelled', error_message='任务已在排队时取消。')
        saved = str(session.get('cwd') or '').strip()
        if not self.is_new_session and saved and not _matches_session_cwd(saved, self.cwd):
            return self.finish('failed', error_code='invalid_cwd', error_message='续聊的工作目录必须与已保存的会话目录一致。')
        cur_conv_id = str(session.get('conversation_id') or _extract_conversation_id(session.get('conversation_url') or ''))
        busy_task = svc._find_busy_session_task(
            cur_session_id, cur_conv_id, exclude_task_id=self.task_id, include_queued=False,
        )
        if busy_task:
            return self.finish('failed', error_code='session_busy',
                               error_message=_session_busy_message(busy_task))

        if not self.is_new_session and not self.explicit_model:
            try:
                self.model = normalize_dock_model(session.get('model'))
            except ValueError:
                self.model = DEFAULT_DOCK_MODEL
        with svc._state_lock:
            if not svc.db.update_dock_task(
                self.task_id, expected_status='queued', status='running', model=self.model, mode='task',
            ):
                return self.finish('cancelled', error_code='cancelled', error_message='任务已在排队时取消。')
            self.entry.update(status='running', conversation_id=cur_conv_id)
        svc._log_event(self.task_id, 'dispatch_started', session_id=cur_session_id, model=self.model,
                       conversation_id=cur_conv_id)

        if self.cancelled():
            return self.finish('cancelled', error_code='cancelled', error_message='任务已取消。')

        return None

    def _update_session(self) -> None:
        sess_upd = {'last_task_id': self.task_id, 'mode': 'task'}
        if not self.session.get('cwd'):
            sess_upd['cwd'] = str(self.cwd)
        if not self.session.get('model') and not self.explicit_model:
            sess_upd['model'] = self.model
        self.service.db.update_dock_session(self.session['session_id'], **sess_upd)
        self.session.update(sess_upd)

    def _ensure_ready(self, borrow: ExitStack) -> dict | None:
        svc = self.service
        session, deadline, eff_timeout = self.session, self.deadline, self.timeout
        # A running desktop stays cloaked through readiness and submission. A cold
        # launch has no window yet and will acquire its cloak in fast_submit_task.
        cloak = getattr(svc.driver, 'temporary_primary_cloak', None)
        if callable(cloak):
            cloak_kwargs = {}
            if _fn_accepts_kwarg(cloak, 'lease_seconds'):
                startup_s = float(getattr(svc.driver, 'startup_timeout', 60.0))
                rem = max(0.0, deadline - time.monotonic())
                cloak_kwargs['lease_seconds'] = max(90, min(3600, math.ceil(min(rem, startup_s + 120.0) + 60.0)))
            if _fn_accepts_kwarg(cloak, 'deadline'):
                cloak_kwargs['deadline'] = deadline
            opened = borrow.enter_context(cloak(**cloak_kwargs))
            if opened and opened.get('ok') is False and opened.get('error') != 'dock_not_running':
                if opened.get('error') == 'timed_out':
                    return self.finish(
                        'timed_out', error_code='timed_out',
                        error_message=opened.get('message') or _format_timeout_message(
                            eff_timeout, session.get('conversation_url', ''),
                        ),
                    )
                return self.finish('failed', error_code=opened.get('error') or 'cloak_failed',
                                   error_message=opened.get('message') or '无法进入后台操作模式。')
        started = svc._ensure_driver_running(visible=False, cancel_event=self.combined_cancel, deadline=deadline)
        if started.get('cancelled') or started.get('error') == 'cancelled' or self.cancelled():
            return self.finish('cancelled', error_code='cancelled', error_message='任务已取消。')
        if started.get('error') == 'timed_out':
            return self.finish('timed_out', error_code='timed_out',
                               error_message=started.get('message') or _format_timeout_message(eff_timeout))
        blocked = svc._finish_if_blocked(
            session, started, self.finish, sync_identity=False, approval_dir=self.approval_dir_for(started),
        )
        if blocked:
            return blocked
        if started.get('ok') is False or started.get('alive') is False:
            return self.finish(
                'failed',
                error_code=started.get('error') or started.get('error_code') or 'dock_start_failed',
                error_message=started.get('message') or started.get('error_message') or '无法启动 Gemini Desktop。',
            )
        if self.cancelled():
            return self.finish('cancelled', error_code='cancelled', error_message='任务已取消。')
        self.heartbeat()
        if time.monotonic() >= deadline:
            return self.finish('timed_out', error_code='timed_out',
                               error_message=_format_timeout_message(eff_timeout, session.get('conversation_url', '')))
        return None

    def _submit_arguments(self, submit_fn: Callable, outbound_text: str, pointer_text: str) -> tuple[str, dict]:
        submit_kwargs = {}
        if _fn_accepts_kwarg(submit_fn, 'cwd'):
            submit_kwargs['cwd'] = str(self.cwd)
        if _fn_accepts_kwarg(submit_fn, 'cancel_event'):
            submit_kwargs['cancel_event'] = self.combined_cancel
        if _fn_accepts_kwarg(submit_fn, 'deadline'):
            submit_kwargs['deadline'] = self.deadline
        if pointer_text:
            if _fn_accepts_kwarg(submit_fn, 'pointer_text'):
                submit_kwargs['pointer_text'] = pointer_text
            else:
                # Legacy drivers only accept one message. Probe under both dispatch locks.
                with suppress(Exception):
                    if self.service.driver.is_folder_mounted(self.cwd):
                        outbound_text = pointer_text
        return outbound_text, submit_kwargs

    def _submit(self, outbound_text: str, pointer_text: str, need_new_conv: bool, open_target: str) -> dict:
        svc = self.service
        submit_fn = svc.driver.fast_submit_task
        outbound_text, submit_kwargs = self._submit_arguments(submit_fn, outbound_text, pointer_text)
        with svc._state_lock:
            if self.cancelled():
                return {'ok': False, 'error': 'cancelled'}
            self.entry['submitting'] = True
        was_submitted = valid_id = mismatch = False
        self.submit_invoked = True
        try:
            res = submit_fn(
                outbound_text, new_conversation=need_new_conv,
                conversation_id='' if need_new_conv else open_target,
                model=self.model, return_to_original=True, **submit_kwargs,
            )
            res = dict(res) if isinstance(res, dict) else {}
            conv_id = str(res.get('conversation_id') or _extract_conversation_id(str(res.get('url') or '')))
            if not need_new_conv and not conv_id and (res.get('ok') or res.get('submitted')):
                conv_id = open_target
            res['conversation_id'] = conv_id
            valid_id = bool(conv_id and (not open_target or _same_conv_id(conv_id, open_target)))
            # The driver may report a mismatch while retaining the pre-send target ID.
            mismatch = bool(open_target and (
                (conv_id and not valid_id) or res.get('error') == 'conversation_switch_mismatch'
            ))
            # Send can succeed before a new chat exposes its conversation ID.
            interrupted = res.get('cancelled') or res.get('error') in ('cancelled', 'timed_out')
            was_submitted = res.get('submitted') is True or (
                valid_id and (res.get('ok') or (interrupted and res.get('submitted', True)))
            )
            self.send_invoked_at = str(
                res.get('send_invoked_at') or self.send_invoked_at or (utc_now() if was_submitted else '')
            )
            self.ambiguous = bool(res.get('ambiguous')) or self.ambiguous
            if self.send_invoked_at:
                with suppress(Exception):
                    svc.db.update_dock_task(
                        self.task_id, send_invoked_at=self.send_invoked_at, ambiguous=int(self.ambiguous),
                    )
            svc._log_event(
                self.task_id, 'submit_finished', ok=bool(res.get('ok')), submitted=was_submitted,
                ambiguous=self.ambiguous or None, error=res.get('error', ''),
                borrow_seconds=res.get('borrow_seconds'), conversation_id=conv_id,
                send_invoked_at=self.send_invoked_at,
            )
            self.submit_invoked = False
            return res
        finally:
            with svc._stop_condition:
                self.entry['submitting'] = False
                if mismatch:
                    self.entry.update(conversation_mismatch=True, conversation_id='', submitted=False)
                elif was_submitted or (self.submit_invoked and open_target):
                    # A raised submit may have sent the follow-up. A concurrent cancel
                    # must wait for a real stop before it can confirm that cancellation.
                    self.entry['submitted'] = True
                    if valid_id:
                        self.entry['conversation_id'] = conv_id
                svc._stop_condition.notify_all()

    def _send_failed(self, res: dict, *, stop_confirmed: bool = False) -> dict:
        return self.finish(
            'failed', stop_confirmed=stop_confirmed, error_code=res.get('error') or res.get('error_code') or 'send_failed',
            error_message=res.get('message') or res.get('error_message') or '无法提交 Gemini 任务。',
        )

    def _check_submission(self, res: dict, open_target: str) -> dict | None:
        svc = self.service
        conv_id = res.get('conversation_id', '')
        stoppable = self.entry['submitted'] and conv_id and _same_conv_id(conv_id, self.entry['conversation_id'])
        if res.get('cancelled') or res.get('error') == 'cancelled' or (stoppable and self.cancelled()):
            if not stoppable:
                return self.finish('cancelled', error_code='cancelled', error_message='任务已取消。')
            self.task_cancel.set()
        elif res.get('error') == 'timed_out':
            if not stoppable:
                return self.finish('timed_out', error_code='timed_out',
                                   error_message=_format_timeout_message(self.timeout, self.session.get('conversation_url', '')))
        elif not stoppable:
            blocked = svc._finish_if_blocked(self.session, res, self.finish, approval_dir=self.approval_dir_for(res))
            if blocked:
                return blocked
            if res.get('ok') is False:
                return self._send_failed(res)
        if not conv_id:
            return self.finish('failed', error_code='missing_conversation_id',
                               error_message='提交任务后未获取到对话 ID。')
        if open_target and not _same_conv_id(conv_id, open_target):
            return self.finish('failed', error_code='conversation_switch_mismatch',
                               error_message='实际提交的对话与目标对话不一致。')
        if res.get('error') != 'window_blocked_by_approval':
            svc._sync_session_identity(self.session, conv_id=conv_id, conv_url=str(res.get('url') or ''))
        if (self.explicit_model and self.session.get('model') != self.explicit_model
                and res.get('ok') is not False and res.get('error') != 'timed_out'
                and not _is_blocked_state(res) and not self.cancelled()):
            svc.db.update_dock_session(self.session['session_id'], model=self.explicit_model)
            self.session['model'] = self.explicit_model
        return None
