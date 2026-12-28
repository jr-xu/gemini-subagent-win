"""One-click Windows login auto-start via per-user HKCU Run registry + pythonw.exe (no UAC)."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import stat
import warnings

try:
    import winreg
except ImportError:
    winreg = None

from . import config as _config_mod
from .config import (
    APP_ROOT,
    _PYTHONW_EXE_RE,
    _expand_short_path_safe,
    _is_ephemeral_shim,
    _is_local_drive_path,
    _is_project_bin,
    _is_python_311_plus,
    _is_store_stub,
    _strip_extended_prefix,
    check_app_root_acl,
    check_dir_acl,
    discover_pythonw,
    is_name_surrogate_reparse,
)

STARTUP_REG_PATH = r'Software\Microsoft\Windows\CurrentVersion\Run'
STARTUP_REG_VALUE = 'GeminiSubagentWin'
REG_SZ = getattr(winreg, 'REG_SZ', 1)


def startup_entry() -> str:
    return rf'HKCU\{STARTUP_REG_PATH}\{STARTUP_REG_VALUE}'


def _read_startup_reg() -> tuple[object | None, int | None]:
    """Return (value, reg_type) from HKCU Run, or (None, None) if absent."""
    if winreg is None:
        return None, None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, reg_type = winreg.QueryValueEx(key, STARTUP_REG_VALUE)
            return val, reg_type
    except FileNotFoundError:
        return None, None


def _write_startup_reg(command: str) -> None:
    if winreg is None:
        raise RuntimeError('当前环境不支持 Windows 注册表 (winreg)，无法安装开机自启')
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, STARTUP_REG_VALUE, 0, REG_SZ, command)


def _delete_startup_reg() -> bool:
    """Delete the HKCU Run value if present. Return True if removed, False if absent."""
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, STARTUP_REG_VALUE)
            return True
    except FileNotFoundError:
        return False


def is_installed() -> bool:
    try:
        val, _ = _read_startup_reg()
        return val is not None
    except OSError:
        return False


def check_startup_app_root_acl(app_root: Path | None = None) -> dict:
    return check_app_root_acl(APP_ROOT if app_root is None else app_root)


def _check_file_write_acl(target_file: Path) -> dict:
    """Verify no non-privileged local principal has write/modify/delete ACEs on *target_file*."""
    target = Path(target_file)
    warnings_list: list[str] = []
    explicit: dict[str, str] = {}

    def report() -> dict:
        _, sid = _config_mod._win32_user_identity()
        user_principal = f'*{sid}' if sid else '%USERNAME%'
        parts = [f'icacls "{target}"', '/inheritance:r']
        for name in explicit.values():
            account = '*' + name if name.upper().startswith('S-') else name
            parts.append(f'/remove:g "{account}"')
        parts.extend((
            f'/grant:r "{user_principal}:F"',
            '/grant:r "*S-1-5-18:F"',
            '/grant:r "*S-1-5-32-544:F"',
        ))
        return {
            'ok': not warnings_list,
            'path': str(target),
            'warnings': warnings_list,
            'remediation': ' '.join(parts),
        }

    try:
        st = target.lstat()
        if is_name_surrogate_reparse(st) or not stat.S_ISREG(st.st_mode):
            warnings_list.append(f'目标文件不能是符号链接或非普通文件: {target}')
            return report()
    except OSError as exc:
        warnings_list.append(f'{target}: 检查文件失败: {exc}')
        return report()
    dacl_warnings, dacl_explicit = _config_mod._inspect_path_dacl(target, check_read=False)
    warnings_list.extend(dacl_warnings)
    explicit.update(dacl_explicit)
    return report()


def check_startup_pythonw_acl(pyw_path: Path) -> dict:
    """Check write-only ACLs on both pythonw.exe's parent directory and pythonw.exe itself."""
    pyw = _resolve_norm(pyw_path)
    dir_acl = check_dir_acl(pyw.parent, check_read=False)
    file_acl = _check_file_write_acl(pyw)
    warnings_list = [*dir_acl.get('warnings', []), *file_acl.get('warnings', [])]
    remediations: list[str] = []
    if not dir_acl.get('ok') and dir_acl.get('remediation'):
        remediations.append(str(dir_acl['remediation']))
    if not file_acl.get('ok') and file_acl.get('remediation'):
        remediations.append(str(file_acl['remediation']))
    return {
        'ok': bool(dir_acl.get('ok')) and bool(file_acl.get('ok')),
        'path': str(pyw),
        'warnings': warnings_list,
        'remediation': '\n'.join(remediations),
    }


class _VS_FIXEDFILEINFO(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        'dwSignature', 'dwStrucVersion', 'dwFileVersionMS', 'dwFileVersionLS',
        'dwProductVersionMS', 'dwProductVersionLS', 'dwFileFlagsMask', 'dwFileFlags',
        'dwFileOS', 'dwFileType', 'dwFileSubtype', 'dwFileDateMS', 'dwFileDateLS',
    )]


_VERSION_DLL = None


def _version_dll():
    global _VERSION_DLL
    if _VERSION_DLL is None and os.name == 'nt' and hasattr(ctypes, 'WinDLL'):
        dll = ctypes.WinDLL('version', use_last_error=True)
        dll.GetFileVersionInfoSizeW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD))
        dll.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        dll.GetFileVersionInfoW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
        dll.GetFileVersionInfoW.restype = wintypes.BOOL
        dll.VerQueryValueW.argtypes = (
            ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT),
        )
        dll.VerQueryValueW.restype = wintypes.BOOL
        _VERSION_DLL = dll
    return _VERSION_DLL


def _is_pythonw_pe_311_plus(path: Path) -> bool:
    """Passively verify CPython 3.11+ pythonw PE version resources without executing the binary."""
    dll = _version_dll()
    if dll is None:
        return False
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
            if not orig_name or _PYTHONW_EXE_RE.fullmatch(orig_name):
                return True
    return False


def _resolve_norm(path: Path | str) -> Path:
    return Path(_strip_extended_prefix(Path(_strip_extended_prefix(path)).resolve(strict=False)))


def _is_valid_regular_file(path: Path) -> bool:
    raw = str(path)
    raw_bs = raw.replace('/', '\\')
    if raw_bs.casefold().startswith(('\\??\\', '\\\\?\\unc\\', '\\\\.\\')):
        return False
    norm = Path(_strip_extended_prefix(raw))
    if not _is_local_drive_path(norm) or ':' in str(norm)[2:] or '..' in norm.parts:
        return False
    cur = Path(norm.anchor)
    try:
        for part in norm.parts[1:-1]:
            cur = cur / part
            st = cur.lstat()
            if is_name_surrogate_reparse(st) or not stat.S_ISDIR(st.st_mode):
                return False
        st = norm.lstat()
        return not is_name_surrogate_reparse(st) and stat.S_ISREG(st.st_mode)
    except OSError:
        return False


def _validate_pythonw_path(path: Path) -> Path | None:
    if not _is_valid_regular_file(path):
        return None
    norm = Path(_strip_extended_prefix(path))
    expanded = _expand_short_path_safe(norm)
    if not _is_local_drive_path(expanded) or ':' in str(expanded)[2:] or '..' in expanded.parts:
        return None
    if not _PYTHONW_EXE_RE.fullmatch(expanded.name):
        return None
    if _is_store_stub(expanded) or _is_ephemeral_shim(expanded) or _is_project_bin(expanded.parent):
        return None
    return expanded


def _is_valid_pythonw(path: Path, *, execute_probe: bool = True) -> bool:
    expanded = _validate_pythonw_path(path)
    if expanded is None:
        return False
    if execute_probe:
        return _is_python_311_plus(expanded)
    return _is_pythonw_pe_311_plus(expanded)


def _split_windows_cmdline(cmdline: str) -> list[str] | None:
    """Parse a Windows command line following native argv[0] + Windows UCRT argv[1..] rules."""
    if not cmdline or any((ord(ch) < 0x20 and ch != '\t') or ord(ch) == 0x7F for ch in cmdline):
        return None
    args: list[str] = []
    i = 0
    n = len(cmdline)
    while i < n and cmdline[i] in (' ', '\t'):
        i += 1
    if i >= n:
        return args

    # Windows parses argv[0] without backslash quote-escaping; quoted argv[0] runs literally
    # until the next quote and must end at whitespace or EOS, while unquoted argv[0] keeps quotes verbatim.
    if cmdline[i] == '"':
        i += 1
        start = i
        while i < n and cmdline[i] != '"':
            i += 1
        if i >= n:
            return None
        args.append(cmdline[start:i])
        i += 1
        if i < n and cmdline[i] not in (' ', '\t'):
            return None
    else:
        start = i
        while i < n and cmdline[i] not in (' ', '\t'):
            i += 1
        args.append(cmdline[start:i])

    while i < n:
        while i < n and cmdline[i] in (' ', '\t'):
            i += 1
        if i >= n:
            break
        buf: list[str] = []
        in_quotes = False
        while i < n:
            ch = cmdline[i]
            if ch == '\\':
                slashes = 0
                while i < n and cmdline[i] == '\\':
                    slashes += 1
                    i += 1
                if i < n and cmdline[i] == '"':
                    buf.append('\\' * (slashes // 2))
                    if slashes % 2 == 1:
                        buf.append('"')
                        i += 1
                    elif in_quotes and i + 1 < n and cmdline[i + 1] == '"':
                        buf.append('"')
                        i += 2
                    else:
                        in_quotes = not in_quotes
                        i += 1
                else:
                    buf.append('\\' * slashes)
            elif ch == '"':
                if in_quotes and i + 1 < n and cmdline[i + 1] == '"':
                    buf.append('"')
                    i += 2
                else:
                    in_quotes = not in_quotes
                    i += 1
            elif ch in (' ', '\t') and not in_quotes:
                break
            else:
                buf.append(ch)
                i += 1
        if in_quotes:
            return None
        args.append(''.join(buf))
    return args


def install_startup(force: bool = False) -> str:
    run_py = APP_ROOT / 'gemini_bus' / 'run.py'
    if not _is_valid_regular_file(run_py):
        raise RuntimeError(f'未找到启动入口 {run_py}，无法安装开机自启')
    pyw = discover_pythonw()
    if pyw is None or not _is_valid_pythonw(pyw, execute_probe=True):
        raise RuntimeError('未找到可用的 pythonw.exe（需为 Python 3.11+ 非链接普通文件），无法安装静默开机自启')
    pyw_clean = _resolve_norm(pyw)
    run_clean = _resolve_norm(run_py)
    acl_app = check_startup_app_root_acl(APP_ROOT)
    acl_pyw = check_startup_pythonw_acl(pyw_clean)
    if not acl_app.get('ok') or not acl_pyw.get('ok'):
        parts: list[str] = []
        remediations: list[str] = []
        if not acl_app.get('ok'):
            parts.append(
                f'安装目录 {APP_ROOT} 的写权限过宽或无法验证，其他账户可能篡改登录启动目标。'
                '请仅允许当前用户、SYSTEM 和管理员写入，或将程序移至受保护的目录后重新安装自启。'
            )
            rem = str(acl_app.get('remediation') or '').strip()
            if rem:
                remediations.append(rem)
        if not acl_pyw.get('ok'):
            parts.append(
                f'自启目标 {pyw_clean} 或其所在目录的写权限过宽或无法验证，其他账户可能替换可执行文件或劫持 DLL。'
            )
            rem = str(acl_pyw.get('remediation') or '').strip()
            if rem:
                remediations.append(rem)
        msg = ' '.join(parts)
        if remediations:
            msg = f"{msg} 修复参考:\n" + '\n'.join(remediations)
        if not force:
            raise PermissionError(f'{msg} 如确认为单用户环境需强制覆盖，请显式传入 --force / force=True。')
        warnings.warn(msg, stacklevel=2)

    if '"' in str(pyw_clean) or '"' in str(run_clean):
        raise ValueError('自启路径不能包含双引号')
    command = f'"{pyw_clean}" -I -B -X utf8 "{run_clean}" start'
    _write_startup_reg(command)
    return startup_entry()


def validate_startup_entry(app_root: Path | None = None) -> tuple[bool, str]:
    warning = '登录自启目标已失效，请运行 gemini-bus.cmd install-startup 重新安装。'
    try:
        raw_val, reg_type = _read_startup_reg()
        if raw_val is None:
            return False, '未找到登录自启注册表项，请运行 gemini-bus.cmd install-startup 安装。'
        if reg_type != REG_SZ or not isinstance(raw_val, str):
            return False, warning
        argv = _split_windows_cmdline(raw_val)
        if argv is None or len(argv) != 7 or argv[1:5] != ['-I', '-B', '-X', 'utf8'] or argv[6] != 'start':
            return False, warning
        # Validate expected run.py target BEFORE inspecting argv[0] binary.
        run_py = Path(argv[5])
        target_root = Path(app_root) if app_root is not None else APP_ROOT
        expected_entry = target_root / 'gemini_bus' / 'run.py'
        if not _is_valid_regular_file(run_py) or not _is_valid_regular_file(expected_entry):
            return False, warning
        if _resolve_norm(run_py) != _resolve_norm(expected_entry):
            return False, warning
        pyw = Path(argv[0])
        expanded_pyw = _validate_pythonw_path(pyw)
        if expanded_pyw is None:
            return False, warning
        pyw_acl = check_startup_pythonw_acl(expanded_pyw)
        if not pyw_acl.get('ok'):
            return False, f'登录自启目标 {expanded_pyw} 或其目录写权限过宽，{warning}'
        if not _is_valid_pythonw(expanded_pyw, execute_probe=False):
            return False, warning
        return True, ''
    except (OSError, ValueError, RuntimeError) as exc:
        return False, f'{warning} {exc}'


def uninstall_startup() -> bool:
    return _delete_startup_reg()
