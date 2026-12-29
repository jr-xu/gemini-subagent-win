"""Windows test fixtures with isolated temporary directories."""
from __future__ import annotations

import atexit
import base64
from contextlib import contextmanager, suppress
import ctypes
from ctypes import wintypes
from functools import wraps
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from gemini_bus import cli, config as cfg, db, dock, dock_uia, dock_uia_win32, executor, mcp_server as mcp_mod, startup, worker

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_STATE_DIR = REPO_ROOT / 'state'
REAL_CENTRAL_BUS_DIR = REPO_ROOT / 'bus'
_REAL_STATE_NORM = os.path.normcase(os.path.realpath(os.path.abspath(str(REAL_STATE_DIR))))
_REAL_STATE_PREFIX = _REAL_STATE_NORM + os.sep
_REAL_BUS_NORM = os.path.normcase(os.path.realpath(os.path.abspath(str(REAL_CENTRAL_BUS_DIR))))
_REAL_BUS_PREFIX = _REAL_BUS_NORM + os.sep
_SYSTEM_TEMP_DIR = tempfile.gettempdir()
_BASE_ENV = dict(os.environ)
CMD = os.path.join(os.environ.get('SystemRoot') or r'C:\Windows', 'System32', 'cmd.exe')
PS5 = str(Path(CMD).parent / 'WindowsPowerShell/v1.0/powershell.exe')


def make_temp_dir(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix)).resolve()


def make_shared_temp_dir(prefix: str) -> Path:
    """Create a process-lifetime temp dir outside any per-test tempfile.tempdir patch."""
    return Path(tempfile.mkdtemp(prefix=prefix, dir=_SYSTEM_TEMP_DIR)).resolve()


def init_git_dir(repo_dir: Path):
    git = repo_dir / '.git'
    (git / 'info').mkdir(parents=True)
    (git / 'objects').mkdir()
    (git / 'HEAD').write_text('ref: refs/heads/main\n', encoding='ascii', newline='\n')


def _rmtree_err(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def rmtree_safe(path: Path):
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_rmtree_err)
    else:
        shutil.rmtree(path, onerror=_rmtree_err)


_K32_REPARSE = None


def _get_k32_reparse():
    global _K32_REPARSE
    if _K32_REPARSE is None:
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.DeviceIoControl.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
            wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        k32.DeviceIoControl.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        _K32_REPARSE = k32
    return _K32_REPARSE


def mk_junction(testcase: unittest.TestCase, link: Path, target: Path):
    """Create a genuine kernel NTFS mount-point junction via Win32 FSCTL_SET_REPARSE_POINT."""
    target_abs = os.path.abspath(cfg._strip_extended_prefix(target))
    if target_abs.startswith('\\\\'):
        subst = '\\??\\UNC\\' + target_abs.lstrip('\\')
    else:
        subst = '\\??\\' + target_abs
    subst_b = subst.encode('utf-16le')
    print_b = target_abs.encode('utf-16le')
    data_len = 8 + len(subst_b) + 2 + len(print_b) + 2
    buf = (
        struct.pack(
            '<IHHHHHH',
            0xA0000003,  # IO_REPARSE_TAG_MOUNT_POINT
            data_len,
            0,
            0,
            len(subst_b),
            len(subst_b) + 2,
            len(print_b),
        )
        + subst_b + b'\x00\x00' + print_b + b'\x00\x00'
    )
    os.mkdir(link)
    k32 = _get_k32_reparse()
    invalid_handle = wintypes.HANDLE(-1).value
    handle = k32.CreateFileW(
        str(link),
        0x40000000,  # GENERIC_WRITE
        0x7,  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
        None,
        3,  # OPEN_EXISTING
        0x02200000,  # FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS
        None,
    )
    if handle == invalid_handle or not handle:
        err = ctypes.get_last_error()
        with suppress(OSError):
            os.rmdir(link)
        raise ctypes.WinError(err)
    try:
        returned = wintypes.DWORD(0)
        ok = k32.DeviceIoControl(
            handle, 0x000900A4, buf, len(buf), None, 0, ctypes.byref(returned), None,  # FSCTL_SET_REPARSE_POINT
        )
        if not ok:
            err = ctypes.get_last_error()
            raise ctypes.WinError(err)
    except BaseException:
        k32.CloseHandle(handle)
        with suppress(OSError):
            os.rmdir(link)
        raise
    k32.CloseHandle(handle)

    def remove_link():
        if os.path.lexists(link) and cfg.is_name_surrogate_reparse(link.lstat()):
            link.rmdir()

    testcase.addCleanup(remove_link)


def read_json_line(stream, timeout: float = 5.0):
    lines = []
    error = []

    def _read():
        try:
            lines.append(stream.readline())
        except BaseException as exc:
            error.append(exc)

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive():
        raise AssertionError(f'No JSON response within {timeout}s')
    if error:
        raise error[0]
    if not lines or not lines[0]:
        raise AssertionError('Unexpected EOF while reading JSON')
    return json.loads(lines[0])


def read_lsp_message(stream, timeout: float = 5.0):
    result = []
    error = []

    def _read():
        try:
            headers = {}
            while True:
                line = stream.readline()
                if not line:
                    raise AssertionError('Unexpected EOF while reading LSP header')
                if line == b'\r\n':
                    break
                if b':' not in line:
                    raise AssertionError(f'Malformed LSP header: {line!r}')
                key, value = line.split(b':', 1)
                headers[key.strip().lower()] = value.strip()
            length = int(headers[b'content-length'])
            body = b''
            while len(body) < length:
                chunk = stream.read(length - len(body))
                if not chunk:
                    raise AssertionError('Unexpected EOF while reading LSP body')
                body += chunk
            result.append(json.loads(body))
        except BaseException as exc:
            error.append(exc)

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive():
        raise AssertionError(f'No LSP response within {timeout}s')
    if error:
        raise error[0]
    return result[0]


def wait_until(testcase: unittest.TestCase, predicate, message: str, timeout: float = 3.0):
    deadline = time.monotonic() + timeout
    while not (value := predicate()):
        if time.monotonic() >= deadline:
            testcase.fail(message)
        time.sleep(0.003)
    return value


def make_task_row(channel: Path, cwd: Path, tid: str, **overrides) -> dict:
    now = cfg.utc_now()
    row = dict(
        id=tid, payload_sha='sha', channel_dir=str(channel), status='pending', kind='cmd',
        cwd=str(cwd), workspace_key=str(cwd).casefold(), cmd='echo 1', engine='', script='',
        shell='pwsh', env_json='{}', timeout_seconds=60, created_at=now, started_at='',
        updated_at=now, finished_at='', exit_code=None, elapsed_seconds=0.0, output_lines=0,
        readable_lines=0, log_bytes=0, log_capped=0, truncated=0, summary='', next_read_json='',
        error_code='', error_message='', log_path=str(channel / 'logs' / f'{tid}.log'),
    )
    row.update(overrides)
    return row


def has_interactive_desktop() -> bool:
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel.ProcessIdToSessionId.restype = wintypes.BOOL
    session = wintypes.DWORD()
    if not kernel.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)) or not session.value:
        return False
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user.OpenInputDesktop.restype = wintypes.HANDLE
    user.CloseDesktop.argtypes = [wintypes.HANDLE]
    user.CloseDesktop.restype = wintypes.BOOL
    desktop = user.OpenInputDesktop(0, False, 1)  # DESKTOP_READOBJECTS
    if not desktop:
        return False
    user.CloseDesktop(desktop)
    return True


def _is_under_real_root(norm_path: str) -> bool:
    return (
        norm_path == _REAL_STATE_NORM or norm_path.startswith(_REAL_STATE_PREFIX)
        or norm_path == _REAL_BUS_NORM or norm_path.startswith(_REAL_BUS_PREFIX)
    )


_GET_FINAL_PATH = getattr(os.path, '_getfinalpathname', None)


def _fast_realpath(raw: str) -> str:
    """Resolve symlinks/junctions via one kernel GetFinalPathNameByHandleW call when possible."""
    if _GET_FINAL_PATH is not None:
        try:
            return cfg._strip_extended_prefix(_GET_FINAL_PATH(raw))
        except OSError:
            parent, leaf = os.path.split(raw)
            if parent and parent != raw:
                try:
                    return os.path.join(cfg._strip_extended_prefix(_GET_FINAL_PATH(parent)), leaf)
                except OSError:
                    pass
    return os.path.realpath(raw)


def _guard(path):
    raw = os.path.abspath(cfg._strip_extended_prefix(path))
    if _is_under_real_root(os.path.normcase(raw)) or _is_under_real_root(os.path.normcase(_fast_realpath(raw))):
        raise AssertionError(f'Test attempted to touch real repo state/bus: {path}')


def _guarded(fn):
    @wraps(fn)
    def checked(*args, **kwargs):
        path = args[0] if args else kwargs.get('path', kwargs.get('lock_path', kwargs.get('target_dir')))
        _guard(path if path is not None else cfg.LOCK_FILE)
        if kwargs.get('expected_dir') is not None:
            _guard(kwargs['expected_dir'])
        pin_dirs = kwargs.get('pin_dirs')
        if pin_dirs is not None:
            for pin_dir in pin_dirs:
                _guard(pin_dir)
        return fn(*args, **kwargs)
    return checked


class IsolatedBusTestCase(unittest.TestCase):
    _mk_junction = mk_junction
    _wait_until = wait_until
    _allow_real_helper = False

    def setUp(self):
        super().setUp()
        self.addCleanup(cfg._py_version_cache.clear)

        def _clear_uia_caches() -> None:
            with dock_uia_win32._EXE_HASH_LOCK:
                dock_uia_win32._EXE_HASH_CACHE = None
            dock_uia._cached_source_digest.cache_clear()

        self.addCleanup(_clear_uia_caches)
        self.tmp = make_temp_dir('tmp_')
        self.addCleanup(rmtree_safe, self.tmp)
        self.app = self.tmp / 'app'
        self.state = self.app / 'state'
        self.bus = self.app / 'bus'
        for directory in (self.state, self.bus):
            directory.mkdir(parents=True)

        self.host_appdata = os.environ.get('APPDATA')
        self.real_read_startup_reg = startup._read_startup_reg
        self.real_write_startup_reg = startup._write_startup_reg
        self.real_delete_startup_reg = startup._delete_startup_reg
        self.real_check_startup_pythonw_acl = startup.check_startup_pythonw_acl
        self.fake_startup_reg: dict[str, tuple[object, int]] = {}
        self.addCleanup(self.fake_startup_reg.clear)
        self.real_dock_readiness = cli._gemini_dock_readiness
        self.real_is_folder_mounted = dock_uia.GeminiDockDriver.is_folder_mounted
        self.real_run_helper = dock_uia.GeminiDockDriver._run_helper
        self.enterContext(mock.patch.dict(os.environ, {
            'APPDATA': str(self.tmp / 'appdata'), 'LOCALAPPDATA': str(self.tmp / 'localappdata'),
            'USERPROFILE': str(self.tmp / 'profile'), 'TEMP': str(self.tmp), 'TMP': str(self.tmp),
            'GEMINI_BUS_STATE_DIR': str(self.state), 'GEMINI_BUS_CENTRAL_DIR': str(self.bus),
        }))
        for name in ('GEMINI_DESKTOP_EXE', 'GEMINI_BUS_ATTACH_DIR'):
            os.environ.pop(name, None)
        saved_attrs: list[tuple[object, str, object]] = []

        def _patch_attr(obj, attr, value):
            saved_attrs.append((obj, attr, getattr(obj, attr)))
            setattr(obj, attr, value)

        def _restore_attrs():
            for obj, attr, orig in reversed(saved_attrs):
                setattr(obj, attr, orig)

        self.addCleanup(_restore_attrs)
        _patch_attr(tempfile, 'tempdir', str(self.tmp))

        paths = dict(APP_ROOT=self.app, STATE_DIR=self.state, CENTRAL_BUS_DIR=self.bus)
        for name in ('CONFIG_FILE', 'CONFIG_LOCK_FILE', 'DB_FILE', 'LOCK_FILE', 'PID_FILE',
                     'STOP_FILE', 'REFRESH_ENV_FILE', 'WORKER_LOG'):
            paths[name] = self.state / getattr(cfg, name).name
        paths['_DEFAULT_CONFIG_LOCK_FILE'] = paths['CONFIG_LOCK_FILE']
        for module in (cfg, worker, cli, dock, dock_uia, startup):
            for name, path in paths.items():
                if hasattr(module, name):
                    _patch_attr(module, name, path)

        # Patch direct imports too, including those in shims and the Win32 helper.
        modules = [m for name, m in sys.modules.copy().items() if name.startswith('gemini_bus.')]
        for fn in (cfg.atomic_write, cfg.atomic_write_pinned, cfg.ensure_real_dir,
                   cfg.single_instance_lock, cfg.safe_remove_real_dir, cfg.safe_unlink_real_file,
                   cfg.read_registry_path):
            replacement = mock.Mock(return_value=[]) if fn is cfg.read_registry_path else _guarded(fn)
            for module in modules:
                if getattr(module, fn.__name__, None) is fn:
                    _patch_attr(module, fn.__name__, replacement)

        def _fake_read_startup_reg():
            return self.fake_startup_reg.get(startup.STARTUP_REG_VALUE, (None, None))

        def _fake_write_startup_reg(command: str) -> None:
            self.fake_startup_reg[startup.STARTUP_REG_VALUE] = (str(command), startup.REG_SZ)

        def _fake_delete_startup_reg() -> bool:
            return self.fake_startup_reg.pop(startup.STARTUP_REG_VALUE, None) is not None

        for fn, replacement in (
            (startup._read_startup_reg, _fake_read_startup_reg),
            (startup._write_startup_reg, _fake_write_startup_reg),
            (startup._delete_startup_reg, _fake_delete_startup_reg),
        ):
            for module in modules:
                if getattr(module, fn.__name__, None) is fn:
                    _patch_attr(module, fn.__name__, replacement)

        init = db.BusDB.__init__

        @wraps(init)
        def checked_init(instance, path, **kwargs):
            _guard(path)
            init(instance, path, **kwargs)

        _patch_attr(db.BusDB, '__init__', checked_init)
        _patch_attr(dock.GeminiDockService, '_DISK_POLL_INTERVAL', 0.002)
        _patch_attr(worker, 'send_completion_notification', mock.MagicMock())
        _patch_attr(
            startup,
            'check_startup_pythonw_acl',
            lambda path: {'ok': True, 'path': str(path), 'warnings': [], 'remediation': ''},
        )
        _patch_attr(cli, '_gemini_dock_readiness', mock.MagicMock(return_value={
            'gemini_exe': '', 'primary_running': False, 'mounted_folders': [],
            'mcp_registered': False, 'mcp_config_file': str(self.tmp / 'mcp_config.json'),
        }))
        _patch_attr(dock_uia.GeminiDockDriver, 'is_folder_mounted', mock.MagicMock(return_value=False))
        if not self._allow_real_helper:
            def _blocked_run_helper(*_args, **_kwargs):
                raise AssertionError(
                    'Unmocked GeminiDockDriver._run_helper() in IsolatedBusTestCase; '
                    'mock _run_helper or inherit CompiledHelperCase'
                )

            _patch_attr(dock_uia.GeminiDockDriver, '_run_helper', _blocked_run_helper)


_TEMPLATE_DB_LOCK = threading.Lock()
_TEMPLATE_DB_PATH: Path | None = None


def seed_bus_db(dest: Path) -> None:
    """Copy a pre-initialized empty real SQLite WAL BusDB so tests skip repeated schema DDL."""
    global _TEMPLATE_DB_PATH
    with _TEMPLATE_DB_LOCK:
        if _TEMPLATE_DB_PATH is None or not _TEMPLATE_DB_PATH.is_file():
            tmpl_dir = make_shared_temp_dir('dbtmpl_')
            tmpl_path = tmpl_dir / 'bus.db'
            try:
                with db.BusDB(tmpl_path):
                    pass
            except BaseException:
                rmtree_safe(tmpl_dir)
                raise
            _register_shared_cleanup_dir(tmpl_dir)
            _TEMPLATE_DB_PATH = tmpl_path
        src = _TEMPLATE_DB_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)


_SHARED_GEMINI_EXE_LOCK = threading.Lock()
_SHARED_GEMINI_EXE: Path | None = None


def shared_dummy_gemini_exe() -> Path:
    """Provide one per-process private copy of python.exe named Gemini.exe for WMI watchdog tests."""
    global _SHARED_GEMINI_EXE
    with _SHARED_GEMINI_EXE_LOCK:
        if _SHARED_GEMINI_EXE is not None and _SHARED_GEMINI_EXE.is_file():
            return _SHARED_GEMINI_EXE
        rt_dir = make_shared_temp_dir('gemrt_')
        try:
            launcher_python(rt_dir / 'rt')
            exe = rt_dir / 'rt' / 'Gemini.exe'
            (rt_dir / 'rt' / 'python.exe').rename(exe)
        except BaseException:
            rmtree_safe(rt_dir)
            raise
        _register_shared_cleanup_dir(rt_dir)
        _SHARED_GEMINI_EXE = exe
        return exe


def launcher_python(directory: Path) -> str:
    """Give where.exe a local, enumerable interpreter even on restricted desktops."""
    directory.mkdir(parents=True)
    home = Path(sys.executable).parent
    shutil.copyfile(sys.executable, directory / 'python.exe')
    for dll in home.glob('*.dll'):
        shutil.copyfile(dll, directory / dll.name)
    (directory / 'pyvenv.cfg').write_text(f'home = {home}\n', encoding='utf-8')
    return os.pathsep.join((str(directory), str(Path(CMD).parent)))


class PollClock:
    def __init__(self, case):
        self.now = 100.0
        clock = case.enterContext(mock.patch.object(dock, 'time', wraps=time))
        clock.monotonic.side_effect = lambda: self.now
        case.enterContext(mock.patch.object(dock._CombinedCancelEvent, 'wait', self.wait))
        case.enterContext(mock.patch.object(dock.GeminiDockService, '_DISK_POLL_INTERVAL', 0.05))

    def wait(self, seconds):
        self.now += seconds
        return False


class FakeFastSubmitDriver:
    """A primary desktop with independently controllable file and UIA replies."""

    def __init__(self):
        self.alive = True
        self.pid = 1234
        self.current_model = 'auto'
        self.needs_login = self.needs_approval = self.busy = False
        self.is_primary_cloaked = False
        self.calls = []
        self._conv_seq = 0
        self.conversations = {}
        self.wait_started = threading.Event()
        self.stop_called = threading.Event()
        self.mounted = True
        self.fast_submits: list[dict] = []
        self.inspect_conv_calls: list[str] = []
        self.stop_conv_calls: list[str] = []
        self.next_inspect_conv: dict[str, dict] = {}
        self.next_fast_submit_result: dict | None = None
        self.last_replies: dict[str, str] = {}
        self.on_fast_submit = None
        self._lock = threading.Lock()

    def ensure_running(
        self, visible: bool = False, *, cancel_event: threading.Event | None = None, deadline: float | None = None,
    ) -> dict:
        if cancel_event is not None and cancel_event.is_set():
            return {'ok': False, 'cancelled': True, 'error': 'cancelled'}
        self.calls.append(('ensure_running', visible))
        return {'ok': self.alive, **self.inspect_state()}

    def inspect_state(self) -> dict:
        return {
            'alive': self.alive, 'pid': self.pid, 'busy': self.busy,
            'logged_in': not self.needs_login, 'needs_login': self.needs_login,
            'needs_approval': self.needs_approval, 'approval_buttons': [],
            'modal_blocked': False, 'modal_buttons': [],
            'has_doc': True, 'iconic': False, 'has_input': True, 'has_send': True,
            'input_has_draft': False, 'input_draft_len': 0, 'controls_summary': {},
            'url': '', 'conversation_id': '',
            'current_model': self.current_model, 'ui_mode': 'task',
        }

    def diagnose_uia(self, timeout: float = 15.0) -> dict:
        return {
            'ok': self.alive, **self.inspect_state(),
            'window_visible': self.alive, 'model_label': self.current_model,
            'landmarks': {}, 'doc_candidates': [],
        }

    @contextmanager
    def temporary_primary_cloak(self, *, lease_seconds=None, deadline=None):
        self.is_primary_cloaked = True
        try:
            yield {'ok': True}
        finally:
            self.is_primary_cloaked = False

    def emergency_uncloak_primary(self, *, force=False, deadline=None):
        self.calls.append(('emergency_uncloak_primary', force))
        recovered = self.is_primary_cloaked
        self.is_primary_cloaked = False
        return {'ok': True, 'recovered': recovered}

    def list_mounted_folders(self):
        return []

    def is_folder_mounted(self, cwd: Path | str) -> bool:
        self.wait_started.set()
        return self.mounted

    def fast_submit_task(
        self,
        text: str,
        *,
        new_conversation: bool = True,
        conversation_id: str = '',
        model: str = 'neon',
        return_to_original: bool = True,
        cwd: Path | str | None = None,
        pointer_text: str = '',
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> dict:
        if cancel_event is not None and cancel_event.is_set():
            return {'ok': False, 'submitted': False, 'cancelled': True, 'error': 'cancelled'}
        if not isinstance(text, str) or not text.strip():
            return {'ok': False, 'submitted': False, 'error': 'empty_message'}
        if not new_conversation and (not isinstance(conversation_id, str) or not conversation_id.strip()):
            return {'ok': False, 'submitted': False, 'error': 'invalid_conversation_id'}
        if pointer_text and self.mounted:
            text = pointer_text
        self.calls.append(('fast_submit_task', text, new_conversation, conversation_id, model))
        if self.next_fast_submit_result is not None:
            res = dict(self.next_fast_submit_result)
            self.next_fast_submit_result = None
            return res
        if self.needs_login:
            return {'ok': False, 'needs_login': True, 'error': 'needs_login', 'message': 'Login required.'}
        if self.needs_approval:
            return {'ok': False, 'needs_approval': True, 'error': 'needs_approval', 'approval_buttons': ['跳过', '允许']}
        if self.busy:
            return {'ok': False, 'error': 'dock_busy', 'message': 'Primary Gemini is busy.'}
        with self._lock:
            self.current_model = model
            if new_conversation or not conversation_id:
                self._conv_seq += 1
                conv_id = f'fastconv{self._conv_seq:04d}'
                self.conversations[conv_id] = []
                base_reply = ''
                base_resp_count = 0
            else:
                conv_id = conversation_id
                self.conversations.setdefault(conv_id, [])
                base_reply = self.last_replies.get(conv_id, '')
                base_resp_count = len(self.conversations[conv_id])
            self.conversations[conv_id].append(text)
            url = f'https://gemini.google.com/app/{conv_id}'
            result_path = None
            prompt_path = None
            for token in text.split('`'):
                if token.endswith('result.md'):
                    result_path = Path(token)
                elif token.endswith('prompt.md'):
                    prompt_path = Path(token)
            rec = {
                'conv_id': conv_id,
                'url': url,
                'text': text,
                'model': model,
                'new_conversation': new_conversation,
                'prompt_path': prompt_path,
                'result_path': result_path,
            }
            self.fast_submits.append(rec)
        if self.on_fast_submit is not None:
            self.on_fast_submit(rec)
        cancelled = cancel_event is not None and cancel_event.is_set()
        return {
            'ok': not cancelled, 'submitted': True,
            'url': url,
            'conversation_id': conv_id,
            'model': model or 'neon',
            'ui_mode': 'task',
            'baseline_reply': base_reply,
            'baseline_resp_count': base_resp_count,
            'baseline_response_action_count': base_resp_count,
            'orig_conversation_id': '',
            'borrow_seconds': 0.125,
            'needs_login': False,
            'needs_approval': False,
            'error': 'cancelled' if cancelled else '',
            'message': '',
        }

    def inspect_conversation(
        self, conversation_id: str, *, return_to_original: bool = True,
        cancel_event: threading.Event | None = None, deadline: float | None = None,
    ) -> dict:
        if cancel_event is not None and cancel_event.is_set():
            return {'ok': False, 'cancelled': True, 'error': 'cancelled', 'conversation_id': conversation_id, 'url': ''}
        self.calls.append(('inspect_conversation', conversation_id, bool(return_to_original)))
        self.inspect_conv_calls.append(conversation_id)
        if conversation_id in self.next_inspect_conv:
            res = dict(self.next_inspect_conv[conversation_id])
        elif '*' in self.next_inspect_conv:
            res = dict(self.next_inspect_conv['*'])
        else:
            res = {'ok': True, 'busy': True, 'needs_login': False, 'needs_approval': False, 'last_reply': ''}
        res.setdefault('conversation_id', conversation_id)
        res.setdefault('url', f'https://gemini.google.com/app/{conversation_id}')
        return res

    def stop_conversation(
        self, conversation_id: str, *, return_to_original: bool = True,
        cancel_event: threading.Event | None = None, deadline: float | None = None,
    ) -> dict:
        if cancel_event is not None and cancel_event.is_set():
            return {'ok': False, 'stopped': False, 'cancelled': True, 'error': 'cancelled',
                    'conversation_id': conversation_id, 'url': ''}
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            return {'ok': False, 'stopped': False, 'error': 'invalid_conversation_id',
                    'conversation_id': '', 'url': ''}
        self.calls.append(('stop_conversation', conversation_id, bool(return_to_original)))
        self.stop_conv_calls.append(conversation_id)
        self.stop_called.set()
        return {
            'ok': True,
            'stopped': True,
            'conversation_id': conversation_id,
            'url': f'https://gemini.google.com/app/{conversation_id}',
        }


class MCPCase(IsolatedBusTestCase):
    @contextmanager
    def _mcp_pipe(self, service, release=None, *, framing='jsonl'):
        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        with (
            os.fdopen(r_in, 'rb', buffering=0) as in_f,
            os.fdopen(w_out, 'wb', buffering=0) as out_f,
            os.fdopen(w_in, 'wb', buffering=0) as client_w,
            os.fdopen(r_out, 'rb', buffering=0) as client_r,
        ):
            srv = mcp_mod.MCPServer(service=service, stdin=in_f, stdout=out_f, stderr=io.StringIO())
            rc = []
            thread = threading.Thread(target=lambda: rc.append(srv.serve_forever()), daemon=True)
            thread.start()

            def send(obj):
                raw = (obj if isinstance(obj, str) else json.dumps(obj)).encode('utf-8')
                if framing == 'lsp':
                    client_w.write(f'Content-Length: {len(raw)}\r\n\r\n'.encode('ascii') + raw)
                else:
                    client_w.write(raw + b'\n')

            def receive(timeout=5.0):
                if framing == 'jsonl':
                    return read_json_line(client_r, timeout)
                return read_lsp_message(client_r, timeout)

            try:
                yield srv, send, receive, client_r, thread
            finally:
                if release is not None:
                    release.set()
                client_w.close()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), 'MCP server did not exit')
                self.assertEqual(rc, [0])


def _dummy_window_main():
    """Runs only in the private Python child. Keep the GUI thread pumping during helper calls."""
    import ctypes as ct
    from ctypes import wintypes as wt
    import json
    import os
    import threading

    user = ct.WinDLL('user32', use_last_error=True)
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    wndproc = ct.WINFUNCTYPE(ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class WindowClass(ct.Structure):
        _fields_ = [
            ('style', wt.UINT), ('proc', wndproc), ('class_extra', ct.c_int), ('window_extra', ct.c_int),
            ('instance', wt.HINSTANCE), ('icon', wt.HANDLE), ('cursor', wt.HANDLE), ('background', wt.HANDLE),
            ('menu', wt.LPCWSTR), ('name', wt.LPCWSTR),
        ]

    class Placement(ct.Structure):
        _fields_ = [
            ('length', wt.UINT), ('flags', wt.UINT), ('show', wt.UINT),
            ('min_pos', wt.POINT), ('max_pos', wt.POINT), ('normal', wt.RECT),
        ]

    def bind(fn, result, *args):
        fn.restype, fn.argtypes = result, args
        return fn

    def check(ok):
        if not ok:
            raise ct.WinError(ct.get_last_error())
        return ok

    bind(kernel.GetModuleHandleW, wt.HINSTANCE, wt.LPCWSTR)
    bind(user.DefWindowProcW, ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    bind(user.PostQuitMessage, None, ct.c_int)
    bind(user.RegisterClassW, wt.WORD, ct.POINTER(WindowClass))
    bind(user.CreateWindowExW, wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
         ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID)
    bind(user.ShowWindow, wt.BOOL, wt.HWND, ct.c_int)
    bind(user.SetWindowPos, wt.BOOL, wt.HWND, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.UINT)
    bind(user.GetWindowLongW, wt.LONG, wt.HWND, ct.c_int)
    bind(user.GetLayeredWindowAttributes, wt.BOOL, wt.HWND, ct.POINTER(wt.DWORD),
         ct.POINTER(ct.c_ubyte), ct.POINTER(wt.DWORD))
    bind(user.GetWindowPlacement, wt.BOOL, wt.HWND, ct.POINTER(Placement))
    bind(user.SetWindowPlacement, wt.BOOL, wt.HWND, ct.POINTER(Placement))
    bind(user.GetForegroundWindow, wt.HWND)
    bind(user.IsWindowVisible, wt.BOOL, wt.HWND)
    bind(user.IsIconic, wt.BOOL, wt.HWND)
    bind(user.PostMessageW, wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    bind(user.GetMessageW, ct.c_int, ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
    bind(user.TranslateMessage, wt.BOOL, ct.POINTER(wt.MSG))
    bind(user.DispatchMessageW, ct.c_ssize_t, ct.POINTER(wt.MSG))

    @wndproc
    def window_proc(hwnd, msg, wp, lp):
        if msg == 2:  # WM_DESTROY
            user.PostQuitMessage(0)
            return 0
        return user.DefWindowProcW(hwnd, msg, wp, lp)

    instance = check(kernel.GetModuleHandleW(None))
    name = 'Chrome_WidgetWin_1'
    wc = WindowClass(proc=window_proc, instance=instance, name=name)
    check(user.RegisterClassW(ct.byref(wc)))
    hwnd = check(user.CreateWindowExW(0x40000, name, 'Gemini Dummy Test Window', 0x00CF0000,
                                      -20000, -20000, 820, 620, None, None, instance, None))
    no_activate = 0x0001 | 0x0002 | 0x0010  # SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
    user.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
    check(user.SetWindowPos(hwnd, 1, 0, 0, 0, 0, no_activate))  # HWND_BOTTOM

    def placement():
        wp = Placement(length=ct.sizeof(Placement))
        check(user.GetWindowPlacement(hwnd, ct.byref(wp)))
        return wp

    def snapshot():
        ex = user.GetWindowLongW(hwnd, -20) & 0xffffffff  # GWL_EXSTYLE
        alpha, color, flags = ct.c_ubyte(255), wt.DWORD(), wt.DWORD()
        if ex & 0x80000:
            check(user.GetLayeredWindowAttributes(hwnd, ct.byref(color), ct.byref(alpha), ct.byref(flags)))
            if not flags.value & 2:  # LWA_ALPHA
                alpha.value = 255
        wp = placement()
        print(json.dumps(dict(hwnd=hwnd, pid=os.getpid(), visible=bool(user.IsWindowVisible(hwnd)),
                              iconic=bool(user.IsIconic(hwnd)), foreground=user.GetForegroundWindow() == hwnd,
                              width=wp.normal.right - wp.normal.left, height=wp.normal.bottom - wp.normal.top,
                              ex_style=ex, alpha=alpha.value, placement_flags=wp.flags, show_cmd=wp.show)), flush=True)

    commands = [b'snapshot', b'iconic', b'hidden', b'topmost']
    wm_app = 0x8000

    def read_commands():
        # Unbuffered reads allow WM_CLOSE to exit even while stdin is open.
        line = b''
        while chunk := os.read(0, 1):
            if chunk == b'\n':
                cmd = line.strip()
                line = b''
                if cmd in commands:
                    user.PostMessageW(hwnd, wm_app, commands.index(cmd), 0)
            else:
                line += chunk
        user.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE on parent EOF

    threading.Thread(target=read_commands, daemon=True).start()
    msg = wt.MSG()
    while True:
        rc = user.GetMessageW(ct.byref(msg), None, 0, 0)
        if rc == -1:
            raise ct.WinError(ct.get_last_error())
        if rc == 0:
            return
        if msg.message == wm_app and msg.hWnd == hwnd:
            command = commands[msg.wParam]
            if command == b'iconic':
                wp = placement()
                wp.flags |= 2  # WPF_RESTORETOMAXIMIZED
                wp.show = 7  # SW_SHOWMINNOACTIVE
                check(user.SetWindowPlacement(hwnd, ct.byref(wp)))
            elif command == b'hidden':
                user.ShowWindow(hwnd, 0)  # SW_HIDE
            elif command == b'topmost':
                check(user.SetWindowPos(hwnd, -1, 0, 0, 0, 0, no_activate))  # HWND_TOPMOST
            snapshot()
        else:
            user.TranslateMessage(ct.byref(msg))
            user.DispatchMessageW(ct.byref(msg))


def _dummy_window_pool_main():
    """Reusable GUI host for private dummy windows. Creates/destroys fresh Win32 HWNDs on command."""
    import ctypes as ct
    from ctypes import wintypes as wt
    import json
    import os
    import threading

    user = ct.WinDLL('user32', use_last_error=True)
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    wndproc = ct.WINFUNCTYPE(ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class WindowClass(ct.Structure):
        _fields_ = [
            ('style', wt.UINT), ('proc', wndproc), ('class_extra', ct.c_int), ('window_extra', ct.c_int),
            ('instance', wt.HINSTANCE), ('icon', wt.HANDLE), ('cursor', wt.HANDLE), ('background', wt.HANDLE),
            ('menu', wt.LPCWSTR), ('name', wt.LPCWSTR),
        ]

    class Placement(ct.Structure):
        _fields_ = [
            ('length', wt.UINT), ('flags', wt.UINT), ('show', wt.UINT),
            ('min_pos', wt.POINT), ('max_pos', wt.POINT), ('normal', wt.RECT),
        ]

    def bind(fn, result, *args):
        fn.restype, fn.argtypes = result, args
        return fn

    def check(ok):
        if not ok:
            raise ct.WinError(ct.get_last_error())
        return ok

    bind(kernel.GetModuleHandleW, wt.HINSTANCE, wt.LPCWSTR)
    bind(kernel.GetCurrentThreadId, wt.DWORD)
    bind(user.DefWindowProcW, ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
    bind(user.PostQuitMessage, None, ct.c_int)
    bind(user.RegisterClassW, wt.WORD, ct.POINTER(WindowClass))
    bind(user.CreateWindowExW, wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
         ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID)
    bind(user.DestroyWindow, wt.BOOL, wt.HWND)
    bind(user.ShowWindow, wt.BOOL, wt.HWND, ct.c_int)
    bind(user.SetWindowPos, wt.BOOL, wt.HWND, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.UINT)
    bind(user.GetWindowLongW, wt.LONG, wt.HWND, ct.c_int)
    bind(user.GetLayeredWindowAttributes, wt.BOOL, wt.HWND, ct.POINTER(wt.DWORD),
         ct.POINTER(ct.c_ubyte), ct.POINTER(wt.DWORD))
    bind(user.GetWindowPlacement, wt.BOOL, wt.HWND, ct.POINTER(Placement))
    bind(user.SetWindowPlacement, wt.BOOL, wt.HWND, ct.POINTER(Placement))
    bind(user.GetForegroundWindow, wt.HWND)
    bind(user.IsWindowVisible, wt.BOOL, wt.HWND)
    bind(user.IsIconic, wt.BOOL, wt.HWND)
    bind(user.PostThreadMessageW, wt.BOOL, wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM)
    bind(user.PeekMessageW, wt.BOOL, ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
    bind(user.GetMessageW, ct.c_int, ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
    bind(user.TranslateMessage, wt.BOOL, ct.POINTER(wt.MSG))
    bind(user.DispatchMessageW, ct.c_ssize_t, ct.POINTER(wt.MSG))

    @wndproc
    def window_proc(hwnd, msg, wp, lp):
        return user.DefWindowProcW(hwnd, msg, wp, lp)

    instance = check(kernel.GetModuleHandleW(None))
    name = 'Chrome_WidgetWin_1'
    wc = WindowClass(proc=window_proc, instance=instance, name=name)
    check(user.RegisterClassW(ct.byref(wc)))
    no_activate = 0x0001 | 0x0002 | 0x0010  # SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
    main_tid = kernel.GetCurrentThreadId()
    msg = wt.MSG()
    # Ensure thread message queue exists before reader thread posts thread messages.
    user.PeekMessageW(ct.byref(msg), None, 0x0400, 0x0400, 0)

    active_hwnd = None

    def placement(h):
        wp = Placement(length=ct.sizeof(Placement))
        check(user.GetWindowPlacement(h, ct.byref(wp)))
        return wp

    def snapshot(h):
        ex = user.GetWindowLongW(h, -20) & 0xffffffff
        alpha, color, flags = ct.c_ubyte(255), wt.DWORD(), wt.DWORD()
        if ex & 0x80000:
            check(user.GetLayeredWindowAttributes(h, ct.byref(color), ct.byref(alpha), ct.byref(flags)))
            if not flags.value & 2:
                alpha.value = 255
        wp = placement(h)
        print(json.dumps(dict(hwnd=h, pid=os.getpid(), visible=bool(user.IsWindowVisible(h)),
                              iconic=bool(user.IsIconic(h)), foreground=user.GetForegroundWindow() == h,
                              width=wp.normal.right - wp.normal.left, height=wp.normal.bottom - wp.normal.top,
                              ex_style=ex, alpha=alpha.value, placement_flags=wp.flags, show_cmd=wp.show)), flush=True)

    commands = [b'create', b'snapshot', b'iconic', b'hidden', b'topmost', b'destroy', b'quit']
    wm_app = 0x8000

    def read_commands():
        line = b''
        while chunk := os.read(0, 1):
            if chunk == b'\n':
                cmd = line.strip()
                line = b''
                if cmd in commands:
                    user.PostThreadMessageW(main_tid, wm_app, commands.index(cmd), 0)
            else:
                line += chunk
        user.PostThreadMessageW(main_tid, wm_app, commands.index(b'quit'), 0)

    threading.Thread(target=read_commands, daemon=True).start()
    while True:
        rc = user.GetMessageW(ct.byref(msg), None, 0, 0)
        if rc == -1:
            raise ct.WinError(ct.get_last_error())
        if rc == 0:
            return
        if msg.message == wm_app and not msg.hWnd and 0 <= msg.wParam < len(commands):
            command = commands[msg.wParam]
            if command == b'create':
                if active_hwnd:
                    user.DestroyWindow(active_hwnd)
                    active_hwnd = None
                active_hwnd = check(user.CreateWindowExW(
                    0x40000, name, 'Gemini Dummy Test Window', 0x00CF0000,
                    -20000, -20000, 820, 620, None, None, instance, None,
                ))
                user.ShowWindow(active_hwnd, 4)  # SW_SHOWNOACTIVATE
                check(user.SetWindowPos(active_hwnd, 1, 0, 0, 0, 0, no_activate))  # HWND_BOTTOM
                snapshot(active_hwnd)
            elif command == b'destroy':
                if active_hwnd:
                    user.DestroyWindow(active_hwnd)
                    active_hwnd = None
                print('{"destroyed":true}', flush=True)
            elif command == b'quit':
                if active_hwnd:
                    user.DestroyWindow(active_hwnd)
                    active_hwnd = None
                user.PostQuitMessage(0)
            else:
                if command == b'iconic':
                    wp = placement(active_hwnd)
                    wp.flags |= 2  # WPF_RESTORETOMAXIMIZED
                    wp.show = 7  # SW_SHOWMINNOACTIVE
                    check(user.SetWindowPlacement(active_hwnd, ct.byref(wp)))
                elif command == b'hidden':
                    user.ShowWindow(active_hwnd, 0)  # SW_HIDE
                elif command == b'topmost':
                    check(user.SetWindowPos(active_hwnd, -1, 0, 0, 0, 0, no_activate))  # HWND_TOPMOST
                snapshot(active_hwnd)
        else:
            user.TranslateMessage(ct.byref(msg))
            user.DispatchMessageW(ct.byref(msg))


_SHARED_CLEANUP_LOCK = threading.Lock()
_SHARED_CLEANUP_DIRS: list[Path] = []
_SHARED_ATEXIT_REGISTERED = False
_SHARED_WORKER_JOB = None
_CREATE_KILL_JOB = executor.create_kill_job
_WORKER_STDERR_DIR: Path | None = None
_WORKER_STDERR_SEQ = 0
_PROC_STDERR_FILES: dict[int, tuple[object, Path]] = {}

_DUMMY_POOL_LOCK = threading.Lock()
_DUMMY_POOL_FREE: list[subprocess.Popen] = []
_DUMMY_POOL_ALL: list[subprocess.Popen] = []
_DUMMY_POOL_CODE: str | None = None


def _assign_to_shared_job(proc: subprocess.Popen) -> None:
    global _SHARED_WORKER_JOB
    if os.name != 'nt' or not getattr(proc, '_handle', None):
        return
    with _SHARED_CLEANUP_LOCK:
        if _SHARED_WORKER_JOB is None:
            with suppress(Exception):
                _SHARED_WORKER_JOB = _CREATE_KILL_JOB()
        job = _SHARED_WORKER_JOB
    if job is not None:
        with suppress(Exception):
            job.assign(int(proc._handle))


def _cleanup_all_shared_resources() -> None:
    """Single deterministic teardown order: close workers/CLR and job first, then delete temp dirs."""
    global _SHARED_WORKER_JOB
    _close_dummy_pool()
    _close_ps_reflection()
    with _SHARED_CLEANUP_LOCK:
        job = _SHARED_WORKER_JOB
        _SHARED_WORKER_JOB = None
        dirs = list(_SHARED_CLEANUP_DIRS)
        _SHARED_CLEANUP_DIRS.clear()
    if job is not None:
        with suppress(Exception):
            job.close()
    for directory in reversed(dirs):
        with suppress(OSError):
            if directory.exists():
                rmtree_safe(directory)


def _register_shared_cleanup_dir(directory: Path | None = None) -> None:
    global _SHARED_ATEXIT_REGISTERED
    with _SHARED_CLEANUP_LOCK:
        if directory is not None and directory not in _SHARED_CLEANUP_DIRS:
            _SHARED_CLEANUP_DIRS.append(directory)
        if not _SHARED_ATEXIT_REGISTERED:
            atexit.register(_cleanup_all_shared_resources)
            _SHARED_ATEXIT_REGISTERED = True


def _open_worker_stderr(prefix: str) -> tuple[object, Path]:
    global _WORKER_STDERR_DIR, _WORKER_STDERR_SEQ
    with _SHARED_CLEANUP_LOCK:
        if _WORKER_STDERR_DIR is None or not _WORKER_STDERR_DIR.exists():
            _WORKER_STDERR_DIR = make_shared_temp_dir('werr_')
            if _WORKER_STDERR_DIR not in _SHARED_CLEANUP_DIRS:
                _SHARED_CLEANUP_DIRS.append(_WORKER_STDERR_DIR)
        _WORKER_STDERR_SEQ += 1
        err_path = _WORKER_STDERR_DIR / f'{prefix}_{_WORKER_STDERR_SEQ}.stderr.log'
    _register_shared_cleanup_dir()
    return err_path.open('w+b'), err_path


def _read_stderr_tail(fh, max_bytes: int = 16384) -> bytes:
    with suppress(OSError, ValueError):
        fh.flush()
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - max_bytes), os.SEEK_SET)
        return fh.read(max_bytes) or b''
    return b''


def _terminate_and_close_proc(
    proc: subprocess.Popen, *, force_kill: bool = False, wait_timeout: float = 2.0, read_stderr: bool = False,
) -> bytes:
    """Consistently terminate, reap, optionally read stderr tail, and close all stdio handles."""
    with suppress(OSError):
        if proc.stdin:
            proc.stdin.close()
    if proc.poll() is None:
        if force_kill:
            with suppress(Exception):
                proc.kill()
            with suppress(Exception):
                proc.wait(timeout=wait_timeout)
        else:
            try:
                proc.wait(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                with suppress(Exception):
                    proc.kill()
                with suppress(Exception):
                    proc.wait(timeout=2)
    err_bytes = b''
    stderr_entry = _PROC_STDERR_FILES.pop(id(proc), None)
    if stderr_entry is not None:
        err_fh, err_path = stderr_entry
        if read_stderr:
            err_bytes = _read_stderr_tail(err_fh)
        with suppress(OSError):
            err_fh.close()
        with suppress(OSError):
            err_path.unlink(missing_ok=True)
    elif read_stderr and proc.stderr and proc.poll() is not None:
        with suppress(OSError, ValueError):
            err_bytes = proc.stderr.read() or b''
    # Close stdout only after process has exited so any timed-out reader thread unblocks on EOF first.
    for stream in (proc.stdout, proc.stderr):
        with suppress(OSError):
            if stream:
                stream.close()
    return err_bytes


def _close_dummy_pool() -> None:
    with _DUMMY_POOL_LOCK:
        procs = list(_DUMMY_POOL_ALL)
        _DUMMY_POOL_ALL.clear()
        _DUMMY_POOL_FREE.clear()
    for proc in procs:
        with suppress(OSError):
            if proc.stdin:
                proc.stdin.close()
    for proc in procs:
        _terminate_and_close_proc(proc, force_kill=False, wait_timeout=3.0)


def _spawn_dummy_pool_proc(env: dict[str, str] | None = None) -> subprocess.Popen:
    global _DUMMY_POOL_CODE
    if _DUMMY_POOL_CODE is None:
        _DUMMY_POOL_CODE = inspect.getsource(_dummy_window_pool_main) + '\n_dummy_window_pool_main()\n'
    proc_env = dict(env if env is not None else _BASE_ENV)
    err_fh, err_path = _open_worker_stderr('dummy_pool')
    try:
        proc = subprocess.Popen(
            [sys.executable, '-I', '-B', '-X', 'utf8', '-c', _DUMMY_POOL_CODE],
            cwd=REPO_ROOT,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err_fh,
            env=proc_env,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except BaseException:
        with suppress(OSError):
            err_fh.close()
        with suppress(OSError):
            err_path.unlink(missing_ok=True)
        raise
    _assign_to_shared_job(proc)
    _PROC_STDERR_FILES[id(proc)] = (err_fh, err_path)
    _DUMMY_POOL_ALL.append(proc)
    _register_shared_cleanup_dir()
    return proc


def _acquire_dummy_pool_procs(count: int) -> list[subprocess.Popen]:
    acquired: list[subprocess.Popen] = []
    dead: list[subprocess.Popen] = []
    with _DUMMY_POOL_LOCK:
        while len(acquired) < count and _DUMMY_POOL_FREE:
            proc = _DUMMY_POOL_FREE.pop()
            if proc.poll() is None:
                acquired.append(proc)
            else:
                with suppress(ValueError):
                    _DUMMY_POOL_ALL.remove(proc)
                dead.append(proc)
        while len(acquired) < count:
            acquired.append(_spawn_dummy_pool_proc(env=_BASE_ENV))
    for proc in dead:
        _terminate_and_close_proc(proc, force_kill=True)
    return acquired


def _release_dummy_pool_proc(proc: subprocess.Popen, healthy: bool, *, read_stderr: bool = False) -> bytes:
    if healthy and proc.poll() is None:
        with _DUMMY_POOL_LOCK:
            if proc in _DUMMY_POOL_ALL:
                _DUMMY_POOL_FREE.append(proc)
                return b''
    with _DUMMY_POOL_LOCK:
        with suppress(ValueError):
            _DUMMY_POOL_ALL.remove(proc)
        with suppress(ValueError):
            _DUMMY_POOL_FREE.remove(proc)
    return _terminate_and_close_proc(proc, force_kill=not healthy, wait_timeout=2.0, read_stderr=read_stderr)


_COMPILED_HELPER_CACHE_LOCK = threading.Lock()
_COMPILED_HELPER_CACHE: tuple[str, Path, Path, Path] | None = None


def _shared_helper_cache_key() -> str:
    digest_fn = getattr(dock_uia, '_current_helper_digest', None)
    if callable(digest_fn):
        with suppress(OSError, ValueError):
            return str(digest_fn())
    return hashlib.sha256(dock_uia._HELPER_CS.encode('utf-8')).hexdigest()


def _get_shared_compiled_helper() -> tuple[Path, Path, Path]:
    """Compile the shared C# helper on demand (once per process) inside a KILL_ON_JOB_CLOSE Job Object."""
    global _COMPILED_HELPER_CACHE
    cs_digest = _shared_helper_cache_key()
    with _COMPILED_HELPER_CACHE_LOCK:
        if (_COMPILED_HELPER_CACHE is not None and _COMPILED_HELPER_CACHE[0] == cs_digest
                and _COMPILED_HELPER_CACHE[2].is_file() and _COMPILED_HELPER_CACHE[3].is_file()):
            return _COMPILED_HELPER_CACHE[1], _COMPILED_HELPER_CACHE[2], _COMPILED_HELPER_CACHE[3]
        shared_dir = make_shared_temp_dir('uia_')
        code = (
            'import json, sys\n'
            'from pathlib import Path\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'from gemini_bus import dock_uia\n'
            'exe, _sha = dock_uia._ensure_compiled_helper(Path(sys.argv[2]))\n'
            'print(json.dumps({"exe": str(exe), "sha": str(exe.with_suffix(".sha256"))}), flush=True)\n'
        )
        child_env = {**_BASE_ENV, 'TEMP': str(shared_dir), 'TMP': str(shared_dir)}
        job = executor.create_kill_job() if os.name == 'nt' else None
        proc: subprocess.Popen | None = None
        try:
            proc = subprocess.Popen(
                [sys.executable, '-I', '-B', '-X', 'utf8', '-c', code, str(REPO_ROOT), str(shared_dir)],
                cwd=REPO_ROOT,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=child_env, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if job is not None and getattr(proc, '_handle', None):
                job.assign(int(proc._handle))
            out, err = proc.communicate(timeout=40)
            if proc.returncode != 0:
                raise RuntimeError(
                    f'Shared helper compile failed (rc={proc.returncode}): '
                    f'{err.decode("utf-8", errors="replace").strip()}'
                )
            info = json.loads(out.decode('utf-8').strip())
            exe_path = Path(info['exe'])
            sha_path = Path(info['sha'])
            if not (exe_path.is_file() and sha_path.is_file()):
                raise RuntimeError(f'Shared helper output missing: {info!r}')
        except BaseException:
            if job is not None:
                with suppress(Exception):
                    job.terminate()
            if proc is not None:
                _terminate_and_close_proc(proc, force_kill=True)
            with suppress(OSError):
                if shared_dir.exists():
                    rmtree_safe(shared_dir)
            raise
        finally:
            if proc is not None:
                for stream in (proc.stdout, proc.stderr):
                    with suppress(OSError):
                        if stream:
                            stream.close()
            if job is not None:
                with suppress(Exception):
                    job.close()

        _register_shared_cleanup_dir(shared_dir)
        _COMPILED_HELPER_CACHE = (cs_digest, shared_dir, exe_path, sha_path)
        return shared_dir, exe_path, sha_path


_PS_REFLECTION_LOCK = threading.Lock()
_PS_REFLECTION_PROC: tuple[str, subprocess.Popen] | None = None


def _close_ps_reflection() -> None:
    global _PS_REFLECTION_PROC
    with _PS_REFLECTION_LOCK:
        entry = _PS_REFLECTION_PROC
        _PS_REFLECTION_PROC = None
    if entry is None:
        return
    _terminate_and_close_proc(entry[1], force_kill=False, wait_timeout=3.0)


_PS_REFLECTION_LOOP_B64 = base64.b64encode((
    "$ErrorActionPreference = 'Stop'\n"
    "[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)\n"
    "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n"
    "$__origCwd = (Get-Location).Path\n"
    "$__asm = [Reflection.Assembly]::LoadFile($env:HELPER)\n"
    "$__type = $__asm.GetType('GeminiDockUiaHelper')\n"
    "while (($__line = [Console]::In.ReadLine()) -ne $null) {\n"
    "    if (-not $__line) { continue }\n"
    "    $__req = ConvertFrom-Json $__line\n"
    "    $__saved = @{}\n"
    "    try {\n"
    "        if ($__req.env) {\n"
    "            foreach ($__p in $__req.env.PSObject.Properties) {\n"
    "                $__k = $__p.Name\n"
    "                $__saved[$__k] = [Environment]::GetEnvironmentVariable($__k, 'Process')\n"
    "                [Environment]::SetEnvironmentVariable($__k, [string]$__p.Value, 'Process')\n"
    "            }\n"
    "        }\n"
    "        $__code = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($__req.code))\n"
    "        $__sb = [ScriptBlock]::Create($__code)\n"
    "        $__res = (& $__sb | Out-String).Trim()\n"
    "        $__resp = ConvertTo-Json -InputObject @{ ok = $true; out = $__res } -Compress\n"
    "    } catch {\n"
    "        $__resp = ConvertTo-Json -InputObject @{ ok = $false; err = ($_ | Out-String) } -Compress\n"
    "    } finally {\n"
    "        foreach ($__k in $__saved.Keys) {\n"
    "            [Environment]::SetEnvironmentVariable($__k, $__saved[$__k], 'Process')\n"
    "        }\n"
    "        if ($__type) {\n"
    "            $__bf = [Reflection.BindingFlags]'Static,NonPublic,Public'\n"
    "            foreach ($__reset in @(\n"
    "                @('_cmdSw', $null),\n"
    "                @('_cmdBudgetMs', [long]0),\n"
    "                @('_cloakHwnd', [IntPtr]::Zero),\n"
    "                @('_cloakPrevFg', [IntPtr]::Zero),\n"
    "                @('_cloakPids', $null),\n"
    "                @('_cloakFgLocked', $false)\n"
    "            )) {\n"
    "                $__f = $__type.GetField($__reset[0], $__bf)\n"
    "                if ($__f) { try { $__f.SetValue($null, $__reset[1]) } catch {} }\n"
    "            }\n"
    "        }\n"
    "        try { Set-Location -LiteralPath $__origCwd } catch {}\n"
    "        $Error.Clear()\n"
    "    }\n"
    "    [Console]::Out.WriteLine($__resp)\n"
    "    [Console]::Out.Flush()\n"
    "}\n"
).encode('utf-16le')).decode('ascii')


def _ensure_ps_reflection_proc_locked(exe_str: str, base_env: dict[str, str] | None = None) -> subprocess.Popen:
    global _PS_REFLECTION_PROC
    if _PS_REFLECTION_PROC is None or _PS_REFLECTION_PROC[0] != exe_str or _PS_REFLECTION_PROC[1].poll() is not None:
        if _PS_REFLECTION_PROC is not None:
            old = _PS_REFLECTION_PROC[1]
            _PS_REFLECTION_PROC = None
            _terminate_and_close_proc(old, force_kill=True)
        proc_env = dict(base_env if base_env is not None else _BASE_ENV, HELPER=exe_str)
        err_fh, err_path = _open_worker_stderr('ps_reflect')
        try:
            proc = subprocess.Popen(
                [PS5, '-NoProfile', '-NonInteractive', '-EncodedCommand', _PS_REFLECTION_LOOP_B64],
                cwd=REPO_ROOT,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err_fh,
                env=proc_env,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except BaseException:
            with suppress(OSError):
                err_fh.close()
            with suppress(OSError):
                err_path.unlink(missing_ok=True)
            raise
        _assign_to_shared_job(proc)
        _PROC_STDERR_FILES[id(proc)] = (err_fh, err_path)
        _register_shared_cleanup_dir()
        _PS_REFLECTION_PROC = (exe_str, proc)
    return _PS_REFLECTION_PROC[1]


def warm_ps_reflection(helper_exe: Path, base_env: dict[str, str] | None = None) -> None:
    """Spawn the shared PS5 reflection worker asynchronously so CLR loads while unit tests run."""
    with _PS_REFLECTION_LOCK:
        _ensure_ps_reflection_proc_locked(str(helper_exe), base_env=base_env if base_env is not None else _BASE_ENV)


def run_compiled_helper_ps_reflection(
    helper_exe: Path, script: str, *, env: dict[str, str] | None = None, timeout: float = 20.0,
) -> str:
    """Run a PowerShell 5.1 reflection snippet in a shared persistent PS5 worker (one CLR cold start per run)."""
    global _PS_REFLECTION_PROC
    exe_str = str(helper_exe)
    with _PS_REFLECTION_LOCK:
        proc = _ensure_ps_reflection_proc_locked(exe_str, base_env=_BASE_ENV)
        payload = json.dumps({
            'code': base64.b64encode(script.encode('utf-8')).decode('ascii'),
            'env': env or {},
        }) + '\n'
        try:
            proc.stdin.write(payload.encode('utf-8'))
            proc.stdin.flush()
            resp = read_json_line(proc.stdout, timeout=timeout)
        except BaseException as exc:
            _PS_REFLECTION_PROC = None
            err_tail = _terminate_and_close_proc(proc, force_kill=True, read_stderr=True)
            if err_tail:
                raise AssertionError(
                    f'PS5 reflection worker failed: {exc}; stderr={err_tail.decode("utf-8", errors="replace")!r}'
                ) from exc
            raise
    if not resp.get('ok'):
        raise AssertionError(f'PowerShell reflection failed: {resp.get("err")}')
    return str(resp.get('out') or '')


class CompiledHelperCase(IsolatedBusTestCase):
    _allow_real_helper = True

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._shared_helper_dir, cls._shared_helper_exe, cls._shared_helper_sha = _get_shared_compiled_helper()
        warm_ps_reflection(cls._shared_helper_exe, base_env=_BASE_ENV)

    def _run_ps_reflection(self, script: str, *, env: dict[str, str] | None = None, timeout: float = 20.0) -> str:
        merged_env = {
            'TEMP': str(self.tmp),
            'TMP': str(self.tmp),
            'HELPER': str(self._shared_helper_exe),
        }
        for key in ('APPDATA', 'LOCALAPPDATA', 'USERPROFILE', 'GEMINI_BUS_STATE_DIR', 'GEMINI_BUS_CENTRAL_DIR'):
            val = os.environ.get(key)
            if val is not None:
                merged_env[key] = val
        if env:
            merged_env.update(env)
        return run_compiled_helper_ps_reflection(self._shared_helper_exe, script, env=merged_env, timeout=timeout)

    def setUp(self):
        super().setUp()
        self.drv = dock_uia.GeminiDockDriver()

    @staticmethod
    def _doc(conv_id='', **fields):
        url = 'https://gemini.google.com/app' + (f'/{conv_id}' if conv_id else '')
        return {
            'ok': True, 'has_doc': True, 'has_quill': True, 'url': url, 'conversation_id': conv_id,
            'ui_mode': 'task', 'current_model': 'neon', 'resp_count': 0, **fields,
        }

    @contextmanager
    def _dummy_windows(self, *executables):
        """Spawn multiple dummy GUI windows concurrently (using warm reusable pool for default Python)."""
        if not has_interactive_desktop():
            self.skipTest('No interactive input desktop')
        specs = executables or (sys.executable,)
        default_exe = os.path.normcase(os.path.abspath(sys.executable))
        use_pool = all(os.path.normcase(os.path.abspath(str(exe))) == default_exe for exe in specs)

        def _make_query(proc):
            def query(command='snapshot'):
                proc.stdin.write(command.encode('ascii') + b'\n')
                proc.stdin.flush()
                state = read_json_line(proc.stdout)
                self.assertEqual(state['pid'], proc.pid)
                self.assertGreater(state['hwnd'], 0)
                return state
            return query

        if use_pool:
            procs = _acquire_dummy_pool_procs(len(specs))
            healthy = [False] * len(procs)
            released = [False] * len(procs)
            try:
                # Serialize the initial HWND_BOTTOM placements across hosts. Racing them can
                # leave a later HWND_TOPMOST call reporting success without WS_EX_TOPMOST.
                pairs = []
                for idx, child in enumerate(procs):
                    try:
                        child.stdin.write(b'create\n')
                        child.stdin.flush()
                        initial = read_json_line(child.stdout)
                    except BaseException as exc:
                        released[idx] = True
                        err = _release_dummy_pool_proc(child, False, read_stderr=True)
                        if err:
                            raise AssertionError(
                                f'Pooled dummy window {child.pid} failed: {exc}; '
                                f'stderr={err.decode("utf-8", errors="replace")!r}'
                            ) from exc
                        raise
                    self.assertEqual(initial['pid'], child.pid)
                    self.assertGreater(initial['hwnd'], 0)
                    self.assertTrue(initial['visible'])
                    self.assertEqual((initial['width'], initial['height']), (820, 620))
                    self.assertFalse(initial['iconic'] or initial['foreground'], initial)
                    healthy[idx] = True

                    def _make_pooled_query(p, i):
                        def query(command='snapshot'):
                            try:
                                p.stdin.write(command.encode('ascii') + b'\n')
                                p.stdin.flush()
                                state = read_json_line(p.stdout)
                            except BaseException as exc:
                                healthy[i] = False
                                released[i] = True
                                err = _release_dummy_pool_proc(p, False, read_stderr=True)
                                if err:
                                    raise AssertionError(
                                        f'Pooled dummy window {p.pid} query {command!r} failed: {exc}; '
                                        f'stderr={err.decode("utf-8", errors="replace")!r}'
                                    ) from exc
                                raise
                            self.assertEqual(state['pid'], p.pid)
                            self.assertGreater(state['hwnd'], 0)
                            return state
                        return query

                    pairs.append((child, _make_pooled_query(child, idx)))
                yield pairs
            finally:
                for idx, child in enumerate(procs):
                    if not released[idx] and healthy[idx] and child.poll() is None:
                        try:
                            child.stdin.write(b'destroy\n')
                            child.stdin.flush()
                        except OSError:
                            healthy[idx] = False
                for idx, child in enumerate(procs):
                    if released[idx]:
                        continue
                    if healthy[idx] and child.poll() is None:
                        try:
                            ack = read_json_line(child.stdout, timeout=4.0)
                            healthy[idx] = bool(ack.get('destroyed'))
                        except BaseException:
                            healthy[idx] = False
                    _release_dummy_pool_proc(child, healthy[idx])
            return

        code = inspect.getsource(_dummy_window_main) + '\n_dummy_window_main()\n'
        procs = []
        try:
            for executable in specs:
                procs.append(subprocess.Popen(
                    [str(executable), '-I', '-B', '-X', 'utf8', '-c', code], cwd=self.tmp,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                ))
            pairs = []
            for child in procs:
                q = _make_query(child)
                child.stdin.write(b'snapshot\n')
                child.stdin.flush()
                pairs.append((child, q))
            for child, _q in pairs:
                initial = read_json_line(child.stdout)
                self.assertEqual(initial['pid'], child.pid)
                self.assertGreater(initial['hwnd'], 0)
                self.assertTrue(initial['visible'])
                self.assertEqual((initial['width'], initial['height']), (820, 620))
                self.assertFalse(initial['iconic'] or initial['foreground'], initial)
            yield pairs
        finally:
            in_exc = sys.exc_info()[0] is not None
            for child in procs:
                with suppress(OSError):
                    if child.stdin:
                        child.stdin.close()
            err_msg = None
            for child in procs:
                try:
                    child.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=3)
                    err_msg = err_msg or AssertionError(f'Dummy window {child.pid} timed out on exit')
                else:
                    if child.returncode != 0 and err_msg is None:
                        err_msg = AssertionError(child.stderr.read())
                finally:
                    with suppress(OSError):
                        child.stdout.close()
                    with suppress(OSError):
                        child.stderr.close()
            if err_msg is not None and not in_exc:
                raise err_msg

    @contextmanager
    def _dummy_window(self, executable=sys.executable):
        with self._dummy_windows(executable) as pairs:
            yield pairs[0]

    def _helper_command(self, *args, error=None, stdin_text=None):
        run_kwargs = {'input': stdin_text} if stdin_text is not None else {'stdin': subprocess.DEVNULL}
        proc = subprocess.run(
            [str(self._shared_helper_exe), *map(str, args)], cwd=self.tmp,
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=15, creationflags=subprocess.CREATE_NO_WINDOW, **run_kwargs,
        )
        self.assertEqual(proc.returncode, 0 if args else 1, (proc.stdout, proc.stderr))
        result = json.loads(proc.stdout)
        self.assertIs(result['ok'], error is None, result)
        if error:
            self.assertEqual(result['error'], error, result)
        return result
