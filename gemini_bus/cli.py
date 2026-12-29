"""Unified CLI for gemini-subagent-win (zero-dependency Windows Gemini subagent & host command bus)."""
from __future__ import annotations

import argparse
from contextlib import nullcontext, suppress
import inspect
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time

from . import __version__
from . import config as _config_mod
from .config import (
    APP_ROOT,
    CENTRAL_BUS_DIR,
    CHANNEL_SUBDIR,
    CONFIG_FILE,
    DB_FILE,
    PID_FILE,
    REFRESH_ENV_FILE,
    STATE_DIR,
    STOP_FILE,
    WORKER_LOG,
    BusBusy,
    _check_removal_dirs,
    _check_reparse_targets_safe,
    _is_real_dir,
    _is_unsafe_reparse_target,
    _strip_extended_prefix,
    all_channels,
    assert_real_dir_ancestors,
    atomic_write_pinned,
    check_dir_acl,
    cleanup_pruned_files,
    config_lock,
    default_user_gemini_dir,
    detect_recursive_skill_files,
    detect_tools,
    detect_workspace_key,
    discover_pythonw,
    ensure_real_dir,
    gemini_desktop_skill_dirs,
    is_name_surrogate_reparse,
    load_config,
    load_json,
    loads_unique,
    normalize_config,
    read_small_file,
    safe_remove_real_dir,
    safe_unlink_real_file,
    save_config,
    single_instance_lock,
    system_powershell_exe,
    utc_now,
    validate_cwd,
    worker_is_alive,
)
from .db import DOCK_TERMINAL_STATUSES, TERMINAL_STATUSES, BusDB, format_task_result
from .logs import read_log_slice
from .shims import add_git_exclude, sync_channel
from .startup import install_startup, is_installed, startup_entry, uninstall_startup, validate_startup_entry
from .worker import BusWorker, log_worker_error


def _positive_finite_float(raw: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        raise argparse.ArgumentTypeError('必须是大于 0 的有限数值') from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError('必须是大于 0 的有限数值')
    return value


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError('必须是非负整数') from None
    if value < 0:
        raise argparse.ArgumentTypeError('必须是非负整数')
    return value


def _positive_int(raw: str) -> int:
    value = _non_negative_int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError('必须是正整数')
    return value


def _load_config(*, read_only: bool = False) -> dict:
    if read_only:
        if 'read_only' in inspect.signature(load_config).parameters:
            return load_config(read_only=True)
        if not os.path.lexists(CONFIG_FILE):
            return normalize_config()
    return load_config()


def _open_db(path: Path | None = None, *, read_only: bool = False) -> BusDB:
    target = DB_FILE if path is None else path
    if read_only:
        if 'read_only' in inspect.signature(BusDB.__init__).parameters:
            return BusDB(target, read_only=True)
        if not os.path.lexists(target):
            raise FileNotFoundError(target)
    return BusDB(target)


def _has_valid_pid(meta: dict) -> bool:
    pid = meta.get('pid') if isinstance(meta, dict) else None
    return type(pid) is int and pid > 0


def _probe_worker_alive() -> tuple[bool, dict, str]:
    try:
        alive, meta = worker_is_alive()
        return bool(alive), (meta if isinstance(meta, dict) else {}), ''
    except (OSError, ValueError) as exc:
        return False, {}, f'后台锁状态检查失败: {exc}'


def _cleanup_stopped_state_files() -> None:
    """Remove STOP_FILE / PID_FILE only while holding worker.lock exclusively."""
    if not os.path.lexists(STOP_FILE) and not os.path.lexists(PID_FILE):
        return
    try:
        with single_instance_lock(exclusive=True, retry_timeout=0.0):
            safe_unlink_real_file(STOP_FILE, expected_dir=STATE_DIR)
            safe_unlink_real_file(PID_FILE, expected_dir=STATE_DIR)
    except (BusBusy, OSError, ValueError):
        pass


_POPEN_TYPE = subprocess.Popen
_START_HINT = '请查看 state/worker.log 或运行 gemini-bus.cmd doctor。'


def _claim_worker_start(stale_pid: int | None, stale_token: str | None) -> int | None:
    """Clear a stale PID under lock, or return the PID of a concurrent worker."""
    deadline = None
    while True:
        try:
            with single_instance_lock(exclusive=True, retry_timeout=0.0):
                safe_unlink_real_file(PID_FILE, expected_dir=STATE_DIR)
                return None
        except BusBusy:
            if deadline is None:
                deadline = time.monotonic() + 5.0
        while True:
            alive, meta, lock_err = _probe_worker_alive()
            if lock_err:
                raise OSError(lock_err)
            if alive and _has_valid_pid(meta) and (meta['pid'], meta.get('token')) != (stale_pid, stale_token):
                return meta['pid']
            if time.monotonic() >= deadline:
                raise TimeoutError(f'后台启动超时，5 秒内未就绪。{_START_HINT}')
            time.sleep(0.05)
            if not alive:
                break


def cmd_start(args) -> int:
    alive, meta, lock_err = _probe_worker_alive()
    if lock_err:
        print(f'后台启动失败：{lock_err}', file=sys.stderr)
        return 1
    if alive and not _has_valid_pid(meta):
        deadline = time.monotonic() + min(2.0, float(getattr(args, 'timeout', 2.0)))
        while alive and not _has_valid_pid(meta) and time.monotonic() < deadline:
            time.sleep(0.05)
            alive, meta, lock_err = _probe_worker_alive()
            if lock_err:
                print(f'后台启动失败：{lock_err}', file=sys.stderr)
                return 1
        if alive and not _has_valid_pid(meta):
            print('后台启动超时，尚未读取到有效 PID。', file=sys.stderr)
            return 1
    if alive:
        print(f"后台已在运行 (PID={meta.get('pid', '?')})。")
        return 0
    stale_pid = meta.get('pid') if _has_valid_pid(meta) else None
    stale_token = meta.get('token') if isinstance(meta, dict) else None
    try:
        ensure_real_dir(STATE_DIR)
        sync_channel(CENTRAL_BUS_DIR)
        concurrent_pid = _claim_worker_start(stale_pid, stale_token)
    except (OSError, ValueError) as exc:
        print(f'后台启动失败：{exc}', file=sys.stderr)
        return 1
    if concurrent_pid is not None:
        print(f'后台已在运行 (PID={concurrent_pid})。')
        return 0
    pyw = discover_pythonw()
    if pyw is None:
        print('错误：未找到可用的 Python 运行时。', file=sys.stderr)
        return 1
    entry = APP_ROOT / 'gemini_bus' / 'run.py'
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    breakaway = getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0)
    for creationflags in (flags | breakaway, flags):
        try:
            proc = subprocess.Popen(
                [str(pyw), '-I', '-B', '-X', 'utf8', str(entry), 'worker'],
                cwd=str(APP_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=True,
            )
            break
        except OSError as exc:
            if getattr(exc, 'winerror', None) == 5 and creationflags != flags:
                continue
            print(f'后台启动失败：{exc}。{_START_HINT}', file=sys.stderr)
            return 1

    try:
        return _await_worker_start(proc, stale_pid, stale_token)
    finally:
        if isinstance(proc, _POPEN_TYPE) and proc.returncode is None:
            threading.Thread(target=proc.wait, name='gemini-worker-wait', daemon=True).start()


def _await_worker_start(proc: subprocess.Popen, stale_pid: int | None, stale_token: str | None) -> int:
    child_pid = getattr(proc, 'pid', None)

    def _is_fresh_meta(cand: dict, *, child_exited: bool) -> bool:
        if not _has_valid_pid(cand):
            return False
        pid = cand.get('pid')
        token = cand.get('token')
        if stale_pid is not None and pid == stale_pid and token == stale_token:
            return False
        if not child_exited and type(child_pid) is int and child_pid > 0:
            if pid == child_pid:
                return True
            return bool(token) and token != stale_token
        return True

    deadline = time.monotonic() + 5.0
    while True:
        alive, meta, lock_err = _probe_worker_alive()
        if lock_err:
            print(f'后台启动失败：{lock_err}', file=sys.stderr)
            return 1
        if alive and _is_fresh_meta(meta, child_exited=False):
            break
        rc = proc.poll()
        if rc is not None:
            # A concurrent worker may have acquired the lock while our child exited.
            alive, meta, lock_err = _probe_worker_alive()
            if lock_err:
                print(f'后台启动失败：{lock_err}', file=sys.stderr)
                return 1
            if alive and _is_fresh_meta(meta, child_exited=True):
                break
            if not alive:
                print(f'后台启动失败，子进程已退出（退出码 {rc}）。{_START_HINT}', file=sys.stderr)
                return 1
        if time.monotonic() >= deadline:
            print(f'后台启动超时，5 秒内未就绪。{_START_HINT}', file=sys.stderr)
            return 1
        time.sleep(0.1)
    print(f"gemini-subagent-win 后台已启动 (PID={meta.get('pid', '?')})。")
    return 0


def cmd_stop(args) -> int:
    alive, meta, lock_err = _probe_worker_alive()
    if lock_err:
        print(f'停止后台失败：{lock_err}', file=sys.stderr)
        return 1
    if not alive:
        _cleanup_stopped_state_files()
        print('后台未在运行。')
        return 0
    req_id = secrets.token_hex(8)
    try:
        ensure_real_dir(STATE_DIR)
        atomic_write_pinned(
            STOP_FILE,
            {'request_id': req_id, 'target_token': meta.get('token', ''), 'at': utc_now()},
            pin_dirs=(STATE_DIR,),
        )
    except (OSError, ValueError) as exc:
        print(f'停止后台失败：{exc}', file=sys.stderr)
        return 1
    deadline = time.monotonic() + float(getattr(args, 'timeout', 15.0))
    while time.monotonic() < deadline:
        alive, _, lock_err = _probe_worker_alive()
        if lock_err:
            print(f'停止后台失败：{lock_err}', file=sys.stderr)
            return 1
        if not alive:
            _cleanup_stopped_state_files()
            print('后台已停止。')
            return 0
        time.sleep(0.15)
    print('已发送停止信号，后台正在等待当前任务退出。', file=sys.stderr)
    return 1


def cmd_restart(args) -> int:
    if cmd_stop(args) != 0:
        return 1
    return cmd_start(args)


def cmd_worker(args) -> int:
    try:
        ensure_real_dir(STATE_DIR)
    except (OSError, ValueError) as exc:
        print(f'后台启动失败：{exc}', file=sys.stderr)
        return 1
    try:
        BusWorker().run_forever()
    except BusBusy:
        return 0
    except Exception as exc:
        log_worker_error('worker_start', exc)
        print(f'后台启动失败：{exc}', file=sys.stderr)
        return 1
    return 0


def cmd_attach(args) -> int:
    target_dir = getattr(args, 'dir', '')
    if getattr(args, 'from_env', False):
        if str(target_dir or '').strip():
            print('请勿同时指定目录和 --from-env。', file=sys.stderr)
            return 1
        target_dir = os.environ.get('GEMINI_BUS_ATTACH_DIR', '')
    if not target_dir:
        print('挂载失败：请指定项目目录，或使用 --from-env 并设置 GEMINI_BUS_ATTACH_DIR。', file=sys.stderr)
        return 1
    try:
        ensure_real_dir(STATE_DIR)
        with config_lock():
            cfg = load_config()
            if cfg.get('_config_error'):
                print(cfg['_config_error'], file=sys.stderr)
                return 1
            cwd, err = validate_cwd(target_dir, cfg)
            if cwd is None:
                print(f'错误：{err}', file=sys.stderr)
                return 1
            attached = list(cfg.get('attached_projects') or [])
            watched = {str(ch).casefold() for ch in all_channels(cfg)}
            already_attached = str(cwd / CHANNEL_SUBDIR).casefold() in watched
            channel = sync_channel(cwd / CHANNEL_SUBDIR, quarantine_preexisting=not already_attached)
            excluded = add_git_exclude(cwd)
            if not already_attached:
                attached.append(str(cwd))
                cfg['attached_projects'] = attached
                save_config(cfg)
    except (BusBusy, OSError, ValueError) as exc:
        print(f'挂载失败：{exc}', file=sys.stderr)
        return 1
    print(f'已挂载项目通道: {channel}')
    if excluded:
        print('已自动将 .gemini-bus/ 写入 .git/info/exclude（不污染 git status）。')
    try:
        from .dock_uia import GeminiDockDriver

        mounted = GeminiDockDriver(state_dir=STATE_DIR, recover_on_init=False).is_folder_mounted(cwd)
    except Exception:
        mounted = False
    if mounted:
        print('Gemini Desktop 主实例已授权该目录，可在 Task Mode 中使用。')
    else:
        print('未检测到 Gemini Desktop 对该目录的授权。若 Task Mode 请求访问，请核对目录后点击「允许 / Allow」。')
    print('请使用纯文件通道 .gemini-bus/in/<unique_id>.json -> .gemini-bus/out/<unique_id>.json。')
    alive, _, lock_err = _probe_worker_alive()
    if lock_err:
        print(f'检查后台状态失败：{lock_err}', file=sys.stderr)
        return 1
    if alive:
        print('后台将自动加载该通道。请等待 .gemini-bus/state.json 更新后再提交请求。')
    else:
        print('后台尚未运行，请执行 gemini-bus.cmd start 或双击「一键启用.cmd」。')
    return 0


def _safe_remove_channel_dir(project_dir: Path, channel_dir: Path) -> bool:
    _check_removal_dirs(project_dir)
    if channel_dir != project_dir / CHANNEL_SUBDIR:
        raise ValueError(f'清理路径必须是项目的 {CHANNEL_SUBDIR} 目录')
    return safe_remove_real_dir(channel_dir)


def _removal_path(raw: str) -> Path:
    # Keep junctions visible to the component-by-component lstat checks.
    return Path(os.path.abspath(_strip_extended_prefix(raw)))


def _wait_for_detach(project_dir: Path) -> bool:
    deadline = time.monotonic() + 2.5
    while True:
        alive, _, lock_err = _probe_worker_alive()
        if lock_err:
            raise OSError(f'取消挂载已生效，但检查后台状态失败，已拒绝清理目录: {lock_err}')
        if not alive:
            return True
        with suppress(OSError, ValueError, TypeError, RecursionError):
            state = load_json(CENTRAL_BUS_DIR / 'state.json')
            projects = state.get('attached_projects') if isinstance(state, dict) else None
            if isinstance(projects, list) and not any(
                not isinstance(p, str) or _removal_path(p) == project_dir for p in projects
            ):
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _channel_has_running_task(channel: Path) -> bool:
    try:
        DB_FILE.lstat()
    except FileNotFoundError:
        return False
    with BusDB(DB_FILE, read_only=True) as db:
        return any(_removal_path(row['channel_dir']) == channel for row in db.by_status('running'))


def cmd_detach(args) -> int:
    remove_files = getattr(args, 'remove_files', False)
    if not os.path.lexists(CONFIG_FILE):
        print(f'未在已挂载列表中找到: {args.dir}', file=sys.stderr)
        return 1

    def project_path(raw: str) -> Path:
        if remove_files:
            return _removal_path(raw)
        return Path(_strip_extended_prefix(Path(raw).resolve(strict=False)))

    try:
        raw_dir = os.fspath(args.dir).strip()
        if not raw_dir:
            raise ValueError('清理仅接受有效的本地项目路径: ' + repr(args.dir) if remove_files else '取消挂载目录不能为空')
        if remove_files and (
            '\0' in raw_dir or _is_unsafe_reparse_target(raw_dir)
            or raw_dir.replace('/', '\\').startswith('\\??\\')
        ):
            raise ValueError(f'清理仅接受有效的本地项目路径: {raw_dir}')
        project_dir = project_path(raw_dir)
        if remove_files:
            _check_removal_dirs(project_dir)
        ensure_real_dir(STATE_DIR)
        with config_lock():
            cfg = _load_config(read_only=True)
            if cfg.get('_config_error'):
                print(cfg['_config_error'], file=sys.stderr)
                return 1
            before = cfg.get('attached_projects') or []
            after = [p for p in before if project_path(p) != project_dir]
            if len(after) == len(before):
                refusal = '，已拒绝 --remove-files' if remove_files else ''
                print(f'未在已挂载列表中找到: {args.dir}{refusal}', file=sys.stderr)
                return 1
            cfg['attached_projects'] = after
            save_config(cfg)
            print(f'已从监听列表移除: {args.dir}')
        if remove_files:
            ch = project_dir / CHANNEL_SUBDIR
            if not _wait_for_detach(project_dir):
                print(
                    f'后台在 2.5 秒内尚未确认摘除通道，已拒绝清理目录 {ch}（请稍后重试或先停止后台）。',
                    file=sys.stderr,
                )
                return 1
            with config_lock():
                latest_cfg = _load_config(read_only=True)
                if latest_cfg.get('_config_error'):
                    print(f'配置异常，已拒绝清理目录 {ch}: {latest_cfg["_config_error"]}', file=sys.stderr)
                    return 1
                if any(project_path(p) == project_dir for p in latest_cfg.get('attached_projects') or []):
                    print(f'检测到目录已被并发重新挂载，已拒绝清理目录: {ch}', file=sys.stderr)
                    return 1
                if _channel_has_running_task(ch):
                    print(f'通道仍有正在运行的任务，已拒绝清理目录: {ch}', file=sys.stderr)
                    return 1
                if _safe_remove_channel_dir(project_dir, ch):
                    print(f'已清理目录: {ch}')
    except (BusBusy, OSError, ValueError, sqlite3.Error) as exc:
        print(f'取消挂载失败：{exc}', file=sys.stderr)
        return 1
    return 0


def cmd_cancel(args) -> int:
    if not os.path.lexists(DB_FILE):
        print(f'未找到任务: {args.task_id}', file=sys.stderr)
        return 1
    try:
        ensure_real_dir(STATE_DIR)
        with BusDB(DB_FILE) as db:
            row = db.get(args.task_id)
            if row is None:
                print(f'未找到任务: {args.task_id}', file=sys.stderr)
                return 1
            if row['status'] == 'pending':
                if db.update(
                    args.task_id, expected_status='pending', status='cancelled', finished_at=utc_now(),
                    exit_code=-15, summary='已由命令行取消排队任务。',
                    error_code='cancelled', error_message='已由命令行取消排队任务。',
                ):
                    ch = Path(row['channel_dir'])
                    if _is_real_dir(ch):
                        try:
                            out_dir = ensure_real_dir(ch / 'out')
                            target = out_dir / f"{row['id']}.json"
                            atomic_write_pinned(
                                target, format_task_result(db.get(row['id'])), pin_dirs=(ch, out_dir),
                            )
                        except (OSError, ValueError) as exc:
                            print(f'未能写入取消回执: {exc}', file=sys.stderr)
                    print(f'已取消排队中的任务: {args.task_id}')
                    return 0
                row = db.get(args.task_id) or row
            if row['status'] in TERMINAL_STATUSES:
                print(f"任务 {args.task_id} 已处于终态 ({row['status']})。")
                return 0
            alive, _ = worker_is_alive()
            if not alive:
                print(
                    '后台未在运行，无法向运行中的任务发送取消信号。'
                    '请运行 gemini-bus.cmd start，启动时会将遗留的 running 任务自动标为 interrupted。',
                    file=sys.stderr,
                )
                return 1
            req_name = f"cancel-{row['id']}-{secrets.token_hex(3)}.json"
            try:
                in_dir = ensure_real_dir(CENTRAL_BUS_DIR / 'in')
                atomic_write_pinned(
                    in_dir / req_name,
                    {'action': 'cancel', 'id': row['id']},
                    pin_dirs=(CENTRAL_BUS_DIR, in_dir),
                )
            except (OSError, ValueError) as exc:
                print(f'无法投递取消请求: {exc}', file=sys.stderr)
                return 1
            deadline = time.monotonic() + max(1.0, float(args.wait))
            while time.monotonic() < deadline:
                cur = db.get(args.task_id)
                if cur and cur['status'] in TERMINAL_STATUSES:
                    print(f"任务 {args.task_id} 已结束 ({cur['status']}, rc={cur['exit_code']})。")
                    return 0
                time.sleep(0.05)
            print(f'已投递取消请求: {args.task_id}（后台正在终止进程树）。')
            return 0
    except (sqlite3.Error, OSError, ValueError) as exc:
        print(f'取消任务失败：{exc}', file=sys.stderr)
        return 1


def cmd_unlock(args) -> int:
    unlock_all = getattr(args, 'all', False)
    has_dir = bool(args.dir.strip())
    if unlock_all and has_dir:
        print('请勿同时指定目录和 --all。', file=sys.stderr)
        return 1
    list_only = not unlock_all and not has_dir
    try:
        if not list_only:
            ensure_real_dir(STATE_DIR)
        with _open_db(DB_FILE, read_only=list_only) as db:
            if unlock_all:
                count = db.unlock(None)
                print(f'已解锁全部 {count} 个被隔离的工作区。')
                return 0
            if has_dir:
                p = Path(args.dir.strip())
                resolved = Path(_strip_extended_prefix(p.resolve(strict=False)))
                key = detect_workspace_key(resolved) if p.exists() else str(resolved).casefold()
                count = db.unlock(key)
                if count:
                    print(f'已解锁 {count} 个工作区隔离记录: {args.dir}')
                    return 0
                print(f'未找到匹配的隔离记录: {args.dir}')
                return 1
            rows = db.list_quarantined()
    except (sqlite3.Error, OSError, ValueError) as exc:
        if not list_only or not isinstance(exc, FileNotFoundError):
            print(f'访问隔离区失败：{exc}', file=sys.stderr)
            return 1
        rows = []
    if not rows:
        print('当前没有被隔离的工作区。')
        return 0
    print(f'当前有 {len(rows)} 个被隔离的工作区（请传目录路径或 --all 解锁）：')
    for r in rows:
        print(f"  - {r['cwd']} (task={r['task_id']}, reason={r['reason']})")
    return 0


def cmd_refresh_env(args) -> int:
    alive, _, lock_err = _probe_worker_alive()
    if lock_err:
        print(f'刷新环境失败：{lock_err}', file=sys.stderr)
        return 1
    if not alive:
        tools = detect_tools()
        print(f'后台未在运行；本机当前已探测到 {len(tools)} 个工具（下次启动将自动生效）。')
        return 0
    try:
        ensure_real_dir(STATE_DIR)
        atomic_write_pinned(REFRESH_ENV_FILE, {'requested_at': utc_now()}, pin_dirs=(STATE_DIR,))
    except (OSError, ValueError) as exc:
        print(f'刷新环境失败：{exc}', file=sys.stderr)
        return 1
    deadline = time.monotonic() + max(1.0, float(args.wait))
    while time.monotonic() < deadline:
        if not REFRESH_ENV_FILE.exists():
            print('已通知运行中的后台从 Windows 注册表热刷新 PATH 与工具链。')
            return 0
        time.sleep(0.05)
    print('已写入环境刷新请求，后台将在下一轮询周期应用。')
    return 0


def _primary_gemini_running() -> bool:
    """Match the driver's primary process selection without loading its UI helper."""
    # Keep in sync with SelectPrimaryProcs / TryExtractUserDataDir in dock_uia_win32.cs.
    pwsh = system_powershell_exe()
    if not pwsh:
        return False
    query = (
        '[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); '
        """Get-CimInstance Win32_Process -Filter "Name='Gemini.exe'" | """
        'Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress'
    )
    result = subprocess.run(
        [str(pwsh), '-NoProfile', '-NonInteractive', '-Command', query],
        stdin=subprocess.DEVNULL, capture_output=True, encoding='utf-8-sig', errors='replace',
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=4,
    )
    if result.returncode or not result.stdout.strip():
        return False
    rows = json.loads(result.stdout)
    if isinstance(rows, dict):
        rows = [rows]
    primary = Path(_strip_extended_prefix(default_user_gemini_dir())).resolve(strict=False)
    parents = {}
    excluded = set()
    implicit = set()
    for row in rows:
        pid = int(row['ProcessId'])
        parents[pid] = int(row.get('ParentProcessId') or 0)
        cmd = (row.get('CommandLine') or '').strip()
        if not cmd:
            continue
        args = [a.replace('"', '') for a in re.findall(r'(?:[^\s"]|"[^"]*")+', cmd)]
        profile = None
        has_type = False
        for i, arg in enumerate(args):
            flag, sep, value = arg.partition('=')
            if flag.casefold() == '--type':
                has_type = True
            elif flag.casefold() == '--user-data-dir':
                if not sep:
                    value = args[i + 1] if i + 1 < len(args) and not args[i + 1].startswith('--') else ''
                profile = value.strip()
        if profile:
            if Path(_strip_extended_prefix(profile)).resolve(strict=False) == primary:
                return True  # An explicit primary profile overrides the parent's choice.
            excluded.add(pid)
        elif profile is None and not has_type:
            implicit.add(pid)

    # Children can omit --user-data-dir, even several levels below a non-primary process.
    while children := {pid for pid, parent in parents.items() if parent in excluded} - excluded:
        excluded.update(children)
    return bool(implicit - excluded)


def _gemini_dock_readiness() -> dict:
    mcp_file = Path.home() / '.gemini' / 'config' / 'mcp_config.json'
    info = {
        'gemini_exe': '', 'primary_running': False, 'mounted_folders': [],
        'mcp_registered': False, 'mcp_command_exists': False, 'mcp_config_file': str(mcp_file),
        'recursive_skill_files': [],
    }
    with suppress(Exception):
        from .dock_uia import GeminiDockDriver

        drv = GeminiDockDriver(state_dir=STATE_DIR, recover_on_init=False)
        with suppress(Exception):
            info['gemini_exe'] = str(drv.discover_gemini_exe() or '')
        info['mounted_folders'] = [str(p) for p in getattr(drv, 'list_mounted_folders', lambda: [])()]
    with suppress(Exception):
        info['primary_running'] = _primary_gemini_running()
    with suppress(Exception):
        data = load_json(mcp_file)
        servers = data.get('mcpServers') if isinstance(data, dict) else None
        server = servers.get('gemini-subagent') if isinstance(servers, dict) else None
        command = server.get('command') if isinstance(server, dict) else None
        if isinstance(command, str) and command.strip():
            info['mcp_registered'] = True
            expanded = os.path.expandvars(command.strip()).strip('"')
            info['mcp_command_exists'] = Path(expanded).is_file() or (
                bool(expanded) and not any(c in expanded for c in '\\/:') and shutil.which(expanded) is not None
            )
    with suppress(Exception):
        info['recursive_skill_files'] = detect_recursive_skill_files()
    return info


def _print_recursive_skills(paths: list[str], indent: str = '    ') -> None:
    if not paths:
        print(f'{indent}recursive_skills: 无')
        return
    print(f'{indent}recursive_skills: WARN ({len(paths)})')
    for item in paths:
        print(f'{indent}  ! {item}')


def _print_mounted_folders(folders: list[str], indent: str = '  ') -> None:
    count = f'({len(folders)})' if folders else '无'
    print(f'{indent}mounted_folders : {count}')
    for folder in folders:
        print(f'{indent}  - {folder}')


def _check_app_root_acl() -> dict:
    check = getattr(_config_mod, 'check_app_root_acl', None)
    return check(APP_ROOT) if callable(check) else check_dir_acl(APP_ROOT)


def cmd_doctor(args) -> int:
    read_only = bool(getattr(args, 'read_only', False))
    if not read_only:
        try:
            ensure_real_dir(STATE_DIR)
            sync_channel(CENTRAL_BUS_DIR)
        except (OSError, ValueError) as exc:
            if getattr(args, 'json', False):
                print(json.dumps({'ok': False, 'error': 'init_failed', 'message': str(exc)}, ensure_ascii=False))
            else:
                print(f'初始化体检目录失败：{exc}', file=sys.stderr)
            return 1
    cfg = _load_config(read_only=read_only)
    alive, meta, lock_warning = _probe_worker_alive()
    tools = detect_tools()
    db_ok, db_msg = True, 'not_initialized'
    recent, stale_running, quarantined = [], [], []
    if not read_only or os.path.lexists(DB_FILE):
        try:
            with _open_db(DB_FILE, read_only=read_only) as db:
                db_ok, db_msg = db.integrity_check()
                recent = db.recent(5)
                stale_running = db.by_status('running') if not alive else []
                quarantined = db.list_quarantined()
        except (sqlite3.Error, OSError, ValueError) as exc:
            recent, stale_running, quarantined = [], [], []
            if read_only and isinstance(exc, FileNotFoundError):
                db_ok, db_msg = True, 'not_initialized'
            else:
                db_ok = False
                db_msg = f'SQLite 错误: {exc}' if isinstance(exc, sqlite3.Error) else str(exc)
    state_acl = check_dir_acl(STATE_DIR)
    bus_acl = check_dir_acl(CENTRAL_BUS_DIR)
    app_root_acl = _check_app_root_acl()
    first_failure = next((acl for acl in (state_acl, bus_acl, app_root_acl) if not acl['ok']), state_acl)
    invalid_allowed: list[str] = []
    unsafe_allowed: list[str] = []
    for r in cfg['allowed_roots']:
        root_p = Path(r)
        safe_root, reason = _check_reparse_targets_safe(root_p)
        if not safe_root:
            unsafe_allowed.append(f'{r} ({reason})')
        elif not root_p.is_dir():
            invalid_allowed.append(r)
    worker_log_bytes = 0
    worker_log_warning = ''
    try:
        assert_real_dir_ancestors(WORKER_LOG.parent)
        st = WORKER_LOG.lstat()
        if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
            worker_log_warning = f'worker.log 不能是符号链接、联接点或非普通文件: {WORKER_LOG}'
        else:
            worker_log_bytes = st.st_size
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        worker_log_warning = f'无法检查 worker.log: {exc}'

    startup_installed = is_installed()
    startup_valid, startup_warning = validate_startup_entry(APP_ROOT) if startup_installed else (True, '')
    warnings: list[str] = []
    if lock_warning:
        warnings.append(lock_warning)
    if startup_warning:
        warnings.append(startup_warning)
    if worker_log_warning:
        warnings.append(worker_log_warning)
    if cfg.get('_config_error'):
        warnings.append(str(cfg['_config_error']))
    if not db_ok:
        warnings.append(f'SQLite 完整性检查异常: {db_msg}')
    if stale_running:
        warnings.append(f'检测到 {len(stale_running)} 条上次异常中断遗留的 running 记录（下次启动将自动标为 interrupted）')
    if quarantined:
        warnings.append(f'存在 {len(quarantined)} 个被隔离的工作区，确认无残留进程后可用 gemini-bus.cmd unlock 解锁')
    if unsafe_allowed:
        warnings.append(f'allowed_roots 中包含不安全的符号链接或联接目录: {unsafe_allowed}')
    if invalid_allowed:
        warnings.append(f'allowed_roots 中包含不存在的目录: {invalid_allowed}')
    for project in cfg.get('attached_projects', []):
        directory = Path(project)
        safe_proj, reason = _check_reparse_targets_safe(directory)
        if not safe_proj:
            warnings.append(f'attached_projects 中包含不安全的符号链接或联接目录: {project} ({reason})')
        elif not directory.is_dir():
            warnings.append(f'attached_projects 中的目录已不存在，可运行 gemini-bus.cmd detach "{project}"')
    warnings.extend(state_acl['warnings'])
    warnings.extend(bus_acl['warnings'])
    warnings.extend(app_root_acl['warnings'])
    if worker_log_bytes > 5 * 1024 * 1024:
        warnings.append(f'worker.log 体积较大 ({worker_log_bytes} B)，可运行 gemini-bus.cmd clean --service-logs 清理')

    channels = [str(c) for c in all_channels(cfg)]
    gemini_dock = _gemini_dock_readiness()
    if gemini_dock['mcp_registered'] and not gemini_dock.get('mcp_command_exists'):
        warnings.append('gemini-subagent 的 MCP 启动文件不存在，请检查 mcp_config.json 中的 command 路径。')
    recursive_skills = list(gemini_dock.get('recursive_skill_files') or ())
    if recursive_skills:
        warnings.append(
            f'检测到 Gemini Desktop 本地 skill 目录存在可能触发递归派发的子代理 skill: {recursive_skills}'
        )
    report = {
        'version': __version__,
        'worker_alive': alive,
        'worker_pid': meta.get('pid') if alive else None,
        'startup_installed': startup_installed,
        'startup_valid': startup_valid,
        'startup_entry': str(startup_entry()),
        'db_ok': db_ok,
        'acl_ok': bool(state_acl['ok'] and bus_acl['ok'] and app_root_acl['ok']),
        'acl_remediation': first_failure['remediation'],
        'app_root_acl_ok': app_root_acl['ok'],
        'app_root_acl_remediation': app_root_acl['remediation'],
        'state_acl_ok': state_acl['ok'],
        'bus_acl_ok': bus_acl['ok'],
        'bus_acl_remediation': bus_acl['remediation'],
        'max_workers': cfg['max_workers'],
        'notify': cfg['notify'],
        'notify_min_seconds': cfg['notify_min_seconds'],
        'allowed_roots': cfg['allowed_roots'],
        'quarantined_workspaces': quarantined,
        'channels': channels,
        'db_file': str(DB_FILE),
        'config_file': str(CONFIG_FILE),
        'worker_log': str(WORKER_LOG),
        'worker_log_bytes': worker_log_bytes,
        'tools': tools,
        'gemini_dock': gemini_dock,
        'warnings': warnings,
        'recent_tasks': [
            {'id': r['id'], 'status': r['status'], 'exit_code': r['exit_code'], 'cwd': r['cwd']}
            for r in recent
        ],
    }
    strict_fail = bool(getattr(args, 'strict', False)) and (bool(warnings) or not db_ok)
    if getattr(args, 'json', False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1 if strict_fail else 0

    print(f'gemini-subagent-win Doctor (v{__version__} · 零依赖原生版)')
    print(f"  worker_alive    : {alive}" + (f" (PID {meta.get('pid')})" if alive else ''))
    startup_status = '已开启' if startup_installed else '未开启'
    if startup_installed and not startup_valid:
        startup_status += ' [目标失效]'
    print(f"  login_autostart : {startup_status} ({report['startup_entry']})")
    print(f"  sqlite_wal      : {'OK' if db_ok else db_msg}")
    print(f"  state_acl       : {'OK' if state_acl['ok'] else 'WARN'}")
    if not state_acl['ok']:
        print(f"    修复权限建议: {state_acl['remediation']}")
    print(f"  bus_acl         : {'OK' if bus_acl['ok'] else 'WARN'}")
    if not bus_acl['ok']:
        print(f"    修复权限建议: {bus_acl['remediation']}")
    print(f"  app_root_acl    : {'OK' if app_root_acl['ok'] else 'WARN'}")
    if not app_root_acl['ok']:
        print(f"    修复权限建议: {app_root_acl['remediation']}")
    print(f"  notify          : {'开启' if cfg['notify'] else '关闭'} (>= {cfg['notify_min_seconds']}s)")
    print(f"  max_workers     : {cfg['max_workers']}")
    print(f"  allowed_roots   : {cfg['allowed_roots'] or '全部非系统/非内部目录'}")
    if quarantined:
        print(f'  quarantined ({len(quarantined)}) :')
        for q in quarantined:
            print(f"    - {q['cwd']} (task={q['task_id']})")
    print(f'  channels ({len(channels)})    :')
    for ch in channels:
        print(f'    - {ch}')
    print('  tools:')
    for k, v in sorted(tools.items()):
        print(f'    - {k:10s}: {v}')
    print('  gemini_dock:')
    print(f"    gemini_exe      : {gemini_dock['gemini_exe'] or '未检测到'}")
    print(f"    primary_running : {gemini_dock['primary_running']}")
    _print_mounted_folders(gemini_dock['mounted_folders'], indent='    ')
    print(f"    mcp_registered  : {gemini_dock['mcp_registered']}")
    print(f"    mcp_command_exists: {gemini_dock.get('mcp_command_exists', False)}")
    print(f"    mcp_config_file : {gemini_dock['mcp_config_file']}")
    _print_recursive_skills(recursive_skills)
    if not gemini_dock['mcp_registered']:
        print('    尚未注册 gemini-subagent，请将以下配置合并到 mcp_config.json 中。')
        server = {'command': str(APP_ROOT / 'gemini-subagent-mcp.cmd'), 'args': []}
        print(json.dumps({'mcpServers': {'gemini-subagent': server}}, ensure_ascii=False, indent=2))
    if warnings:
        print('  warnings:')
        for w in warnings:
            print(f'    ! {w}')
    if recent:
        print('  recent_tasks:')
        for r in recent:
            print(f"    - {r['id']} [{r['status']}] rc={r['exit_code']} cwd={r['cwd']}")
    return 1 if strict_fail else 0


def cmd_status(args) -> int:
    alive, meta, lock_err = _probe_worker_alive()
    if lock_err:
        print(f'查询状态失败：{lock_err}', file=sys.stderr)
        return 1
    try:
        with _open_db(DB_FILE, read_only=True) as db:
            rows = db.recent(limit=args.limit, status=args.status, cwd=args.cwd)
            quarantined = db.list_quarantined()
    except FileNotFoundError:
        rows, quarantined = [], []
    except (sqlite3.Error, OSError, ValueError) as exc:
        print(f'查询状态失败：{exc}', file=sys.stderr)
        return 1
    print(f"worker_alive={alive} pid={meta.get('pid') if alive else '-'} tasks={len(rows)} quarantined={len(quarantined)}")
    for r in rows:
        print(f"  {r['id']}  [{r['status']:11s}]  rc={str(r['exit_code']):>4s}  {r['elapsed_seconds']:5.2f}s  {r['cwd']}")
    return 0


_WORKER_LOG_TAIL_MAX_BYTES = 2 * 1024 * 1024


def cmd_logs(args) -> int:
    as_json = bool(getattr(args, 'json', False))
    start = getattr(args, 'start', 0)
    end = getattr(args, 'end', None)
    if start < 0 or (end is not None and (end < 0 or end < start)):
        message = '--start 和 --end 必须是非负整数，且 --end 不能小于 --start。'
        if as_json:
            print(json.dumps({'error': 'invalid_range', 'message': message}, ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
        return 1
    if not args.task_id:
        try:
            assert_real_dir_ancestors(WORKER_LOG.parent)
            st = WORKER_LOG.lstat()
            if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
                raise ValueError(f'无效的后台日志文件: {WORKER_LOG}')
            with WORKER_LOG.open('rb') as f:
                fst = os.fstat(f.fileno())
                if not os.path.samestat(st, fst):
                    raise ValueError(f'日志文件在读取时发生变化: {WORKER_LOG}')
                start_offset = max(0, fst.st_size - _WORKER_LOG_TAIL_MAX_BYTES)
                if start_offset > 0:
                    f.seek(start_offset)
                raw = f.read(_WORKER_LOG_TAIL_MAX_BYTES + 1)
                if len(raw) > _WORKER_LOG_TAIL_MAX_BYTES:
                    raw = raw[-_WORKER_LOG_TAIL_MAX_BYTES:]
                    start_offset = 1
                if start_offset > 0:
                    nl = raw.find(b'\n')
                    if nl >= 0:
                        raw = raw[nl + 1:]
                    else:
                        idx = 0
                        while idx < len(raw) and (raw[idx] & 0xC0) == 0x80:
                            idx += 1
                        raw = raw[idx:]
                lines = raw.decode('utf-8', errors='replace').splitlines()[-80:]
        except FileNotFoundError:
            if as_json:
                print(json.dumps({'worker_log': str(WORKER_LOG), 'exists': False, 'lines': []}, ensure_ascii=False))
            else:
                print('尚无后台错误日志。')
            return 0
        except (OSError, ValueError) as exc:
            if as_json:
                print(json.dumps({'error': 'log_unavailable', 'message': str(exc)}, ensure_ascii=False))
            else:
                print(f'读取后台日志失败：{exc}', file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps({'worker_log': str(WORKER_LOG), 'exists': True, 'lines': lines}, ensure_ascii=False))
        else:
            print('\n'.join(lines))
        return 0

    try:
        with _open_db(DB_FILE, read_only=True) as db:
            row = db.get(args.task_id)
    except FileNotFoundError:
        row = None
    except (sqlite3.Error, OSError, ValueError) as exc:
        if as_json:
            print(json.dumps({'error': 'db_error', 'task_id': args.task_id, 'message': str(exc)}, ensure_ascii=False))
        else:
            print(f'读取任务记录失败：{exc}', file=sys.stderr)
        return 1
    if row is None or not row['log_path']:
        message = f'未找到任务日志: {args.task_id}'
        if as_json:
            print(json.dumps({'error': 'log_not_found', 'task_id': args.task_id, 'message': message}, ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
        return 1
    log_path = Path(row['log_path'])
    try:
        assert_real_dir_ancestors(log_path.parent)
    except (OSError, ValueError) as exc:
        res = {'error': 'log_unavailable', 'message': str(exc)}
    else:
        res = read_log_slice(
            log_path,
            start_line=1 if start == 0 and end else start,
            end_line=end or 0,
            search=args.search,
            cursor=args.cursor,
        )
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif 'content' in res and 'error' not in res:
        if res['content']:
            print(res['content'])
    else:
        print(res.get('message') or res.get('error') or json.dumps(res, ensure_ascii=False), file=sys.stderr)
    return 1 if 'error' in res else 0


def _truncate_log_in_place(
    path: Path, max_bytes: int, expected_st: os.stat_result | None = None,
) -> tuple[int, int]:
    expected_st = expected_st or path.lstat()
    if is_name_surrogate_reparse(expected_st) or not stat.S_ISREG(expected_st.st_mode):
        raise ValueError(f'无效的后台日志文件: {path}')
    with path.open('r+b') as f:
        fst = os.fstat(f.fileno())
        if not os.path.samestat(expected_st, fst) or not stat.S_ISREG(fst.st_mode):
            raise ValueError(f'日志文件在打开时发生变化: {path}')
        before = fst.st_size
        if max_bytes <= 0:
            f.seek(0)
            f.truncate(0)
            return before, 0
        if before <= max_bytes:
            return before, before
        f.seek(before - max_bytes)
        kept = f.read(max_bytes)
        idx = 0
        while idx < len(kept) and 0x80 <= kept[idx] <= 0xBF:
            idx += 1
        kept = kept[idx:]
        f.seek(0)
        f.write(kept)
        f.truncate(len(kept))
        return before, len(kept)


def cmd_clean(args) -> int:
    dry = bool(getattr(args, 'dry_run', False))
    if not dry:
        try:
            ensure_real_dir(STATE_DIR)
        except (OSError, ValueError) as exc:
            print(f'清理失败：{exc}', file=sys.stderr)
            return 1
    cfg = _load_config(read_only=dry)
    if cfg.get('_config_error'):
        print(f"无法清理，请先修复 state/config.json。{cfg['_config_error']}", file=sys.stderr)
        return 1
    days = args.days if getattr(args, 'days', None) is not None else cfg['retention_days']
    keep = args.keep if getattr(args, 'keep', None) is not None else cfg['retention_min']
    max_b = getattr(args, 'service_log_max_bytes', 0)
    if any(type(value) is not int or value < 0 for value in (days, keep, max_b)):
        print('--days、--keep 和 --service-log-max-bytes 必须是非负整数。', file=sys.stderr)
        return 1
    service_logs = bool(getattr(args, 'service_logs', False))
    if service_logs and not dry:
        alive, _, lock_err = _probe_worker_alive()
        if lock_err:
            print(f'清理服务日志失败：{lock_err}', file=sys.stderr)
            return 1
        if alive:
            print('后台正在运行，请先执行 gemini-bus.cmd stop 后再清理服务日志，避免并发截断。', file=sys.stderr)
            return 1
    try:
        with _open_db(DB_FILE, read_only=dry) as db:
            pruned = db.prune(days, keep, dry_run=dry)
    except (sqlite3.Error, OSError, ValueError) as exc:
        if not dry or not isinstance(exc, FileNotFoundError):
            print(f'清理任务记录失败：{exc}', file=sys.stderr)
            return 1
        pruned = {'tasks': [], 'dock_tasks': [], 'dock_handoff_dirs': []}
    records = f"{len(pruned['tasks'])} 条过期任务记录，{len(pruned['dock_tasks'])} 条 Dock 任务记录"
    handoff_dirs = pruned['dock_handoff_dirs']
    if dry:
        print(f'[dry-run] 预计清理 {records}，{len(handoff_dirs)} 个 Dock 交接目录。')
        for directory in handoff_dirs:
            print(f'[dry-run] Dock 交接目录: {directory}')
    else:
        removed_dirs = cleanup_pruned_files(pruned)
        print(f'已清理 {records}，已删除 {removed_dirs}/{len(handoff_dirs)} 个 Dock 交接目录。')

    if service_logs:
        return _clean_service_logs(dry, max_b)
    return 0


def _clean_service_logs(dry: bool, max_b: int) -> int:
    try:
        with nullcontext() if dry else single_instance_lock(retry_timeout=0.0):
            assert_real_dir_ancestors(WORKER_LOG.parent)
            for log_p in (WORKER_LOG, WORKER_LOG.with_name(WORKER_LOG.name + '.1')):
                if not _is_real_dir(log_p.parent) or not os.path.lexists(log_p):
                    continue
                st = log_p.lstat()
                if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
                    continue
                sz = st.st_size
                if dry:
                    print(f'[dry-run] 服务日志 {log_p.name}: 当前 {sz} B -> 保留上限 {max_b} B')
                elif log_p.name.endswith('.1') and max_b == 0:
                    if safe_unlink_real_file(log_p, expected_dir=WORKER_LOG.parent):
                        print(f'已删除轮转日志 {log_p.name} ({sz} B)。')
                else:
                    before, after = _truncate_log_in_place(log_p, max_b, expected_st=st)
                    print(f'已截断服务日志 {log_p.name}: {before} B -> {after} B。')
    except BusBusy:
        print('后台正在运行，请先执行 gemini-bus.cmd stop 后再清理服务日志。', file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f'清理服务日志失败：{exc}', file=sys.stderr)
        return 1
    return 0


def cmd_install_startup(args) -> int:
    force = bool(getattr(args, 'force', False))
    try:
        entry = install_startup(force=True) if force else install_startup()
    except PermissionError as exc:
        print(f'安装登录自启失败：{exc}', file=sys.stderr)
        if not force:
            acl = _check_app_root_acl()
            if isinstance(acl, dict) and not acl.get('ok'):
                remediation = acl.get('remediation') or ''
                if remediation and remediation not in str(exc):
                    print(f'修复权限建议: {remediation}', file=sys.stderr)
                print('若确认仅本机单用户使用，请先按上述建议收紧安装目录权限，或附加 --force 强制安装。', file=sys.stderr)
        return 1
    except (RuntimeError, OSError, ValueError) as exc:
        print(f'安装登录自启失败：{exc}', file=sys.stderr)
        return 1
    print(f'已开启 Windows 登录自动静默启动: {entry}')
    return 0


def cmd_uninstall_startup(args) -> int:
    try:
        removed = uninstall_startup()
    except (OSError, ValueError) as exc:
        print(f'关闭登录自启失败。{exc}', file=sys.stderr)
        return 1
    print('已关闭 Windows 登录自动启动。' if removed else '当前未设置登录自启。')
    return 0


def cmd_mcp(args) -> int:
    from .mcp_server import run_mcp_stdio

    return run_mcp_stdio()


_AGENT_CLIENT_PRESETS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    'antigravity': (('.gemini', 'config', 'mcp_config.json'), ('.gemini', 'config', 'skills', 'gemini-subagent')),
    'claude': (('.claude.json',), ('.claude', 'skills', 'gemini-subagent')),
    'cursor': (('.cursor', 'mcp.json'), ('.cursor', 'skills', 'gemini-subagent')),
}


def _norm_compare_path(path: Path) -> Path:
    resolved = _strip_extended_prefix(path.resolve(strict=False))
    return Path(os.path.normcase(os.path.abspath(resolved)))


def _resolve_setup_path(raw: str, default: Path, label: str) -> Path:
    text = (raw or '').strip()
    if any(ord(ch) < 32 for ch in text):
        raise ValueError(f'{label} 路径包含非法控制字符。')
    target = Path(text).expanduser() if text else default
    return Path(os.path.abspath(_strip_extended_prefix(target)))


def _plan_mcp_config_update(mcp_path: Path, mcp_cmd: Path) -> tuple[dict, bool]:
    assert_real_dir_ancestors(mcp_path.parent)
    if os.path.lexists(mcp_path):
        st = mcp_path.lstat()
        if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f'拒绝覆盖符号链接或非普通文件: {mcp_path}')
        raw = read_small_file(mcp_path, 4 * 1024 * 1024)
        data = loads_unique(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise ValueError(f'MCP 配置文件顶层必须是 JSON 对象: {mcp_path}')
    else:
        data = {}
    servers = data.get('mcpServers')
    if servers is None:
        servers = {}
        data['mcpServers'] = servers
    elif not isinstance(servers, dict):
        raise ValueError(f'MCP 配置文件中的 mcpServers 必须是对象: {mcp_path}')
    entry = {'command': str(mcp_cmd), 'args': []}
    changed = servers.get('gemini-subagent') != entry
    servers['gemini-subagent'] = entry
    return data, changed


def _plan_skill_install(skill_dir: Path, source_skill: Path) -> tuple[Path, bytes, bool]:
    if not os.path.lexists(source_skill):
        raise ValueError(f'缺少仓库内 SKILL.md 源文件: {source_skill}')
    source_bytes = read_small_file(source_skill, 512 * 1024)
    target_dir = skill_dir if skill_dir.name.casefold() == 'gemini-subagent' else skill_dir / 'gemini-subagent'
    assert_real_dir_ancestors(target_dir)
    norm_target = _norm_compare_path(target_dir)
    for forbidden in gemini_desktop_skill_dirs():
        if norm_target.is_relative_to(_norm_compare_path(forbidden)):
            raise ValueError(f'拒绝将 SKILL.md 写入 Gemini Desktop 本地 skill 目录（会触发递归）: {target_dir}')
    skill_file = target_dir / 'SKILL.md'
    if os.path.lexists(skill_file):
        st = skill_file.lstat()
        if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f'拒绝覆盖符号链接或非普通文件: {skill_file}')
        existing = read_small_file(skill_file, 512 * 1024)
        changed = existing != source_bytes
    else:
        changed = True
    return skill_file, source_bytes, changed


def cmd_setup_agent(args) -> int:
    as_json = bool(getattr(args, 'json', False))
    dry_run = bool(getattr(args, 'dry_run', False))
    skip_mcp = bool(getattr(args, 'skip_mcp', False))
    skip_skill = bool(getattr(args, 'skip_skill', False))
    client = str(getattr(args, 'client', 'antigravity') or 'antigravity')
    if skip_mcp and skip_skill:
        return _emit_dock_error(as_json, 'nothing_to_do', 'setup-agent 参数无效', ValueError('不能同时指定 --skip-mcp 和 --skip-skill。'))
    preset = _AGENT_CLIENT_PRESETS.get(client)
    if preset is None:
        return _emit_dock_error(as_json, 'invalid_client', 'setup-agent 参数无效', ValueError(f'不支持的客户端预设: {client}'))

    home = Path.home()
    mcp_cmd = Path(os.path.abspath(_strip_extended_prefix(APP_ROOT / 'gemini-subagent-mcp.cmd')))
    source_skill = APP_ROOT / 'skills' / 'gemini-subagent' / 'SKILL.md'
    mcp_path: Path | None = None
    mcp_data: dict | None = None
    mcp_updated = False
    skill_file: Path | None = None
    skill_bytes: bytes | None = None
    skill_updated = False
    try:
        if not skip_mcp:
            mcp_path = _resolve_setup_path(getattr(args, 'mcp_config', ''), home.joinpath(*preset[0]), '--mcp-config')
            mcp_data, mcp_updated = _plan_mcp_config_update(mcp_path, mcp_cmd)
        if not skip_skill:
            skill_dir = _resolve_setup_path(getattr(args, 'skill_dir', ''), home.joinpath(*preset[1]), '--skill-dir')
            skill_file, skill_bytes, skill_updated = _plan_skill_install(skill_dir, source_skill)
        if not dry_run:
            if mcp_path is not None and mcp_data is not None and mcp_updated:
                atomic_write_pinned(mcp_path, mcp_data)
            if skill_file is not None and skill_bytes is not None and skill_updated:
                atomic_write_pinned(skill_file, skill_bytes)
    except (OSError, ValueError) as exc:
        return _emit_dock_error(as_json, 'setup_agent_failed', '写入客户端配置失败', exc)

    recursive_skills = detect_recursive_skill_files()
    payload = {
        'ok': True,
        'client': client,
        'dry_run': dry_run,
        'mcp_config_file': str(mcp_path) if mcp_path is not None else '',
        'mcp_command': str(mcp_cmd),
        'mcp_command_exists': mcp_cmd.is_file(),
        'mcp_updated': mcp_updated,
        'skill_file': str(skill_file) if skill_file is not None else '',
        'skill_updated': skill_updated,
        'recursive_skill_files': recursive_skills,
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    prefix = '[dry-run] ' if dry_run else ''
    print(f'{prefix}setup-agent ({client}) 完成:')
    if mcp_path is not None:
        state = '需更新' if dry_run and mcp_updated else ('已更新' if mcp_updated else '已是最新')
        print(f'  mcp_config : {mcp_path} [{state}]')
    if skill_file is not None:
        state = '需更新' if dry_run and skill_updated else ('已更新' if skill_updated else '已是最新')
        print(f'  skill_file : {skill_file} [{state}]')
    if recursive_skills:
        print(f'  ! 警告: Gemini Desktop 本地 skill 目录存在可能引发递归的文件: {recursive_skills}')
    if not dry_run and mcp_path is not None:
        print('  提示: 请在客户端刷新/重载 MCP 服务使新配置生效。')
    return 0


def _build_dock_service(args):
    from .dock import GeminiDockService

    ensure_real_dir(STATE_DIR)
    db = BusDB(DB_FILE)
    try:
        return GeminiDockService(db=db)
    except BaseException:
        db.close()
        raise


def _login_hint(res: dict) -> str:
    return res.get('message') or '请打开 Gemini Desktop 主窗口并登录 Google 账号。'


def _resolve_dock_prompt(args) -> str:
    prompt = getattr(args, 'prompt', None)
    prompt_file = getattr(args, 'prompt_file', None)
    if prompt is not None and prompt_file is not None:
        raise ValueError('提示词和 --prompt-file 不能同时指定。')
    if prompt is None and prompt_file is None:
        raise ValueError('请提供提示词或指定 --prompt-file。')
    if prompt_file is not None:
        if not isinstance(prompt_file, str) or not prompt_file.strip():
            raise ValueError('--prompt-file 必须是 UTF-8 文件路径或 -。')
        try:
            if prompt_file == '-':
                buffer = getattr(sys.stdin, 'buffer', None)
                prompt = buffer.read().decode('utf-8-sig') if buffer is not None else sys.stdin.read().lstrip('\ufeff')
            else:
                path = Path(prompt_file)
                if not path.is_file():
                    raise ValueError(f'--prompt-file 文件不存在或不是普通文件: {path}')
                prompt = path.read_bytes().decode('utf-8-sig')
        except UnicodeDecodeError as exc:
            raise ValueError(f'--prompt-file 需要 UTF-8 编码: {prompt_file}') from exc
        except OSError as exc:
            raise ValueError(f'无法读取 --prompt-file {prompt_file}: {exc}') from exc
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('提示词不能为空。')
    return prompt


def _emit_dock_error(as_json: bool, error_code: str, prefix: str, exc: Exception) -> int:
    if as_json:
        print(json.dumps({
            'ok': False, 'error_code': error_code, 'error_message': str(exc),
        }, ensure_ascii=False))
    else:
        print(f'{prefix}：{exc}', file=sys.stderr)
    return 1


class _DockTerminated(BaseException):
    pass


_READ_ONLY_DOCK_ACTIONS = frozenset({'info', 'status', 'diagnose-uia', 'sessions', 'task-status', 'wait'})
_DOCK_DETACH_DIR_NAME = 'dock_detached'
_DOCK_DETACH_WAIT_SECONDS = 45.0


def _spawn_detached_dock_child(argv: list[str]) -> subprocess.Popen:
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    breakaway = getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0)
    last_exc: OSError | None = None
    for creationflags in (flags | breakaway, flags):
        try:
            return subprocess.Popen(
                argv,
                cwd=str(_config_mod.APP_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=True,
            )
        except OSError as exc:
            last_exc = exc
            if getattr(exc, 'winerror', None) == 5 and creationflags != flags:
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _build_detached_dock_argv(
    pyw: Path, action: str, prompt_file: Path, *, cwd: str, session_id: str, new_chat: bool,
    timeout: float | None, model: str, host_commands: bool, request_id: str,
) -> list[str]:
    entry = _config_mod.APP_ROOT / 'gemini_bus' / 'run.py'
    argv = [str(pyw), '-I', '-B', '-X', 'utf8', str(entry), 'dock', action]
    if action == 'followup':
        argv.append(session_id)
    argv.extend(['--prompt-file', str(prompt_file), '--delete-prompt-file', '--request-id', request_id, '--omit-reply', '--json'])
    if action == 'run':
        argv.extend(['--cwd', cwd])
        if session_id:
            argv.extend(['--session-id', session_id])
        if new_chat:
            argv.append('--new-chat')
    if timeout is not None:
        argv.extend(['--timeout', str(timeout)])
    if model:
        argv.extend(['--model', model])
    if not host_commands:
        argv.append('--no-host-commands')
    return argv


def _poll_detached_dock_child(
    svc, proc: subprocess.Popen, request_id: str, prompt_file: Path, detach_dir: Path,
) -> dict:
    watcher_pid = getattr(proc, 'pid', None)
    deadline = time.monotonic() + _DOCK_DETACH_WAIT_SECONDS
    row: dict | None = None

    def ready_snap(task_row: dict) -> dict:
        snap = _compact_dock_status(svc.get_task_status(task_row['task_id']))
        snap.update(detached=True, watcher_pid=watcher_pid)
        return snap

    try:
        while True:
            row = svc.db.get_dock_task_by_request_id(request_id)
            if row is not None and (
                row.get('status') in DOCK_TERMINAL_STATUSES
                or (row.get('status') == 'running' and bool(row.get('send_invoked_at')))
            ):
                return ready_snap(row)
            exited = proc.poll()
            if exited is not None:
                row = svc.db.get_dock_task_by_request_id(request_id)
                if row is not None:
                    return ready_snap(row)
                with suppress(OSError, ValueError):
                    safe_unlink_real_file(prompt_file, expected_dir=detach_dir)
                return {
                    'ok': False, 'status': 'failed', 'request_id': request_id, 'watcher_pid': watcher_pid,
                    'error_code': 'detach_child_exited', 'error_message': f'后台提交进程异常退出 (exit={exited})。',
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if row is not None:
                    return ready_snap(row)
                return {
                    'ok': False, 'status': 'failed', 'request_id': request_id, 'watcher_pid': watcher_pid,
                    'error_code': 'detach_timeout', 'error_message': '等待后台进程创建任务超时，请稍后通过 dock sessions 核对。',
                }
            time.sleep(min(0.1, remaining))
    finally:
        if isinstance(proc, _POPEN_TYPE) and proc.returncode is None:
            threading.Thread(target=proc.wait, name='gemini-dock-detach-wait', daemon=True).start()


def _dock_detach_run(svc, args, action: str) -> dict:
    host_commands = not (getattr(args, 'no_host_commands', False) is True)
    raw_req_id = str(getattr(args, 'request_id', '') or '').strip()
    request_id = raw_req_id or f'cli_{int(time.time())}_{secrets.token_hex(4)}'
    session_id = str(getattr(args, 'session_id', '') or '').strip()
    new_chat = (getattr(args, 'new_chat', False) is True) if action == 'run' else False
    cwd = str(getattr(args, 'cwd', '') or '') if action == 'run' else ''
    timeout = getattr(args, 'timeout', None)
    model = str(getattr(args, 'model', '') or '')
    if action == 'followup' and not session_id:
        return {'ok': False, 'status': 'failed', 'error_code': 'invalid_session_id', 'error_message': '请提供非空的会话 ID。'}
    early = svc.preflight_detached_task(
        args.prompt, cwd=cwd, session_id=session_id, new_chat=new_chat, timeout=timeout,
        model=model, host_commands=host_commands, request_id=request_id,
    )
    if early is not None:
        return _compact_dock_status(early)
    pyw = discover_pythonw()
    if pyw is None:
        return {'ok': False, 'status': 'failed', 'error_code': 'python_not_found', 'error_message': '未找到可用的 Python 运行时。'}

    detach_dir = _config_mod.STATE_DIR / _DOCK_DETACH_DIR_NAME
    ensure_real_dir(detach_dir)
    prompt_file = detach_dir / f'prompt_{int(time.time())}_{secrets.token_hex(6)}.md'
    atomic_write_pinned(prompt_file, args.prompt, pin_dirs=(_config_mod.STATE_DIR, detach_dir))
    argv = _build_detached_dock_argv(
        pyw, action, prompt_file, cwd=cwd, session_id=session_id, new_chat=new_chat,
        timeout=timeout, model=model, host_commands=host_commands, request_id=request_id,
    )
    try:
        proc = _spawn_detached_dock_child(argv)
    except OSError as exc:
        with suppress(OSError, ValueError):
            safe_unlink_real_file(prompt_file, expected_dir=detach_dir)
        return {'ok': False, 'status': 'failed', 'error_code': 'detach_spawn_failed', 'error_message': f'启动后台任务进程失败: {exc}'}
    return _poll_detached_dock_child(svc, proc, request_id, prompt_file, detach_dir)


def _print_dock_task_result(out_res: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(out_res, ensure_ascii=False, indent=2))
        return 0 if out_res.get('ok') else 1
    print(
        f"task_id={out_res.get('task_id', '-')} session_id={out_res.get('session_id', '-')} "
        f"status={out_res.get('status')} model={out_res.get('model') or '-'} "
        f"conv={out_res.get('conversation_id') or '-'}"
    )
    if out_res.get('conversation_url'):
        print(f"url={out_res['conversation_url']}")
    if out_res.get('blocked_url'):
        print(f"blocked_url={out_res['blocked_url']}")
    if out_res.get('file_truncated'):
        line = 'file_truncated=True'
        if 'result_has_done' in out_res:
            line += f" has_done={bool(out_res['result_has_done'])}"
        print(line)
    elif out_res.get('result_bytes') is not None:
        line = f"result_bytes={out_res['result_bytes']}"
        if 'result_has_done' in out_res:
            line += f" has_done={bool(out_res['result_has_done'])}"
        print(line)
    if out_res.get('reply_text'):
        print(out_res['reply_text'])
    elif out_res.get('reply_omitted'):
        print(f"reply_chars={out_res.get('reply_chars', 0)} result={out_res.get('result_path') or '-'}")
        if out_res.get('summary'):
            print(out_res['summary'])
    if out_res.get('error_message') and not out_res.get('ok'):
        print(out_res['error_message'], file=sys.stderr)
    return 0 if out_res.get('ok') else 1


def cmd_dock(args) -> int:
    action = args.dock_action
    as_json = bool(getattr(args, 'json', False))

    def terminate(signum, frame):
        raise _DockTerminated(signum)

    previous = {}
    try:
        if action in ('run', 'followup'):
            try:
                args.prompt = _resolve_dock_prompt(args)
            except ValueError as exc:
                return _emit_dock_error(as_json, 'invalid_dock_options', 'Dock 参数无效', exc)
            if getattr(args, 'delete_prompt_file', False) is True and getattr(args, 'prompt_file', None):
                with suppress(OSError, ValueError):
                    safe_unlink_real_file(
                        Path(args.prompt_file), expected_dir=_config_mod.STATE_DIR / _DOCK_DETACH_DIR_NAME,
                    )
        if threading.current_thread() is threading.main_thread():
            for name in ('SIGTERM', 'SIGBREAK'):
                sig = getattr(signal, name, None)
                if sig is not None:
                    previous[sig] = signal.signal(sig, terminate)
        svc = _build_dock_service(args)
        try:
            return _run_dock_action(svc, args, action, as_json)
        finally:
            detached_parent = action in ('run', 'followup') and getattr(args, 'detach', False) is True
            if (
                action not in _READ_ONLY_DOCK_ACTIONS
                and not detached_parent
                and (action != 'smoke' or getattr(args, 'test_cloak', False) is True)
            ):
                with suppress(Exception):
                    svc.emergency_uncloak()
            with suppress(sqlite3.Error):
                svc.db.close()
    except (_DockTerminated, KeyboardInterrupt):
        return 130
    except sqlite3.Error as exc:
        return _emit_dock_error(as_json, 'db_error', 'SQLite 错误', exc)
    except OSError as exc:
        return _emit_dock_error(as_json, 'io_error', 'Dock IO 错误', exc)
    except Exception as exc:
        return _emit_dock_error(as_json, 'dock_error', 'Dock 执行失败', exc)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _dock_window_unavailable(res: dict) -> bool:
    return bool(
        res.get('alive') and not res.get('borrow_in_progress')
        and (res.get('iconic') or res.get('has_doc') is False)
    )


def _dock_status(res: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif not res.get('ok', True):
        print(f"读取 Gemini Dock 状态失败: {res.get('error_message') or res.get('error_code') or 'unknown'}", file=sys.stderr)
        return 1
    else:
        print(
            f"alive={res.get('alive', False)} pid={res.get('pid') or '-'} logged_in={res.get('logged_in', False)} "
            f"needs_login={res.get('needs_login', False)} needs_approval={res.get('needs_approval', False)} "
            f"busy={res.get('busy', False)}"
        )
        print(f"  gemini_exe      : {res.get('gemini_exe') or '未检测到'}")
        print(f"  bus_worker_alive: {res.get('bus_worker_alive', False)}")
        _print_mounted_folders(res.get('mounted_folders') or [])
        print(f"  ui_mode         : {res.get('ui_mode') or '-'}")
        print(f"  active_task_ids : {', '.join(res.get('active_task_ids') or []) or '-'}")
        print(f"  current_model   : {res.get('current_model') or '-'}")
        print(f"  default_model   : {res.get('default_model') or 'neon'}")
        if res.get('default_task_timeout') is not None:
            print(f"  default_task_timeout: {res.get('default_task_timeout')}")
        if res.get('url'):
            print(f"  url             : {res.get('url')}")
        if res.get('conversation_id'):
            print(f"  conversation_id : {res.get('conversation_id')}")
        if res.get('borrow_in_progress'):
            print('  提示：Gemini 窗口正被其他任务借用，请待借用结束后再检查登录态。')
        elif not res.get('iconic') and (
            res.get('modal_blocked') or 'window_modal_or_unloaded' in (res.get('warnings') or ())
        ):
            print('  提示：Gemini 窗口可能被模态对话框阻塞，或输入框尚未加载。请处理弹窗或等待加载完成。')
        elif _dock_window_unavailable(res):
            print('  提示：Gemini 窗口当前处于最小化或加载中，暂未读取登录态，请展开窗口后再检查。')
        if res.get('needs_login'):
            print(f"  login_hint      : {_login_hint(res)}")
    return 0 if res.get('ok', True) else 1


def _dock_diagnosis(res: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif not res.get('ok'):
        print(
            f"Gemini UIA 诊断失败: {res.get('error_message') or res.get('error_code') or 'unknown'}",
            file=sys.stderr,
        )
        return 1
    else:
        print(
            f"alive={res.get('alive', False)} pid={res.get('pid') or '-'} has_doc={res.get('has_doc', False)} "
            f"logged_in={res.get('logged_in', False)} needs_login={res.get('needs_login', False)} "
            f"needs_approval={res.get('needs_approval', False)}"
        )
        if res.get('borrow_in_progress'):
            print(f"  borrow_in_progress: True ({res.get('message') or '窗口正被其他任务借用'})")
        print(f"  window_visible  : {res.get('window_visible', False)}  iconic={res.get('iconic', False)}")
        print(f"  ui_mode         : {res.get('ui_mode') or '-'}  model_label={res.get('model_label') or '-'}")
        if res.get('url'):
            print(f"  url             : {res.get('url')}")
        docs = res.get('doc_candidates') or []
        print(f'  doc_candidates  : {len(docs)}')
        for item in docs:
            if isinstance(item, dict):
                print(
                    f"    - score={item.get('score')} offscreen={item.get('offscreen')} "
                    f"bounds={item.get('has_valid_bounds')} kind={item.get('url_kind') or '-'}"
                )
        landmarks = res.get('landmarks') or {}
        if isinstance(landmarks, dict) and landmarks:
            print('  landmarks:')
            for name, info in landmarks.items():
                if isinstance(info, dict):
                    print(f"    - {name:18s}: found={bool(info.get('found'))} count={info.get('count', 0)}")
        if _dock_window_unavailable(res):
            print('  提示：Gemini 窗口当前处于最小化或加载中，暂未读取文档地标，请展开窗口后再诊断。')
        if res.get('needs_login'):
            print(f"  login_hint      : {_login_hint(res)}")
    return 0 if res.get('ok') else 1


def _dock_smoke(res: dict, as_json: bool) -> int:
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"ok={res.get('ok', False)} alive={res.get('alive', False)} pid={res.get('pid') or '-'} "
            f"logged_in={res.get('logged_in', False)} has_doc={res.get('has_doc', False)} "
            f"borrow_in_progress={res.get('borrow_in_progress', False)} elapsed_ms={res.get('elapsed_ms', 0)}"
        )
        print(
            f"  bus_worker_alive: {res.get('bus_worker_alive', False)}  "
            f"ui_mode={res.get('ui_mode') or '-'}  current_model={res.get('current_model') or '-'}"
        )
        checks = res.get('checks') or {}
        if isinstance(checks, dict):
            for name, item in checks.items():
                if not isinstance(item, dict):
                    continue
                if item.get('skipped'):
                    status = f"SKIP ({item.get('reason') or 'skipped'})"
                elif item.get('ok'):
                    status = 'OK'
                else:
                    status = f"FAIL ({item.get('error_code') or 'failed'})"
                print(f'  check[{name:15s}]: {status}')
        for warning in res.get('warnings') or []:
            print(f'  ! {warning}')
        if not res.get('ok') and (res.get('error_message') or res.get('error_code')):
            print(
                f"Gemini Dock 冒烟检查失败: {res.get('error_message') or res.get('error_code')}",
                file=sys.stderr,
            )
    return 0 if res.get('ok') else 1


def _dock_cancel(svc, args, as_json: bool) -> int:
    task_id = args.task_id.strip()
    if not task_id:
        active = svc.db.list_active_dock_tasks(include_unconfirmed_cancelled=True)
        ids = [row['task_id'] for row in active]
        message = ('请指定任务 ID，执行 gemini-bus.cmd dock cancel <task_id>。' if ids
                   else '当前没有活动的 Dock 任务。')
        if as_json:
            res = {'ok': not ids, 'cancelled': False, 'active_task_ids': ids,
                   'status': 'task_id_required' if ids else 'idle'}
            if ids:
                res.update(error_code='task_id_required', error_message=message)
            else:
                res['message'] = message
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            for row in active:
                print(f"  {row['task_id']}  {row['status']}  {row['cwd']}")
            print(message)
        return int(bool(ids))
    res = svc.cancel_task(task_id)
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"cancelled={res.get('cancelled')} status={res.get('status')} task_id={res.get('task_id') or '-'}")
        if res.get('error_message'):
            print(res['error_message'], file=sys.stderr)
    return 0 if res.get('ok') else 1


def _run_dock_action(svc, args, action: str, as_json: bool) -> int:
    if action == 'status':
        return _dock_status(svc.dock_info(), as_json)
    if action == 'diagnose-uia':
        return _dock_diagnosis(svc.diagnose_uia(), as_json)
    if action == 'smoke':
        return _dock_smoke(svc.smoke_check(test_cloak=bool(getattr(args, 'test_cloak', False))), as_json)
    if action in ('run', 'followup', 'task-status'):
        host_commands = not (getattr(args, 'no_host_commands', False) is True)
        request_id = str(getattr(args, 'request_id', '') or '')
        include_reply = getattr(args, 'include_reply', False) is True
        omit_reply = getattr(args, 'omit_reply', False) is True
        if action in ('run', 'followup') and getattr(args, 'detach', False) is True:
            res = _dock_detach_run(svc, args, action)
        elif action == 'run':
            res = svc.run_task(
                args.prompt,
                cwd=args.cwd,
                session_id=getattr(args, 'session_id', ''),
                new_chat=getattr(args, 'new_chat', False) is True,
                timeout=getattr(args, 'timeout', None),
                model=getattr(args, 'model', ''),
                host_commands=host_commands,
                request_id=request_id,
            )
        elif action == 'task-status':
            res = svc.get_task_status(args.task_id)
        else:
            res = svc.followup(
                args.session_id,
                args.prompt,
                timeout=getattr(args, 'timeout', None),
                model=getattr(args, 'model', ''),
                host_commands=host_commands,
                request_id=request_id,
            )
        compact = (action == 'task-status' and not include_reply) or (action in ('run', 'followup') and omit_reply)
        out_res = _compact_dock_status(res) if compact else res
        return _print_dock_task_result(out_res, as_json)

    if action == 'sessions':
        res = svc.list_sessions(limit=getattr(args, 'limit', 20), cwd=getattr(args, 'cwd', ''))
        if as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"dock_sessions={res['count']}")
            for s in res['sessions']:
                print(
                    f"  {s['session_id']}  turns={s['turns']}  model={s.get('model') or 'neon'}  "
                    f"conv={s['conversation_id'] or '-'}  cwd={s['cwd'] or '-'}  {s['title']}"
                )
        return 0

    if action == 'cancel':
        return _dock_cancel(svc, args, as_json)
    if action == 'wait':
        return _dock_wait(svc, args, as_json)
    print(f'未知 dock 子命令: {action}', file=sys.stderr)
    return 1


def _is_dock_task_terminal(res: dict) -> bool:
    if not res.get('found'):
        return True
    status = str(res.get('status') or '')
    if status not in DOCK_TERMINAL_STATUSES:
        return False
    return status != 'cancelled' or bool(res.get('stop_confirmed'))


def _dock_snapshot_final(res: dict) -> bool:
    if not _is_dock_task_terminal(res):
        return False
    status = res.get('status')
    if status in ('needs_approval', 'timed_out') or (
        status == 'failed' and (res.get('ambiguous') or res.get('error_code') == 'missing_done_marker')
    ):
        return False
    if status == 'interrupted':
        return bool(res.get('stop_confirmed')) and res.get('error_code') not in ('owner_exited', 'stale_lease_expired')
    return True


def _compact_dock_status(res: dict) -> dict:
    out = dict(res)
    if 'reply_text' in out:
        reply_text = str(out.pop('reply_text') or '')
        out['reply_omitted'] = True
        out['reply_chars'] = len(reply_text)
    return out


def _dock_wait(svc, args, as_json: bool) -> int:
    raw_ids = [str(tid or '').strip() for tid in (getattr(args, 'task_ids', None) or ())]
    if not raw_ids or any(not tid for tid in raw_ids):
        return _emit_dock_error(as_json, 'invalid_task_id', 'Dock 参数无效', '请提供至少一个非空的 task_id。')
    task_ids = list(dict.fromkeys(raw_ids))
    wait_any = bool(getattr(args, 'any', False))
    timeout = float(getattr(args, 'timeout', 900.0))
    interval = float(getattr(args, 'interval', 5.0))
    start = time.monotonic()
    deadline = start + timeout
    snapshots: dict[str, dict] = {}
    timed_out = False
    while True:
        ready_ids: list[str] = []
        pending_ids: list[str] = []
        for tid in task_ids:
            if tid in snapshots and _dock_snapshot_final(snapshots[tid]):
                ready_ids.append(tid)
                continue
            status = svc.get_task_status(tid)
            snapshots[tid] = status
            if _is_dock_task_terminal(status):
                ready_ids.append(tid)
            else:
                pending_ids.append(tid)
        if (wait_any and ready_ids) or not pending_ids:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        time.sleep(min(interval, remaining))

    tasks = [_compact_dock_status(snapshots[tid]) for tid in task_ids]
    checked = [snapshots[tid] for tid in (ready_ids if wait_any else task_ids)]
    ok = (not timed_out) and bool(checked) and all(bool(item.get('ok')) for item in checked)
    payload = {
        'ok': ok,
        'mode': 'any' if wait_any else 'all',
        'timed_out': timed_out,
        'elapsed_seconds': round(time.monotonic() - start, 2),
        'completed_count': sum(1 for t in tasks if t.get('status') == 'completed'),
        'terminal_count': len(ready_ids),
        'ready_task_ids': ready_ids,
        'pending_task_ids': pending_ids,
        'tasks': tasks,
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"dock_wait ok={ok} mode={payload['mode']} timed_out={timed_out} "
            f"ready={len(ready_ids)}/{len(task_ids)} elapsed={payload['elapsed_seconds']}s"
        )
        for item in tasks:
            print(
                f"  {item.get('task_id') or '-'}  status={item.get('status') or 'not_found'}  "
                f"ok={bool(item.get('ok'))}  reply_chars={item.get('reply_chars', 0)}  "
                f"result={item.get('result_path') or '-'}"
            )
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog='gemini-bus', description='gemini-subagent-win 零依赖 Windows Gemini 子代理与本机命令总线')
    sub = p.add_subparsers(dest='command', required=True)

    sub.add_parser('worker', help='前台运行后台守护进程（供启动脚本/自启调用）').set_defaults(func=cmd_worker)
    sub.add_parser('start', help='在后台静默启动守护进程').set_defaults(func=cmd_start)

    p_stop = sub.add_parser('stop', help='同步等待并停止后台守护进程')
    p_stop.add_argument('--timeout', type=_positive_finite_float, default=15.0)
    p_stop.set_defaults(func=cmd_stop)

    p_restart = sub.add_parser('restart', help='重启后台守护进程')
    p_restart.add_argument('--timeout', type=_positive_finite_float, default=15.0)
    p_restart.set_defaults(func=cmd_restart)

    p_doc = sub.add_parser('doctor', help='检查后台状态、SQLite、NTFS ACL、隔离区与本机工具链')
    p_doc.add_argument('--json', action='store_true')
    p_doc.add_argument('--strict', action='store_true', help='存在任何告警时返回非零退出码')
    p_doc.add_argument('--read-only', action='store_true', help='只读检查，不初始化状态目录、配置、数据库或通道')
    p_doc.set_defaults(func=cmd_doctor)

    p_st = sub.add_parser('status', help='查看后台与最近任务状态')
    p_st.add_argument('--limit', type=_positive_int, default=10)
    p_st.add_argument('--status', default='')
    p_st.add_argument('--cwd', default='')
    p_st.set_defaults(func=cmd_status)

    p_log = sub.add_parser('logs', help='查看后台日志或指定任务输出')
    p_log.add_argument('task_id', nargs='?', default='')
    p_log.add_argument('--start', type=_non_negative_int, default=0)
    p_log.add_argument('--end', type=_non_negative_int, default=None)
    p_log.add_argument('--search', default='')
    p_log.add_argument('--cursor', default='')
    p_log.add_argument('--json', action='store_true')
    p_log.set_defaults(func=cmd_logs)

    p_can = sub.add_parser('cancel', help='取消排队或运行中的任务')
    p_can.add_argument('task_id', help='要取消的任务 ID')
    p_can.add_argument('--wait', type=_positive_finite_float, default=5.0)
    p_can.set_defaults(func=cmd_cancel)

    p_unl = sub.add_parser('unlock', help='解锁因强杀未确认而被隔离的工作区')
    p_unl.add_argument('dir', nargs='?', default='', help='要解锁的目录路径（留空列出隔离区）')
    p_unl.add_argument('--all', action='store_true', help='解锁全部隔离工作区')
    p_unl.set_defaults(func=cmd_unlock)

    p_ref = sub.add_parser('refresh-env', help='热刷新运行中后台的 Windows 注册表 PATH 与工具链')
    p_ref.add_argument('--wait', type=_positive_finite_float, default=5.0)
    p_ref.set_defaults(func=cmd_refresh_env)

    p_att = sub.add_parser('attach', help='在项目目录初始化 .gemini-bus/ 通道并热加载监听')
    p_att.add_argument('dir', nargs='?', default='', help='目标项目目录路径')
    p_att.add_argument('--from-env', action='store_true', help='从环境变量 GEMINI_BUS_ATTACH_DIR 读取项目目录')
    p_att.set_defaults(func=cmd_attach)

    p_det = sub.add_parser('detach', help='取消监听指定项目的 .gemini-bus/ 通道')
    p_det.add_argument('dir', help='目标项目目录路径')
    p_det.add_argument('--remove-files', action='store_true', help='同时删除项目内的 .gemini-bus/ 目录')
    p_det.set_defaults(func=cmd_detach)

    p_clean = sub.add_parser('clean', help='按保留策略清理过期任务、日志与服务日志')
    p_clean.add_argument('--days', type=_non_negative_int, default=None)
    p_clean.add_argument('--keep', type=_non_negative_int, default=None)
    p_clean.add_argument('--dry-run', action='store_true')
    p_clean.add_argument('--service-logs', action='store_true', help='同时清理/截断 state/worker.log')
    p_clean.add_argument('--service-log-max-bytes', type=_non_negative_int, default=0)
    p_clean.set_defaults(func=cmd_clean)

    p_inst = sub.add_parser('install-startup', help='开启当前用户 Windows 登录静默自启（HKCU Run + pythonw.exe）')
    p_inst.add_argument('--force', action='store_true', help='忽略安装目录 ACL 过宽检查并强制安装登录自启')
    p_inst.set_defaults(func=cmd_install_startup)
    sub.add_parser('uninstall-startup', help='关闭当前用户 Windows 登录自启并清理旧版启动脚本').set_defaults(func=cmd_uninstall_startup)

    p_mcp = sub.add_parser('mcp', help='运行标准 MCP stdio JSON-RPC 2.0 服务（Gemini Dock 子代理）')
    p_mcp.set_defaults(func=cmd_mcp)

    p_setup = sub.add_parser('setup-agent', help='一键写入客户端 MCP 配置并分发 SKILL.md（含防递归目录保护）')
    p_setup.add_argument('--client', choices=['antigravity', 'claude', 'cursor'], default='antigravity', help='目标客户端预设（默认 antigravity）')
    p_setup.add_argument('--mcp-config', default='', help='自定义客户端 MCP 配置文件路径（覆盖预设）')
    p_setup.add_argument('--skill-dir', default='', help='自定义客户端 skill 目录路径（覆盖预设）')
    p_setup.add_argument('--skip-mcp', action='store_true', help='跳过写入 MCP 配置')
    p_setup.add_argument('--skip-skill', action='store_true', help='跳过分发 SKILL.md')
    p_setup.add_argument('--dry-run', action='store_true', help='仅预览计划变更，不写入磁盘')
    p_setup.add_argument('--json', action='store_true')
    p_setup.set_defaults(func=cmd_setup_agent)

    p_dock = sub.add_parser('dock', help='在 Gemini Desktop 主实例中使用 Task Mode')
    dock_sub = p_dock.add_subparsers(dest='dock_action', required=True)

    p_dstat = dock_sub.add_parser('status', help='查看 Gemini Desktop 实例、登录状态与活动任务')
    p_dstat.add_argument('--json', action='store_true')
    p_dstat.set_defaults(func=cmd_dock)

    p_ddiag = dock_sub.add_parser('diagnose-uia', help='只读诊断 Gemini Desktop UIA 地标结构（不修改界面，不输出正文内容）')
    p_ddiag.add_argument('--json', action='store_true')
    p_ddiag.set_defaults(func=cmd_dock)

    p_dsmoke = dock_sub.add_parser('smoke', help='非破坏性真机冒烟体检（不新建/切换/发送对话，不改动草稿）')
    p_dsmoke.add_argument('--test-cloak', action='store_true', help='额外执行一次无损隐身借用/恢复往返检查')
    p_dsmoke.add_argument('--json', action='store_true')
    p_dsmoke.set_defaults(func=cmd_dock)

    p_drun = dock_sub.add_parser('run', allow_abbrev=False, help='在指定项目中提交 Task Mode 任务')
    p_drun.add_argument('prompt', nargs='?', default=None, help='要发送给 Gemini 的任务或问题')
    p_drun.add_argument('--prompt-file', default=None, help='UTF-8 提示词文件路径，- 表示从标准输入读取')
    p_drun.add_argument('--cwd', required=True, help='本机项目目录的绝对路径')
    p_drun.add_argument('--session-id', default='', help='继续指定 session_id 对话')
    p_drun.add_argument('--new-chat', action='store_true', help='强制新开独立对话')
    p_drun.add_argument('--timeout', type=_positive_finite_float, default=None, help='等待回复超时秒数')
    p_drun.add_argument('--model', choices=['neon', 'carbon', 'helium', 'auto'], default='', help='Gemini 模型模式（默认 neon）')
    p_drun.add_argument('--no-host-commands', action='store_true', help='只读/禁用 .gemini-bus/in/ 宿主机命令队列')
    p_drun.add_argument('--request-id', default='', help='可选幂等键（1-128 字符）')
    p_drun.add_argument('--detach', action='store_true', help='后台独立子进程提交并监听，约 5 秒快返 task_id（适合无 MCP 场景配合 dock wait）')
    p_drun.add_argument('--omit-reply', action='store_true', help='省略 reply_text 正文，仅输出摘要、字符数与 result_path')
    p_drun.add_argument('--delete-prompt-file', action='store_true', help=argparse.SUPPRESS)
    p_drun.add_argument('--json', action='store_true')
    p_drun.set_defaults(func=cmd_dock)

    p_dfol = dock_sub.add_parser('followup', allow_abbrev=False, help='在已有 session_id 对应的同一对话中继续追问')
    p_dfol.add_argument('session_id', help='已有会话 session_id')
    p_dfol.add_argument('prompt', nargs='?', default=None, help='追问内容')
    p_dfol.add_argument('--prompt-file', default=None, help='UTF-8 提示词文件路径，- 表示从标准输入读取')
    p_dfol.add_argument('--timeout', type=_positive_finite_float, default=None, help='等待回复超时秒数')
    p_dfol.add_argument('--model', choices=['neon', 'carbon', 'helium', 'auto'], default='', help='可选覆盖会话模型模式（默认沿用会话模型，缺省 neon）')
    p_dfol.add_argument('--no-host-commands', action='store_true', help='只读/禁用 .gemini-bus/in/ 宿主机命令队列')
    p_dfol.add_argument('--request-id', default='', help='可选幂等键（1-128 字符）')
    p_dfol.add_argument('--detach', action='store_true', help='后台独立子进程提交并监听，约 5 秒快返 task_id（适合无 MCP 场景配合 dock wait）')
    p_dfol.add_argument('--omit-reply', action='store_true', help='省略 reply_text 正文，仅输出摘要、字符数与 result_path')
    p_dfol.add_argument('--delete-prompt-file', action='store_true', help=argparse.SUPPRESS)
    p_dfol.add_argument('--json', action='store_true')
    p_dfol.set_defaults(func=cmd_dock)

    p_dsess = dock_sub.add_parser('sessions', help='列出已记录的 Gemini Dock 会话')
    p_dsess.add_argument('--limit', type=_positive_int, default=20)
    p_dsess.add_argument('--cwd', default='')
    p_dsess.add_argument('--json', action='store_true')
    p_dsess.set_defaults(func=cmd_dock)

    p_dtask = dock_sub.add_parser('task-status', help='查询指定任务的状态和结果（默认省略 reply_text）')
    p_dtask.add_argument('task_id')
    p_dtask.add_argument('--include-reply', action='store_true', help='输出完整 reply_text 正文')
    p_dtask.add_argument('--json', action='store_true')
    p_dtask.set_defaults(func=cmd_dock)

    p_dwait = dock_sub.add_parser('wait', help='零 LLM 消耗阻塞等待一个或多个异步任务到达终态并自动对账（省略 reply_text）')
    p_dwait.add_argument('task_ids', nargs='+', help='要等待的一个或多个 Dock task_id')
    p_dwait.add_argument('--any', action='store_true', help='任一任务到达终态即返回（适用于流式交接下一阶段）')
    p_dwait.add_argument('--timeout', type=_positive_finite_float, default=900.0, help='最长等待秒数（默认 900）')
    p_dwait.add_argument('--interval', type=_positive_finite_float, default=5.0, help='本地轮询间隔秒数（默认 5）')
    p_dwait.add_argument('--json', action='store_true')
    p_dwait.set_defaults(func=cmd_dock)

    p_dcan = dock_sub.add_parser('cancel', help='取消指定任务，省略 ID 时仅列出活动任务')
    p_dcan.add_argument('task_id', nargs='?', default='')
    p_dcan.add_argument('--json', action='store_true')
    p_dcan.set_defaults(func=cmd_dock)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)
