"""Configuration, atomic IO, zero-dependency Windows toolchain discovery, ACL check, and guardrails."""
from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from contextlib import ExitStack, contextmanager, suppress
import ctypes
from ctypes import wintypes
import datetime as dt
import getpass
import json
import locale
import math
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
import urllib.parse

if os.name == 'nt':
    import msvcrt

try:
    import winreg
except ImportError:
    winreg = None

class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ('Internal', ctypes.c_void_p),
        ('InternalHigh', ctypes.c_void_p),
        ('Offset', wintypes.DWORD),
        ('OffsetHigh', wintypes.DWORD),
        ('hEvent', wintypes.HANDLE),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ('dwSize', wintypes.DWORD),
        ('cntUsage', wintypes.DWORD),
        ('th32ProcessID', wintypes.DWORD),
        ('th32DefaultHeapID', ctypes.c_size_t),
        ('th32ModuleID', wintypes.DWORD),
        ('cntThreads', wintypes.DWORD),
        ('th32ParentProcessID', wintypes.DWORD),
        ('pcPriClassBase', wintypes.LONG),
        ('dwFlags', wintypes.DWORD),
        ('szExeFile', wintypes.WCHAR * 260),
    ]


_ENUM_WINDOWS_PROC = (
    ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM) if os.name == 'nt' else None
)

_dll_lock = threading.Lock()
_dlls: dict[str, ctypes.WinDLL] = {}


def _init_kernel32_dll(dll: ctypes.WinDLL) -> None:
    dll.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    dll.OpenProcess.restype = wintypes.HANDLE
    dll.GetExitCodeProcess.argtypes = (wintypes.HANDLE, wintypes.PDWORD)
    dll.GetExitCodeProcess.restype = wintypes.BOOL
    dll.CloseHandle.argtypes = (wintypes.HANDLE,)
    dll.CloseHandle.restype = wintypes.BOOL
    dll.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    dll.GetProcessTimes.restype = wintypes.BOOL
    dll.LockFileEx.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    )
    dll.LockFileEx.restype = wintypes.BOOL
    dll.UnlockFileEx.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
    )
    dll.UnlockFileEx.restype = wintypes.BOOL
    dll.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    dll.CreateFileW.restype = wintypes.HANDLE
    dll.GetFileInformationByHandleEx.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    dll.GetFileInformationByHandleEx.restype = wintypes.BOOL
    dll.GetFinalPathNameByHandleW.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    dll.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    dll.GetLongPathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    dll.GetLongPathNameW.restype = wintypes.DWORD
    dll.GetCurrentProcess.argtypes = ()
    dll.GetCurrentProcess.restype = wintypes.HANDLE
    dll.LocalFree.argtypes = (ctypes.c_void_p,)
    dll.LocalFree.restype = ctypes.c_void_p
    dll.GetWindowsDirectoryW.argtypes = (wintypes.LPWSTR, wintypes.UINT)
    dll.GetWindowsDirectoryW.restype = wintypes.UINT
    dll.GetCurrentThreadId.argtypes = ()
    dll.GetCurrentThreadId.restype = wintypes.DWORD
    dll.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    dll.WaitForSingleObject.restype = wintypes.DWORD
    dll.CreateProcessW.argtypes = (
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID, wintypes.LPVOID,
        wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR,
        wintypes.LPVOID, wintypes.LPVOID,
    )
    dll.CreateProcessW.restype = wintypes.BOOL
    dll.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    dll.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    dll.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
    dll.Process32FirstW.restype = wintypes.BOOL
    dll.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
    dll.Process32NextW.restype = wintypes.BOOL
    dll.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    dll.CreateJobObjectW.restype = wintypes.HANDLE
    dll.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    dll.SetInformationJobObject.restype = wintypes.BOOL
    dll.QueryInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    )
    dll.QueryInformationJobObject.restype = wintypes.BOOL
    dll.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    dll.AssignProcessToJobObject.restype = wintypes.BOOL
    dll.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    dll.TerminateJobObject.restype = wintypes.BOOL
    dll.ResumeThread.argtypes = (wintypes.HANDLE,)
    dll.ResumeThread.restype = wintypes.DWORD
    dll.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    dll.OpenThread.restype = wintypes.HANDLE
    dll.CancelSynchronousIo.argtypes = (wintypes.HANDLE,)
    dll.CancelSynchronousIo.restype = wintypes.BOOL
    dll.CancelIoEx.argtypes = (wintypes.HANDLE, wintypes.LPVOID)
    dll.CancelIoEx.restype = wintypes.BOOL


def _win_dll(name: str) -> ctypes.WinDLL:
    with _dll_lock:
        if name in _dlls:
            return _dlls[name]
        dll = ctypes.WinDLL(name, use_last_error=True)
        if name == 'kernel32':
            _init_kernel32_dll(dll)
        elif name == 'advapi32':
            dll.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.PHANDLE)
            dll.OpenProcessToken.restype = wintypes.BOOL
            dll.GetTokenInformation.argtypes = (
                wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, wintypes.PDWORD,
            )
            dll.GetTokenInformation.restype = wintypes.BOOL
            dll.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR))
            dll.ConvertSidToStringSidW.restype = wintypes.BOOL
            dll.GetAclInformation.argtypes = (ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int)
            dll.GetAclInformation.restype = wintypes.BOOL
            dll.GetAce.argtypes = (ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p))
            dll.GetAce.restype = wintypes.BOOL
            dll.LookupAccountSidW.argtypes = (
                wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPWSTR, wintypes.PDWORD,
                wintypes.LPWSTR, wintypes.PDWORD, wintypes.PDWORD,
            )
            dll.LookupAccountSidW.restype = wintypes.BOOL
            dll.GetNamedSecurityInfoW.argtypes = (
                wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                ctypes.POINTER(ctypes.c_void_p),
            )
            dll.GetNamedSecurityInfoW.restype = wintypes.DWORD
            dll.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
                wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG),
            )
            dll.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
            dll.GetSecurityDescriptorDacl.argtypes = (
                ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
                ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
            )
            dll.GetSecurityDescriptorDacl.restype = wintypes.BOOL
            dll.SetNamedSecurityInfoW.argtypes = (
                wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            )
            dll.SetNamedSecurityInfoW.restype = wintypes.DWORD
        elif name == 'version':
            dll.GetFileVersionInfoSizeW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD))
            dll.GetFileVersionInfoSizeW.restype = wintypes.DWORD
            dll.GetFileVersionInfoW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
            dll.GetFileVersionInfoW.restype = wintypes.BOOL
            dll.VerQueryValueW.argtypes = (
                ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT),
            )
            dll.VerQueryValueW.restype = wintypes.BOOL
        elif name == 'secur32':
            dll.GetUserNameExW.argtypes = (wintypes.ULONG, wintypes.LPWSTR, wintypes.PULONG)
            dll.GetUserNameExW.restype = wintypes.BOOLEAN
        elif name == 'user32':
            dll.IsWindow.argtypes = (wintypes.HWND,)
            dll.IsWindow.restype = wintypes.BOOL
            dll.IsWindowVisible.argtypes = (wintypes.HWND,)
            dll.IsWindowVisible.restype = wintypes.BOOL
            dll.IsIconic.argtypes = (wintypes.HWND,)
            dll.IsIconic.restype = wintypes.BOOL
            dll.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
            dll.ShowWindow.restype = wintypes.BOOL
            dll.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
            dll.GetWindowThreadProcessId.restype = wintypes.DWORD
            dll.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
            dll.GetClassNameW.restype = ctypes.c_int
            dll.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
            dll.GetWindowTextW.restype = ctypes.c_int
            is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
            get_wl = dll.GetWindowLongPtrW if is_64 else dll.GetWindowLongW
            set_wl = dll.SetWindowLongPtrW if is_64 else dll.SetWindowLongW
            get_wl.argtypes = (wintypes.HWND, ctypes.c_int)
            get_wl.restype = ctypes.c_ssize_t
            set_wl.argtypes = (wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t)
            set_wl.restype = ctypes.c_ssize_t
            dll.GetLayeredWindowAttributes.argtypes = (
                wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(wintypes.DWORD),
            )
            dll.GetLayeredWindowAttributes.restype = wintypes.BOOL
            dll.SetLayeredWindowAttributes.argtypes = (
                wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD,
            )
            dll.SetLayeredWindowAttributes.restype = wintypes.BOOL
            dll.SetWindowPos.argtypes = (
                wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, wintypes.UINT,
            )
            dll.SetWindowPos.restype = wintypes.BOOL
            dll.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
            dll.GetWindowRect.restype = wintypes.BOOL
            dll.GetForegroundWindow.argtypes = ()
            dll.GetForegroundWindow.restype = wintypes.HWND
            dll.EnumWindows.argtypes = (_ENUM_WINDOWS_PROC, wintypes.LPARAM)
            dll.EnumWindows.restype = wintypes.BOOL
            dll.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
            dll.AttachThreadInput.restype = wintypes.BOOL
            dll.LockSetForegroundWindow.argtypes = (wintypes.UINT,)
            dll.LockSetForegroundWindow.restype = wintypes.BOOL
            dll.AllowSetForegroundWindow.argtypes = (wintypes.DWORD,)
            dll.AllowSetForegroundWindow.restype = wintypes.BOOL
            dll.SetForegroundWindow.argtypes = (wintypes.HWND,)
            dll.SetForegroundWindow.restype = wintypes.BOOL
            dll.GetWindowPlacement.argtypes = (wintypes.HWND, ctypes.c_void_p)
            dll.GetWindowPlacement.restype = wintypes.BOOL
            dll.SetWindowPlacement.argtypes = (wintypes.HWND, ctypes.c_void_p)
            dll.SetWindowPlacement.restype = wintypes.BOOL
            get_dpi = getattr(dll, 'GetWindowDpiAwarenessContext', None)
            set_dpi = getattr(dll, 'SetThreadDpiAwarenessContext', None)
            if get_dpi is not None and set_dpi is not None:
                get_dpi.argtypes = (wintypes.HWND,)
                get_dpi.restype = ctypes.c_void_p
                set_dpi.argtypes = (ctypes.c_void_p,)
                set_dpi.restype = ctypes.c_void_p
        elif name == 'dwmapi':
            dll.DwmGetWindowAttribute.argtypes = (
                wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            )
            dll.DwmGetWindowAttribute.restype = wintypes.LONG
        _dlls[name] = dll
        return dll


def _strip_extended_prefix(path_str: str | os.PathLike[str]) -> str:
    raw = str(path_str).replace('/', '\\')
    if raw[:8].casefold() == '\\\\?\\unc\\':
        return '\\\\' + raw[8:]
    if raw.startswith('\\\\?\\') and re.match(r'[A-Za-z]:', raw[4:]):
        return raw[4:]
    return raw


def _normalized_dir(path: Path | str) -> Path:
    return Path(os.path.abspath(_strip_extended_prefix(path)))


def resolve_clean(path: Path | str, *, strict: bool = False) -> Path:
    return Path(_strip_extended_prefix(Path(_strip_extended_prefix(path)).resolve(strict=strict)))


def norm_path_key(path: Path | str) -> str:
    cleaned = _strip_extended_prefix(str(path).strip()) if isinstance(path, str) else _strip_extended_prefix(path)
    if not cleaned:
        return ''
    resolved = _strip_extended_prefix(Path(cleaned).resolve(strict=False)).casefold()
    return resolved if re.fullmatch(r'[a-z]:\\', resolved) else resolved.rstrip('\\')


def is_name_surrogate_reparse_tag(tag: int) -> bool:
    return tag == 0 or bool(tag & 0x20000000) or tag in (
        getattr(stat, 'IO_REPARSE_TAG_SYMLINK', 0xA000000C),
        getattr(stat, 'IO_REPARSE_TAG_MOUNT_POINT', 0xA0000003),
    )


def is_name_surrogate_reparse(info: os.stat_result) -> bool:
    if stat.S_ISLNK(getattr(info, 'st_mode', 0)):
        return True
    attrs = getattr(info, 'st_file_attributes', 0)
    if not (isinstance(attrs, int) and attrs & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
        return False
    tag = getattr(info, 'st_reparse_tag', 0)
    return not isinstance(tag, int) or is_name_surrogate_reparse_tag(tag)


def _expand_short_path_safe(path: Path) -> Path:
    """Expand Windows 8.3 short names after lstat-verifying no component is a name-surrogate reparse point."""
    p = _normalized_dir(path)
    if os.name != 'nt' or not p.anchor:
        return p
    existing = Path(p.anchor)
    tail: list[str] = []
    for part in p.parts[1:]:
        if tail:
            tail.append(part)
            continue
        cand = existing / part
        try:
            st = cand.lstat()
        except FileNotFoundError:
            tail.append(part)
            continue
        except OSError:
            return p
        if is_name_surrogate_reparse(st):
            return p
        existing = cand
    if existing == Path(p.anchor):
        return p
    try:
        kernel = _win_dll('kernel32')
        buf = ctypes.create_unicode_buffer(32768)
        length = kernel.GetLongPathNameW(str(existing), buf, len(buf))
        if 0 < length < len(buf):
            expanded = Path(os.path.normpath(_strip_extended_prefix(buf.value)))
            return expanded.joinpath(*tail) if tail else expanded
    except OSError:
        pass
    return p


APP_ROOT = Path(_strip_extended_prefix(Path(__file__).resolve().parents[1]))
_state_override = os.environ.get('GEMINI_BUS_STATE_DIR', '').strip()
_central_override = os.environ.get('GEMINI_BUS_CENTRAL_DIR', '').strip()
STATE_DIR = _expand_short_path_safe(Path(os.path.expanduser(_state_override))) if _state_override else APP_ROOT / 'state'
CENTRAL_BUS_DIR = _expand_short_path_safe(Path(os.path.expanduser(_central_override))) if _central_override else APP_ROOT / 'bus'
CONFIG_FILE = STATE_DIR / 'config.json'
CONFIG_LOCK_FILE = STATE_DIR / 'config.lock'
DB_FILE = STATE_DIR / 'bus.db'
LOCK_FILE = STATE_DIR / 'worker.lock'
PID_FILE = STATE_DIR / 'worker.pid'
STOP_FILE = STATE_DIR / 'stop.request'
REFRESH_ENV_FILE = STATE_DIR / 'refresh_env.request'
WORKER_LOG = STATE_DIR / 'worker.log'

TASK_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
CHANNEL_SUBDIR = '.gemini-bus'
DOCK_LOGS_SUBDIR = 'dock_logs'
DEFAULT_DOCK_MODEL = 'neon'
SUPPORTED_DOCK_MODELS = ('auto', 'helium', 'neon', 'carbon')
ENV_IN_HOST_COMMAND = 'GEMINI_BUS_IN_HOST_COMMAND'
ENV_HOST_TASK_ID = 'GEMINI_BUS_HOST_TASK_ID'
ENV_ALLOW_NESTED = 'GEMINI_SUBAGENT_ALLOW_NESTED'

DEFAULT_CONFIG: dict = {
    'enabled': True,
    'max_workers': 2,
    'default_timeout': 120,
    'max_timeout': 3600,
    'queue_ttl': 300,
    'max_log_bytes': 10 * 1024 * 1024,
    'retention_days': 14,
    'retention_min': 50,
    'heartbeat_interval': 15.0,
    'notify': True,
    'notify_min_seconds': 25.0,
    'allowed_roots': [],
    'attached_projects': [],
    'dock_task_timeout': 300,
}


class BusBusy(Exception):
    """Raised when the single-instance worker lock is already held."""


def is_inbound_request_filename(name: str) -> bool:
    folded = name.casefold()
    return folded.endswith('.json') and not folded.startswith('.tmp-')


def is_valid_task_id(task_id: object) -> bool:
    return (
        isinstance(task_id, str)
        and TASK_ID_RE.fullmatch(task_id) is not None
        and not task_id.endswith('.')
        and not re.fullmatch(r'CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]', task_id.partition('.')[0], re.I)
    )


def _process_token_win32(pid: int) -> str | None:
    """Return the process creation FILETIME, '' if inaccessible, or None after exit."""
    if pid <= 0 or os.name != 'nt':
        return None
    kernel = _win_dll('kernel32')
    handle = kernel.OpenProcess(0x00101000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    can_wait = bool(handle)
    if not handle:
        if ctypes.get_last_error() != 5:  # ERROR_ACCESS_DENIED
            return None
        handle = kernel.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return '' if ctypes.get_last_error() == 5 else None
    try:
        if can_wait:
            # An exited process can itself have returned STILL_ACTIVE (259).
            if kernel.WaitForSingleObject(handle, 0) != 0x00000102:  # WAIT_TIMEOUT
                return None
        else:
            code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return ''
            if code.value != 259:  # STILL_ACTIVE
                return None
        times = (wintypes.FILETIME * 4)()
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return ''
        return f'filetime:{times[0].dwHighDateTime:08x}{times[0].dwLowDateTime:08x}'
    finally:
        kernel.CloseHandle(handle)


def _is_pid_alive_win32(pid: int, owner_token: str = '') -> bool:
    token = _process_token_win32(pid)
    # Access denied returns '' (not evidence of exit); empty owner_token checks liveness only.
    return token is not None and (not token or not owner_token or token == owner_token)


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='milliseconds')


def retry_fs(fn, *args, **kwargs):
    """Retry transient Windows file sharing/AV locks."""
    for i in range(12):
        try:
            return fn(*args, **kwargs)
        except PermissionError as exc:
            if getattr(exc, 'winerror', None) not in (5, 32, 33) or i == 11:
                raise
            time.sleep(min(0.04 * (i + 1), 0.25))


def assert_real_dir_ancestors(path: Path | str) -> Path:
    """Validate all existing directory components of *path* without creating any directories."""
    p = _normalized_dir(path)
    cur = Path(p.anchor) if p.anchor else Path('.')
    for part in p.parts[1:] if p.anchor else p.parts:
        cur = cur / part
        if not os.path.lexists(cur):
            break
        info = cur.lstat()
        if is_name_surrogate_reparse(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f'目录或祖先不能是符号链接、联接点或非目录: {cur}')
    return p


def ensure_real_dir(path: Path) -> Path:
    """Create directory safely while rejecting any pre-existing symlink/junction along the path."""
    path = _normalized_dir(path)
    # Check every existing component from root downward BEFORE calling mkdir
    cur = Path(path.anchor) if path.anchor else Path('.')
    for part in path.parts[1:] if path.anchor else path.parts:
        cur = cur / part
        if os.path.lexists(cur):
            info = cur.lstat()
            if is_name_surrogate_reparse(info) or not stat.S_ISDIR(info.st_mode):
                raise ValueError(f'目录或祖先不能是符号链接或重解析点: {cur}')
        else:
            cur.mkdir(exist_ok=True)
            info = cur.lstat()
            if is_name_surrogate_reparse(info) or not stat.S_ISDIR(info.st_mode):
                raise ValueError(f'目录不能是符号链接或重解析点: {cur}')
    return path


def read_small_file(path: Path, limit: int = 512 * 1024) -> bytes:
    info = path.lstat()
    if is_name_surrogate_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f'拒绝读取链接或非普通文件: {path.name}')
    if info.st_size > limit:
        raise ValueError(f'文件超过体积上限 ({limit} B): {path.name}')
    with path.open('rb') as f:
        fs = os.fstat(f.fileno())
        if (fs.st_dev, fs.st_ino) != (info.st_dev, info.st_ino) or not stat.S_ISREG(fs.st_mode):
            raise ValueError(f'文件在读取时发生变化: {path.name}')
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'文件超过体积上限 ({limit} B): {path.name}')
    return data


def loads_unique(raw: bytes | str):
    text = raw.decode('utf-8-sig') if isinstance(raw, (bytes, bytearray)) else raw.removeprefix('\ufeff')

    def unique(pairs):
        if len(pairs) != len(dict(pairs)):
            raise ValueError('JSON 包含重复字段')
        return dict(pairs)

    return json.loads(text, object_pairs_hook=unique)


def load_json(path: Path, limit: int = 4 * 1024 * 1024):
    return loads_unique(read_small_file(path, limit))


def atomic_write(path: Path, value: bytes | str | dict | list, *, replace: bool = True) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_in_dir(path, value, replace)


def atomic_write_pinned(
    path: Path,
    value: bytes | str | dict | list,
    *,
    pin_dirs: Iterable[Path] = (),
    replace: bool = True,
) -> None:
    path = Path(path)
    parent = ensure_real_dir(path.parent)
    dirs_to_pin = list(dict.fromkeys([Path(d) for d in pin_dirs] + [parent]))
    with ExitStack() as pins:
        if not pin_dir_handles(dirs_to_pin, pins):
            raise ValueError(f'目录或祖先为符号链接、联接点或非目录: {parent}')
        if os.path.lexists(path):
            st = path.lstat()
            if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
                raise ValueError(f'拒绝覆盖符号链接或非普通文件: {path}')
        _atomic_write_in_dir(path, value, replace)


def _atomic_write_in_dir(path: Path, value: bytes | str | dict | list, replace: bool) -> None:
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        raw = value.encode('utf-8')
    else:
        raw = (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    tmp = path.with_name(f'.tmp-{secrets.token_hex(8)}')
    stream = tmp.open('xb')
    try:
        with stream as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        # On Windows rename fails if another writer has already published the target.
        retry_fs(os.replace if replace else os.rename, tmp, path)
    finally:
        with suppress(OSError):
            retry_fs(tmp.unlink, missing_ok=True)


@contextmanager
def single_instance_lock(
    lock_path: Path | None = None,
    *,
    exclusive: bool = True,
    retry_timeout: float = 0.0,
    create_if_missing: bool = False,
):
    lock = lock_path or LOCK_FILE
    create = exclusive or create_if_missing
    if create:
        ensure_real_dir(lock.parent)
    else:
        assert_real_dir_ancestors(lock.parent)
    pre_st = None
    if os.path.lexists(lock):
        pre_st = lock.lstat()
        if is_name_surrogate_reparse(pre_st) or not stat.S_ISREG(pre_st.st_mode):
            raise ValueError(f'无效的锁文件: {lock}')
    elif not create:
        yield
        return

    kernel = _win_dll('kernel32')
    flags = 0x1 | (0x2 if exclusive else 0)  # FAIL_IMMEDIATELY | EXCLUSIVE_LOCK
    with retry_fs(lock.open, 'a+b' if create else 'rb') as f:
        fst = os.fstat(f.fileno())
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError(f'无效的锁文件: {lock}')
        if pre_st is not None:
            if not os.path.samestat(pre_st, fst):
                raise ValueError(f'锁文件在打开时发生变化: {lock}')
        else:
            post_st = lock.lstat()
            if is_name_surrogate_reparse(post_st) or not os.path.samestat(post_st, fst):
                raise ValueError(f'无效的锁文件: {lock}')
        handle = msvcrt.get_osfhandle(f.fileno())
        offset = _OVERLAPPED()
        deadline = time.monotonic() + retry_timeout
        while not kernel.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(offset)):
            error = ctypes.get_last_error()
            if error != 33:  # ERROR_LOCK_VIOLATION
                raise ctypes.WinError(error)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BusBusy(str(lock))
            time.sleep(min(0.02, remaining))
        try:
            yield
        finally:
            if not kernel.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(offset)):
                raise ctypes.WinError(ctypes.get_last_error())


def worker_is_alive(lock_path: Path | None = None, pid_file: Path | None = None) -> tuple[bool, dict]:
    lock = lock_path or LOCK_FILE
    assert_real_dir_ancestors(lock.parent)
    alive = False
    if os.path.lexists(lock):
        try:
            with single_instance_lock(lock, exclusive=False):
                pass
        except BusBusy:
            alive = True
        except FileNotFoundError:
            pass
    meta = {}
    pid_path = pid_file or PID_FILE
    assert_real_dir_ancestors(pid_path.parent)
    if os.path.lexists(pid_path):
        with suppress(Exception):
            loaded = load_json(pid_path, 16384)
            if isinstance(loaded, dict):
                meta = loaded
    return alive, meta


_config_lock_state = threading.local()


@contextmanager
def config_lock(timeout: float = 5.0):
    lock = CONFIG_LOCK_FILE
    # attach/detach may call load_config() under this lock on first use.
    previous = getattr(_config_lock_state, 'held', None)
    if previous == lock:
        yield
        return
    with single_instance_lock(lock, retry_timeout=timeout):
        _config_lock_state.held = lock
        try:
            yield
        finally:
            _config_lock_state.held = previous


def default_user_gemini_dir() -> Path:
    return Path(os.environ.get('APPDATA') or str(Path.home() / 'AppData' / 'Roaming')) / 'Gemini'


def default_user_local_gemini_dir() -> Path:
    return Path(os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')) / 'Gemini'


def _same_conv_id(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and str(a).casefold() == str(b).casefold()


_RESERVED_APP_SEGMENTS = frozenset({
    'settings', 'download', 'extensions', 'gems', 'mystuff', 'saved-info', 'updates', 'faq', 'help',
    'privacy', 'terms', 'new', 'login', 'signin', 'logout', 'auth', 'account', 'accounts', 'share',
    'shared', 'search', 'explore', 'about', 'support', 'feedback', 'billing', 'upgrade', 'plan', 'plans',
    'mini', 'downloads', 'advanced', 'subscriptions',
})


def _extract_conversation_id(url_or_id: str) -> str:
    raw = (url_or_id or '').strip()
    if not raw:
        return ''
    if re.fullmatch(r'[A-Za-z0-9_-]{6,64}', raw):
        return raw if raw.casefold() not in _RESERVED_APP_SEGMENTS else ''
    try:
        parsed = urllib.parse.urlsplit(raw)
        if (
            parsed.scheme.lower() != 'https' or (parsed.hostname or '').lower() != 'gemini.google.com'
            or parsed.port is not None or parsed.username is not None or parsed.password is not None
        ):
            return ''
    except ValueError:
        return ''
    path = parsed.path[:-1] if parsed.path.endswith('/') and len(parsed.path) > 1 else parsed.path
    m = re.fullmatch(r'(?:/u/\d+)?/app/([A-Za-z0-9_-]+)', path)
    if not m or m.group(1).casefold() in _RESERVED_APP_SEGMENTS:
        return ''
    return m.group(1)


def _is_local_drive_path(p: Path) -> bool:
    s = str(p)
    return (
        '\0' not in s and not s.startswith(('\\\\', '//', '\\??\\')) and 'volume{' not in s.casefold()
        and p.is_absolute() and len(p.drive) == 2 and p.drive[0].isascii()
        and p.drive[0].isalpha() and p.drive[1] == ':' and ':' not in s[2:]
    )


def _is_local_nonroot_path(p: Path) -> bool:
    return _is_local_drive_path(p) and p.parent != p


def _is_unsafe_reparse_target(target: str) -> bool:
    raw = target.replace('/', '\\')
    if 'volume{' in raw.casefold():
        return True
    if raw.startswith(('\\??\\', '\\\\?\\')):
        return not re.match(r'[A-Za-z]:\\', raw[4:])
    return raw.startswith('\\')


def _parse_local_path(
    raw: object, *, allow_root: bool = True, normpath: bool = False,
) -> tuple[Path | None, str]:
    if not isinstance(raw, str) or not raw.strip() or '\0' in raw:
        return None, 'empty'
    stripped = raw.strip().replace('/', '\\')
    if stripped.startswith('\\??\\') or _is_unsafe_reparse_target(stripped):
        return None, 'unsafe'
    p = Path(_strip_extended_prefix(stripped))
    if not _is_local_drive_path(p):
        return None, 'not_local'
    if normpath:
        p = Path(os.path.normpath(p))
    if not allow_root and p.parent == p:
        return None, 'root'
    return p, ''


def _check_reparse_targets_safe(path: Path, max_hops: int = 16) -> tuple[bool, str]:
    """Inspect each link locally before allowing Windows to resolve the next component."""
    while True:
        path = Path(os.path.normpath(path))
        cur = Path(path.anchor)
        for i, part in enumerate(path.parts[1:], 1):
            cur /= part
            try:
                st = cur.lstat()
            except FileNotFoundError:
                return True, ''
            except OSError as exc:
                return False, f'无法检查目录: {exc}'
            if not is_name_surrogate_reparse(st):
                continue
            if max_hops <= 0:
                return False, '符号链接/联接层数过多或存在循环'
            try:
                target = os.readlink(cur)
            except OSError as exc:
                return False, f'无法读取符号链接/联接: {exc}'
            if _is_unsafe_reparse_target(target):
                return False, '拒绝指向网络共享、设备路径或卷挂载点的符号链接或联接'
            if target.replace('/', '\\').startswith('\\??\\'):
                target = target[4:]
            target_path = cur.parent / _strip_extended_prefix(target)
            if not target_path.is_absolute() or len(target_path.drive) != 2:
                return False, '无法确定符号链接/联接的本地目标'
            path = target_path.joinpath(*path.parts[i + 1:])
            max_hops -= 1
            break
        else:
            return True, ''


def _safe_int(val, default, lo, hi=None) -> int:
    try:
        value = default if isinstance(val, bool) else int(val)
    except (TypeError, ValueError, OverflowError):
        value = default
    return max(lo, min(value, hi) if hi is not None else value)


def _safe_float(val, default, lo, hi=None) -> float:
    try:
        value = default if isinstance(val, bool) else float(val)
    except (TypeError, ValueError, OverflowError):
        value = default
    if not math.isfinite(value):
        value = default
    return max(lo, min(value, hi) if hi is not None else value)


def normalize_config(raw: dict | None = None) -> dict:
    if raw is not None and not isinstance(raw, dict):
        raise ValueError('配置顶层必须是 JSON 对象')
    cfg = dict(DEFAULT_CONFIG)
    if raw is not None:
        for k, v in raw.items():
            if k in DEFAULT_CONFIG:
                cfg[k] = v
    if not isinstance(cfg['enabled'], bool):
        raise ValueError('enabled 必须是布尔值 (true/false)')
    cfg['max_workers'] = _safe_int(cfg['max_workers'], 2, 1, 4)
    cfg['default_timeout'] = _safe_int(cfg['default_timeout'], 120, 5, 3600)
    cfg['max_timeout'] = _safe_int(cfg['max_timeout'], 3600, cfg['default_timeout'], 7200)
    cfg['queue_ttl'] = _safe_int(cfg['queue_ttl'], 300, 30)
    cfg['max_log_bytes'] = _safe_int(cfg['max_log_bytes'], 10 * 1024 * 1024, 64 * 1024, 50 * 1024 * 1024)
    cfg['retention_days'] = _safe_int(cfg['retention_days'], 14, 0)
    cfg['retention_min'] = _safe_int(cfg['retention_min'], 50, 10)
    cfg['heartbeat_interval'] = _safe_float(cfg['heartbeat_interval'], 15.0, 2.0)
    cfg['notify'] = bool(cfg.get('notify', True))
    cfg['notify_min_seconds'] = _safe_float(cfg['notify_min_seconds'], 25.0, 0.0)
    for key in ('allowed_roots', 'attached_projects'):
        if not isinstance(cfg[key], list):
            raise ValueError(f'{key} 必须是路径字符串列表')
        seen: set[str] = set()
        clean: list[str] = []
        for item in cfg[key]:
            p, reason = _parse_local_path(item, allow_root=(key != 'attached_projects'), normpath=True)
            if p is None:
                if reason == 'empty':
                    raise ValueError(f'{key} 必须是路径字符串列表')
                if reason == 'unsafe':
                    raise ValueError(f'{key} 不允许网络共享、设备路径或卷挂载点')
                if reason == 'root':
                    raise ValueError('attached_projects 不允许盘符根目录')
                raise ValueError(f'{key} 仅接受本地绝对路径')
            norm = str(p)
            if norm.casefold() not in seen:
                seen.add(norm.casefold())
                clean.append(norm)
        cfg[key] = clean
    cfg['dock_task_timeout'] = _safe_int(cfg['dock_task_timeout'], 300, 10, 3600)
    return cfg


def load_config(read_only: bool = False) -> dict:
    try:
        assert_real_dir_ancestors(CONFIG_FILE.parent)
        if STATE_DIR != CONFIG_FILE.parent:
            assert_real_dir_ancestors(STATE_DIR)
        if not os.path.lexists(CONFIG_FILE):
            cfg = normalize_config()
            if read_only:
                return cfg
            with config_lock(timeout=2.0):
                if not os.path.lexists(CONFIG_FILE):
                    with suppress(FileExistsError):
                        atomic_write_pinned(CONFIG_FILE, cfg, pin_dirs=(STATE_DIR,), replace=False)
                        return cfg
        pin_targets = tuple(dict.fromkeys((STATE_DIR, CONFIG_FILE.parent)))
        for attempt in range(8):
            try:
                with ExitStack() as pins:
                    if not pin_dir_handles(pin_targets, pins):
                        raise ValueError(f'配置目录或祖先不能是符号链接、联接点或非目录: {CONFIG_FILE.parent}')
                    raw = load_json(CONFIG_FILE)
                break
            except (PermissionError, ValueError) as exc:
                transient = (
                    isinstance(exc, PermissionError) and getattr(exc, 'winerror', None) in (5, 32, 33)
                    or isinstance(exc, ValueError) and str(exc).startswith('文件在读取时发生变化')
                )
                if not transient or attempt == 7:
                    raise
                time.sleep(min(0.03 * (attempt + 1), 0.15))
        if not isinstance(raw, dict):
            raise ValueError('配置顶层必须是 JSON 对象')
        return normalize_config(raw)
    except Exception as exc:
        cfg = normalize_config()
        cfg['_config_error'] = f'state/config.json 解析失败（已按安全策略拒绝执行）: {type(exc).__name__}: {exc}'
        return cfg


def save_config(cfg: dict) -> dict:
    clean = normalize_config(cfg)
    with config_lock():
        atomic_write_pinned(CONFIG_FILE, clean, pin_dirs=(STATE_DIR,))
    return clean


def _is_real_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return not is_name_surrogate_reparse(info) and stat.S_ISDIR(info.st_mode)


class _FILE_ATTRIBUTE_TAG_INFO(ctypes.Structure):
    _fields_ = [
        ('FileAttributes', wintypes.DWORD),
        ('ReparseTag', wintypes.DWORD),
    ]


def _check_handle_not_surrogate_reparse(handle: int, *, expect_dir: bool = False, strict: bool = False) -> bool:
    """Return True iff *handle* matches *expect_dir* and is not a name-surrogate reparse point."""
    kernel = _win_dll('kernel32')
    tag_info = _FILE_ATTRIBUTE_TAG_INFO()
    if not kernel.GetFileInformationByHandleEx(handle, 9, ctypes.byref(tag_info), ctypes.sizeof(tag_info)):
        err = ctypes.get_last_error()
        if strict or err not in (1, 50):  # ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED
            raise ctypes.WinError(err)
        return True
    is_dir = bool(tag_info.FileAttributes & stat.FILE_ATTRIBUTE_DIRECTORY)
    if is_dir != expect_dir:
        return False
    return not (
        tag_info.FileAttributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        and is_name_surrogate_reparse_tag(tag_info.ReparseTag)
    )


def _open_directory_handle(kernel, path: Path) -> int:
    # FILE_LIST_DIRECTORY, share read/write, OPEN_EXISTING, BACKUP_SEMANTICS | OPEN_REPARSE_POINT.
    for attempt in range(5):
        handle = kernel.CreateFileW(str(path), 0x01, 0x01 | 0x02, None, 3, 0x02000000 | 0x00200000, None)
        if handle != wintypes.HANDLE(-1).value:
            return handle
        err = ctypes.get_last_error()
        if err not in (32, 33) or attempt == 4:
            raise ctypes.WinError(err)
        time.sleep(0.02 + 0.01 * attempt)


def pin_real_dir(path: Path, stack: ExitStack) -> bool:
    """Hold a real directory without FILE_SHARE_DELETE until the caller exits."""
    path = _normalized_dir(path)
    if os.name != 'nt':
        st = path.lstat()
        return not is_name_surrogate_reparse(st) and stat.S_ISDIR(st.st_mode)

    # Pre-check existing ancestors and target before CreateFileW so an intermediate
    # name-surrogate reparse point is rejected without kernel traversal.
    for cur in (*reversed(path.parents), path):
        try:
            st = cur.lstat()
        except FileNotFoundError:
            raise
        except OSError:
            return False
        if is_name_surrogate_reparse(st) or not stat.S_ISDIR(st.st_mode):
            return False

    kernel = _win_dll('kernel32')
    handle = _open_directory_handle(kernel, path)
    registered = False
    try:
        if not _check_handle_not_surrogate_reparse(handle, expect_dir=True, strict=False):
            return False
        # Verify every component is a real directory before expanding 8.3 short names.
        if not all(_is_real_dir(p) for p in (*reversed(path.parents), path)):
            return False
        expected_path = _expand_short_path_safe(path)
        if expected_path != path and not all(_is_real_dir(p) for p in (*reversed(expected_path.parents), expected_path)):
            return False
        # OPEN_REPARSE_POINT only covers the last component. Never resolve the
        # expected path through a potentially substituted ancestor.
        buf = ctypes.create_unicode_buffer(32768)
        length = kernel.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
        if not length:
            raise ctypes.WinError(ctypes.get_last_error())
        if length >= len(buf) or Path(os.path.normpath(_strip_extended_prefix(buf.value))) != expected_path:
            return False
        stack.callback(kernel.CloseHandle, handle)
        registered = True
        return True
    finally:
        if not registered:
            kernel.CloseHandle(handle)


def pin_dir_handles(paths: Iterable[Path], stack: ExitStack) -> bool:
    with ExitStack() as local_stack:
        for path in paths:
            if not pin_real_dir(Path(path), local_stack):
                return False
        stack.push(local_stack.pop_all())
        return True


def _check_removal_dirs(path: Path) -> None:
    if not _is_local_nonroot_path(path) or '..' in path.parts:
        raise ValueError(f'清理仅接受非盘符根目录的本地绝对路径: {path}')
    for cur in (*reversed(path.parents), path):
        try:
            st = cur.lstat()
        except FileNotFoundError:
            break
        if is_name_surrogate_reparse(st) or not stat.S_ISDIR(st.st_mode):
            raise ValueError(f'拒绝清理符号链接、联接点或非目录: {cur}')


def _clear_readonly_attr(path: Path, st: os.stat_result) -> None:
    if not is_name_surrogate_reparse(st) and getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_READONLY:
        with suppress(OSError):
            os.chmod(path, stat.S_IWRITE)


def unlink_inbox_entry(path: Path, st: os.stat_result | None = None) -> bool:
    """Safely remove an inbox file, symlink, or junction (never a junction's contents or a real directory)."""
    if st is None:
        try:
            st = path.lstat()
        except FileNotFoundError:
            return False
    if is_name_surrogate_reparse(st):
        if stat.S_ISDIR(st.st_mode):
            try:
                retry_fs(path.rmdir)  # Remove a junction itself, never its contents.
            except FileNotFoundError:
                return False
            return True
        retry_fs(path.unlink, missing_ok=True)
        return True
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectoryError(f'拒绝删除普通目录: {path}')
    _clear_readonly_attr(path, st)
    retry_fs(path.unlink, missing_ok=True)
    return True


def safe_unlink_real_file(path: Path, *, expected_dir: Path | None = None) -> bool:
    path = Path(path)
    if expected_dir is not None and path.parent != expected_dir:
        return False
    try:
        parent = path.parent.absolute()
        _check_removal_dirs(parent)
        pin_targets = tuple(dict.fromkeys([Path(d).absolute() for d in (expected_dir, parent) if d is not None]))
        with ExitStack() as pins:
            if not pin_dir_handles(pin_targets, pins):
                return False
            st = path.lstat()
            if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
                return False
            _clear_readonly_attr(path, st)
            retry_fs(path.unlink)
            return True
    except (OSError, ValueError):
        return False


def safe_remove_real_dir(target_dir: Path) -> bool:
    target_dir = Path(target_dir)
    _check_removal_dirs(target_dir)
    if not os.path.lexists(target_dir):
        return False

    parent = target_dir.parent
    with ExitStack() as parent_pins:
        if not pin_dir_handles((parent,), parent_pins):
            raise ValueError(f'父目录不能是符号链接、联接点或非目录: {parent}')

        # Complete inspection and file deletion while pinning every traversed
        # directory handle, then release child handles before bottom-up rmdir.
        directories = [target_dir]
        files = []
        with ExitStack() as tree_pins:
            for directory in directories:
                _check_removal_dirs(directory)
                try:
                    pinned = pin_real_dir(directory, tree_pins)
                except FileNotFoundError:
                    if directory == target_dir:
                        return False
                    raise
                if not pinned:
                    raise ValueError(f'拒绝清理符号链接、联接点或非目录: {directory}')
                with os.scandir(directory) as entries:
                    for entry in entries:
                        path = Path(entry.path)
                        st = os.lstat(path)
                        if is_name_surrogate_reparse(st):
                            raise ValueError(f'目录内存在符号链接或联接点，拒绝清理: {path}')
                        if stat.S_ISDIR(st.st_mode):
                            directories.append(path)
                        else:
                            files.append(path)

            for path in files:
                _check_removal_dirs(path.parent)
                info = path.lstat()
                if is_name_surrogate_reparse(info):
                    raise ValueError(f'文件已变为符号链接或联接点，停止清理: {path}')
                if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_READONLY:
                    os.chmod(path, stat.S_IWRITE)
                retry_fs(path.unlink)

        for directory in reversed(directories):
            with ExitStack() as rmdir_pin:
                if directory != target_dir and not pin_real_dir(directory.parent, rmdir_pin):
                    raise ValueError(f'父目录已变为符号链接、联接点或非目录，停止清理: {directory.parent}')
                _check_removal_dirs(directory)
                dir_st = directory.lstat()
                if is_name_surrogate_reparse(dir_st) or not stat.S_ISDIR(dir_st.st_mode):
                    raise ValueError(f'目录已变为符号链接、联接点或非目录，停止清理: {directory}')
                if getattr(dir_st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_READONLY:
                    os.chmod(directory, stat.S_IWRITE)
                retry_fs(directory.rmdir)
    return True


def cleanup_pruned_files(pruned: dict, *, state_dir: Path | None = None) -> int:
    """Remove only the channel files and handoff directories belonging to pruned rows."""
    for row in pruned['tasks']:
        ch = Path(row['channel_dir'])
        if not _is_real_dir(ch) or not is_valid_task_id(row['id']):
            continue
        out, logs = ch / 'out', ch / 'logs'
        safe_unlink_real_file(out / f"{row['id']}.json", expected_dir=out)
        log_path = Path(row['log_path']) if row['log_path'] else logs / f"{row['id']}.log"
        safe_unlink_real_file(log_path, expected_dir=logs)

    removed = 0
    task_ids = {row['task_id'].casefold() for row in pruned['dock_tasks']}
    for raw in pruned['dock_handoff_dirs']:
        directory = Path(raw)
        if (
            directory.name.casefold() in task_ids and directory.parent.name.casefold() == 'dock'
            and directory.parent.parent.name.casefold() == CHANNEL_SUBDIR.casefold()
        ):
            with suppress(OSError, ValueError):
                if safe_remove_real_dir(directory):
                    removed += 1
    dock_logs_dir = (STATE_DIR if state_dir is None else Path(state_dir)) / DOCK_LOGS_SUBDIR
    if _is_real_dir(dock_logs_dir):
        for row in pruned['dock_tasks']:
            tid = row.get('task_id')
            if is_valid_task_id(tid):
                safe_unlink_real_file(dock_logs_dir / f'{tid}.log', expected_dir=dock_logs_dir)
    return removed


def all_channels(cfg: dict) -> list[Path]:
    """Return the central channel and explicitly attached project channels."""
    channels = [CENTRAL_BUS_DIR]
    seen = {str(CENTRAL_BUS_DIR).casefold()}
    if isinstance(cfg, dict) and cfg.get('_config_error'):
        return channels
    for proj in cfg.get('attached_projects') or []:
        if not isinstance(proj, str) or not proj.strip():
            continue
        p = Path(_strip_extended_prefix(proj.strip()))
        if not _is_real_dir(p):
            continue
        valid_cwd, _ = validate_cwd(proj, cfg)
        if valid_cwd is None:
            continue
        expanded = _expand_short_path_safe(p)
        if expanded != valid_cwd:
            continue
        ch = expanded / CHANNEL_SUBDIR
        if os.path.lexists(ch) and not _is_real_dir(ch):
            continue
        key = str(ch).casefold()
        if key not in seen:
            seen.add(key)
            channels.append(ch)
    return channels


def _is_store_stub(path: Path) -> bool:
    return '\\microsoft\\windowsapps\\' in str(path).lower()


def _is_ephemeral_shim(path: Path) -> bool:
    return 'plugin_cli_shims' in str(path).lower()


def _windows_dir() -> Path:
    if os.name == 'nt':
        with suppress(OSError, AttributeError):
            buf = ctypes.create_unicode_buffer(32768)
            size = _win_dll('kernel32').GetWindowsDirectoryW(buf, len(buf))
            if 0 < size < len(buf) and Path(buf.value).is_absolute():
                return Path(buf.value)
    root = Path(os.environ.get('SystemRoot') or r'C:\Windows')
    return root if root.is_absolute() else Path(r'C:\Windows')


def _system32_exe(name: str) -> Path | None:
    if Path(name).anchor or '..' in Path(name).parts:
        return None
    exe = _windows_dir() / 'System32' / name
    with suppress(OSError):
        if exe.is_absolute() and exe.is_file() and not is_name_surrogate_reparse(exe.lstat()):
            return exe
    return None


def system_powershell_exe() -> Path | None:
    return _system32_exe(r'WindowsPowerShell\v1.0\powershell.exe')


def _is_project_bin(path: Path) -> bool:
    return str(path).casefold().endswith((r'\.venv\scripts', r'\venv\scripts', r'\node_modules\.bin'))


def _host_path_entries(entries: list[str]):
    try:
        cwd = Path(_strip_extended_prefix(Path.cwd()))
    except OSError:
        cwd = None
    seen: set[Path] = set()
    for entry in entries:
        path, _ = _parse_local_path(entry.strip().strip('"'), normpath=True)
        if path is None or path == cwd or path in seen or _is_ephemeral_shim(path):
            continue
        seen.add(path)
        yield path


def trusted_host_path(registry_path: list[str] | None = None) -> str:
    registry = read_registry_path() if registry_path is None else registry_path
    env_path = os.environ.get('PATH') or os.environ.get('Path') or ''
    return os.pathsep.join(map(str, _host_path_entries(registry + env_path.split(os.pathsep))))


def _resolve_trusted_file(
    cand: Path,
    *,
    allow_reparse: bool = True,
    expand_short: bool = False,
    reject_store_stub: bool = False,
    reject_input_untrusted: bool = False,
) -> Path | None:
    if not allow_reparse:
        if not _is_real_regular_file(cand):
            return None
        real = Path(_strip_extended_prefix(cand))
    else:
        p, _ = _parse_local_path(str(cand))
        if p is None:
            return None
        if reject_input_untrusted and (_is_ephemeral_shim(p) or _is_project_bin(p.parent)):
            return None
        if not _check_reparse_targets_safe(p)[0]:
            return None
        try:
            real = resolve_clean(p, strict=True)
        except (OSError, RuntimeError, ValueError):
            return None
    if expand_short:
        real = _expand_short_path_safe(real)
    if not _is_local_drive_path(real) or '..' in real.parts:
        return None
    if allow_reparse:
        if expand_short:
            if not _is_real_regular_file(real):
                return None
        elif not real.is_file():
            return None
    if _is_ephemeral_shim(real) or _is_project_bin(real.parent):
        return None
    if reject_store_stub and _is_store_stub(real):
        return None
    return real


def _is_trusted_candidate_file(cand: Path) -> bool:
    return _resolve_trusted_file(cand, reject_input_untrusted=True) is not None


def _which_trusted(exe_names: tuple[str, ...], search_path: str) -> Path | None:
    for entry in _host_path_entries(search_path.split(os.pathsep)):
        if _is_project_bin(entry):
            continue
        for name in exe_names:
            cand = entry / name
            if _is_trusted_candidate_file(cand):
                return cand
    return None


_PYTHON_EXE_RE = re.compile(r'^python(?:\d+(?:\.\d+)*)?\.exe$', re.I)
_PYTHONW_EXE_RE = re.compile(r'^pythonw(?:\d+(?:\.\d+)*)?\.exe$', re.I)
_UV_PY_DIR_RE = re.compile(r'^cpython-(\d+)\.(\d+)\.(\d+)([A-Za-z0-9._+-]*)-windows-([^-]+)(?:-.*)?$', re.I)
_py_version_cache_lock = threading.Lock()
_py_version_cache: dict[tuple[str, int, int], bool] = {}


class _VS_FIXEDFILEINFO(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        'dwSignature', 'dwStrucVersion', 'dwFileVersionMS', 'dwFileVersionLS',
        'dwProductVersionMS', 'dwProductVersionLS', 'dwFileFlagsMask', 'dwFileFlags',
        'dwFileOS', 'dwFileType', 'dwFileSubtype', 'dwFileDateMS', 'dwFileDateLS',
    )]


def _is_python_pe_311_plus(path: Path, exe_re: re.Pattern[str]) -> bool:
    """Passively verify CPython 3.11+ PE version resources without executing the binary."""
    if os.name != 'nt':
        return False
    dll = _win_dll('version')
    dummy = wintypes.DWORD(0)
    size = dll.GetFileVersionInfoSizeW(str(path), ctypes.byref(dummy))
    if not size:
        return False
    buf = ctypes.create_string_buffer(size)
    if not dll.GetFileVersionInfoW(str(path), 0, size, buf):
        return False
    ptr = ctypes.c_void_p()
    length = wintypes.UINT(0)
    if not dll.VerQueryValueW(buf, '\\', ctypes.byref(ptr), ctypes.byref(length)):
        return False
    if not ptr.value or length.value < ctypes.sizeof(_VS_FIXEDFILEINFO):
        return False
    fixed = ctypes.cast(ptr, ctypes.POINTER(_VS_FIXEDFILEINFO)).contents
    if fixed.dwSignature != 0xFEEF04BD:
        return False
    ver_ms = fixed.dwProductVersionMS or fixed.dwFileVersionMS
    major = (ver_ms >> 16) & 0xFFFF
    minor = ver_ms & 0xFFFF
    if (major, minor) < (3, 11):
        return False

    translations: list[tuple[int, int]] = []
    t_ptr = ctypes.c_void_p()
    t_len = wintypes.UINT(0)
    if dll.VerQueryValueW(buf, '\\VarFileInfo\\Translation', ctypes.byref(t_ptr), ctypes.byref(t_len)) and t_ptr.value:
        pair_count = t_len.value // 4
        if pair_count > 0:
            words = ctypes.cast(t_ptr, ctypes.POINTER(wintypes.WORD * (pair_count * 2))).contents
            for idx in range(pair_count):
                translations.append((int(words[idx * 2]), int(words[idx * 2 + 1])))
    if not translations:
        translations.extend(((0x0409, 0x04B0), (0x0000, 0x04B0)))

    def query_str(lang: int, cp: int, key: str) -> str:
        sp = ctypes.c_void_p()
        sl = wintypes.UINT(0)
        if dll.VerQueryValueW(buf, f'\\StringFileInfo\\{lang:04x}{cp:04x}\\{key}', ctypes.byref(sp), ctypes.byref(sl)):
            if sp.value and sl.value:
                return ctypes.wstring_at(sp.value, sl.value).rstrip('\0').strip()
        return ''

    for lang, cp in translations:
        product = query_str(lang, cp, 'ProductName')
        orig_name = query_str(lang, cp, 'OriginalFilename')
        if 'python' in product.casefold():
            if not orig_name or exe_re.fullmatch(orig_name):
                return True
    return False


def _is_pythonw_pe_311_plus(path: Path) -> bool:
    return _is_python_pe_311_plus(path, _PYTHONW_EXE_RE)


def _is_real_regular_file(path: Path) -> bool:
    raw = str(path)
    if not raw or '\0' in raw:
        return False
    raw_bs = raw.replace('/', '\\')
    if raw_bs.startswith('\\??\\') or _is_unsafe_reparse_target(raw_bs):
        return False
    norm = Path(_strip_extended_prefix(raw))
    if not _is_local_nonroot_path(norm) or '..' in norm.parts:
        return False
    for cur in (*reversed(norm.parents), norm):
        try:
            st = cur.lstat()
        except OSError:
            return False
        if is_name_surrogate_reparse(st):
            return False
        if cur == norm:
            return stat.S_ISREG(st.st_mode)
        if not stat.S_ISDIR(st.st_mode):
            return False
    return False


def _resolve_trusted_python_exe(
    cand: Path, *, allow_reparse: bool = True, exe_re: re.Pattern[str] | None = None,
) -> Path | None:
    real = _resolve_trusted_file(cand, allow_reparse=allow_reparse, expand_short=True, reject_store_stub=True)
    if real is None:
        return None
    if exe_re is not None and not exe_re.fullmatch(real.name):
        return None
    return real


def _is_python_311_plus(exe: Path) -> bool:
    real = _resolve_trusted_python_exe(exe)
    if real is None:
        return False
    try:
        st = real.lstat()
        if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
            return False
    except OSError:
        return False
    cache_key = (str(real).casefold(), st.st_mtime_ns, st.st_size)
    with _py_version_cache_lock:
        cached = _py_version_cache.get(cache_key)
    if cached is not None:
        return cached
    ok = False
    with suppress(OSError, subprocess.SubprocessError):
        res = subprocess.run(
            [str(real), '-I', '-B', '-c', 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        ok = res.returncode == 0
    with _py_version_cache_lock:
        if len(_py_version_cache) >= 128:
            _py_version_cache.clear()
        _py_version_cache[cache_key] = ok
    return ok


def _uv_python_candidates(uv_root: Path, exe_name: str) -> Iterable[Path]:
    if not _check_reparse_targets_safe(uv_root)[0] or not _is_real_dir(uv_root):
        return
    candidates: list[tuple[int, int, int, bool, bool, Path]] = []
    with suppress(OSError):
        with os.scandir(uv_root) as entries:
            for entry in entries:
                m = _UV_PY_DIR_RE.fullmatch(entry.name)
                if not m:
                    continue
                major, minor, patch = int(m[1]), int(m[2]), int(m[3])
                if (major, minor) < (3, 11):
                    continue
                directory = Path(entry.path)
                if not _is_real_dir(directory):
                    continue
                exe = directory / exe_name
                try:
                    st = exe.lstat()
                except OSError:
                    continue
                if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode) or _is_store_stub(exe):
                    continue
                is_64 = m[5].casefold() in ('x86_64', 'aarch64')
                candidates.append((major, minor, patch, not m[4], is_64, exe))
    for *_, exe in sorted(candidates, reverse=True):
        yield exe


def read_registry_path() -> list[str]:
    """Read fresh Machine + User PATH from Windows Registry (zero-restart env refresh)."""
    if winreg is None:
        return []
    entries: list[str] = []
    locations = (
        (winreg.HKEY_CURRENT_USER, r'Environment'),
        (winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'),
    )
    for hive, sub in locations:
        try:
            with winreg.OpenKey(hive, sub) as key:
                val, _ = winreg.QueryValueEx(key, 'Path')
                if isinstance(val, str):
                    expanded = os.path.expandvars(val)
                    entries.extend(part.strip().strip('"') for part in expanded.split(os.pathsep) if part.strip())
        except OSError:
            continue
    return entries


def _installed_python_candidates(exe_name: str) -> Iterable[Path]:
    appdata = Path(os.environ.get('APPDATA') or Path.home() / 'AppData/Roaming')
    if _is_local_drive_path(appdata):
        yield from _uv_python_candidates(appdata / 'uv' / 'python', exe_name)
    for entry in _host_path_entries(trusted_host_path().split(os.pathsep)):
        if not _is_project_bin(entry) and not _is_store_stub(entry / exe_name):
            yield entry / exe_name


def discover_python(*, execute_probe: bool = True) -> Path | None:
    """Dynamically find real Python 3.11+ (avoiding Windows Store stubs and reparse ancestors)."""
    cur = Path(sys.executable)
    if _PYTHONW_EXE_RE.fullmatch(cur.name):
        sibling = cur.with_name(re.sub(r'^pythonw', 'python', cur.name, flags=re.I))
        if sibling.is_file():
            cur = sibling
        elif cur.with_name('python.exe').is_file():
            cur = cur.with_name('python.exe')
    if sys.version_info >= (3, 11) and _PYTHON_EXE_RE.fullmatch(cur.name):
        resolved_cur = _resolve_trusted_python_exe(cur)
        if resolved_cur is not None and _PYTHON_EXE_RE.fullmatch(resolved_cur.name):
            return resolved_cur
    for path in _installed_python_candidates('python.exe'):
        cand = _resolve_trusted_python_exe(path)
        if cand is None or not _PYTHON_EXE_RE.fullmatch(cand.name):
            continue
        valid = _is_python_311_plus(cand) if execute_probe else _is_python_pe_311_plus(cand, _PYTHON_EXE_RE)
        if valid:
            return cand
    return None


def discover_pythonw() -> Path | None:
    # Discovery runs before startup ACL checks. Never execute either interpreter here.
    py = discover_python(execute_probe=False)
    if py:
        names = ['pythonw.exe']
        versioned = re.sub(r'^python', 'pythonw', py.name, flags=re.I)
        if versioned.casefold() != 'pythonw.exe':
            names.append(versioned)
        for name in names:
            pw = _resolve_trusted_python_exe(py.with_name(name))
            if pw is not None and _PYTHONW_EXE_RE.fullmatch(pw.name):
                return pw
    for path in _installed_python_candidates('pythonw.exe'):
        pw = _resolve_trusted_python_exe(path)
        if pw is not None and _PYTHONW_EXE_RE.fullmatch(pw.name) and _is_pythonw_pe_311_plus(pw):
            return pw
    return py


def discover_pwsh(search_path: str | None = None) -> Path | None:
    """Find PowerShell 7 if natively installed, else built-in Windows PowerShell 5.1."""
    path = search_path if search_path is not None else trusted_host_path()
    found = _which_trusted(('pwsh.exe',), path)
    if found:
        return found
    pf_raw = (os.environ.get('ProgramFiles', r'C:\Program Files') or '').strip()
    if pf_raw:
        pf = Path(_strip_extended_prefix(pf_raw))
        for cand in (pf / 'PowerShell' / '7' / 'pwsh.exe', pf / 'PowerShell' / '7-preview' / 'pwsh.exe'):
            if _is_trusted_candidate_file(cand):
                return cand
    return system_powershell_exe()


def discover_node(search_path: str | None = None) -> Path | None:
    """Find native Node.js (PATH, Program Files, Volta, nvm)."""
    path = search_path if search_path is not None else trusted_host_path()
    found = _which_trusted(('node.exe',), path)
    if found:
        return found
    cands: list[Path] = []
    nvm_sym = (os.environ.get('NVM_SYMLINK') or '').strip()
    if nvm_sym:
        cands.append(Path(_strip_extended_prefix(nvm_sym)) / 'node.exe')
    pf_raw = (os.environ.get('ProgramFiles', r'C:\Program Files') or '').strip()
    if pf_raw:
        cands.append(Path(_strip_extended_prefix(pf_raw)) / 'nodejs' / 'node.exe')
    local_raw = (os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData/Local')) or '').strip()
    if local_raw:
        cands.append(Path(_strip_extended_prefix(local_raw)) / 'Volta' / 'bin' / 'node.exe')
    for cand in cands:
        if _is_trusted_candidate_file(cand):
            return cand
    return None


def is_valid_env_entry(key: object, value: object) -> bool:
    return (
        isinstance(key, str) and bool(key) and '=' not in key and '\0' not in key
        and isinstance(value, str) and '\0' not in value
    )


def _project_path_entries(cwd: Path) -> list[str]:
    try:
        cwd_real = Path(_strip_extended_prefix(cwd.resolve(strict=True)))
    except (OSError, RuntimeError, ValueError):
        return []
    entries = []
    for rel in ('.venv/Scripts', 'venv/Scripts', 'node_modules/.bin'):
        directory = cwd / rel
        if not _is_real_dir(directory.parent) or not _is_real_dir(directory):
            continue
        with suppress(OSError, RuntimeError, ValueError):
            if Path(_strip_extended_prefix(directory.resolve(strict=True))).is_relative_to(cwd_real):
                entries.append(str(directory))
    return entries


def build_host_env(
    cwd: Path | None = None,
    extra: dict[str, str] | None = None,
    *,
    registry_path: list[str] | None = None,
) -> dict[str, str]:
    """3-tier deterministic Windows host environment: Project -> Registry/User Toolchains -> System."""
    env = os.environ.copy()
    reg_entries = registry_path if registry_path is not None else read_registry_path()
    orig = env.get('PATH') or env.get('Path') or ''
    base_search = os.pathsep.join(reg_entries + orig.split(os.pathsep))

    prefix = _project_path_entries(cwd) if cwd is not None else []
    for exe in (discover_python(), discover_node(base_search), discover_pwsh(base_search)):
        if exe and exe.is_file():
            prefix.append(str(exe.parent))
    for extra_bin in (Path.home() / '.local' / 'bin', Path.home() / '.cargo' / 'bin'):
        if extra_bin.is_dir():
            prefix.append(str(extra_bin))

    seen: set[str] = set()
    merged: list[str] = []
    for entry in prefix + reg_entries + orig.split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or _is_ephemeral_shim(Path(entry)):
            continue
        k = entry.casefold()
        if k not in seen:
            seen.add(k)
            merged.append(entry)
    for ek in [ek for ek in env if ek.casefold() == 'path']:
        env.pop(ek)
    env['PATH'] = os.pathsep.join(merged)
    env['PYTHONUTF8'] = '1'
    env['PYTHONIOENCODING'] = 'utf-8'
    env['NO_COLOR'] = '1'
    env['TERM'] = 'dumb'
    env['GIT_TERMINAL_PROMPT'] = '0'
    if extra:
        for k, v in extra.items():
            if not is_valid_env_entry(k, v):
                continue
            for ek in [ek for ek in env if ek.casefold() == k.casefold()]:
                env.pop(ek)
            env[k] = v
    for ek in [ek for ek in env if ek.casefold() == ENV_ALLOW_NESTED.casefold()]:
        env.pop(ek)
    return env


def detect_tools(registry_path: list[str] | None = None) -> dict[str, str]:
    host_path = trusted_host_path(registry_path=registry_path)
    tools: dict[str, str] = {}
    py = discover_python()
    if py:
        tools['python'] = str(py)
    pwsh = discover_pwsh(host_path)
    if pwsh and pwsh.name.lower() == 'pwsh.exe':
        tools['pwsh'] = str(pwsh)
    powershell = system_powershell_exe()
    if powershell:
        tools['powershell'] = str(powershell)
    node = discover_node(host_path)
    npm_names = ('npm.cmd', 'npm.exe')
    if node:
        tools['node'] = str(node)
        for filename in npm_names:
            npm = node.parent / filename
            if npm.is_file():
                tools['npm'] = str(npm)
                break
    for name in ('git', 'uv', 'gh', 'npm'):
        if name in tools:
            continue
        names = npm_names if name == 'npm' else (f'{name}.exe',)
        found = _which_trusted(names, host_path)
        if found:
            tools[name] = str(found)
    return tools


def _win32_user_identity() -> tuple[str, str]:
    """Get the account name and process token SID independently of environment variables."""
    sam = sid = ''
    if os.name != 'nt':
        return sam, sid
    with suppress(Exception):
        secur32 = _win_dll('secur32')
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.ULONG(len(buf))
        if secur32.GetUserNameExW(2, buf, ctypes.byref(size)):  # NameSamCompatible
            sam = buf.value
    with suppress(Exception):
        kernel = _win_dll('kernel32')
        advapi = _win_dll('advapi32')
        token = wintypes.HANDLE()
        if advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            try:
                size = wintypes.DWORD()
                advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser
                data = ctypes.create_string_buffer(size.value)
                if advapi.GetTokenInformation(token, 1, data, size, ctypes.byref(size)):
                    # TOKEN_USER starts with SID_AND_ATTRIBUTES.Sid.
                    psid = ctypes.c_void_p.from_buffer(data)
                    text = wintypes.LPWSTR()
                    if advapi.ConvertSidToStringSidW(psid, ctypes.byref(text)):
                        try:
                            sid = text.value
                        finally:
                            kernel.LocalFree(text)
            finally:
                kernel.CloseHandle(token)
    return sam, sid


def _decode_icacls(output: str | bytes) -> str:
    if isinstance(output, str):
        return output
    try:
        return output.decode('utf-8-sig')
    except UnicodeDecodeError:
        return output.decode(locale.getencoding(), errors='replace')


_SYSTEM_SID = 'S-1-5-18'
_ADMIN_SID = 'S-1-5-32-544'
_TRUSTED_INSTALLER_SID = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'


_ACL_WRITE_MASK = (
    0x02 | 0x04 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000 |
    0x01000000 | 0x02000000 | 0x10000000 | 0x40000000
)
_ACL_READ_MASK = 0x01 | 0x08 | 0x20 | 0x80 | 0x20000 | 0x80000000 | 0x20000000
_acl_context = threading.local()


class _ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [('AceCount', wintypes.DWORD), ('AclBytesInUse', wintypes.DWORD), ('AclBytesFree', wintypes.DWORD)]


class _ACE_HEADER(ctypes.Structure):
    _fields_ = [('AceType', ctypes.c_ubyte), ('AceFlags', ctypes.c_ubyte), ('AceSize', wintypes.WORD)]


def _lookup_sid_principal(ptr: ctypes.c_void_p, sid: str) -> str:
    name, domain = ctypes.create_unicode_buffer(512), ctypes.create_unicode_buffer(512)
    n, d, use = wintypes.DWORD(len(name)), wintypes.DWORD(len(domain)), wintypes.DWORD()
    if _win_dll('advapi32').LookupAccountSidW(
        None, ptr, name, ctypes.byref(n), domain, ctypes.byref(d), ctypes.byref(use),
    ) and name.value:
        return f'{domain.value}\\{name.value}' if domain.value else name.value
    return sid


def _is_private_dir_path(target: Path) -> bool:
    norm = _normalized_dir(target)
    return norm.is_relative_to(_normalized_dir(STATE_DIR)) or norm.is_relative_to(_normalized_dir(CENTRAL_BUS_DIR))


def _private_dir_key_subdirs(target: Path) -> list[Path]:
    normalized = _normalized_dir(target)
    if normalized == _normalized_dir(STATE_DIR):
        names = ('tmp',)
    elif normalized == _normalized_dir(CENTRAL_BUS_DIR):
        names = ('in', 'out', 'logs', 'quarantined-in')
    else:
        return []
    return [sub for name in names if os.path.lexists(sub := target / name)]


_SID_PREFIX = re.compile(r'^S-\d-', re.I)


def _build_acl_remediation(target: Path, explicit: Iterable[str] = (), *, is_file: bool = False) -> str:
    _, sid = _win32_user_identity()
    user_principal = f'*{sid}' if sid and _SID_PREFIX.match(sid) else '%USERNAME%'
    parts = [f'icacls "{target}" /inheritance:r']
    unmapped = []
    for principal in explicit:
        if _SID_PREFIX.match(principal):
            unmapped.append(principal)
        else:
            parts.append(f'/remove:g "{principal}"')
    rights = 'F' if is_file else '(OI)(CI)F'
    for account in (user_principal, '*S-1-5-18', '*S-1-5-32-544'):
        parts.append(f'/grant:r "{account}:{rights}"')
    hint = ' '.join(parts)
    if unmapped:
        hint += '\n另需在 PowerShell 中通过 Get-Acl 和 Set-Acl 删除以下未映射 SID 的显式允许条目：' + ', '.join(unmapped)
    return hint


def _read_dacl_aces_win32(p_dacl: ctypes.c_void_p):
    advapi = _win_dll('advapi32')
    info = _ACL_SIZE_INFORMATION()
    if not advapi.GetAclInformation(p_dacl, ctypes.byref(info), ctypes.sizeof(info), 2):  # AclSizeInformation
        raise OSError(f'GetAclInformation 失败 (error={ctypes.get_last_error()})')
    for index in range(info.AceCount):
        p_ace = ctypes.c_void_p()
        if not advapi.GetAce(p_dacl, index, ctypes.byref(p_ace)) or not p_ace.value:
            raise OSError(f'GetAce({index}) 失败 (error={ctypes.get_last_error()})')
        yield _ACE_HEADER.from_address(p_ace.value), p_ace.value


def _inspect_path_dacl(target: Path, *, check_read: bool) -> tuple[list[str], dict[str, str]]:
    """Decide trust by SID. Account names are only for diagnostics and repair."""
    warnings: list[str] = []
    explicit: dict[str, str] = {}
    trusted = {_SYSTEM_SID, _ADMIN_SID, 'S-1-3-0', 'S-1-3-4'}
    if current := _win32_user_identity()[1]:
        trusted.add(current.upper())
    if not check_read:
        trusted.add(_TRUSTED_INSTALLER_SID)
    ancestor = getattr(_acl_context, 'ancestor', False)
    write_mask = _ACL_WRITE_MASK
    if ancestor and target == Path(target.anchor):
        write_mask &= ~0x04  # FILE_ADD_SUBDIRECTORY at the drive root allows creating siblings.
    checked = write_mask | (_ACL_READ_MASK if check_read else 0)
    advapi = _win_dll('advapi32')
    kernel = _win_dll('kernel32')
    p_dacl, p_sd = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        err = advapi.GetNamedSecurityInfoW(str(target), 1, 0x4, None, None, ctypes.byref(p_dacl), None, ctypes.byref(p_sd))
        if err:
            raise OSError(f'GetNamedSecurityInfoW 失败 (error={err})')
        if not p_dacl.value:
            raise OSError('NULL DACL 允许所有人完全访问')
        for header, address in _read_dacl_aces_win32(p_dacl):
            if ancestor and header.AceFlags & 0x08:  # INHERIT_ONLY_ACE
                continue
            # Deny, audit, alarm and system policy ACEs cannot grant file access.
            if header.AceType in (1, 2, 3, 6, 7, 8, 10, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21):
                continue
            if header.AceType != 0:
                warnings.append(f'{target}: 不支持的 ACE 类型 {header.AceType}，无法验证权限')
                continue
            # Eight bytes precede the SID, which has an 8-byte header and a DWORD per subauthority.
            if header.AceSize < 16 or header.AceSize < 16 + 4 * ctypes.c_ubyte.from_address(address + 9).value:
                warnings.append(f'{target}: 无效的允许 ACE 长度')
                continue
            mask = wintypes.DWORD.from_address(address + 4).value
            if not mask & checked:
                continue
            ptr = ctypes.c_void_p(address + 8)
            text = wintypes.LPWSTR()
            if not advapi.ConvertSidToStringSidW(ptr, ctypes.byref(text)):
                warnings.append(f'{target}: ConvertSidToStringSidW 失败 (error={ctypes.get_last_error()})')
                continue
            try:
                sid = text.value
            finally:
                kernel.LocalFree(text)
            if not sid:
                warnings.append(f'{target}: 无法读取 ACE SID')
                continue
            if sid.upper() in trusted:
                continue
            principal = _lookup_sid_principal(ptr, sid)
            access = '写' if mask & write_mask else '读'
            warnings.append(f'{target}: 检测到未授权{access}权限条目: {principal} (0x{mask:08X})')
            if not header.AceFlags & 0x10:  # INHERITED_ACE
                explicit.setdefault(sid, principal)
    except OSError as exc:
        warnings.append(f'{target}: DACL 检查失败: {exc}')
    finally:
        if p_sd.value:
            kernel.LocalFree(p_sd)
    return warnings, explicit


def _inspect_dir_acl(target_dir: Path, *, check_read: bool | None = None) -> tuple[dict, list[str]]:
    """Report unsafe grants and identify those that survive disabling inheritance."""
    target = Path(target_dir)
    if check_read is None:
        check_read = _is_private_dir_path(target)
    warnings: list[str] = []
    explicit: dict[str, str] = {}

    def report() -> tuple[dict, list[str]]:
        explicit_list = list(explicit.values())
        acl = {
            'ok': not warnings,
            'path': str(target),
            'warnings': warnings,
            'remediation': _build_acl_remediation(target, explicit_list),
        }
        return acl, explicit_list

    try:
        st = target.lstat()
        if is_name_surrogate_reparse(st) or not stat.S_ISDIR(st.st_mode):
            warnings.append(f'目标目录不能是符号链接、联接点或非目录: {target}')
            return report()
    except FileNotFoundError:
        return report()
    except OSError as exc:
        warnings.append(f'{target}: 检查目录失败: {exc}')
        return report()

    _check_owner_sid(target, warnings, check_read=check_read)
    dacl_warnings, dacl_explicit = _inspect_path_dacl(target, check_read=check_read)
    warnings.extend(dacl_warnings)
    explicit.update(dacl_explicit)
    return report()


def _file_owner_sid_win32(path: Path) -> tuple[str, str]:
    """Read the file owner SID via Win32 GetNamedSecurityInfoW."""
    if os.name != 'nt':
        return '', ''
    advapi = _win_dll('advapi32')
    kernel = _win_dll('kernel32')
    p_owner = ctypes.c_void_p()
    p_sd = ctypes.c_void_p()
    # SE_FILE_OBJECT = 1, OWNER_SECURITY_INFORMATION = 0x1
    err = advapi.GetNamedSecurityInfoW(
        str(path), 1, 0x00000001, ctypes.byref(p_owner), None, None, None, ctypes.byref(p_sd),
    )
    if err != 0:
        return '', f'GetNamedSecurityInfoW 失败 (error={err})'
    try:
        if not p_owner.value:
            return '', '无法获取文件所有者 SID'
        sid_ptr = wintypes.LPWSTR()
        if not advapi.ConvertSidToStringSidW(p_owner, ctypes.byref(sid_ptr)):
            return '', f'ConvertSidToStringSidW 失败 (error={ctypes.get_last_error()})'
        try:
            return str(sid_ptr.value or ''), ''
        finally:
            kernel.LocalFree(sid_ptr)
    finally:
        if p_sd.value:
            kernel.LocalFree(p_sd)


def _check_owner_sid(target: Path, warnings: list[str], *, check_read: bool) -> str:
    """An untrusted owner can rewrite even a restrictive DACL."""
    if os.name != 'nt':
        return ''
    try:
        owner_sid, error = _file_owner_sid_win32(target)
    except OSError as exc:
        owner_sid, error = '', str(exc)
    if error or not owner_sid:
        warnings.append(f'{target}: 无法验证所有者 SID: {error or "unknown"}')
        return owner_sid
    _, current_sid = _win32_user_identity()
    trusted = {current_sid.upper(), _SYSTEM_SID, _ADMIN_SID}
    if not check_read:
        trusted.add(_TRUSTED_INSTALLER_SID)
    if owner_sid.upper() not in trusted:
        warnings.append(f'{target}: 所有者 SID 未受信任: {owner_sid}')
    return owner_sid


def check_file_acl_private(path: Path) -> dict:
    """Fail-closed read-only check that a regular file has a trusted owner SID and private DACL."""
    target = _normalized_dir(path)
    warnings: list[str] = []

    def report() -> dict:
        return {
            'ok': not warnings,
            'path': str(target),
            'warnings': warnings,
        }

    try:
        assert_real_dir_ancestors(target.parent)
        st = target.lstat()
    except (OSError, ValueError) as exc:
        warnings.append(f'{target}: 无法校验目标文件: {exc}')
        return report()
    if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
        warnings.append(f'目标文件不能是符号链接、联接点或非普通文件: {target}')
        return report()
    if os.name != 'nt':
        return report()

    try:
        with ExitStack() as pins:
            if not pin_dir_handles((target.parent,), pins):
                warnings.append(f'父目录不能是符号链接、联接点或非目录: {target.parent}')
                return report()
            st_pinned = target.lstat()
            if (
                is_name_surrogate_reparse(st_pinned)
                or not stat.S_ISREG(st_pinned.st_mode)
                or not os.path.samestat(st, st_pinned)
            ):
                warnings.append(f'目标文件在校验期间发生变化或类型不合法: {target}')
                return report()

            _check_owner_sid(target, warnings, check_read=True)
            dacl_warnings, _ = _inspect_path_dacl(target, check_read=True)
            warnings.extend(dacl_warnings)

            st_after = target.lstat()
            if (
                is_name_surrogate_reparse(st_after)
                or not stat.S_ISREG(st_after.st_mode)
                or not os.path.samestat(st_pinned, st_after)
            ):
                warnings.append(f'目标文件在校验期间发生变化: {target}')
    except (OSError, ValueError) as exc:
        warnings.append(f'{target}: 文件 ACL 校验异常: {exc}')
    return report()


def purge_helper_cache_files(target_dir: Path) -> int:
    """Remove pre-existing UIA helper cache files inside a real directory."""
    target = _normalized_dir(target_dir)
    if not os.path.lexists(target):
        return 0
    assert_real_dir_ancestors(target)
    if not _is_real_dir(target):
        return 0
    removed = 0
    with ExitStack() as pins:
        if not pin_dir_handles((target,), pins):
            return 0
        candidates: list[Path] = []
        with os.scandir(target) as entries:
            for entry in entries:
                lower = entry.name.casefold()
                if (
                    (lower.startswith('dock_uia_helper_') and lower.endswith(('.exe', '.sha256')))
                    or lower.startswith('.tmp_dock_uia_')
                ):
                    candidates.append(Path(entry.path))
        for cand in candidates:
            if safe_unlink_real_file(cand, expected_dir=target):
                removed += 1
    return removed


def _tighten_state_file_acl(path: Path, original: os.stat_result) -> str:
    # Hold the verified file without FILE_SHARE_DELETE across the named DACL update.
    try:
        kernel = _win_dll('kernel32')
        handle = kernel.CreateFileW(str(path), 0, 0x03, None, 3, 0x00200000, None)
        if handle == wintypes.HANDLE(-1).value:
            error = ctypes.get_last_error()
            return '' if error in (2, 3) else f'CreateFileW 失败 (WinError {error})'
        try:
            st = path.lstat()
            if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode) or not os.path.samestat(original, st):
                return '文件在检查期间发生变化'
            return _set_private_dir_dacl_win32(path, _win32_user_identity()[1], is_file=True)
        finally:
            kernel.CloseHandle(handle)
    except FileNotFoundError:
        return ''
    except OSError as exc:
        return str(exc)


def _inspect_state_files(target: Path, *, tighten: bool = False) -> dict:
    warnings = []
    tightening_failures = []
    remediations = []
    tightened = False
    state_files = {CONFIG_FILE, CONFIG_LOCK_FILE, DB_FILE, LOCK_FILE, PID_FILE, WORKER_LOG, STOP_FILE, REFRESH_ENV_FILE}
    for directory in (target, *_private_dir_key_subdirs(target)):
        try:
            with ExitStack() as pins:
                if not pin_dir_handles((directory,), pins):
                    raise ValueError('目录或祖先是重解析点或非目录')
                entries = pins.enter_context(os.scandir(directory))
                for entry in entries:
                    path = Path(entry.path)
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if is_name_surrogate_reparse(st):
                            warnings.append(f'{path}: 状态文件不能是符号链接或联接点')
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            if path in state_files or path.name.casefold() == 'helper_compile.lock':
                                warnings.append(f'{path}: 状态文件不能是目录')
                            continue
                        # Windows DirEntry.stat lacks the file ID needed for the pinned repair check.
                        if tighten and not st.st_ino:
                            st = path.lstat()
                        if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
                            warnings.append(f'{path}: 状态文件不是普通文件')
                            continue
                        owner_warnings = []
                        _check_owner_sid(path, owner_warnings, check_read=True)
                        issues, explicit = _inspect_path_dacl(path, check_read=True)
                        warnings.extend(owner_warnings)
                        warnings.extend(issues)
                        if not issues and not owner_warnings:
                            continue
                        remediations.append(_build_acl_remediation(path, explicit.values(), is_file=True))
                        if not tighten or owner_warnings:
                            continue
                        failure = _tighten_state_file_acl(path, st)
                        if not failure:
                            tightened = True
                            continue
                        warning = f'{path}: 收紧权限失败: {failure}'
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        warning = f'{path}: 状态文件 ACL 校验异常: {exc}'
                    warnings.append(warning)
                    if tighten:
                        tightening_failures.append(warning)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            warnings.append(f'{directory}: 状态文件 ACL 校验异常: {exc}')
    return {
        'ok': not warnings, 'warnings': warnings, 'remediation': '\n'.join(remediations),
        'tightened': tightened, 'tightening_failures': tightening_failures,
    }


def check_dir_acl(target_dir: Path, *, check_read: bool | None = None) -> dict:
    effective_check_read = _is_private_dir_path(Path(target_dir)) if check_read is None else check_read
    acl, _ = _inspect_dir_acl(target_dir, check_read=effective_check_read)
    remediations = [] if acl['ok'] else [acl['remediation']]
    for sub in _private_dir_key_subdirs(Path(target_dir)):
        sub_acl, _ = _inspect_dir_acl(sub, check_read=effective_check_read)
        acl['warnings'].extend(sub_acl['warnings'])
        if not sub_acl['ok']:
            remediations.append(sub_acl['remediation'])
    if effective_check_read:
        files = _inspect_state_files(Path(target_dir))
        if not files['ok']:
            acl['warnings'].extend(files['warnings'])
            if files['remediation']:
                remediations.append(files['remediation'])
    acl['ok'] = not acl['warnings']
    if remediations:
        acl['remediation'] = '\n'.join(remediations)
    return acl


def _check_file_write_acl(target_file: Path) -> dict:
    """Verify no non-privileged local principal has write/modify/delete ACEs on *target_file*."""
    target = Path(target_file)
    warnings_list: list[str] = []
    explicit: dict[str, str] = {}

    def report() -> dict:
        return {
            'ok': not warnings_list,
            'path': str(target),
            'warnings': warnings_list,
            'remediation': _build_acl_remediation(target, explicit.values(), is_file=True),
        }

    try:
        st = target.lstat()
        if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
            warnings_list.append(f'目标文件不能是符号链接或非普通文件: {target}')
            return report()
    except OSError as exc:
        warnings_list.append(f'{target}: 检查文件失败: {exc}')
        return report()
    _check_owner_sid(target, warnings_list, check_read=False)
    dacl_warnings, dacl_explicit = _inspect_path_dacl(target, check_read=False)
    warnings_list.extend(dacl_warnings)
    explicit.update(dacl_explicit)
    return report()


def _check_ancestor_dirs_write_acl(path: Path) -> list[dict]:
    checks = []
    previous = getattr(_acl_context, 'ancestor', False)
    _acl_context.ancestor = True
    try:
        for ancestor in reversed(_normalized_dir(path).parents):
            warnings = []
            real = _is_real_dir(ancestor)
            if real:
                _check_owner_sid(ancestor, warnings, check_read=False)
                issues, _ = _inspect_path_dacl(ancestor, check_read=False)
                warnings.extend(issues)
            else:
                warnings.append(f'{ancestor}: 祖先目录不可访问或是符号链接、联接点或非目录')
            if warnings:
                # Never recommend replacing the DACL of a shared system directory.
                checks.append({
                    'ok': False, 'path': str(ancestor), 'warnings': warnings,
                    'remediation': f'请检查祖先目录 {ancestor} 的所有者和写权限',
                })
            if not real:
                break
    finally:
        _acl_context.ancestor = previous
    return checks


def check_app_root_acl(app_root: Path | None = None) -> dict:
    root = Path(app_root) if app_root is not None else APP_ROOT
    acl = check_dir_acl(root, check_read=False)
    pkg = root / 'gemini_bus'
    if not _is_real_dir(root):
        if acl['ok']:
            acl['warnings'].append(f'{root}: 无法验证安装目录')
            acl['ok'] = False
        return acl
    # -B prevents writes but Python still imports existing bytecode.
    cache = pkg / '__pycache__'
    cache_seen = False
    checks = _check_ancestor_dirs_write_acl(root)
    for directory, suffixes in ((pkg, ('.py', '.cs', '.pyd', '.dll')), (cache, ('.pyc',))):
        if directory == cache and not cache_seen and not os.path.lexists(cache):
            break
        directory_acl, _ = _inspect_dir_acl(directory, check_read=False)
        checks.append(directory_acl)
        if not _is_real_dir(directory):
            if directory_acl['ok']:
                directory_acl['warnings'].append(f'{directory}: 无法验证启动目录')
                directory_acl['ok'] = False
            break
        if directory == pkg:
            checks.append(_check_file_write_acl(pkg / 'run.py'))
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name.casefold()
                    st = entry.stat(follow_symlinks=False)
                    if is_name_surrogate_reparse(st):
                        directory_acl['warnings'].append(f'启动目录条目不能是符号链接或联接点: {entry.path}')
                        directory_acl['ok'] = False
                    elif directory == pkg and name == cache.name and stat.S_ISDIR(st.st_mode):
                        cache_seen = True
                    elif not stat.S_ISREG(st.st_mode):
                        directory_acl['warnings'].append(f'启动目录条目不是普通文件: {entry.path}')
                        directory_acl['ok'] = False
                    elif name.endswith(suffixes) and name != 'run.py':
                        checks.append(_check_file_write_acl(Path(entry.path)))
        except OSError as exc:
            directory_acl['warnings'].append(f'{directory}: 扫描启动文件失败: {exc}')
            directory_acl['ok'] = False
    for check in checks:
        if not check['ok']:
            acl['warnings'].extend(check['warnings'])
            acl['remediation'] = check['remediation'] if acl['ok'] else acl['remediation'] + '\n' + check['remediation']
            acl['ok'] = False
    return acl


def _set_private_dir_dacl_win32(target: Path, user_sid: str, *, is_file: bool = False) -> str:
    """Replace a private directory or state file DACL via Win32 SDDL."""
    if os.name != 'nt' or not re.fullmatch(r'S-\d+(?:-\d+)+', user_sid, re.I):
        return '无效的用户 SID，无法通过 Win32 API 收紧 DACL'
    advapi = _win_dll('advapi32')
    kernel = _win_dll('kernel32')
    flags = '' if is_file else 'OICI'
    sddl = f'D:P(A;{flags};FA;;;SY)(A;{flags};FA;;;BA)(A;{flags};FA;;;{user_sid})'
    p_sd = ctypes.c_void_p()
    # SDDL_REVISION_1 = 1
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(p_sd), None):
        return f'ConvertStringSecurityDescriptorToSecurityDescriptorW 失败 (error={ctypes.get_last_error()})'
    try:
        present = wintypes.BOOL()
        defaulted = wintypes.BOOL()
        p_dacl = ctypes.c_void_p()
        if not advapi.GetSecurityDescriptorDacl(p_sd, ctypes.byref(present), ctypes.byref(p_dacl), ctypes.byref(defaulted)):
            return f'GetSecurityDescriptorDacl 失败 (error={ctypes.get_last_error()})'
        if not present.value or not p_dacl.value:
            return '生成的 SDDL 未包含有效 DACL'
        # SE_FILE_OBJECT = 1, DACL_SECURITY_INFORMATION (0x4) | PROTECTED_DACL_SECURITY_INFORMATION (0x80000000)
        err = advapi.SetNamedSecurityInfoW(str(target), 1, 0x80000004, None, None, p_dacl, None)
        return '' if err == 0 else f'SetNamedSecurityInfoW 失败 (error={err})'
    finally:
        if p_sd.value:
            kernel.LocalFree(p_sd)


def _tighten_dir_acl(target: Path, explicit: list[str], icacls: Path) -> str:
    sam, sid = _win32_user_identity()
    if any(_SID_PREFIX.match(p) for p in explicit):
        # icacls /remove:g cannot resolve orphan SIDs (ERROR_NONE_MAPPED).
        return _set_private_dir_dacl_win32(target, sid)
    current_user = sam
    if not current_user:
        username = os.environ.get('USERNAME') or getpass.getuser()
        domain = os.environ.get('USERDOMAIN')
        current_user = f'{domain}\\{username}' if domain else username
    principals = [(current_user, 'SYSTEM', 'Administrators')]
    if sid:
        principals.append((f'*{sid}', '*S-1-5-18', '*S-1-5-32-544'))

    failure = ''
    for accounts in principals:
        cmd = [str(icacls), str(target), '/inheritance:r']
        for principal in explicit:
            cmd.extend(('/remove:g', principal))
        for account in accounts:
            cmd.extend(('/grant:r', f'{account}:(OI)(CI)F'))
        try:
            res = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, capture_output=True,
                timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            failure = str(exc)
            break
        if res.returncode == 0:
            failure = ''
            break
        output = getattr(res, 'stderr', None) or getattr(res, 'stdout', None) or b''
        failure = _decode_icacls(output).strip() or f'退出码 {res.returncode}'
    if failure and re.fullmatch(r'S-\d+(?:-\d+)+', sid, re.I):
        fallback = _set_private_dir_dacl_win32(target, sid)
        return f'icacls: {failure}；Win32 SDDL: {fallback}' if fallback else ''
    return failure


def ensure_private_dir_acl(target_dir: Path) -> dict:
    target = ensure_real_dir(Path(target_dir))
    with ExitStack() as pins:
        directories = (target, *_private_dir_key_subdirs(target))
        for directory in directories:
            try:
                if not pin_dir_handles((directory,), pins):
                    raise ValueError('目录或祖先是重解析点或非目录')
            except (OSError, ValueError) as exc:
                return {'ok': False, 'path': str(target), 'tightened': False, 'remediation': '',
                        'warnings': [f'{directory}: 无法固定目录，拒绝修改 ACL: {exc}']}
        reports = [_inspect_dir_acl(directory, check_read=True)[0] for directory in directories]
        files = _inspect_state_files(target, tighten=False)
        if files['ok'] and all(report['ok'] for report in reports):
            return {**reports[0], 'tightened': False}

        # Keep the directory pinned until the lock is released. Another writer may
        # have repaired the ACL and rebuilt the cache while we waited.
        is_central_bus = (
            _normalized_dir(target) == _normalized_dir(CENTRAL_BUS_DIR)
            and _normalized_dir(target) != _normalized_dir(STATE_DIR)
        )
        lock_path = (STATE_DIR if is_central_bus else target) / 'helper_compile.lock'
        try:
            pins.enter_context(single_instance_lock(lock_path, exclusive=True, retry_timeout=5.0))
        except (BusBusy, OSError, ValueError) as exc:
            return {'ok': False, 'path': str(target), 'tightened': False, 'remediation': '',
                    'warnings': [f'{lock_path}: 无法获取独占锁，拒绝修改 ACL: {exc}']}

        failures = []
        tightened = False
        for directory in directories:
            acl, explicit = _inspect_dir_acl(directory, check_read=True)
            if acl['ok']:
                continue
            icacls = _system32_exe('icacls.exe')
            if icacls:
                failure = _tighten_dir_acl(directory, explicit, icacls)
            else:
                failure = _set_private_dir_dacl_win32(directory, _win32_user_identity()[1])
            if failure:
                failures.append(f'{directory}: 收紧权限失败: {failure}')
            else:
                tightened = True
        files = _inspect_state_files(target, tighten=True)
        tightened |= files['tightened']
        recheck = check_dir_acl(target, check_read=True)
        if not recheck['ok']:
            failures.extend(files.get('tightening_failures', ()))
            for failure in failures:
                if failure not in recheck['warnings']:
                    recheck['warnings'].append(failure)
        did_tighten = tightened and recheck['ok']
        if did_tighten and not is_central_bus:
            with suppress(OSError, ValueError):
                purge_helper_cache_files(target)
        return {**recheck, 'tightened': did_tighten}


def _denied_roots() -> list[Path]:
    windows = _windows_dir()
    roots = [STATE_DIR, CENTRAL_BUS_DIR, APP_ROOT / 'gemini_bus', windows]
    system_root = os.environ.get('SystemRoot')
    if system_root and Path(system_root).is_absolute() and Path(system_root) != windows:
        roots.append(Path(system_root))
    for name, var in (('Program Files', 'ProgramFiles'), ('Program Files (x86)', 'ProgramFiles(x86)'),
                      ('ProgramData', 'ProgramData')):
        roots.append(Path(windows.anchor) / name)
        val = Path(_strip_extended_prefix(os.environ.get(var, '')))
        if val.is_absolute():
            roots.append(val)
    out = []
    for p in roots:
        with suppress(OSError):
            out.append(Path(_strip_extended_prefix(p.resolve(strict=False))))
    return list(dict.fromkeys(out))


def iter_safe_allowed_roots(cfg: Mapping[str, object], *, strict: bool = True) -> Iterable[tuple[str, Path]]:
    """Yield (raw_entry, resolved_root) for each safe local allowed_roots entry."""
    for item in cfg.get('allowed_roots') or ():
        root_p, _ = _parse_local_path(item)
        if root_p is None or not _check_reparse_targets_safe(root_p)[0]:
            continue
        with suppress(OSError, RuntimeError, ValueError):
            root = resolve_clean(root_p, strict=strict)
            if _is_local_drive_path(root):
                yield str(item), root


def validate_cwd(raw_cwd: str, cfg: dict) -> tuple[Path | None, str]:
    if isinstance(cfg, dict) and cfg.get('_config_error'):
        return None, str(cfg['_config_error'])
    p, reason = _parse_local_path(raw_cwd, allow_root=False)
    if p is None:
        if reason == 'empty':
            return None, 'cwd 必须为非空本地绝对路径'
        if reason == 'unsafe':
            return None, 'cwd 不允许 UNC 网络共享、设备路径或卷挂载点'
        return None, 'cwd 仅接受非盘符根目录的本地绝对路径'
    safe, reparse_err = _check_reparse_targets_safe(p)
    if not safe:
        return None, reparse_err
    try:
        if not p.exists() or not p.is_dir():
            return None, f'目录不存在: {raw_cwd}'
        real = resolve_clean(p, strict=True)
        if not _is_local_nonroot_path(real) or not real.is_dir():
            return None, 'cwd 解析后必须是非盘符根目录的本地目录'
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f'无法解析目录: {exc}'
    for denied in _denied_roots():
        if real.is_relative_to(denied):
            return None, f'拒绝在受保护系统或助手内部目录执行: {real}'
    app_root = resolve_clean(APP_ROOT)
    allowed = cfg.get('allowed_roots') or []
    if allowed:
        matched_root: Path | None = None
        for _raw_root, root in iter_safe_allowed_roots(cfg, strict=True):
            if real.is_relative_to(root):
                matched_root = root
                if not real.is_relative_to(app_root) or root.is_relative_to(app_root):
                    break
        if matched_root is None:
            return None, f'cwd 不在 state/config.json 的 allowed_roots 允许范围内: {real}'
        if real.is_relative_to(app_root) and not matched_root.is_relative_to(app_root):
            return None, f'拒绝在受保护系统或助手内部目录执行: {real}'
    elif real.is_relative_to(app_root):
        return None, f'拒绝在受保护系统或助手内部目录执行: {real}'
    return real, ''


def detect_workspace_key(cwd: Path) -> str:
    """Resolve Git worktree root with pure filesystem walk (zero subprocess overhead)."""
    cur = cwd
    while True:
        if os.path.lexists(cur / '.git'):
            return str(cur).casefold()
        if cur.parent == cur:
            break
        cur = cur.parent
    return str(cwd).casefold()


def workspaces_conflict(key_a: str, key_b: str) -> bool:
    if key_a == key_b:
        return True
    pa, pb = Path(key_a), Path(key_b)
    return pa.is_relative_to(pb) or pb.is_relative_to(pa)


def _ancestor_process_names_win32(pid: int | None = None) -> list[str]:
    """Walk parent process executable basenames via Toolhelp32 snapshot (excluding self)."""
    if os.name != 'nt':
        return []
    target_pid = os.getpid() if pid is None else int(pid)
    if target_pid <= 0:
        return []
    with suppress(Exception):
        k32 = _win_dll('kernel32')
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return []
        try:
            proc_map: dict[int, tuple[int, str]] = {}
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                proc_map[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), str(entry.szExeFile))
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
        ancestors: list[str] = []
        seen = {target_pid}
        cur = proc_map.get(target_pid, (0, ''))[0]
        while cur > 0 and cur not in seen and len(ancestors) < 32:
            seen.add(cur)
            info = proc_map.get(cur)
            if info is None:
                break
            ppid, exe_name = info
            if exe_name:
                ancestors.append(Path(exe_name).name)
            cur = ppid
        return ancestors
    return []


def _env_lookup_ci(env_map: Mapping[str, str], name: str) -> str:
    folded = name.casefold()
    for k, v in env_map.items():
        if isinstance(k, str) and k.casefold() == folded:
            return str(v or '').strip()
    return ''


def _path_has_component(raw_path: str | Path | None, target: str) -> bool:
    if not raw_path:
        return False
    folded = target.casefold()
    try:
        path = Path(_strip_extended_prefix(raw_path))
    except (OSError, TypeError, ValueError):
        return False
    if any(part.casefold() == folded for part in path.parts):
        return True
    with suppress(OSError, RuntimeError, ValueError):
        resolved = Path(_strip_extended_prefix(path.resolve(strict=False)))
        if any(part.casefold() == folded for part in resolved.parts):
            return True
    return False


def check_recursion_guard(
    cwd: str | Path | None = None,
    *,
    env_map: Mapping[str, str] | None = None,
    process_cwd: str | Path | None = None,
    ancestor_names: Iterable[str] | None = None,
) -> tuple[bool, str]:
    """Block recursive gemini-subagent dispatch from host commands, .gemini-bus dirs, or Gemini.exe."""
    env = os.environ if env_map is None else env_map
    if _env_lookup_ci(env, ENV_ALLOW_NESTED) == '1':
        return False, ''
    in_host = _env_lookup_ci(env, ENV_IN_HOST_COMMAND).lower()
    if in_host and in_host not in ('0', 'false', 'no', 'off'):
        return True, f'拒绝在宿主命令子进程内递归调用 gemini-subagent ({ENV_IN_HOST_COMMAND})。'
    if process_cwd is None:
        with suppress(OSError):
            process_cwd = Path.cwd()
    if _path_has_component(process_cwd, CHANNEL_SUBDIR) or _path_has_component(cwd, CHANNEL_SUBDIR):
        return True, f'拒绝在 {CHANNEL_SUBDIR} 通道目录内递归调用 gemini-subagent。'
    names = _ancestor_process_names_win32() if ancestor_names is None else ancestor_names
    for name in names:
        if isinstance(name, str) and Path(name).name.casefold() == 'gemini.exe':
            return True, '拒绝从 Gemini.exe 子进程内递归调用 gemini-subagent。'
    return False, ''


_MAX_SKILL_SCAN_BYTES = 256 * 1024
_MAX_SKILL_SCAN_DEPTH = 16
_MAX_SKILL_SCAN_DIRS = 256
_RECURSIVE_SKILL_MARKERS = (
    'gemini-subagent',
    'gemini_run_task',
    'gemini_followup',
    'gemini-bus.cmd dock',
    'dispatch_subagent',
)


def gemini_desktop_skill_dirs() -> tuple[Path, ...]:
    """Return local Gemini Desktop/CLI skill roots (excluding Antigravity's ~/.gemini/config/skills)."""
    return (
        Path.home() / '.gemini' / 'skills',
        default_user_gemini_dir() / 'skills',
        default_user_local_gemini_dir() / 'skills',
    )


def _file_has_skill_marker(path: Path, markers: tuple[str, ...]) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
    except OSError:
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return False
        remaining = _MAX_SKILL_SCAN_BYTES
        chunks: list[bytes] = []
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError:
        return False
    finally:
        os.close(fd)
    text = b''.join(chunks).decode('utf-8', errors='replace').casefold()
    return any(marker in text for marker in markers)


def _scan_skill_root(
    root: Path,
    markers: tuple[str, ...],
    visited_roots: set[tuple[int, int]],
    matches: set[str],
) -> None:
    if not os.path.lexists(root):
        return
    with suppress(OSError):
        if is_name_surrogate_reparse(root.lstat()) and any(
            marker in os.path.realpath(root).casefold() for marker in markers
        ):
            matches.add(str(root))
    try:
        root_info = root.stat()
    except OSError:
        return
    if not stat.S_ISDIR(root_info.st_mode):
        return
    root_key = (root_info.st_dev, root_info.st_ino)
    if root_key in visited_roots:
        return
    visited_roots.add(root_key)
    visited_dirs = {root_key}
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    while queue:
        current, depth = queue.popleft()
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for path in entries:
            try:
                linfo = path.lstat()
            except OSError:
                continue
            if any(marker in path.name.casefold() for marker in markers):
                matches.add(str(path))
            if is_name_surrogate_reparse(linfo):
                if any(marker in os.path.realpath(path).casefold() for marker in markers):
                    matches.add(str(path))
                try:
                    tinfo = path.stat()
                except OSError:
                    continue
            else:
                tinfo = linfo
            if stat.S_ISDIR(tinfo.st_mode):
                key = (tinfo.st_dev, tinfo.st_ino)
                if key not in visited_dirs and depth + 1 < _MAX_SKILL_SCAN_DEPTH and len(visited_dirs) < _MAX_SKILL_SCAN_DIRS:
                    visited_dirs.add(key)
                    queue.append((path, depth + 1))
            elif stat.S_ISREG(tinfo.st_mode) and str(path) not in matches:
                if _file_has_skill_marker(path, markers):
                    matches.add(str(path))


def detect_recursive_skill_files() -> list[str]:
    """Scan local Gemini Desktop skill directories for recursive subagent skill definitions."""
    matches: set[str] = set()
    visited_roots: set[tuple[int, int]] = set()
    for root in gemini_desktop_skill_dirs():
        _scan_skill_root(root, _RECURSIVE_SKILL_MARKERS, visited_roots, matches)
    return sorted(matches)
