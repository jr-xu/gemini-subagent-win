"""Windows process, window and .NET helper cache operations for the dock."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import contextmanager, suppress
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import threading
import time

from .config import (
    BusBusy, _win_dll, _windows_dir, atomic_write, check_file_acl_private, ensure_private_dir_acl, ensure_real_dir,
    is_name_surrogate_reparse, purge_helper_cache_files, read_small_file, retry_fs, single_instance_lock,
)


class _UiaDotnetMissingError(RuntimeError):
    pass


class _UiaCompileFailedError(RuntimeError):
    pass


class _UiaHelperUnsafeError(PermissionError):
    pass


_FRAMEWORK_REFS = (
    'mscorlib.dll',
    'System.dll',
    'System.Core.dll',
    'System.Management.dll',
    'System.Web.Extensions.dll',
)
_WPF_REFS = (
    'UIAutomationClient.dll',
    'UIAutomationTypes.dll',
    'WindowsBase.dll',
)


def _find_csc() -> tuple[Path | None, Path | None]:
    base = _windows_dir() / 'Microsoft.NET' / 'Framework64' / 'v4.0.30319'
    csc = base / 'csc.exe'
    wpf = base / 'WPF'
    try:
        _assert_real_existing_dir(wpf)
        required = (csc, *(base / name for name in _FRAMEWORK_REFS), *(wpf / name for name in _WPF_REFS))
        if all(_assert_not_reparse_regular(path) is not None for path in required):
            return csc, wpf
    except (OSError, ValueError):
        pass
    return None, None


_COMPILE_LOCK = threading.Lock()
_EXE_HASH_LOCK = threading.Lock()
_EXE_HASH_CACHE: tuple[tuple, int, str] | None = None


def _assert_not_reparse_regular(path: Path) -> os.stat_result | None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f'Refusing symlink/reparse or non-regular file: {path}')
    return st


def _sha256_regular_file(path: Path, limit: int = 16 * 1024 * 1024) -> str:
    st = _assert_not_reparse_regular(path)
    if st is None:
        raise FileNotFoundError(str(path))
    if not 0 < st.st_size <= limit:
        raise ValueError(f'Invalid helper file size: {path}')
    with path.open('rb') as f:
        fs = os.fstat(f.fileno())
        if (fs.st_dev, fs.st_ino) != (st.st_dev, st.st_ino) or not stat.S_ISREG(fs.st_mode):
            raise ValueError(f'Helper file changed while opening: {path}')
        data = f.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError(f'Invalid helper file size: {path}')
    return hashlib.sha256(data).hexdigest()


def _helper_sha_path(exe_path: Path) -> Path:
    return exe_path.with_suffix('.sha256')


def _helper_file_acl_ok(path: Path) -> bool:
    if os.name != 'nt':
        return True
    res = check_file_acl_private(path)
    return isinstance(res, dict) and res.get('ok') is True


def _helper_change_time(path: Path, st: os.stat_result) -> int:
    # Windows st_ctime can be the creation time. An equal-size rewrite can restore mtime.
    if os.name != 'nt':
        return st.st_ctime_ns
    import msvcrt

    with path.open('rb') as f:
        if not os.path.samestat(st, os.fstat(f.fileno())):
            raise ValueError(f'Helper file changed while opening: {path}')
        handle = msvcrt.get_osfhandle(f.fileno())
        # FILE_BASIC_INFO contains four LARGE_INTEGER timestamps followed by attributes and padding.
        info = (ctypes.c_int64 * 5)()
        if _win_dll('kernel32').GetFileInformationByHandleEx(handle, 0, info, ctypes.sizeof(info)):
            return info[3]
    return 0


def _verify_helper_integrity(exe_path: Path, sha_path: Path, expected_sha: str = '') -> tuple[bool, str]:
    global _EXE_HASH_CACHE
    exe_stat = _assert_not_reparse_regular(exe_path)
    sha_stat = _assert_not_reparse_regular(sha_path)
    if exe_stat is None or sha_stat is None:
        return False, ''
    if not (_helper_file_acl_ok(exe_path) and _helper_file_acl_ok(sha_path)):
        return False, ''
    try:
        recorded = retry_fs(read_small_file, sha_path, limit=4096).decode('utf-8').strip().lower()
        if not re.fullmatch(r'[0-9a-f]{64}', recorded):
            return False, ''
        key = (os.path.abspath(exe_path), exe_stat.st_dev, exe_stat.st_ino, exe_stat.st_size,
               exe_stat.st_mtime_ns, exe_stat.st_ctime_ns)
        expected_matches = not expected_sha or recorded == expected_sha.lower()
        with _EXE_HASH_LOCK:
            changed = retry_fs(_helper_change_time, exe_path, exe_stat)
            if changed and expected_matches and _EXE_HASH_CACHE == (key, changed, recorded):
                return True, recorded
            actual = retry_fs(_sha256_regular_file, exe_path)
            _EXE_HASH_CACHE = (key, changed, actual) if changed and actual == recorded else None
        if not expected_matches:
            return False, ''
    except OSError:
        return False, ''
    except ValueError:
        # Malformed or oversized cache entries can be rebuilt. Never replace a link.
        _assert_not_reparse_regular(exe_path)
        _assert_not_reparse_regular(sha_path)
        return False, ''
    return actual == recorded, actual


def verify_helper_integrity_locked(
    exe_path: Path, sha_path: Path, *, expected_sha: str = '', retry_timeout: float = 30.0,
    raise_on_busy: bool = False,
) -> tuple[bool, str]:
    try:
        with single_instance_lock(
            exe_path.parent / 'helper_compile.lock',
            exclusive=False,
            retry_timeout=retry_timeout,
            create_if_missing=True,
        ):
            return _verify_helper_integrity(exe_path, sha_path, expected_sha=expected_sha)
    except BusBusy:
        if raise_on_busy:
            raise
        return False, ''


def _enforce_private_dir_acl(target_dir: Path) -> bool:
    acl_res = ensure_private_dir_acl(target_dir)
    if not isinstance(acl_res, dict) or acl_res.get('ok') is not True:
        warnings = acl_res.get('warnings') if isinstance(acl_res, dict) else None
        detail = '; '.join(map(str, warnings)) if isinstance(warnings, list) else str(warnings or '')
        raise _UiaHelperUnsafeError(
            f'Refusing to execute helper from directory with unsafe ACL ({target_dir}): {detail or "ACL not verified"}'
        )
    return bool(acl_res.get('tightened'))


def _remove_cache_file(path: Path) -> None:
    with suppress(OSError, ValueError):
        if _assert_not_reparse_regular(path) is not None:
            path.unlink(missing_ok=True)


def _assert_real_existing_dir(directory: Path) -> None:
    """Verify an existing directory and every ancestor is a real non-reparse dir (never calls mkdir)."""
    target = Path(os.path.abspath(os.fspath(directory)))
    if not target.is_absolute():
        raise ValueError(f'Path must be absolute: {directory}')
    cur = Path(target.anchor)
    for part in target.parts[1:]:
        cur = cur / part
        try:
            st = cur.lstat()
        except FileNotFoundError:
            raise FileNotFoundError(str(directory))
        if is_name_surrogate_reparse(st):
            raise ValueError(f'Refusing symlink/reparse directory: {cur}')
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f'Expected directory, found non-directory: {cur}')


def load_helper_sources(paths: Sequence[Path]) -> list[tuple[str, str]]:
    """Validate and read all C# helper source files, rejecting symlinks/reparse points."""
    if not paths:
        raise ValueError('No C# helper source files configured.')
    sources: list[tuple[str, str]] = []
    seen_names: set[str] = set()
    for raw_path in paths:
        path = Path(os.path.abspath(os.fspath(raw_path)))
        _assert_real_existing_dir(path.parent)
        if _assert_not_reparse_regular(path) is None:
            raise FileNotFoundError(str(path))
        name = path.name
        if not re.fullmatch(r'[A-Za-z0-9._-]+\.cs', name):
            raise ValueError(f'Invalid helper source filename: {path}')
        key = name.casefold()
        if key in seen_names:
            raise ValueError(f'Duplicate helper source filename: {name}')
        seen_names.add(key)
        content = retry_fs(read_small_file, path, limit=16 * 1024 * 1024).decode('utf-8')
        sources.append((name, content))
    return sources


def helper_sources_digest(sources: Sequence[tuple[str, str]]) -> str:
    """Compute a deterministic 12-hex-char SHA-256 digest over (filename, content) pairs."""
    h = hashlib.sha256()
    for name, content in sources:
        name_b = name.encode('utf-8')
        content_b = content.encode('utf-8')
        h.update(f'{len(name_b)}:{len(content_b)}:'.encode('ascii'))
        h.update(name_b)
        h.update(b'\0')
        h.update(content_b)
        h.update(b'\0')
    return h.hexdigest()[:12]


_MINI_TITLE_RE = re.compile(r'^(?:Google\s+)?Gemini\s+Mini(?:bar|window)?\b|^Mini\b', re.IGNORECASE)


@contextmanager
def _acquire_compile_locks(lock, lock_path: Path, lock_deadline: float):
    acquire = getattr(lock, 'acquire', None)
    if callable(acquire):
        if not acquire(timeout=max(0.0, lock_deadline - time.monotonic())):
            raise BusBusy(str(lock_path))
        try:
            with single_instance_lock(
                lock_path, exclusive=True, retry_timeout=max(0.0, lock_deadline - time.monotonic()),
            ):
                yield
        finally:
            lock.release()
    else:
        with lock, single_instance_lock(
            lock_path, exclusive=True, retry_timeout=max(0.0, lock_deadline - time.monotonic()),
        ):
            yield


def _compile_helper(csc: Path, wpf: Path, exe_tmp: Path, cs_tmps: list[Path], timeout: float = 30.0) -> str:
    framework_dir = csc.parent
    try:
        res = subprocess.run(
            [
                str(csc),
                '/noconfig',
                '/nostdlib+',
                '/nologo',
                '/utf8output',
                '/codepage:65001',
                '/optimize+',
                '/platform:x64',
                '/warnaserror+',
                f'/out:{exe_tmp}',
                *(f'/r:{framework_dir / name}' for name in _FRAMEWORK_REFS),
                *(f'/r:{wpf / name}' for name in _WPF_REFS),
                *(str(cs_tmp) for cs_tmp in cs_tmps),
            ],
            cwd=str(exe_tmp.parent),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except FileNotFoundError as exc:
        raise _UiaDotnetMissingError(f'.NET Framework compiler not found: {csc}') from exc
    except subprocess.TimeoutExpired as exc:
        if timeout < 30.0:
            raise BusBusy(str(exe_tmp.parent / 'helper_compile.lock')) from exc
        raise _UiaCompileFailedError(f'Timed out compiling UIA helper: {exc}') from exc
    exe_stat = _assert_not_reparse_regular(exe_tmp)
    if res.returncode != 0 or exe_stat is None or not exe_stat.st_size:
        detail = ((res.stdout or '') + '\n' + (res.stderr or '')).strip()
        if not detail:
            detail = f'csc.exe exited with code {res.returncode} without a usable executable.'
        raise _UiaCompileFailedError(f'Failed to compile UIA helper: {detail}')
    return _sha256_regular_file(exe_tmp)


def _prune_helper_cache(target_dir: Path, exe_path: Path, sha_path: Path) -> None:
    # Prune stale helper versions cleanly: never delete .sha256 while its .exe is still in use.
    for stale_exe in target_dir.glob('dock_uia_helper_*.exe'):
        if stale_exe == exe_path:
            continue
        _remove_cache_file(stale_exe)
        if not os.path.lexists(stale_exe):
            _remove_cache_file(_helper_sha_path(stale_exe))
    for stale_sha in target_dir.glob('dock_uia_helper_*.sha256'):
        if stale_sha == sha_path:
            continue
        if not os.path.lexists(stale_sha.with_suffix('.exe')):
            _remove_cache_file(stale_sha)


def ensure_compiled_helper(
    cache_dir: Path,
    *,
    helper_cs: str | None = None,
    helper_cs_files: Sequence[Path] | None = None,
    find_csc: Callable[[], tuple[Path | None, Path | None]],
    expected_sha: str = '',
    lock_timeout: float = 30.0,
) -> tuple[Path, str]:
    """Compile and cache the tiny .NET Framework UIAutomation helper EXE once per source hash."""
    lock_deadline = time.monotonic() + max(0.0, float(lock_timeout))
    if helper_cs_files is not None:
        sources = load_helper_sources(helper_cs_files)
        digest = helper_sources_digest(sources)
        multi = True
    elif helper_cs is not None:
        sources = [('dock_uia_helper.cs', helper_cs)]
        digest = hashlib.sha256(helper_cs.encode('utf-8')).hexdigest()[:12]
        multi = False
    else:
        raise ValueError('Either helper_cs or helper_cs_files must be provided.')
    target_dir = ensure_real_dir(Path(os.path.abspath(os.fspath(cache_dir))))
    # ACL repair takes helper_compile.lock itself. Finish it before taking either compile lock.
    tightened = _enforce_private_dir_acl(target_dir)
    exe_path = target_dir / f'dock_uia_helper_{digest}.exe'
    sha_path = _helper_sha_path(exe_path)
    lock_path = target_dir / 'helper_compile.lock'
    if not tightened and all(map(os.path.lexists, (exe_path, sha_path))):
        ok, actual = verify_helper_integrity_locked(
            exe_path, sha_path, expected_sha=expected_sha,
            retry_timeout=max(0.0, lock_deadline - time.monotonic()), raise_on_busy=True,
        )
        if ok:
            return exe_path, actual

    with _acquire_compile_locks(_COMPILE_LOCK, lock_path, lock_deadline):
        if lock_deadline <= time.monotonic():
            raise BusBusy(str(lock_path))
        if tightened:
            purge_helper_cache_files(target_dir)
            if any(map(os.path.lexists, (exe_path, sha_path))):
                raise _UiaHelperUnsafeError(
                    f'Refusing to reuse pre-existing UIA helper cache after ACL tightening: {exe_path}'
                )
        else:
            ok, actual = _verify_helper_integrity(exe_path, sha_path, expected_sha=expected_sha)
            if ok:
                return exe_path, actual
        nonce = f'{os.getpid()}_{secrets.token_hex(4)}'
        if multi:
            cs_tmps = [
                target_dir / f'.tmp_dock_uia_{digest}_{nonce}_{idx}_{name}'
                for idx, (name, _) in enumerate(sources)
            ]
        else:
            cs_tmps = [target_dir / f'.tmp_dock_uia_{digest}_{nonce}.cs']
        exe_tmp = target_dir / f'.tmp_dock_uia_{digest}_{nonce}.exe'
        keep_tmps = {*cs_tmps, exe_tmp}
        for stale in target_dir.glob('.tmp_dock_uia_*'):
            if stale not in keep_tmps:
                _remove_cache_file(stale)
        csc, wpf = find_csc()
        if csc is None or wpf is None:
            raise _UiaDotnetMissingError('Built-in .NET Framework 4.x csc.exe / UIAutomationClient.dll not found.')
        if os.path.lexists(exe_tmp):
            raise FileExistsError(str(exe_tmp))
        try:
            for cs_tmp, (_, content) in zip(cs_tmps, sources):
                with cs_tmp.open('x', encoding='utf-8', newline='\n') as source:
                    source.write(content)
            rem = lock_deadline - time.monotonic()
            if rem <= 0:
                raise BusBusy(str(lock_path))
            compiled_sha = _compile_helper(csc, wpf, exe_tmp, cs_tmps, timeout=min(30.0, rem))
            _assert_not_reparse_regular(exe_path)
            _assert_not_reparse_regular(sha_path)
            try:
                retry_fs(os.replace, exe_tmp, exe_path)
            except OSError as exc:
                if tightened:
                    raise _UiaHelperUnsafeError(
                        f'Failed to replace UIA helper after ACL tightening ({exe_path}): {exc}'
                    ) from exc
                # A watchdog may still have a valid build of this source mapped.
                ok, actual = _verify_helper_integrity(exe_path, sha_path, expected_sha=expected_sha)
                if ok:
                    return exe_path, actual
                raise
            else:
                atomic_write(sha_path, compiled_sha + '\n')
                expected_sha = compiled_sha
            ok, actual = _verify_helper_integrity(exe_path, sha_path, expected_sha=expected_sha)
            if not ok:
                if not (_helper_file_acl_ok(exe_path) and _helper_file_acl_ok(sha_path)):
                    raise _UiaHelperUnsafeError(f'Compiled UIA helper failed file ACL verification: {exe_path}')
                raise _UiaCompileFailedError(f'Compiled UIA helper failed SHA-256 verification: {exe_path}')
            _prune_helper_cache(target_dir, exe_path, sha_path)
            return exe_path, actual
        finally:
            for tmp in (*cs_tmps, exe_tmp):
                _remove_cache_file(tmp)


_ENUM_WINDOWS_PROC = (
    ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM) if os.name == 'nt' else None
)


class _WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ('length', wintypes.UINT), ('flags', wintypes.UINT), ('showCmd', wintypes.UINT),
        ('ptMinPosition', wintypes.POINT), ('ptMaxPosition', wintypes.POINT),
        ('rcNormalPosition', wintypes.RECT),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ('cb', wintypes.DWORD),
        ('lpReserved', wintypes.LPWSTR),
        ('lpDesktop', wintypes.LPWSTR),
        ('lpTitle', wintypes.LPWSTR),
        ('dwX', wintypes.DWORD),
        ('dwY', wintypes.DWORD),
        ('dwXSize', wintypes.DWORD),
        ('dwYSize', wintypes.DWORD),
        ('dwXCountChars', wintypes.DWORD),
        ('dwYCountChars', wintypes.DWORD),
        ('dwFillAttribute', wintypes.DWORD),
        ('dwFlags', wintypes.DWORD),
        ('wShowWindow', wintypes.WORD),
        ('cbReserved2', wintypes.WORD),
        ('lpReserved2', ctypes.POINTER(ctypes.c_byte)),
        ('hStdInput', wintypes.HANDLE),
        ('hStdOutput', wintypes.HANDLE),
        ('hStdError', wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('hProcess', wintypes.HANDLE),
        ('hThread', wintypes.HANDLE),
        ('dwProcessId', wintypes.DWORD),
        ('dwThreadId', wintypes.DWORD),
    ]


def _is_window_win32(hwnd: int) -> bool:
    if os.name != 'nt' or hwnd <= 0:
        return False
    return bool(_win_dll('user32').IsWindow(hwnd))


def _window_pid_win32(hwnd: int) -> int:
    if os.name != 'nt' or hwnd <= 0:
        return 0
    u32 = _win_dll('user32')
    if not u32.IsWindow(hwnd):
        return 0
    pid = wintypes.DWORD()
    if not u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        return 0
    return int(pid.value)


GWL_EXSTYLE = -20
WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW = 0x8, 0x20, 0x80
WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x80000, 0x08000000
CLOAK_MASK = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
LWA_ALPHA = 2
HWND_TOPMOST, HWND_NOTOPMOST, HWND_BOTTOM = -1, -2, 1
WPF_RESTORETOMAXIMIZED = 0x0002
SW_SHOWMINNOACTIVE, SW_SHOWMAXIMIZED, SW_HIDE = 7, 3, 0


def _uncloak_target_error(u32, hwnd: int, allowed_pids: set[int] | None) -> dict | None:
    if not u32.IsWindow(hwnd):
        return {'error': 'no_window'}
    if allowed_pids is not None and not allowed_pids:
        return {'error': 'pid_mismatch'}
    if allowed_pids is not None:
        pid = wintypes.DWORD()
        if not u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
            err = ctypes.get_last_error()
            return {'error': 'pid_mismatch' if u32.IsWindow(hwnd) else 'no_window', 'winerror': err}
        if pid.value not in allowed_pids:
            return {'error': 'pid_mismatch' if u32.IsWindow(hwnd) else 'no_window'}
    cls_buf = ctypes.create_unicode_buffer(128)
    if not u32.GetClassNameW(hwnd, cls_buf, len(cls_buf)) and not u32.IsWindow(hwnd):
        return {'error': 'no_window'}
    if cls_buf.value != 'Chrome_WidgetWin_1':
        return {'error': 'window_mismatch'}
    title_buf = ctypes.create_unicode_buffer(256)
    if not u32.GetWindowTextW(hwnd, title_buf, len(title_buf)) and not u32.IsWindow(hwnd):
        return {'error': 'no_window'}
    if _MINI_TITLE_RE.search(title_buf.value.strip()):
        return {'error': 'window_mismatch'}
    return None


def _read_style(u32, target: int) -> int:
    get_ex = u32.GetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else u32.GetWindowLongW
    ctypes.set_last_error(0)
    style = get_ex(target, GWL_EXSTYLE)
    if not style and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    return style & 0xffffffff


ERROR_INVALID_PARAMETER = 87


def _read_alpha(u32, style: int, target: int) -> int:
    if not style & WS_EX_LAYERED:
        return 255
    key, alpha, attrs = wintypes.DWORD(), ctypes.c_ubyte(), wintypes.DWORD()
    ctypes.set_last_error(0)
    if u32.GetLayeredWindowAttributes(target, ctypes.byref(key), ctypes.byref(alpha), ctypes.byref(attrs)):
        return alpha.value if attrs.value & LWA_ALPHA else 255
    # UpdateLayeredWindow windows have WS_EX_LAYERED without LWA attributes and fail with error 87 or 0 on Win11.
    err = ctypes.get_last_error()
    if err in (ERROR_INVALID_PARAMETER, 0) and (style & CLOAK_MASK) != CLOAK_MASK and u32.IsWindow(target):
        return 255
    return -1


def _restore_foreground(u32, hwnd: int, prev_fg: int, target_pids: set[int], was_topmost: bool,
                        is_dwm_cloaked: Callable[[int], bool], set_position: Callable[[int], None]) -> None:
    def find_fallback_foreground(cur_pid_val: int) -> tuple[int, int]:
        found = [0, 0]

        def _enum_cb(candidate: int, _lparam: int) -> bool:
            if not candidate or candidate == hwnd:
                return True
            with suppress(OSError):
                if not u32.IsWindowVisible(candidate) or u32.IsIconic(candidate):
                    return True
                cand_pid = wintypes.DWORD()
                if not u32.GetWindowThreadProcessId(candidate, ctypes.byref(cand_pid)) or not cand_pid.value:
                    return True
                if cand_pid.value in target_pids or cand_pid.value == cur_pid_val:
                    return True
                style = _read_style(u32, candidate)
                if style & (WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT):
                    return True
                if style & WS_EX_LAYERED and _read_alpha(u32, style, candidate) <= 0:
                    return True
                rect = wintypes.RECT()
                if not u32.GetWindowRect(candidate, ctypes.byref(rect)):
                    return True
                if (rect.right - rect.left) < 50 or (rect.bottom - rect.top) < 50:
                    return True
                if is_dwm_cloaked(candidate):
                    return True
                found[0] = int(candidate)
                found[1] = int(cand_pid.value)
                return False
            return True

        with suppress(OSError):
            u32.EnumWindows(_ENUM_WINDOWS_PROC(_enum_cb), 0)
        return found[0], found[1]

    def previous_thread(cur_pid_val: int) -> tuple[int, int]:
        if (prev_fg <= 0 or prev_fg == hwnd or not u32.IsWindow(prev_fg)
                or not u32.IsWindowVisible(prev_fg) or u32.IsIconic(prev_fg) or is_dwm_cloaked(prev_fg)):
            return 0, 0
        pid = wintypes.DWORD()
        tid = u32.GetWindowThreadProcessId(prev_fg, ctypes.byref(pid))
        if not tid or not pid.value or pid.value in target_pids or pid.value == cur_pid_val:
            return 0, 0
        with suppress(OSError):
            style = _read_style(u32, prev_fg)
            if not style & (WS_EX_NOACTIVATE | WS_EX_TRANSPARENT) and _read_alpha(u32, style, prev_fg) > 0:
                return tid, pid.value
        return 0, 0

    current = u32.GetForegroundWindow()
    if not current:
        return
    cur_pid = wintypes.DWORD()
    cur_tid = u32.GetWindowThreadProcessId(current, ctypes.byref(cur_pid))
    if current != hwnd and cur_pid.value not in target_pids:
        return

    prev_tid, prev_pid = previous_thread(cur_pid.value)
    my_tid = _win_dll('kernel32').GetCurrentThreadId()
    u32.LockSetForegroundWindow(2)  # LSFW_UNLOCK
    attached = []
    try:
        for tid in (cur_tid, prev_tid):
            if tid and tid != my_tid and tid not in attached and u32.AttachThreadInput(my_tid, tid, True):
                attached.append(tid)
        if prev_tid:
            u32.AllowSetForegroundWindow(prev_pid)
            if u32.SetForegroundWindow(prev_fg):
                return
        if not was_topmost:
            set_position(HWND_BOTTOM)
        if prev_tid:
            u32.AllowSetForegroundWindow(prev_pid)
            if u32.SetForegroundWindow(prev_fg):
                return
        fb_hwnd, fb_pid = find_fallback_foreground(cur_pid.value)
        if fb_hwnd:
            u32.AllowSetForegroundWindow(fb_pid)
            u32.SetForegroundWindow(fb_hwnd)
    finally:
        for tid in reversed(attached):
            with suppress(OSError):
                u32.AttachThreadInput(my_tid, tid, False)


def _restore_placement(u32, hwnd: int) -> None:
    wp = _WINDOWPLACEMENT(length=ctypes.sizeof(_WINDOWPLACEMENT))
    get_dpi = getattr(u32, 'GetWindowDpiAwarenessContext', None)
    set_dpi = getattr(u32, 'SetThreadDpiAwarenessContext', None)
    previous = None
    if get_dpi and set_dpi:
        context = get_dpi(hwnd)
        if context:
            previous = set_dpi(context)
    try:
        if u32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
            wp.flags |= WPF_RESTORETOMAXIMIZED
            wp.showCmd = SW_SHOWMINNOACTIVE
            u32.SetWindowPlacement(hwnd, ctypes.byref(wp))
    finally:
        if previous:
            set_dpi(previous)


def _restore_visibility(
    u32, hwnd: int, was_iconic: bool, was_visible: bool, restore_maximized: bool,
    restore_foreground: Callable[[], None],
) -> None:
    if was_iconic:
        u32.ShowWindow(hwnd, SW_SHOWMINNOACTIVE)
        if restore_maximized:
            _restore_placement(u32, hwnd)
    elif not was_visible and restore_maximized:
        wp = _WINDOWPLACEMENT(length=ctypes.sizeof(_WINDOWPLACEMENT))
        if u32.GetWindowPlacement(hwnd, ctypes.byref(wp)) and wp.showCmd != SW_SHOWMAXIMIZED:
            u32.ShowWindow(hwnd, SW_SHOWMAXIMIZED)
            restore_foreground()
    if not was_visible:
        u32.ShowWindow(hwnd, SW_HIDE)


def _uncloak_hwnd_win32_fallback(
    hwnd: int, orig_ex_style: int, was_iconic: bool, was_visible: bool, allowed_pids: set[int] | None = None,
    *, was_topmost: bool = False, restore_maximized: bool = False, orig_prev_hwnd: int = 0,
    prev_fg: int = 0,
) -> dict:
    result = {'ok': False, 'restored': False, 'fallback': 'ctypes', 'hwnd': hwnd}
    if os.name != 'nt' or hwnd <= 0:
        return result
    u32 = _win_dll('user32')

    flags = 0x0001 | 0x0002 | 0x0010 | 0x0020 | 0x0200  # Same SWP flags as CmdPrimaryCloak.
    last_err = 0

    def set_position(anchor: int) -> None:
        nonlocal last_err
        if not u32.SetWindowPos(hwnd, anchor, 0, 0, 0, 0, flags):
            last_err = ctypes.get_last_error()

    dwm_get_attr = None
    with suppress(OSError, AttributeError):
        dwm_get_attr = _win_dll('dwmapi').DwmGetWindowAttribute

    def is_dwm_cloaked(candidate: int) -> bool:
        if dwm_get_attr is None:
            return False
        with suppress(OSError):
            cloaked = wintypes.DWORD()
            if dwm_get_attr(candidate, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                return True
        return False

    def can_anchor(candidate: int) -> bool:
        if not u32.IsWindow(candidate) or not u32.IsWindowVisible(candidate):
            return False
        style = _read_style(u32, candidate)
        if bool(style & WS_EX_TOPMOST) != was_topmost or style & WS_EX_TOOLWINDOW:
            return False
        if style & WS_EX_LAYERED and (_read_alpha(u32, style, candidate) <= 0 or style & CLOAK_MASK == CLOAK_MASK):
            return False
        rect = wintypes.RECT()
        if not u32.GetWindowRect(candidate, ctypes.byref(rect)) or rect.right <= rect.left or rect.bottom <= rect.top:
            return False
        return not is_dwm_cloaked(candidate)

    def restore_z_order() -> None:
        if was_topmost and not (_read_style(u32, hwnd) & WS_EX_TOPMOST):
            set_position(HWND_TOPMOST)
        anchor = HWND_TOPMOST if was_topmost else HWND_BOTTOM
        if not was_iconic and was_visible and orig_prev_hwnd > 0 and orig_prev_hwnd != hwnd:
            with suppress(OSError):
                if can_anchor(orig_prev_hwnd):
                    anchor = orig_prev_hwnd
        set_position(anchor)
        if was_topmost and not (_read_style(u32, hwnd) & WS_EX_TOPMOST):
            set_position(HWND_TOPMOST)
        elif not was_topmost and _read_style(u32, hwnd) & WS_EX_TOPMOST:
            set_position(HWND_NOTOPMOST)

    def restore_foreground() -> None:
        _restore_foreground(u32, hwnd, prev_fg, allowed_pids or set(), was_topmost, is_dwm_cloaked, set_position)

    def restore_attributes(restore_ex: int) -> dict:
        ctypes.set_last_error(0)
        lwa_ok = bool(u32.SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA))
        lwa_err = 0 if lwa_ok else ctypes.get_last_error()
        set_ex = u32.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8 else u32.SetWindowLongW
        # A zero previous style is a valid return when the last error is clear.
        ctypes.set_last_error(0)
        previous = set_ex(hwnd, GWL_EXSTYLE, restore_ex)
        set_ex_err = ctypes.get_last_error() if not previous else 0
        set_ex_ok = set_ex_err == 0
        restore_z_order()
        after_ex = _read_style(u32, hwnd)
        after_alpha = _read_alpha(u32, after_ex, hwnd)
        verify_err = ctypes.get_last_error() if after_alpha < 0 else last_err
        verify_mask = CLOAK_MASK | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        still_window = u32.IsWindow(hwnd)
        restored = (lwa_ok and set_ex_ok and still_window and after_alpha == 255
                    and (after_ex & verify_mask) == (restore_ex & verify_mask))
        if not restored:
            err = lwa_err if not lwa_ok else set_ex_err or verify_err
            if err == 1400 or not still_window:
                return {**result, 'error': 'no_window', 'winerror': err or 1400}
            return {**result, 'error': 'restore_failed', 'winerror': err}
        return {**result, 'ok': True, 'restored': True}

    try:
        error = _uncloak_target_error(u32, hwnd, allowed_pids)
        if error:
            return {**result, **error}
        cur_ex = _read_style(u32, hwnd)
        alpha = _read_alpha(u32, cur_ex, hwnd)
        if cur_ex & WS_EX_TOOLWINDOW or not (cur_ex & WS_EX_LAYERED and (alpha == 0 or cur_ex & CLOAK_MASK == CLOAK_MASK)):
            if alpha < 0:
                last_err = ctypes.get_last_error()
                if last_err == 1400 or not u32.IsWindow(hwnd):
                    return {**result, 'error': 'no_window', 'winerror': last_err or 1400}
                return {**result, 'error': 'unknown_alpha', 'winerror': last_err}
            return {**result, 'ok': True, 'already_uncloaked': True}

        restore_ex = cur_ex if orig_ex_style < 0 else orig_ex_style
        if orig_ex_style < 0 or orig_ex_style & (WS_EX_TRANSPARENT | WS_EX_NOACTIVATE):
            restore_ex &= ~(CLOAK_MASK | WS_EX_TOPMOST)
        else:
            restore_ex &= ~(WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOPMOST)
        if was_topmost:
            restore_ex |= WS_EX_TOPMOST
        else:
            set_position(HWND_NOTOPMOST)
        restore_z_order()
        restore_foreground()
        _restore_visibility(u32, hwnd, was_iconic, was_visible, restore_maximized, restore_foreground)
        return restore_attributes(restore_ex)
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 1400 or not u32.IsWindow(hwnd):
            return {**result, 'error': 'no_window', 'winerror': getattr(exc, 'winerror', 0) or 1400}
        return {**result, 'error': 'restore_failed', 'winerror': getattr(exc, 'winerror', 0), 'message': str(exc)}


CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _spawn_detached_win32(
    argv: list[str],
    cwd: Path,
    *,
    show_window: int,
    create_no_window: bool = False,
) -> int:
    """Spawn a detached Windows GUI process via CreateProcessW and close handles immediately (zero ResourceWarning)."""
    if os.name != 'nt':
        raise OSError('Win32 CreateProcessW unavailable on this platform.')
    k32 = _win_dll('kernel32')

    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(_STARTUPINFOW)
    si.dwFlags = 0x00000001  # STARTF_USESHOWWINDOW
    si.wShowWindow = int(show_window)
    pi = _PROCESS_INFORMATION()

    cmdline = subprocess.list2cmdline(argv)
    flags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200)
    if create_no_window:
        flags |= getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
    for creationflags in (flags | CREATE_BREAKAWAY_FROM_JOB, flags):
        # CreateProcessW may modify its command line, so each attempt needs a fresh buffer.
        ok = k32.CreateProcessW(
            str(argv[0]),
            ctypes.create_unicode_buffer(cmdline),
            None,
            None,
            False,
            creationflags,
            None,
            str(cwd),
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if ok:
            break
        err = ctypes.get_last_error()
        if err != 5 or creationflags == flags:
            raise ctypes.WinError(err)
    pid = int(pi.dwProcessId)
    try:
        if pi.hThread:
            k32.CloseHandle(pi.hThread)
    finally:
        if pi.hProcess:
            k32.CloseHandle(pi.hProcess)
    return pid
