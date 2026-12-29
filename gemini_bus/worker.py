"""Single-instance, multi-channel Windows background worker for gemini-subagent-win."""
from __future__ import annotations

from contextlib import ExitStack, suppress
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import stat
import threading
import time
import traceback

from . import __version__
from . import config as _config_mod
from .config import (
    CHANNEL_SUBDIR,
    _check_reparse_targets_safe,
    _is_real_dir,
    _strip_extended_prefix,
    all_channels,
    atomic_write_pinned,
    cleanup_pruned_files,
    detect_tools,
    detect_workspace_key,
    ensure_real_dir,
    is_inbound_request_filename,
    is_name_surrogate_reparse,
    is_valid_env_entry,
    is_valid_task_id,
    load_config,
    load_json,
    loads_unique,
    pin_dir_handles,
    read_registry_path,
    read_small_file,
    retry_fs,
    safe_unlink_real_file,
    single_instance_lock,
    utc_now,
    validate_cwd,
    workspaces_conflict,
)
from .db import TERMINAL_STATUSES, BusDB, format_task_result
from .executor import ChannelRemovedError, run_task_process, terminate_tree, validate_cmd_line
from .logs import summarize_log
from .notify import send_completion_notification
from .shims import add_git_exclude, sync_channel

MAX_REQUEST_BYTES = 256 * 1024
MAX_SCRIPT_BYTES = 128 * 1024
MAX_CMD_CHARS = 24 * 1024
_WORKER_LOG_LOCK = threading.Lock()


def log_worker_error(stage: str, exc: BaseException) -> None:
    try:
        with _WORKER_LOG_LOCK:
            log_path = Path(_config_mod.WORKER_LOG)
            parent = ensure_real_dir(log_path.parent)
            log_path = parent / log_path.name
            with ExitStack() as pins:
                if not pin_dir_handles((parent,), pins):
                    return
                if os.path.lexists(log_path):
                    st = log_path.lstat()
                    if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
                        return
                    if st.st_size >= 1024 * 1024:
                        rotated = log_path.with_name(log_path.name + '.1')
                        if os.path.lexists(rotated):
                            rst = rotated.lstat()
                            if is_name_surrogate_reparse(rst) or not stat.S_ISREG(rst.st_mode):
                                return
                        retry_fs(log_path.replace, rotated)
                with log_path.open('a', encoding='utf-8', newline='\n') as f:
                    f.write(f'[{utc_now()}] {stage}: {type(exc).__name__}: {exc}\n')
                    if exc.__traceback__ is not None:
                        tb = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
                    else:
                        tb = traceback.format_exc().rstrip()
                        if tb == 'NoneType: None':
                            tb = ''
                    f.write((tb + '\n\n') if tb else '\n')
    except Exception:
        pass


def _config_signature() -> tuple[int, int, int, int] | None:
    try:
        st = _config_mod.CONFIG_FILE.lstat()
    except OSError:
        return None
    if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
        return None
    return st.st_mtime_ns, st.st_size, st.st_ino, st.st_dev


class BusWorker:
    """Watches all channels with adaptive 50ms polling, hot config/env reload, and quarantine."""

    def __init__(self, stop_fn=None):
        self.external_stop = stop_fn or (lambda: False)
        self._cfg: dict | None = None
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._state_publish_lock = threading.Lock()
        self._stopped_published = False
        self._active: dict[str, dict] = {}
        self._orphan_running_ids: set[str] = set()
        self._mem_quarantined: dict[str, dict] = {}
        self._extra_channels: dict[str, set[Path]] = {}
        self._pending_publish: dict[str, tuple[set[Path], int, float]] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._main_thread: threading.Thread | None = None
        self._registry_path: list[str] = []
        self._env_refreshed_at = ''
        self._tools: dict = {}
        self._channels: list[Path] = []
        self._synced_channels: set[str] = set()
        self._pending_bad: dict[str, tuple[int, int, float]] = {}
        # Path key -> (mtime_ns, retry_at, attempts, rejection emitted or cancel handled).
        self._unconsumable: dict[str, tuple[int, float, int, bool]] = {}
        self._pending_bad_grace: float = 1.2
        self._cfg_signature: tuple[int, int, int, int] | None = None
        self._last_scan_signature: tuple[int, int, int, int] | None = None
        self._refresh_retry_at = 0.0
        self._last_scan = 0.0
        self._has_pending_hint = True
        self._last_pending_check = 0.0
        self._last_heartbeat = 0.0
        self._last_prune = time.monotonic()
        self._recent_errors: list[dict] = []
        self._instance_token = secrets.token_hex(8)
        self._started_at_utc = ''
        self._holding_worker_lock = False
        self.db = BusDB(_config_mod.DB_FILE, defer_open=True)

    @property
    def cfg(self) -> dict:
        with self._lock:
            if self._cfg is None:
                self._cfg = load_config()
            return self._cfg

    @cfg.setter
    def cfg(self, value: dict) -> None:
        with self._lock:
            self._cfg = value

    @staticmethod
    def _norm_path_key(p: Path) -> str:
        return _strip_extended_prefix(p.resolve(strict=False)).casefold()

    def _is_central_channel(self, ch: Path) -> bool:
        return self._norm_path_key(ch) == self._norm_path_key(_config_mod.CENTRAL_BUS_DIR)

    def _is_project_channel(self, ch: Path) -> bool:
        return ch.name.casefold() == CHANNEL_SUBDIR.casefold() and not self._is_central_channel(ch)

    def _ensure_private_dirs_acl(self) -> None:
        for directory in (_config_mod.STATE_DIR, _config_mod.CENTRAL_BUS_DIR):
            res = _config_mod.ensure_private_dir_acl(directory)
            if not res.get('ok'):
                details = '；'.join(res.get('warnings') or [])
                raise PermissionError(f'目录权限检查失败，拒绝启动后台: {directory} {details}')

    def _stop_file_targets_me(self) -> bool:
        try:
            data = retry_fs(load_json, _config_mod.STOP_FILE, 16384)
        except FileNotFoundError:
            return False
        except PermissionError:
            return False
        except OSError as exc:
            if getattr(exc, 'winerror', None) in (5, 32, 33):
                return False
            return True
        except (ValueError, UnicodeDecodeError, RecursionError):
            return True
        if not isinstance(data, dict):
            return True
        target = data.get('target_token')
        return not target or target == self._instance_token

    def is_stopping(self) -> bool:
        return self._stop_event.is_set() or bool(self.external_stop()) or self._stop_file_targets_me()

    def refresh_environment(self) -> None:
        """Hot-refresh PATH from Windows Registry and re-probe installed tools."""
        registry_path = read_registry_path()
        tools = detect_tools(registry_path=registry_path)
        with self._lock:
            self._registry_path = registry_path
            self._tools = tools
            self._env_refreshed_at = utc_now()

    def _check_refresh_request(self) -> bool:
        if time.monotonic() < self._refresh_retry_at:
            return False
        try:
            try:
                st = _config_mod.REFRESH_ENV_FILE.lstat()
            except FileNotFoundError:
                return False
            if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
                raise ValueError('刷新请求必须是普通文件')
            # Deleting the request acknowledges that the refreshed state is visible.
            self.refresh_environment()
            self._publish_state(alive=True)
            if not safe_unlink_real_file(_config_mod.REFRESH_ENV_FILE, expected_dir=_config_mod.STATE_DIR):
                raise OSError('无法安全移除刷新请求')
        except (OSError, ValueError) as exc:
            self._refresh_retry_at = time.monotonic() + 5.0
            log_worker_error('refresh_env', exc)
            return False
        return True

    @property
    def _cfg_mtime_ns(self) -> int:
        """Timestamp of the last successfully loaded configuration."""
        return self._cfg_signature[0] if self._cfg_signature else 0

    def _reload_channels(self, force: bool = False) -> bool:
        signature = _config_signature()
        now = time.monotonic()
        with self._lock:
            cfg = self._cfg
            force = force or cfg is None
            if not force and signature == self._last_scan_signature and now - self._last_scan < 1.5:
                return False
            self._last_scan_signature = signature
            self._last_scan = now
            previous_error = cfg.get('_config_error') if cfg else None
            cfg_changed = force or signature != self._cfg_signature or not self._channels
        if cfg_changed or previous_error:
            cfg = load_config()
            # First use can create config.json. Bind the read to a pre-read signature
            # so a replacement during load will still trigger the next scan.
            if signature is None and not cfg.get('_config_error'):
                signature = _config_signature()
                if signature is not None:
                    cfg = load_config()
            error = cfg.get('_config_error')
            if error or previous_error:
                cfg_changed = force or error != previous_error
            if cfg_changed:
                self.refresh_environment()
        valid_channels = self._sync_channels(cfg, cfg_changed)
        current_keys = {str(c).casefold() for c in valid_channels}
        self._synced_channels.intersection_update(current_keys)
        with self._lock:
            changed = cfg_changed or current_keys != {str(c).casefold() for c in self._channels}
            self._channels = valid_channels
            if changed:
                self._has_pending_hint = True
            if cfg_changed:
                self.cfg = cfg
                if not cfg.get('_config_error'):
                    self._cfg_signature = signature
                    self._last_scan_signature = signature
        return changed

    def _sync_channels(self, cfg: dict, cfg_changed: bool) -> list[Path]:
        fresh = all_channels(cfg)
        valid_channels: list[Path] = []
        for ch in fresh:
            key = str(ch).casefold()
            is_new = key not in self._synced_channels
            if cfg_changed or is_new or not (ch / 'INSTRUCTIONS.md').is_file():
                try:
                    sync_channel(ch, quarantine_preexisting=is_new)
                except (ValueError, OSError):
                    self._synced_channels.discard(key)
                    continue
                if self._is_project_channel(ch):
                    with suppress(OSError, ValueError):
                        add_git_exclude(ch.parent)
                self._synced_channels.add(key)
            elif not (_is_real_dir(ch) and _is_real_dir(ch / 'in')):
                self._synced_channels.discard(key)
                continue
            valid_channels.append(ch)
        return valid_channels

    def _write_pid_file(self) -> None:
        if not self._started_at_utc:
            self._started_at_utc = utc_now()
        atomic_write_pinned(
            _config_mod.PID_FILE,
            {'pid': os.getpid(), 'token': self._instance_token, 'started_at': self._started_at_utc},
            pin_dirs=(_config_mod.STATE_DIR,),
        )

    def _ensure_pid_file(self) -> None:
        if not self._holding_worker_lock or self.is_stopping():
            return
        with suppress(OSError, ValueError):
            if not os.path.lexists(_config_mod.PID_FILE):
                self._write_pid_file()

    def _write_channel_out(self, dest: Path, filename: str, payload: dict) -> bool:
        project = self._is_project_channel(dest)
        try:
            if project and not _is_real_dir(dest):
                return True
            out_dir = dest / 'out'
            with ExitStack() as pins:
                if project and not pin_dir_handles((dest,), pins):
                    if not _is_real_dir(dest):
                        return True
                    raise ValueError(f'无法钉住项目通道目录: {dest}')
                atomic_write_pinned(out_dir / filename, payload, pin_dirs=(dest, out_dir))
            return True
        except (OSError, ValueError) as exc:
            log_worker_error(f'write_out:{filename}', exc)
            self._record_error(filename, type(exc).__name__, str(exc)[:300], channel=dest)
            return False

    def _publish_task(
        self,
        task_id: str,
        extra_channel: Path | None = None,
        *,
        _retry_channels: set[Path] | None = None,
    ) -> bool:
        row = self.db.get(task_id)
        if row is None:
            with self._lock:
                self._extra_channels.pop(task_id, None)
                self._pending_publish.pop(task_id, None)
            return True
        task_id = row['id']
        is_terminal = row['status'] in TERMINAL_STATUSES
        with self._lock:
            extras = set(self._extra_channels.get(task_id, ()))
        payload = format_task_result(row)
        owner = Path(row['channel_dir'])
        owner_key = self._norm_path_key(owner)
        real_log_path = row.get('log_path') or ''
        if _retry_channels is not None:
            channels = list(_retry_channels)
        else:
            channels = [owner, *extras]
            if extra_channel is not None:
                channels.append(extra_channel)
        seen: set[str] = set()
        succeeded_keys: set[str] = set()
        failed_dests: list[Path] = []
        for dest in channels:
            key = self._norm_path_key(dest)
            if key in seen:
                continue
            seen.add(key)
            out_payload = payload
            if key != owner_key and real_log_path:
                out_payload = payload.copy()
                out_payload['log_file'] = real_log_path
                nr = payload.get('next_read')
                if isinstance(nr, dict):
                    nr_copy = nr.copy()
                    nr_copy['file'] = real_log_path
                    out_payload['next_read'] = nr_copy
                    if 'hint' in out_payload and 'start_line' in nr_copy and 'end_line' in nr_copy:
                        out_payload['hint'] = (
                            f"可查看 {real_log_path} 第 {nr_copy['start_line']} 至 {nr_copy['end_line']} 行，"
                            f"或运行 gemini-bus.cmd logs {task_id} --start {nr_copy['start_line']} --end {nr_copy['end_line']}。"
                        )
            if self._write_channel_out(dest, f'{task_id}.json', out_payload):
                succeeded_keys.add(key)
            else:
                failed_dests.append(dest)
        with self._lock:
            if is_terminal and task_id in self._extra_channels:
                remaining_extras = {
                    p for p in self._extra_channels[task_id]
                    if self._norm_path_key(p) not in succeeded_keys
                }
                if remaining_extras:
                    self._extra_channels[task_id] = remaining_extras
                else:
                    self._extra_channels.pop(task_id, None)
            if is_terminal:
                prev = self._pending_publish.get(task_id)
                untouched_prev = (
                    {p for p in prev[0] if self._norm_path_key(p) not in succeeded_keys}
                    if prev is not None else set()
                )
                if failed_dests:
                    failed_keys = {self._norm_path_key(p) for p in failed_dests}
                    attempts = (prev[1] + 1) if prev is not None and _retry_channels is not None else 1
                    if attempts <= 5:
                        merged = set(failed_dests) | untouched_prev
                        delay = min(2.0 * (2 ** (attempts - 1)), 30.0)
                        self._pending_publish[task_id] = (merged, attempts, time.monotonic() + delay)
                        if len(self._pending_publish) > 200:
                            oldest = next(iter(self._pending_publish))
                            if oldest != task_id:
                                self._pending_publish.pop(oldest, None)
                    else:
                        remaining_other = {
                            p for p in untouched_prev
                            if self._norm_path_key(p) not in failed_keys
                        }
                        if remaining_other and prev is not None:
                            self._pending_publish[task_id] = (remaining_other, 1, prev[2])
                        else:
                            self._pending_publish.pop(task_id, None)
                        if task_id in self._extra_channels:
                            kept = {
                                p for p in self._extra_channels[task_id]
                                if self._norm_path_key(p) not in failed_keys
                            }
                            if kept:
                                self._extra_channels[task_id] = kept
                            else:
                                self._extra_channels.pop(task_id, None)
                elif prev is not None:
                    if untouched_prev:
                        self._pending_publish[task_id] = (untouched_prev, prev[1], prev[2])
                    else:
                        self._pending_publish.pop(task_id, None)
        return not failed_dests

    def _retry_pending_publishes(self) -> bool:
        now = time.monotonic()
        with self._lock:
            due = [
                (tid, set(dests))
                for tid, (dests, _attempts, next_at) in list(self._pending_publish.items())
                if now >= next_at
            ]
        did_work = False
        for tid, dests in due:
            if self.is_stopping():
                break
            try:
                if self._publish_task(tid, _retry_channels=dests):
                    did_work = True
            except Exception as exc:
                log_worker_error(f'retry_publish:{tid}', exc)
        return did_work

    def _merge_quarantines(self, quarantined: list[dict], mem_q: list[dict]) -> None:
        if mem_q:
            known_q = {
                self._norm_path_key(Path(_strip_extended_prefix(q['workspace_key'])))
                for q in quarantined if q.get('workspace_key')
            }
            for q in mem_q:
                qk = self._norm_path_key(Path(_strip_extended_prefix(q['workspace_key'])))
                if qk not in known_q:
                    quarantined.append(dict(q))
                    known_q.add(qk)

    def _current_channel_keys(self, cfg_signature: tuple[int, int, int, int] | None) -> set[str] | None:
        if _config_signature() != cfg_signature:
            with suppress(OSError):
                fresh_cfg = load_config(read_only=True)
                if not fresh_cfg.get('_config_error'):
                    return {self._norm_path_key(c) for c in all_channels(fresh_cfg)}
        return None

    @staticmethod
    def _project_allowed_roots(cfg: dict, proj_root: Path) -> list[str]:
        allowed_for_proj: list[str] = []
        for root in cfg['allowed_roots']:
            with suppress(OSError, RuntimeError, ValueError):
                root_path = Path(_strip_extended_prefix(root))
                if _check_reparse_targets_safe(root_path)[0] and proj_root.is_relative_to(
                    Path(_strip_extended_prefix(root_path.resolve(strict=False)))
                ):
                    allowed_for_proj.append(root)
        return allowed_for_proj

    @staticmethod
    def _project_quarantines(proj_root: Path, quarantined: list[dict]) -> list[dict]:
        proj_ws_key = detect_workspace_key(proj_root)
        return [
            q for q in quarantined
            if workspaces_conflict(proj_ws_key, q['workspace_key'])
            or Path(_strip_extended_prefix(Path(q['cwd']).resolve(strict=False))).is_relative_to(proj_root)
        ]

    @staticmethod
    def _task_summary(r: dict, target_channel_key: str, owner_keys: dict[str, str]) -> dict:
        item = {
            'id': r['id'],
            'status': r['status'],
            'cwd': r['cwd'],
            'exit_code': r['exit_code'],
            'elapsed_seconds': round(float(r['elapsed_seconds'] or 0.0), 3),
            'created_at': r['created_at'],
            'updated_at': r['updated_at'],
        }
        if r['log_path']:
            if owner_keys.get(r['channel_dir']) == target_channel_key:
                item['log_file'] = f"logs/{r['id']}.log"
            else:
                item['log_file'] = r['log_path']
        if r['error_code']:
            item['error'] = r['error_code']
        return item

    @staticmethod
    def _add_state_details(state: dict, workspaces: list[dict], visible_errors: list[dict]) -> None:
        if workspaces:
            state['quarantined_workspaces'] = workspaces
        if visible_errors:
            state['recent_errors'] = [
                {k: v for k, v in e.items() if k != 'channel_key'} for e in visible_errors[-5:]
            ]

    def _state_owner_keys(self, all_recent_rows: list[dict], active: dict) -> dict[str, str]:
        owners = {r['channel_dir'] for r in all_recent_rows} | set(active.values())
        return {owner: self._norm_path_key(Path(owner)) for owner in owners if owner}

    def _publish_state(self, alive: bool = True) -> None:
        if alive:
            self._ensure_pid_file()
        with self._state_publish_lock:
            if alive and self._stopped_published:
                return
            if not alive and self._stop_event.is_set():
                self._stopped_published = True

            all_recent_rows = self.db.recent(200)
            quarantined = self.db.list_quarantined()
            with self._lock:
                active = {tid: info.get('channel_dir') for tid, info in self._active.items()}
                errors = list(self._recent_errors)
                cfg = self.cfg.copy()
                cfg_signature = self._cfg_signature
                channels = list(self._channels)
                tools = self._tools.copy()
                env_refreshed_at = self._env_refreshed_at
                mem_q = list(self._mem_quarantined.values())
            self._merge_quarantines(quarantined, mem_q)
            attached_channel_keys = self._current_channel_keys(cfg_signature)
            owner_keys = self._state_owner_keys(all_recent_rows, active)
            metadata = {
                'version': __version__,
                'worker_alive': alive,
                'worker_pid': os.getpid() if alive else None,
                'heartbeat_at': utc_now(),
                'env_refreshed_at': env_refreshed_at,
                'enabled': cfg['enabled'] and not cfg.get('_config_error'),
                'max_workers': cfg['max_workers'],
                'default_timeout': cfg['default_timeout'],
                'notify': cfg['notify'],
                'notify_min_seconds': cfg['notify_min_seconds'],
                'tools': tools,
            }
            if cfg.get('_config_error'):
                metadata['config_error'] = str(cfg['_config_error'])
            for ch in channels:
                with suppress(OSError, ValueError):
                    project = self._is_project_channel(ch)
                    if project:
                        if attached_channel_keys is not None and self._norm_path_key(ch) not in attached_channel_keys:
                            continue
                        if not _is_real_dir(ch):
                            continue
                        real_ch = ch
                    else:
                        real_ch = ensure_real_dir(ch)
                    state = metadata.copy()
                    ch_key = self._norm_path_key(ch)
                    if self._is_central_channel(ch):
                        rows = all_recent_rows
                        active_ids = sorted(active)
                        visible_errors = errors
                        workspaces = quarantined
                        state['allowed_roots'] = cfg['allowed_roots']
                        state['attached_projects'] = cfg['attached_projects']
                    else:
                        proj_root = Path(_strip_extended_prefix(ch.parent.resolve(strict=True)))
                        rows = [r for r in all_recent_rows if owner_keys.get(r['channel_dir']) == ch_key]
                        active_ids = sorted(tid for tid, owner in active.items() if owner_keys.get(owner) == ch_key)
                        visible_errors = [e for e in errors if e.get('channel_key') == ch_key]
                        state['allowed_roots'] = self._project_allowed_roots(cfg, proj_root)
                        workspaces = self._project_quarantines(proj_root, quarantined)
                    state['recent_tasks'] = [self._task_summary(r, ch_key, owner_keys) for r in rows[:25]]
                    state['active_tasks'] = active_ids
                    self._add_state_details(state, workspaces, visible_errors)
                    with ExitStack() as pins:
                        # Pin existing project channels before the writer can create a missing parent.
                        if project and not pin_dir_handles((real_ch,), pins):
                            continue
                        atomic_write_pinned(real_ch / 'state.json', state, pin_dirs=(real_ch,))
            with self._lock:
                self._last_heartbeat = time.monotonic()

    def _summarize_existing_log(
        self, row: dict, exit_code: int, status: str
    ) -> tuple[int, str, dict | None, bool, int]:
        tid = row['id']
        log_path = Path(row['log_path']) if row['log_path'] else (Path(row['channel_dir']) / 'logs' / f'{tid}.log')
        actual_log_bytes = int(row['log_bytes'] or 0)
        summary, next_read, truncated, readable = '', None, False, 0
        with suppress(OSError, ValueError):
            st = log_path.lstat()
            if not is_name_surrogate_reparse(st) and stat.S_ISREG(st.st_mode):
                actual_log_bytes = max(actual_log_bytes, int(st.st_size))
                summary, next_read, truncated, readable = summarize_log(
                    log_path, exit_code, status, actual_log_bytes, bool(row['log_capped'])
                )
        return actual_log_bytes, summary, next_read, truncated, readable

    def recover_on_start(self) -> int:
        with self._lock:
            self._has_pending_hint = True
        recovered = len(self.db.reap_stale_dock_tasks())
        tmp_dir = _config_mod.STATE_DIR / 'tmp'
        if _is_real_dir(tmp_dir):
            with suppress(OSError):
                for path in tmp_dir.glob('gemini-bus-*'):
                    if path.suffix.casefold() in ('.py', '.cjs', '.ps1'):
                        safe_unlink_real_file(path, expected_dir=tmp_dir)
        for row in self.db.by_status('running'):
            tid = row['id']
            actual_log_bytes, summary, next_read, truncated, readable = self._summarize_existing_log(
                row, -15, 'interrupted'
            )
            msg = '命令执行期间后台已退出或重启。请检查执行结果，再决定是否重新提交。'
            full_summary = f'{msg}\n{summary}'.strip() if summary else msg
            self.db.update(
                tid,
                status='interrupted',
                finished_at=utc_now(),
                exit_code=-15,
                log_bytes=actual_log_bytes,
                output_lines=max(int(row['output_lines'] or 0), int(readable or 0)),
                readable_lines=readable,
                truncated=int(truncated),
                summary=full_summary,
                next_read_json=json.dumps(next_read, ensure_ascii=False) if next_read else '',
                error_code='interrupted',
                error_message=msg,
            )
            self._publish_task(tid)
            recovered += 1
        return recovered

    def start_background(self) -> None:
        try:
            self._ensure_private_dirs_acl()
            self._reload_channels(force=True)
            self.recover_on_start()
            self._publish_state(alive=True)
            self._main_thread = threading.Thread(target=self._loop, name='gemini-bus-worker', daemon=True)
            self._main_thread.start()
        except BaseException:
            if not self._has_live_threads():
                self.db.close()
            raise

    def _discard_stale_stop(self, start_wall_ns: int) -> None:
        with suppress(OSError):
            stop_file = _config_mod.STOP_FILE
            st = stop_file.lstat()
            if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
                return
            # A fresh untargeted request can predate startup by one coarse NTFS tick.
            stale = st.st_mtime_ns < start_wall_ns - 50_000_000
            with suppress(ValueError, RecursionError):
                data = load_json(stop_file, 16384)
                token = data.get('target_token') if isinstance(data, dict) else None
                if isinstance(token, str) and token:
                    stale = token != self._instance_token
            if stale and os.path.samestat(st, stop_file.lstat()):
                safe_unlink_real_file(stop_file, expected_dir=_config_mod.STATE_DIR)

    def run_forever(self) -> None:
        """Run as the single-instance foreground daemon (holds worker.lock)."""
        def request_stop(signum, frame):
            self._stop_event.set()

        start_wall_ns = time.time_ns()
        previous_handlers = {}
        try:
            if threading.current_thread() is threading.main_thread():
                for sig in (signal.SIGTERM, getattr(signal, 'SIGBREAK', None)):
                    if sig is not None:
                        previous_handlers[sig] = signal.signal(sig, request_stop)
            with single_instance_lock(retry_timeout=0.5):
                self._ensure_private_dirs_acl()
                self._discard_stale_stop(start_wall_ns)
                self._started_at_utc = utc_now()
                self._write_pid_file()
                self._holding_worker_lock = True
                try:
                    self._reload_channels(force=True)
                    self.recover_on_start()
                    self._publish_state(alive=True)
                    self._loop()
                finally:
                    self._holding_worker_lock = False
                    try:
                        self.stop(timeout=15.0)
                    finally:
                        if self._stop_file_targets_me():
                            safe_unlink_real_file(_config_mod.STOP_FILE, expected_dir=_config_mod.STATE_DIR)
                        safe_unlink_real_file(_config_mod.PID_FILE, expected_dir=_config_mod.STATE_DIR)
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
            if not self._has_live_threads():
                self.db.close()

    def _has_live_threads(self) -> bool:
        with self._lock:
            return any(t.is_alive() for t in self._threads.values()) or (
                self._main_thread is not None and self._main_thread.is_alive()
            )

    def stop(self, timeout: float = 15.0) -> None:
        try:
            self._stop_event.set()
            deadline = time.monotonic() + timeout
            with self._lock:
                for tid in list(self._active.keys()):
                    self._cancel_active_locked(tid, reason='后台停止，命令已终止')
                threads = list(self._threads.values())
            for t in threads:
                t.join(timeout=max(0.0, deadline - time.monotonic()))
            if self._main_thread is not None and self._main_thread.is_alive():
                self._main_thread.join(timeout=max(0.0, deadline - time.monotonic()))
            with self._lock:
                remaining = [
                    (tid, info['workspace_key'], info['cwd']) for tid, info in self._active.items()
                ] if any(t.is_alive() for t in threads) else []
            for tid, workspace_key, cwd in remaining:
                self._quarantine_workspace(
                    workspace_key, cwd, tid, f'后台停止超时，任务 {tid} 未能确认退出，已隔离该工作区。',
                )
            self._publish_state(alive=False)
        finally:
            if not self._has_live_threads():
                self.db.close()

    def _record_error(self, file_name: str, code: str, message: str, *, channel: Path | None = None) -> None:
        channel_key = self._norm_path_key(channel) if channel is not None else ''
        with self._lock:
            self._recent_errors.append({
                'at': utc_now(), 'file': file_name, 'error': code, 'message': message, 'channel_key': channel_key,
            })
            matching = [e for e in self._recent_errors if e['channel_key'] == channel_key]
            if len(matching) > 5:
                self._recent_errors.remove(matching[0])
            if len(self._recent_errors) > 50:
                self._recent_errors = self._recent_errors[-50:]

    def _safe_receipt_id(self, reply_id: str, *, suffix: str = 'error') -> tuple[str, str | None]:
        if not is_valid_task_id(reply_id):
            return f'err-{secrets.token_hex(6)}', None
        existing = self.db.get(reply_id)
        if existing is None:
            return reply_id, None
        cand = f'{reply_id[:55]}-{suffix}'
        if is_valid_task_id(cand) and self.db.get(cand) is None:
            return cand, existing['id']
        return f'err-{secrets.token_hex(6)}', existing['id']

    def _write_rejection(self, channel: Path, reply_id: str, code: str, message: str, extra: dict | None = None) -> bool:
        suffix = 'conflict' if code == 'request_id_conflict' else 'error'
        reply_id, existing_id = self._safe_receipt_id(reply_id, suffix=suffix)
        payload = {
            'id': reply_id,
            'status': 'rejected',
            'error': code,
            'message': message,
            'updated_at': utc_now(),
        }
        if extra:
            payload.update(extra)
        if existing_id is not None:
            payload.setdefault('existing_id', existing_id)
        return self._write_channel_out(channel, f'{reply_id}.json', payload)

    def _consume(self, path: Path) -> bool:
        try:
            with ExitStack() as handles:
                if not pin_dir_handles((path.parent.parent, path.parent), handles):
                    return False
                try:
                    st = path.lstat()
                except FileNotFoundError:
                    return True
                if is_name_surrogate_reparse(st) and stat.S_ISDIR(st.st_mode):
                    retry_fs(path.rmdir)
                    return True
                if (
                    not is_name_surrogate_reparse(st)
                    and stat.S_ISREG(st.st_mode) and st.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
                ):
                    with suppress(OSError):
                        os.chmod(path, stat.S_IWRITE)
                retry_fs(path.unlink, missing_ok=True)
                return True
        except OSError:
            return False

    def _mark_unconsumable(self, key: str, mtime: int, *, rejected_emitted: bool = False) -> None:
        previous = self._unconsumable.get(key)
        attempts = previous[2] if previous and previous[0] == mtime else 0
        delay = min(5.0 * (2 ** min(attempts, 3)), 30.0)
        self._unconsumable[key] = (mtime, time.monotonic() + delay, attempts + 1, rejected_emitted)

    def _cancel_active_locked(self, task_id: str, reason: str) -> None:
        info = self._active.get(task_id)
        if not info:
            return
        info['cancelled'] = True
        info['cancel_reason'] = reason
        terminate_tree(info.get('job'), info.get('proc'))

    def _handle_cancel(self, channel: Path, req: dict, req_file: Path) -> bool:
        """Handle cancellation and report whether a rejection receipt was written."""
        target_id = req.get('target_id') or req.get('id')
        reply_id = req_file.stem
        if not is_valid_task_id(target_id):
            return self._write_rejection(channel, reply_id, 'invalid_parameters', 'cancel 缺少合法的任务 id')
        row = self.db.get(target_id)
        if row is None:
            return self._write_rejection(channel, reply_id, 'task_not_found', f'找不到任务 {target_id}', {'target_id': target_id})
        target_id = row['id']
        if self._is_project_channel(channel) and self._norm_path_key(Path(row['channel_dir'])) != self._norm_path_key(channel):
            if reply_id.casefold() == target_id.casefold():
                reply_id = f'cancel-{secrets.token_hex(6)}'
            return self._write_rejection(
                channel, reply_id, 'channel_not_allowed', '当前项目通道无权取消其他通道的任务',
                {'target_id': target_id},
            )
        with self._lock:
            is_active = target_id in self._active
            if is_active:
                self._cancel_active_locked(target_id, reason='已按取消请求终止进程树')
        if is_active:
            out_status = 'cancelling'
        else:
            row = self.db.get(target_id) or row
            out_status = row['status']
            if out_status == 'pending':
                if self.db.update(
                    target_id, expected_status='pending', status='cancelled', finished_at=utc_now(),
                    exit_code=-15, summary='任务在排队阶段已取消。',
                    error_code='cancelled', error_message='任务在排队阶段已取消。',
                ):
                    self._publish_task(target_id)
                    out_status = 'cancelled'
                else:
                    row = self.db.get(target_id) or row
                    out_status = row['status']
            if out_status == 'running':
                with self._lock:
                    thread = self._threads.get(target_id)
                    live = target_id in self._active or (thread is not None and thread.is_alive())
                    if live:
                        self._cancel_active_locked(target_id, reason='已按取消请求终止进程树')
                if live:
                    out_status = 'cancelling'
                elif self._finish_orphan_running(row, 'cancelled', '任务已按取消请求取消。'):
                    out_status = 'cancelled'
                else:
                    out_status = (self.db.get(target_id) or row)['status']
        if reply_id.casefold() == target_id.casefold():
            return False
        if not is_valid_task_id(reply_id) or self.db.get(reply_id) is not None:
            reply_id = f'cancel-{secrets.token_hex(6)}'
        reply = {
            'id': reply_id,
            'action': 'cancel',
            'target_id': target_id,
            'status': out_status,
            'updated_at': utc_now(),
        }
        self._write_channel_out(channel, f'{reply_id}.json', reply)
        return False

    def _ingest_request(self, channel: Path, path: Path) -> bool:
        key = str(path).casefold()

        def consume(rejected_emitted: bool) -> bool:
            if not self._consume(path):
                self._mark_unconsumable(key, mtime, rejected_emitted=rejected_emitted)
                return False
            self._unconsumable.pop(key, None)
            return True

        code = 'invalid_request_file'
        try:
            with ExitStack() as handles:
                try:
                    if not pin_dir_handles((path.parent.parent, path.parent), handles):
                        return False
                except OSError:
                    return False
                mtime = path.lstat().st_mtime_ns
                blocked = self._unconsumable.get(key)
                if blocked and blocked[0] != mtime:
                    self._unconsumable.pop(key)
                elif blocked and blocked[3]:
                    return consume(True)
                raw = read_small_file(path, MAX_REQUEST_BYTES)
            code = 'invalid_json'
            req = loads_unique(raw)
        except FileNotFoundError:
            self._pending_bad.pop(key, None)
            return False
        except (PermissionError, ValueError, RecursionError) as exc:
            transient = isinstance(exc, (PermissionError, UnicodeDecodeError, json.JSONDecodeError)) or (
                code == 'invalid_request_file' and '文件在读取时发生变化' in str(exc)
            )
            if transient:
                try:
                    st = path.lstat()
                except FileNotFoundError:
                    self._pending_bad.pop(key, None)
                    return False
                except OSError:
                    return False
                now = time.monotonic()
                mtime = st.st_mtime_ns
                previous = self._pending_bad.get(key)
                if previous is None or previous[:2] != (st.st_size, st.st_mtime_ns):
                    self._pending_bad[key] = (st.st_size, st.st_mtime_ns, now)
                    return False
                if now - previous[2] < self._pending_bad_grace:
                    return False
            self._pending_bad.pop(key, None)
            self._record_error(path.name, code, str(exc), channel=channel)
            message = f'JSON 解析失败: {exc}' if code == 'invalid_json' else str(exc)
            return consume(self._write_rejection(channel, path.stem, code, message))
        except OSError:
            return False
        self._pending_bad.pop(key, None)

        if not isinstance(req, dict):
            return consume(self._write_rejection(channel, path.stem, 'invalid_parameters', '请求必须为 JSON 对象'))

        action = req.get('action', 'run')
        if not isinstance(action, str) or action not in ('run', 'cancel'):
            return consume(self._write_rejection(channel, path.stem, 'invalid_parameters', 'action 仅支持 run 或 cancel'))
        if action == 'cancel':
            self._handle_cancel(channel, req, path)
            # A locked request must only retry removal, even for a successful cancel.
            return consume(True)

        queued, rejected_emitted = self._queue_request(channel, path, req)
        consumed = consume(rejected_emitted)
        return queued or consumed

    def _queue_request(self, channel: Path, path: Path, req: dict) -> tuple[bool, bool]:
        """Return (queued, rejected_emitted) for this request."""
        task_id = req.get('id', path.stem)
        reply_id = path.stem if is_valid_task_id(path.stem) else task_id
        if not is_valid_task_id(task_id):
            return False, self._write_rejection(channel, path.stem, 'invalid_parameters', '任务 id 格式无效')

        with self._lock:
            cfg = self.cfg
        config_error = cfg.get('_config_error')
        if config_error:
            return False, self._write_rejection(channel, reply_id, 'config_error', str(config_error))

        if not cfg['enabled']:
            return False, self._write_rejection(channel, reply_id, 'bus_disabled', 'state/config.json 已禁用命令总线')

        cwd_path, cwd_err = validate_cwd(req.get('cwd', ''), cfg)
        if cwd_path is None:
            return False, self._write_rejection(channel, reply_id, 'cwd_not_allowed', cwd_err)

        proj_root = None
        if self._is_project_channel(channel):
            try:
                proj_root = Path(_strip_extended_prefix(channel.parent.resolve(strict=True)))
            except OSError:
                return False, self._write_rejection(channel, reply_id, 'cwd_not_allowed', '无法解析项目通道所属目录')
            if not cwd_path.is_relative_to(proj_root):
                return False, self._write_rejection(
                    channel, reply_id, 'cwd_not_allowed', '项目 .gemini-bus 通道仅接受本项目目录及其子目录内的 cwd',
                )

        ws_key = detect_workspace_key(cwd_path)
        quarantined = self._find_quarantine(ws_key)
        if quarantined is not None:
            return False, self._write_rejection(
                channel,
                reply_id,
                'workspace_quarantined',
                f"工作区因前序任务 {quarantined['task_id']} 未能确认退出而被隔离 ({quarantined['reason']})。"
                f"请确认无残留进程后运行 gemini-bus.cmd unlock \"{quarantined['cwd']}\" 解锁。",
                {'quarantined_workspace': quarantined['cwd'], 'quarantined_task': quarantined['task_id']},
            )

        try:
            fields = self._task_parameters(req, cfg, cwd_path)
        except UnicodeEncodeError:
            return False, self._write_rejection(channel, reply_id, 'invalid_parameters', '命令、脚本和环境变量必须是有效的 UTF-8 文本')
        except ValueError as exc:
            return False, self._write_rejection(channel, reply_id, 'invalid_parameters', str(exc))

        existing = self.db.get(task_id)
        if existing is not None:
            return False, self._handle_replay(channel, path, reply_id, proj_root, existing, fields['payload_sha'])

        now = utc_now()
        log_path = channel / 'logs' / f'{task_id}.log'
        row = {
            'id': task_id,
            **fields,
            'channel_dir': str(channel),
            'status': 'pending',
            'cwd': str(cwd_path),
            'workspace_key': ws_key,
            'created_at': now,
            'started_at': '',
            'updated_at': now,
            'finished_at': '',
            'exit_code': None,
            'elapsed_seconds': 0.0,
            'output_lines': 0,
            'readable_lines': 0,
            'log_bytes': 0,
            'log_capped': 0,
            'truncated': 0,
            'summary': '',
            'next_read_json': '',
            'error_code': '',
            'error_message': '',
            'log_path': str(log_path),
        }
        self.db.insert(row)
        with self._lock:
            self._has_pending_hint = True
        return True, False

    @staticmethod
    def _command_fields(req: dict) -> dict:
        cmd, script = req.get('cmd'), req.get('script')
        engine = req.get('engine')
        has_cmd = cmd not in (None, '')
        has_script = script not in (None, '')
        if has_cmd == has_script:
            raise ValueError('cmd 与 script 必须二选一且非空')
        if has_cmd:
            if engine not in (None, ''):
                raise ValueError('cmd 请求不能同时指定 engine')
            shell = req.get('shell', 'pwsh')
            if not isinstance(cmd, str) or not cmd.strip() or '\0' in cmd or shell not in ('pwsh', 'cmd'):
                raise ValueError('cmd 或 shell 参数无效')
            if shell == 'cmd':
                validate_cmd_line(cmd)
            elif len(cmd) > MAX_CMD_CHARS:
                raise ValueError(f'cmd 长度不能超过 {MAX_CMD_CHARS} 字符，请改用 script')
            return dict(kind='cmd', cmd=cmd, shell=shell, engine='', script='')
        if (
            not isinstance(script, str) or not script.strip() or '\0' in script
            or len(script.encode('utf-8')) > MAX_SCRIPT_BYTES
        ):
            raise ValueError('script 须为 <= 128 KiB 的非空 UTF-8 文本')
        if engine not in ('python', 'node', 'powershell'):
            raise ValueError('engine 仅支持 python / node / powershell')
        return dict(kind='script', cmd='', shell='', engine=engine, script=script)

    def _task_parameters(self, req: dict, cfg: dict, cwd_path: Path) -> dict:
        command = self._command_fields(req)
        timeout = req.get('timeout', cfg['default_timeout'])
        extra_env = req.get('env', {})
        if type(timeout) is not int or not (1 <= timeout <= cfg['max_timeout']):
            raise ValueError(f'timeout 须为 1..{cfg["max_timeout"]} 的整数秒')
        if not isinstance(extra_env, dict) or not all(is_valid_env_entry(k, v) for k, v in extra_env.items()):
            raise ValueError('env 必须为字符串键值字典，键不能为空或包含等号，键和值均不能包含空字符。')
        canonical = json.dumps(
            {**command, 'cwd': str(cwd_path).casefold(), 'timeout': timeout, 'env': extra_env},
            sort_keys=True, ensure_ascii=False,
        ).encode('utf-8')
        return {
            **command,
            'payload_sha': hashlib.sha256(canonical).hexdigest(),
            'env_json': json.dumps(extra_env, ensure_ascii=False),
            'timeout_seconds': timeout,
        }

    def _handle_replay(
        self, channel: Path, path: Path, reply_id: str, proj_root: Path | None, existing: dict, payload_sha: str,
    ) -> bool:
        """Handle a replay and report whether a rejection receipt was written."""
        task_id = existing['id']
        if existing['payload_sha'] == payload_sha:
            channel_key = self._norm_path_key(channel)
            owner = Path(existing['channel_dir'])
            same_channel = self._norm_path_key(owner) == channel_key
            if proj_root is not None and not same_channel and not (
                self._is_central_channel(owner)
                and Path(_strip_extended_prefix(Path(_strip_extended_prefix(existing['cwd'])).resolve(strict=False))).is_relative_to(proj_root)
            ):
                return self._write_rejection(channel, reply_id, 'channel_not_allowed', '当前项目通道无权重放其他通道的任务')
            if existing['status'] in TERMINAL_STATUSES:
                self._publish_task(task_id, extra_channel=channel)
            elif not same_channel:
                with self._lock:
                    extras = self._extra_channels.setdefault(task_id, set())
                    if all(self._norm_path_key(p) != channel_key for p in extras):
                        extras.add(channel)
                # Completion may have published before this channel was registered.
                latest = self.db.get(task_id)
                if latest is not None and latest['status'] in TERMINAL_STATUSES:
                    self._publish_task(task_id, extra_channel=channel)
        else:
            conflict_id = path.stem
            if not is_valid_task_id(conflict_id) or self.db.get(conflict_id) is not None:
                # Let _safe_receipt_id derive a free conflict receipt from the canonical id.
                conflict_id = task_id
            return self._write_rejection(
                channel,
                conflict_id,
                'request_id_conflict',
                f"任务 id '{task_id}' 已被用于不同命令或目录，请换一个新 id",
                {'existing_id': task_id},
            )
        return False

    def _quarantine_workspace(self, workspace_key: str, cwd: str, task_id: str, reason: str) -> None:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                self.db.quarantine(workspace_key, cwd, task_id, reason)
                return
            except sqlite3.Error as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.1)
            except Exception as exc:
                last_exc = exc
                break
        if last_exc is not None:
            log_worker_error(f'quarantine:{task_id}', last_exc)
        norm = self._norm_path_key(Path(_strip_extended_prefix(workspace_key))) if workspace_key.strip() else ''
        if norm:
            with self._lock:
                self._mem_quarantined[norm] = {
                    'workspace_key': norm,
                    'cwd': cwd,
                    'task_id': task_id,
                    'reason': reason,
                    'created_at': utc_now(),
                }

    def _find_quarantine(self, workspace_key: str) -> dict | None:
        norm = self._norm_path_key(Path(_strip_extended_prefix(workspace_key))) if workspace_key.strip() else ''
        if norm:
            with self._lock:
                for qkey, info in self._mem_quarantined.items():
                    if workspaces_conflict(norm, qkey):
                        return dict(info)
        return self.db.find_quarantine(workspace_key)

    def _flush_mem_quarantines(self) -> None:
        with self._lock:
            pending = list(self._mem_quarantined.items())
        for qkey, info in pending:
            try:
                self.db.quarantine(info['workspace_key'], info['cwd'], info['task_id'], info['reason'])
            except sqlite3.Error:
                continue
            with self._lock:
                if self._mem_quarantined.get(qkey) is info:
                    self._mem_quarantined.pop(qkey, None)

    def _update_task_terminal(self, tid: str, **fields) -> bool:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                return self.db.update(tid, expected_status='running', **fields)
            except sqlite3.Error as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(0.1)
        assert last_exc is not None
        raise last_exc

    def _finish_orphan_running(self, row: dict, status: str, msg: str) -> bool:
        tid = row['id']
        actual_log_bytes, summary, next_read, truncated, readable = self._summarize_existing_log(
            row, -15, status
        )
        full_summary = f'{msg}\n{summary}'.strip() if summary else msg
        updated = self.db.update(
            tid,
            expected_status='running',
            status=status,
            finished_at=utc_now(),
            exit_code=-15,
            log_bytes=actual_log_bytes,
            output_lines=max(int(row['output_lines'] or 0), int(readable or 0)),
            readable_lines=readable,
            truncated=int(truncated),
            summary=full_summary,
            next_read_json=json.dumps(next_read, ensure_ascii=False) if next_read else '',
            error_code=status,
            error_message=msg,
        )
        if updated:
            with suppress(Exception):
                self._publish_task(tid)
        with self._lock:
            self._orphan_running_ids.discard(tid)
        return updated

    def _recover_orphan_running(self) -> int:
        running_rows = self.db.by_status('running')
        running_ids = {r['id'] for r in running_rows}
        with self._lock:
            self._orphan_running_ids.intersection_update(running_ids)
        recovered = 0
        for row in running_rows:
            tid = row['id']
            with self._lock:
                thread = self._threads.get(tid)
                if thread is not None and thread.is_alive():
                    continue
                if tid in self._active:
                    self._active.pop(tid, None)
                    self._threads.pop(tid, None)
            msg = '任务执行结束但终态写入失败，后台已自动恢复为中断状态。'
            if self._finish_orphan_running(row, 'interrupted', msg):
                recovered += 1
        return recovered

    def _validate_task_launch(self, row: dict, cfg: dict) -> tuple[str, str] | None:
        ch = Path(row['channel_dir'])
        project = self._is_project_channel(ch)
        if project and not _is_real_dir(ch):
            return 'channel_removed', '项目通道目录已移除，已取消排队任务。'
        if project:
            attached_keys = {self._norm_path_key(c) for c in all_channels(cfg)}
            if self._norm_path_key(ch) not in attached_keys:
                return 'channel_detached', '项目通道已解除挂载，已取消排队任务。'
        cwd_path, cwd_err = validate_cwd(row.get('cwd', ''), cfg)
        if cwd_path is None:
            return 'cwd_not_allowed', cwd_err
        if project:
            try:
                proj_root = Path(_strip_extended_prefix(ch.parent.resolve(strict=True)))
            except OSError:
                return 'cwd_not_allowed', '无法解析项目通道所属目录'
            if not cwd_path.is_relative_to(proj_root):
                return 'cwd_not_allowed', '项目 .gemini-bus 通道仅接受本项目目录及其子目录内的 cwd'
        return None

    def _execute_task(self, row: dict) -> None:
        tid = row['id']
        log_path = Path(row['log_path'])

        def on_started(proc, job) -> bool:
            with self._lock:
                info = self._active.get(tid)
                if info is None:
                    return True
                if info.get('cancelled'):
                    return False
                info['proc'] = proc
                info['job'] = job
            with suppress(Exception):
                self.db.redact_task_env(tid)
            return True

        def is_cancelled() -> bool:
            with self._lock:
                return bool(self._active.get(tid, {}).get('cancelled'))

        res: dict | None = None
        db_updated = False
        cancel_reason = ''
        terminal_fields: dict | None = None
        try:
            try:
                self._publish_state(alive=True)
            except Exception as start_pub_exc:
                log_worker_error(f'publish_state_start:{tid}', start_pub_exc)
            with self._lock:
                cfg_snap = self.cfg.copy()
                max_log_bytes = cfg_snap['max_log_bytes']
                registry_path = list(self._registry_path)
            launch_err = self._validate_task_launch(row, cfg_snap)
            if launch_err is not None:
                err_code, msg = launch_err
                terminal_fields = dict(
                    status='cancelled',
                    finished_at=utc_now(),
                    exit_code=-15,
                    summary=msg,
                    error_code=err_code,
                    error_message=msg,
                )
            else:
                is_project = self._is_project_channel(Path(row['channel_dir']))
                try:
                    try:
                        res = run_task_process(
                            row, log_path, max_log_bytes, on_started, is_cancelled,
                            registry_path=registry_path, require_existing_channel=is_project,
                        )
                    finally:
                        with self._lock:
                            info = self._active.get(tid)
                            if info is not None:
                                info['job'] = None
                                info['proc'] = None
                            cancel_reason = info.get('cancel_reason', '') if info is not None else ''
                except ChannelRemovedError:
                    msg = '项目通道目录已移除，已取消排队任务。'
                    res = None
                    terminal_fields = dict(
                        status='cancelled',
                        finished_at=utc_now(),
                        exit_code=-15,
                        summary=msg,
                        error_code='channel_removed',
                        error_message=msg,
                    )
                except Exception as exc:
                    log_worker_error(f'execute:{tid}', exc)
                    msg = f'执行命令失败。{exc}'
                    res = None
                    terminal_fields = dict(
                        status='failed',
                        finished_at=utc_now(),
                        exit_code=-1,
                        summary=msg,
                        error_code='execution_error',
                        error_message=msg,
                    )
                else:
                    quarantine_note = ''
                    if not res.get('termination_verified', True):
                        q_reason = f"任务 {tid} 强制终止后仍无法确认进程已退出，已隔离该工作区。"
                        self._quarantine_workspace(row['workspace_key'], row['cwd'], tid, q_reason)
                        quarantine_note = f'\n[警告] {q_reason}请确认无残留进程后运行 gemini-bus.cmd unlock "{row["cwd"]}"。'
                    drain_note = ''
                    if res.get('drain_error'):
                        drain_err = str(res['drain_error'])
                        log_worker_error(f'drain:{tid}', OSError(drain_err))
                        self._record_error(f'{tid}.log', 'log_write_error', drain_err[:300], channel=Path(row['channel_dir']))
                        drain_note = f'\n[警告] 日志写盘失败 ({drain_err})，输出可能不完整。'

                    summary, next_read, truncated, readable = summarize_log(
                        log_path, res['exit_code'], res['status'], res['log_bytes'], res['log_capped']
                    )
                    if res['status'] == 'cancelled' and cancel_reason and cancel_reason not in summary:
                        summary = f'{cancel_reason}\n{summary}'.strip()
                    if drain_note:
                        summary = (summary + drain_note).strip()
                    if quarantine_note:
                        summary = (summary + quarantine_note).strip()

                    terminal_fields = dict(
                        status=res['status'],
                        finished_at=utc_now(),
                        exit_code=res['exit_code'],
                        elapsed_seconds=res['elapsed'],
                        output_lines=max(res['output_lines'], readable),
                        readable_lines=readable,
                        log_bytes=res['log_bytes'],
                        log_capped=int(res['log_capped']),
                        truncated=int(truncated),
                        summary=summary,
                        next_read_json=json.dumps(next_read, ensure_ascii=False) if next_read else '',
                        error_code='timed_out' if res['status'] == 'timed_out' else ('cancelled' if res['status'] == 'cancelled' else ''),
                        error_message=cancel_reason if res['status'] == 'cancelled' else '',
                    )

            try:
                db_updated = self._update_task_terminal(tid, **terminal_fields)
            except Exception as db_exc:
                log_worker_error(f'terminal_db:{tid}', db_exc)
                with self._lock:
                    self._orphan_running_ids.add(tid)
            else:
                with self._lock:
                    self._active.pop(tid, None)
        finally:
            if db_updated:
                try:
                    self._publish_task(tid)
                except Exception as pub_exc:
                    log_worker_error(f'publish_task:{tid}', pub_exc)
                if res is not None:
                    try:
                        with self._lock:
                            notify = self.cfg['notify'] and float(res['elapsed']) >= float(self.cfg['notify_min_seconds'])
                        if notify:
                            send_completion_notification(tid, res['status'], row['cwd'], float(res['elapsed']))
                    except Exception as notify_exc:
                        log_worker_error(f'notify:{tid}', notify_exc)
            with self._lock:
                self._active.pop(tid, None)
                self._has_pending_hint = True
            try:
                self._publish_state(alive=not self.is_stopping())
            except Exception as state_exc:
                log_worker_error(f'publish_state:{tid}', state_exc)

    def _cancel_pending(self, tid: str, code: str, msg: str) -> None:
        if self.db.update(
            tid, expected_status='pending', status='cancelled', finished_at=utc_now(),
            exit_code=-15, summary=msg, error_code=code, error_message=msg,
        ):
            self._publish_task(tid)

    def _cancel_quarantined(self, tid: str, quarantined: dict) -> None:
        msg = f"工作区已被隔离 ({quarantined['reason']})，已取消排队任务。"
        self._cancel_pending(tid, 'workspace_quarantined', msg)

    def _launch_reserved_pending(self, row: dict) -> bool:
        tid = row['id']
        marked_running = False
        try:
            # The previous owner may have quarantined this workspace before leaving _active.
            quarantined = self._find_quarantine(row['workspace_key'])
            if quarantined is not None:
                with self._lock:
                    self._active.pop(tid, None)
                self._cancel_quarantined(tid, quarantined)
                return False
            marked_running = self.db.update(tid, expected_status='pending', status='running', started_at=utc_now())
            if not marked_running:
                with self._lock:
                    self._active.pop(tid, None)
                return False
            with self._lock:
                if self._stop_event.is_set():
                    self._active.pop(tid, None)
                    stop_abort = True
                else:
                    t = threading.Thread(target=self._execute_task, args=(row,), name=f'gemini-exec-{tid}', daemon=True)
                    self._threads[tid] = t
                    t.start()
                    stop_abort = False
            if stop_abort:
                with suppress(Exception):
                    self.db.update(tid, expected_status='running', status='pending', started_at='')
                return False
        except Exception:
            with self._lock:
                self._active.pop(tid, None)
                self._threads.pop(tid, None)
            if marked_running:
                with suppress(Exception):
                    self.db.update(tid, expected_status='running', status='pending', started_at='')
            raise
        return True

    def _schedule_pending(self) -> bool:
        with self._lock:
            self._last_pending_check = time.monotonic()
            if self.cfg.get('_config_error') or not self.cfg['enabled']:
                self._has_pending_hint = False
                return False
            cfg_snap = self.cfg.copy()
            queue_ttl = cfg_snap['queue_ttl']
            self._has_pending_hint = False
        pending = self.db.by_status('pending')
        if pending:
            with self._lock:
                self._has_pending_hint = True
        launched = False
        blocked_workspaces: list[str] = []
        now_utc = dt.datetime.now(dt.timezone.utc)
        for row in pending:
            tid = row['id']
            launch_err = self._validate_task_launch(row, cfg_snap)
            if launch_err is not None:
                self._cancel_pending(tid, *launch_err)
                continue
            quarantined = self._find_quarantine(row['workspace_key'])
            if quarantined is not None:
                self._cancel_quarantined(tid, quarantined)
                continue
            try:
                created = dt.datetime.fromisoformat(row['created_at'])
                if created.tzinfo is None:
                    created = created.replace(tzinfo=dt.timezone.utc)
            except (ValueError, TypeError):
                created = now_utc
            if (now_utc - created).total_seconds() > queue_ttl:
                self._cancel_pending(tid, 'queue_ttl_expired', '任务排队超时，已自动取消。')
                continue
            if self.is_stopping():
                break
            with self._lock:
                if self._stop_event.is_set():
                    break
                key = row['workspace_key']
                if (
                    len(self._active) >= self.cfg['max_workers']
                    or any(workspaces_conflict(key, info['workspace_key']) for info in self._active.values())
                    or any(workspaces_conflict(key, blocked) for blocked in blocked_workspaces)
                ):
                    # A waiting parent must also block newer tasks in its other children.
                    blocked_workspaces.append(key)
                    continue
                self._active[tid] = {
                    'workspace_key': key, 'cwd': row['cwd'], 'channel_dir': row['channel_dir'],
                    'cancelled': False, 'proc': None, 'job': None,
                }
            if self._launch_reserved_pending(row):
                launched = True
        return launched

    def _prune_old(self) -> None:
        with self._lock:
            cfg = self.cfg
        if not cfg.get('_config_error'):
            pruned = self.db.prune(cfg['retention_days'], cfg['retention_min'])
            cleanup_pruned_files(pruned)
            cutoff_ts = time.time() - cfg['retention_days'] * 86400
            file_cutoff = min(cutoff_ts, time.time() - 300.0)
            with self._lock:
                active_ids = {tid.casefold() for tid in self._active}
                active_prefixes = tuple(f'gemini-bus-{tid}-' for tid in active_ids)
                channels = list(self._channels)

            def expired_files(directory: Path, pattern: str):
                if not _is_real_dir(directory):
                    return
                with suppress(OSError):
                    for path in directory.glob(pattern):
                        with suppress(OSError):
                            st = path.lstat()
                            if st.st_mtime >= file_cutoff:
                                continue
                            if stat.S_ISREG(st.st_mode) and not is_name_surrogate_reparse(st):
                                yield path

            tmp_dir = _config_mod.STATE_DIR / 'tmp'
            for p in expired_files(tmp_dir, 'gemini-bus-*'):
                if p.suffix.casefold() in ('.py', '.cjs', '.ps1') and not p.name.casefold().startswith(active_prefixes):
                    safe_unlink_real_file(p, expected_dir=tmp_dir)
            for ch in channels:
                if not _is_real_dir(ch):
                    continue
                out = ch / 'out'
                for p in expired_files(out, '*.json'):
                    if self.db.get(p.stem) is None:
                        safe_unlink_real_file(p, expected_dir=out)
                logs = ch / 'logs'
                for p in expired_files(logs, '*.log'):
                    if p.stem.casefold() not in active_ids and self.db.get(p.stem) is None:
                        safe_unlink_real_file(p, expected_dir=logs)
                quarantine = ch / 'quarantined-in'
                for p in expired_files(quarantine, '*'):
                    safe_unlink_real_file(p, expected_dir=quarantine)
        self._last_prune = time.monotonic()

    def _poll_once(self) -> bool:
        self._ensure_pid_file()
        did_work = self._check_refresh_request()
        if self._mem_quarantined:
            self._flush_mem_quarantines()
        if self._pending_publish and self._retry_pending_publishes():
            did_work = True
        if self._reload_channels(force=False):
            did_work = True
        seen: set[str] = set()
        failed_inboxes = set()
        with self._lock:
            channels = list(self._channels)
        for ch in channels:
            in_dir = ch / 'in'
            if not (_is_real_dir(ch) and _is_real_dir(in_dir)):
                failed_inboxes.add(str(in_dir).casefold())
                continue
            entries = []
            try:
                for p in in_dir.iterdir():
                    if not is_inbound_request_filename(p.name):
                        continue
                    try:
                        st = p.lstat()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        seen.add(str(p).casefold())
                        continue
                    if not is_name_surrogate_reparse(st) and stat.S_ISDIR(st.st_mode):
                        continue
                    p_key = str(p).casefold()
                    seen.add(p_key)
                    blocked = self._unconsumable.get(p_key)
                    if blocked is not None and blocked[0] == st.st_mtime_ns and time.monotonic() < blocked[1]:
                        continue
                    entries.append((st.st_mtime_ns, p))
            except OSError:
                failed_inboxes.add(str(in_dir).casefold())
                continue
            for mtime, p in sorted(entries, key=lambda entry: entry[0]):
                if self.is_stopping():
                    break
                if not (_is_real_dir(ch) and _is_real_dir(in_dir)):
                    break
                try:
                    if self._ingest_request(ch, p):
                        did_work = True
                except Exception as exc:
                    log_worker_error(f'ingest:{p.name}', exc)
                    self._record_error(p.name, type(exc).__name__, str(exc)[:300], channel=ch)
                    self._mark_unconsumable(str(p).casefold(), mtime)
        if not self.is_stopping():
            for pending in (self._pending_bad, self._unconsumable):
                for key in pending.keys() - seen:
                    if os.path.dirname(key) not in failed_inboxes:
                        pending.pop(key)
            with self._lock:
                check_pending = self._has_pending_hint or time.monotonic() - self._last_pending_check >= 5.0
                check_orphans = bool(self._orphan_running_ids) or check_pending
            if check_orphans and self._recover_orphan_running():
                did_work = True
            if check_pending and self._schedule_pending():
                did_work = True
        with self._lock:
            for tid in [k for k, t in self._threads.items() if not t.is_alive()]:
                self._threads.pop(tid, None)
                if tid in self._active:
                    self._active.pop(tid, None)
                    self._orphan_running_ids.add(tid)
            now = time.monotonic()
            heartbeat_due = now - self._last_heartbeat >= self.cfg['heartbeat_interval']
        if did_work or heartbeat_due:
            self._publish_state(alive=True)
        if now - self._last_prune >= 300.0:
            self._prune_old()
        return did_work

    def _loop(self) -> None:
        intervals = (0.05, 0.1, 0.25, 0.5)
        step = 0
        while not self.is_stopping():
            try:
                did_work = self._poll_once()
                step = 0 if did_work else min(step + 1, 1 if self._pending_bad else len(intervals) - 1)
            except Exception as exc:
                log_worker_error('worker_loop', exc)
                self._record_error('worker_loop', type(exc).__name__, str(exc)[:300])
                step = len(intervals) - 1
            self._stop_event.wait(intervals[step])
