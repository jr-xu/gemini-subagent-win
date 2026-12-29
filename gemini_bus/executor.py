"""Zero-dependency Windows native process executor with Job Object tree kill & streaming logs."""
from __future__ import annotations

import codecs
from contextlib import ExitStack, suppress
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import time

from . import config as _config_mod
from .config import (
    ENV_ALLOW_NESTED,
    ENV_HOST_TASK_ID,
    ENV_IN_HOST_COMMAND,
    _FILE_ATTRIBUTE_TAG_INFO,
    _check_reparse_targets_safe,
    _is_local_drive_path,
    _is_project_bin,
    _is_store_stub,
    _is_unsafe_reparse_target,
    _strip_extended_prefix,
    build_host_env,
    discover_python,
    ensure_real_dir,
    is_name_surrogate_reparse,
    is_name_surrogate_reparse_tag,
    pin_dir_handles,
    read_registry_path,
    retry_fs,
)
from .logs import _safe_utf8_prefix, strip_ansi

if os.name == 'nt':
    import _winapi
    import msvcrt

_kernel32 = (
    ctypes.WinDLL('kernel32', use_last_error=True) if os.name == 'nt' and hasattr(ctypes, 'WinDLL') else None
)
_CREATE_SUSPENDED = 0x00000004
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_THREAD_TERMINATE = 0x0001
MAX_CMD_SHELL_CHARS = 8000
_MAX_PWSH_CMDLINE_CHARS = 28_000


class _CancelledBeforeResume(Exception):
    pass


class ChannelRemovedError(OSError):
    """Raised when a project channel directory is gone before creating/opening its log file."""
    pass


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('PerProcessUserTimeLimit', ctypes.c_int64),
        ('PerJobUserTimeLimit', ctypes.c_int64),
        ('LimitFlags', wintypes.DWORD),
        ('MinimumWorkingSetSize', ctypes.c_size_t),
        ('MaximumWorkingSetSize', ctypes.c_size_t),
        ('ActiveProcessLimit', wintypes.DWORD),
        ('Affinity', ctypes.c_size_t),
        ('PriorityClass', wintypes.DWORD),
        ('SchedulingClass', wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ('ReadOperationCount', ctypes.c_uint64),
        ('WriteOperationCount', ctypes.c_uint64),
        ('OtherOperationCount', ctypes.c_uint64),
        ('ReadTransferCount', ctypes.c_uint64),
        ('WriteTransferCount', ctypes.c_uint64),
        ('OtherTransferCount', ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('BasicLimitInformation', _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ('IoInfo', _IO_COUNTERS),
        ('ProcessMemoryLimit', ctypes.c_size_t),
        ('JobMemoryLimit', ctypes.c_size_t),
        ('PeakProcessMemoryUsed', ctypes.c_size_t),
        ('PeakJobMemoryUsed', ctypes.c_size_t),
    ]


class _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('TotalUserTime', ctypes.c_int64),
        ('TotalKernelTime', ctypes.c_int64),
        ('ThisPeriodTotalUserTime', ctypes.c_int64),
        ('ThisPeriodTotalKernelTime', ctypes.c_int64),
        ('TotalPageFaultCount', wintypes.DWORD),
        ('TotalProcesses', wintypes.DWORD),
        ('ActiveProcesses', wintypes.DWORD),
        ('TotalTerminatedProcesses', wintypes.DWORD),
    ]


if _kernel32 is not None:
    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel32.ResumeThread.restype = wintypes.DWORD
    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    _kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenThread.restype = wintypes.HANDLE
    _kernel32.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
    _kernel32.CancelSynchronousIo.restype = wintypes.BOOL
    _kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    _kernel32.CancelIoEx.restype = wintypes.BOOL
    _kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL


def _query_job_active_processes(handle: int | None) -> int | None:
    if not handle or _kernel32 is None:
        return None
    info = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
    ret_len = wintypes.DWORD(0)
    ok = _kernel32.QueryInformationJobObject(handle, 1, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(ret_len))
    if not ok:
        return None
    return int(info.ActiveProcesses)


class _JobHandle:
    def __init__(self, handle: int):
        self._lock = threading.Lock()
        self._handle: int | None = handle

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._handle is None

    def assign(self, proc_handle: int) -> bool:
        with self._lock:
            if not self._handle or not proc_handle or proc_handle in (-1, wintypes.HANDLE(-1).value):
                return False
            return bool(_kernel32.AssignProcessToJobObject(self._handle, proc_handle))

    def terminate(self, exit_code: int = 1) -> bool:
        with self._lock:
            if not self._handle:
                return False
            return bool(_kernel32.TerminateJobObject(self._handle, exit_code))

    def active_processes(self) -> int | None:
        with self._lock:
            return _query_job_active_processes(self._handle)

    def close(self) -> None:
        with self._lock:
            handle, self._handle = self._handle, None
            if handle:
                _kernel32.CloseHandle(handle)


def job_active_processes(job) -> int | None:
    if hasattr(job, 'active_processes'):
        return job.active_processes()
    return _query_job_active_processes(job)


def _split_incomplete_ansi(text: str) -> tuple[str, str]:
    """Hold back a trailing incomplete ESC sequence across read() boundaries."""
    osc_idx = text.rfind('\x1b]')
    if osc_idx >= 0:
        osc_tail = text[osc_idx:]
        if len(osc_tail) <= 256 and '\x07' not in osc_tail[2:] and '\x1b' not in osc_tail[2:-1]:
            return text[:osc_idx], osc_tail
    idx = text.rfind('\x1b')
    if idx < 0:
        return text, ''
    tail = text[idx:]
    if len(tail) > 64:
        return text, ''
    # Complete CSI / OSC / 2-byte ESC?
    if len(tail) >= 2 and tail[1] == '[':
        if any('@' <= ch <= '~' for ch in tail[2:]):
            return text, ''
        return text[:idx], tail
    if len(tail) >= 2 and tail[1] == ']':
        if '\x07' in tail[2:] or '\x1b\\' in tail[2:]:
            return text, ''
        return text[:idx], tail
    if len(tail) == 1:
        return text[:idx], tail
    return text, ''


def create_kill_job() -> _JobHandle | None:
    if _kernel32 is None:
        return None
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        err = ctypes.get_last_error()
        _kernel32.CloseHandle(job)
        raise ctypes.WinError(err)
    return _JobHandle(job)


def terminate_tree(job, proc) -> None:
    with suppress(Exception):
        if hasattr(job, 'terminate'):
            job.terminate()
        elif job and _kernel32 is not None:
            _kernel32.TerminateJobObject(job, 1)
    if proc is not None:
        with suppress(Exception):
            proc.kill()


def _duplicate_handle(handle: int, *, inheritable: bool) -> int:
    current = _winapi.GetCurrentProcess()
    return _winapi.DuplicateHandle(current, handle, current, 0, inheritable, _winapi.DUPLICATE_SAME_ACCESS)


class _WinProcess:
    def __init__(self, handle: int, pid: int, stdout, cmdline: str):
        self._lock = threading.Lock()
        self._handle: int | None = handle
        self.pid = pid
        self.stdout = stdout
        self._cmd = cmdline
        self.returncode: int | None = None

    def poll(self) -> int | None:
        with self._lock:
            if self.returncode is None and self._handle:
                if _winapi.WaitForSingleObject(self._handle, 0) == _winapi.WAIT_OBJECT_0:
                    self.returncode = _winapi.GetExitCodeProcess(self._handle)
            return self.returncode

    def wait(self, timeout=None) -> int:
        timeout_ms = _winapi.INFINITE if timeout is None else max(0, int(timeout * 1000))
        with self._lock:
            if self.returncode is not None:
                return self.returncode
            if not self._handle:
                raise ValueError('进程句柄已关闭')
            # Keep the wait valid across close() without blocking a concurrent kill().
            handle = _duplicate_handle(self._handle, inheritable=False)
        try:
            if _winapi.WaitForSingleObject(handle, timeout_ms) == _winapi.WAIT_TIMEOUT:
                raise subprocess.TimeoutExpired(self._cmd, timeout)
            with self._lock:
                self.returncode = _winapi.GetExitCodeProcess(handle)
                return self.returncode
        finally:
            _winapi.CloseHandle(handle)

    def kill(self) -> None:
        with self._lock:
            if self.returncode is None and self._handle:
                _winapi.TerminateProcess(self._handle, 1)

    def close(self) -> None:
        with self._lock:
            handle, self._handle = self._handle, None
            if handle:
                _winapi.CloseHandle(handle)


def _spawn_task_process(
    cmdline: str,
    *,
    executable: str,
    cwd: Path,
    env: dict[str, str],
    job: _JobHandle | None,
    before_resume=None,
) -> tuple[_WinProcess, bool]:
    hp = ht = c2pread = None
    proc = None
    stdout_file = None
    try:
        with ExitStack() as child_handles:
            with open(os.devnull, 'rb', buffering=0) as stdin:
                p2cread = _duplicate_handle(msvcrt.get_osfhandle(stdin.fileno()), inheritable=True)
                child_handles.callback(_winapi.CloseHandle, p2cread)
            c2pread, write = _winapi.CreatePipe(None, 0)
            try:
                c2pwrite = _duplicate_handle(write, inheritable=True)
                child_handles.callback(_winapi.CloseHandle, c2pwrite)
            finally:
                _winapi.CloseHandle(write)

            # Restrict inheritance to this task's pipe and stdin, even during parallel launches.
            startupinfo = subprocess.STARTUPINFO(
                dwFlags=_winapi.STARTF_USESTDHANDLES,
                hStdInput=p2cread,
                hStdOutput=c2pwrite,
                hStdError=c2pwrite,
                lpAttributeList={'handle_list': [int(p2cread), int(c2pwrite)]},
            )
            hp, ht, pid, _ = _winapi.CreateProcess(
                executable, cmdline, None, None, 1, subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED,
                env, str(cwd), startupinfo,
            )

        job_assigned = job is not None and job.assign(hp)
        if job is not None and not job_assigned:
            raise OSError('无法将子进程绑定到 Windows Job Object（已终止挂起进程）')
        proc = _WinProcess(hp, pid, None, cmdline)
        hp = None  # Owned by proc now.
        if before_resume is not None and before_resume(proc, job if job_assigned else None) is False:
            raise _CancelledBeforeResume()
        if _kernel32.ResumeThread(ht) == 0xFFFFFFFF:
            raise OSError('ResumeThread 失败，已终止挂起子进程')

        fd = msvcrt.open_osfhandle(c2pread, os.O_RDONLY)
        c2pread = None  # The CRT now owns the pipe.
        try:
            stdout_file = os.fdopen(fd, 'rb', 0)
        except BaseException:
            os.close(fd)
            raise
        proc.stdout = stdout_file
        return proc, job_assigned
    except BaseException:
        if proc is not None:
            with suppress(OSError):
                proc.kill()
            proc.close()
        elif hp is not None:
            with suppress(OSError):
                _winapi.TerminateProcess(hp, 1)
            _winapi.CloseHandle(hp)
        if stdout_file is not None:
            stdout_file.close()
        raise
    finally:
        if ht is not None:
            _winapi.CloseHandle(ht)
        if c2pread is not None:
            _winapi.CloseHandle(c2pread)


_PS_SCRIPT_WRAPPER = (
    '[Console]::InputEncoding=[System.Text.UTF8Encoding]::new($false);'
    '[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);'
    '$OutputEncoding=[Console]::OutputEncoding;'
    # PowerShell 5.1 can reset $? when a .ps1 returns. Only ordinary scripts
    # without parse errors or trailing backtick continuation allow a trailing guard.
    '$_file=$env:GEMINI_BUS_SCRIPT_FILE;'
    '$_parseErrors=$null;'
    '$_ast=[System.Management.Automation.Language.Parser]::ParseFile($_file,[ref]$null,[ref]$_parseErrors);'
    'if ($_parseErrors.Count -eq 0 -and $null -ne $_ast.EndBlock -and $_ast.EndBlock.Unnamed '
    '-and -not ([IO.File]::ReadAllText($_file) -match \'(?<!`)(?:``)*`[ \\t\\r\\n]*$\')) {'
    '[IO.File]::AppendAllText($_file,"`r`n" + \'if (-not $? -and -not $LASTEXITCODE) { exit 1 }\')'
    '};'
    '$global:LASTEXITCODE=$null;'
    '& $_file;'
    '$_ok=$?;'
    'if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE };'
    'if (-not $_ok) { exit 1 }'
)


def _resolve_cwd_safe(cwd: Path) -> Path | None:
    with suppress(OSError, ValueError):
        raw = str(cwd)
        if _is_unsafe_reparse_target(raw):
            return None
        norm = Path(_strip_extended_prefix(raw))
        if not _is_local_drive_path(norm) or not _check_reparse_targets_safe(norm)[0]:
            return None
        return Path(_strip_extended_prefix(norm.resolve(strict=False)))
    return None


def _is_inside_cwd(path: Path, cwd_real: Path | None) -> bool:
    if cwd_real is None:
        return True
    try:
        raw = str(path)
        if _is_unsafe_reparse_target(raw):
            return True
        cwd_norm = Path(_strip_extended_prefix(cwd_real))
        norm = Path(_strip_extended_prefix(raw))
        if norm.is_relative_to(cwd_norm):
            return True
        if not _is_local_drive_path(norm) or not _check_reparse_targets_safe(norm)[0]:
            return True
        resolved = Path(_strip_extended_prefix(norm.resolve(strict=False)))
        return resolved.is_relative_to(cwd_norm)
    except (OSError, ValueError):
        return True  # Cannot establish that this path is outside the project.


def _safe_search_dir(raw_entry: str, cwd_real: Path | None) -> Path | None:
    cleaned = raw_entry.strip().strip('"').strip()
    if not cleaned or _is_unsafe_reparse_target(cleaned):
        return None
    path = Path(_strip_extended_prefix(cleaned))
    if not _is_local_drive_path(path) or '..' in path.parts:
        return None
    if 'plugin_cli_shims' in str(path).casefold() or _is_project_bin(path):
        return None
    if not _check_reparse_targets_safe(path)[0]:
        return None
    if _is_inside_cwd(path, cwd_real):
        return None
    return path


def _trusted_search_dirs(cwd_real: Path | None, registry_path: list[str] | None) -> list[Path]:
    registry = list(registry_path) if registry_path is not None else read_registry_path()
    host_path = (os.environ.get('PATH') or os.environ.get('Path') or '').split(os.pathsep)
    dirs: list[Path] = []
    seen: set[str] = set()
    for entry in registry + host_path:
        path = _safe_search_dir(entry, cwd_real)
        if path is None:
            continue
        key = str(path).casefold()
        if key not in seen:
            seen.add(key)
            dirs.append(path)
    return dirs


def _is_trusted_exe(path: Path, cwd_real: Path | None, *, python: bool = False) -> bool:
    raw = str(path)
    if not raw or _is_unsafe_reparse_target(raw):
        return False
    norm = Path(_strip_extended_prefix(raw))
    if not _is_local_drive_path(norm) or '..' in norm.parts or norm.suffix.casefold() != '.exe':
        return False
    if 'plugin_cli_shims' in str(norm).casefold() or _is_project_bin(norm.parent):
        return False
    if not _check_reparse_targets_safe(norm)[0]:
        return False
    try:
        if _is_inside_cwd(norm, cwd_real) or not norm.is_file():
            return False
        target = Path(_strip_extended_prefix(norm.resolve(strict=True)))
    except OSError:
        return False
    if not _is_local_drive_path(target) or target.suffix.casefold() != '.exe':
        return False
    if 'plugin_cli_shims' in str(target).casefold() or _is_project_bin(target.parent):
        return False
    if python and (
        not _config_mod._PYTHON_EXE_RE.fullmatch(norm.name)
        or not _config_mod._PYTHON_EXE_RE.fullmatch(target.name)
        or _is_store_stub(norm) or _is_store_stub(target)
    ):
        return False
    return not _is_inside_cwd(target, cwd_real)


def _find_trusted_exe(exe_name: str, search_dirs: list[Path], cwd_real: Path | None) -> Path | None:
    for directory in search_dirs:
        candidate = directory / exe_name
        if _is_trusted_exe(candidate, cwd_real, python=exe_name.lower() == 'python.exe'):
            return candidate
    return None


def _resolve_trusted_pwsh(trusted_dirs: list[Path], cwd_real: Path | None) -> str:
    dirs = list(trusted_dirs)
    base = Path(os.environ.get('ProgramFiles') or r'C:\Program Files') / 'PowerShell'
    for cand in (base / '7', base / '7-preview'):
        safe = _safe_search_dir(str(cand), cwd_real)
        if safe is not None:
            dirs.append(safe)
    pwsh = _find_trusted_exe('pwsh.exe', dirs, cwd_real)
    return str(pwsh or _config_mod._windows_dir() / 'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe')


def _resolve_trusted_node(trusted_dirs: list[Path], cwd_real: Path | None) -> str:
    dirs = list(trusted_dirs)
    fallbacks: list[str] = []
    if nvm := os.environ.get('NVM_SYMLINK'):
        fallbacks.append(nvm)
    fallbacks.append(str(Path(os.environ.get('ProgramFiles') or r'C:\Program Files') / 'nodejs'))
    if local := os.environ.get('LOCALAPPDATA'):
        fallbacks.append(str(Path(local) / 'Volta' / 'bin'))
    for entry in fallbacks:
        safe = _safe_search_dir(entry, cwd_real)
        if safe is not None:
            dirs.append(safe)
    node = _find_trusted_exe('node.exe', dirs, cwd_real)
    if not node:
        raise FileNotFoundError('未找到受信任的 node.exe 解释器（已拒绝从项目目录或不可信环境变量解析）')
    return str(node)


def _project_python(cwd: Path, cwd_real: Path | None) -> Path | None:
    if cwd_real is None:
        return None
    for name in ('.venv', 'venv'):
        root = cwd / name
        scripts = root / 'Scripts'
        py = scripts / 'python.exe'
        with suppress(OSError):
            for directory in (root, scripts):
                info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode) or is_name_surrogate_reparse(info):
                    break
            else:
                info = py.lstat()
                if (
                    stat.S_ISREG(info.st_mode)
                    and not is_name_surrogate_reparse(info)
                    and Path(_strip_extended_prefix(py.resolve(strict=True))).is_relative_to(cwd_real)
                ):
                    return py
    return None


def validate_cmd_line(command: str) -> None:
    if '\r' in command or '\n' in command:
        raise ValueError('shell="cmd" 不支持包含换行符的多行命令，请改用 && 拼接或改用 shell="pwsh"')
    if len(command) > MAX_CMD_SHELL_CHARS:
        raise ValueError(f'shell="cmd" 命令长度不能超过 {MAX_CMD_SHELL_CHARS} 字符，请改用 script 或 shell="pwsh"')


def build_argv(
    row: dict,
    temp_script: Path | None,
    *,
    registry_path: list[str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    cwd = Path(row['cwd'])
    cwd_real = _resolve_cwd_safe(cwd)
    if cwd_real is None:
        raise ValueError(f'无法安全解析工作目录: {cwd}')
    extra_env = json.loads(row.get('env_json') or '{}')
    env = build_host_env(cwd, extra_env, registry_path=registry_path)
    reserved_env = {ENV_IN_HOST_COMMAND.casefold(), ENV_HOST_TASK_ID.casefold(), ENV_ALLOW_NESTED.casefold()}
    for key in [k for k in env if k.casefold() in reserved_env]:
        del env[key]
    env[ENV_IN_HOST_COMMAND] = '1'
    if row.get('id'):
        env[ENV_HOST_TASK_ID] = str(row['id'])
    if row['kind'] == 'cmd' and row.get('shell') == 'cmd':
        validate_cmd_line(row['cmd'])
        comspec = str(_config_mod._windows_dir() / 'System32' / 'cmd.exe')
        return [comspec, '/d', '/c', row['cmd']], env

    trusted_dirs = _trusted_search_dirs(cwd_real, registry_path)
    if row['kind'] == 'cmd':
        exe = _resolve_trusted_pwsh(trusted_dirs, cwd_real)
        wrapped = (
            '[Console]::InputEncoding=[System.Text.UTF8Encoding]::new($false);'
            '[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);'
            '$OutputEncoding=[Console]::OutputEncoding;'
            '$global:LASTEXITCODE=$null;\n'
            f"{row['cmd']}\n\n"
            '$_ok=$?;\n'
            'if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE };\n'
            'if (-not $_ok) { exit 1 }'
        )
        return [exe, '-NoLogo', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', wrapped], env

    assert temp_script is not None
    engine = row['engine']
    if engine == 'python':
        py = _project_python(cwd, cwd_real)
        if py is None:
            py = discover_python()
            if not py or not _is_trusted_exe(py, cwd_real, python=True):
                py = _find_trusted_exe('python.exe', trusted_dirs, cwd_real)
        if py is None:
            raise ValueError('未找到受信任的 python.exe 解释器')
        return [str(py), '-B', '-X', 'utf8', str(temp_script)], env
    if engine == 'node':
        return [_resolve_trusted_node(trusted_dirs, cwd_real), str(temp_script)], env
    exe = _resolve_trusted_pwsh(trusted_dirs, cwd_real)
    for key in list(env):
        if key.lower() == 'gemini_bus_script_file':
            del env[key]
    env['GEMINI_BUS_SCRIPT_FILE'] = str(temp_script)
    return [exe, '-NoLogo', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', _PS_SCRIPT_WRAPPER], env


def _build_cmd_cmdline(comspec: str, command: str, env: dict[str, str]) -> tuple[str, str, dict[str, str]]:
    validate_cmd_line(command)
    for key in list(env):
        if key.lower() == 'gemini_bus_cmd':
            del env[key]
    env['GEMINI_BUS_CMD'] = command if command.strip() else 'rem'
    # Set the console code page via trusted System32\chcp.com before the inner cmd starts
    # (preventing bare-name CWD hijacking and stderr noise). Delay expansion until the outer
    # cmd has finished parsing quotes and metacharacters.
    chcp_exe = _config_mod._system32_exe('chcp.com')
    if chcp_exe is not None:
        cmdline = f'"{comspec}" /d /v:on /c ""{chcp_exe}" 65001>nul 2>nul & "{comspec}" /d /c "!GEMINI_BUS_CMD!""'
    else:
        cmdline = f'"{comspec}" /d /v:on /c ""{comspec}" /d /c "!GEMINI_BUS_CMD!""'
    return comspec, cmdline, env


def _open_safe_log_file(log_path: Path, *, require_existing_channel: bool = False):
    channel_dir = log_path.parent.parent
    with ExitStack() as pins:
        if require_existing_channel:
            try:
                info = channel_dir.lstat()
                if (
                    is_name_surrogate_reparse(info)
                    or not stat.S_ISDIR(info.st_mode)
                    or not pin_dir_handles((channel_dir,), pins)
                ):
                    raise ValueError(f'拒绝写入重解析点或非目录: {channel_dir}')
            except FileNotFoundError as exc:
                raise ChannelRemovedError(f'项目通道目录已移除: {channel_dir}') from exc
            ensure_real_dir(log_path.parent)
            if not pin_dir_handles((log_path.parent,), pins):
                raise ValueError(f'拒绝写入重解析点或非目录: {log_path.parent}')
        else:
            ensure_real_dir(log_path.parent)
            if not pin_dir_handles((channel_dir, log_path.parent), pins):
                raise ValueError(f'拒绝写入重解析点或非目录: {log_path.parent}')

        try:
            info = log_path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode) or is_name_surrogate_reparse(info):
                raise ValueError(f'拒绝写入符号链接或非普通日志文件: {log_path}')

        if os.name == 'nt':
            # OPEN_ALWAYS leaves existing contents intact until we verify the actual handle.
            handle = _winapi.CreateFile(
                str(log_path), _winapi.GENERIC_WRITE, 3, 0, 4, 0x80 | _FILE_FLAG_OPEN_REPARSE_POINT, 0,
            )
            try:
                tag_info = _FILE_ATTRIBUTE_TAG_INFO()
                if not _kernel32.GetFileInformationByHandleEx(
                    handle, 9, ctypes.byref(tag_info), ctypes.sizeof(tag_info),  # FileAttributeTagInfo
                ):
                    err = ctypes.get_last_error()
                    if err not in (1, 50):  # FileAttributeTagInfo unsupported on some filesystems.
                        raise ctypes.WinError(err)
                elif tag_info.FileAttributes & stat.FILE_ATTRIBUTE_DIRECTORY or (
                    tag_info.FileAttributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and is_name_surrogate_reparse_tag(tag_info.ReparseTag)
                ):
                    raise ValueError(f'拒绝写入符号链接或非普通日志文件: {log_path}')
                fd = msvcrt.open_osfhandle(handle, os.O_WRONLY)
            except BaseException:
                _winapi.CloseHandle(handle)
                raise
        else:
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.ftruncate(fd, 0)
            return os.fdopen(fd, 'wb')
        except BaseException:
            os.close(fd)
            raise


def _write_temp_script(task_id: str, engine: str, content: str) -> Path:
    ext = {'python': '.py', 'node': '.cjs', 'powershell': '.ps1'}[engine]
    raw_script = content.encode('utf-8')
    if engine == 'powershell' and not raw_script.startswith(b'\xef\xbb\xbf'):
        raw_script = b'\xef\xbb\xbf' + raw_script
    tmp_dir = ensure_real_dir(_config_mod.STATE_DIR / 'tmp')
    fd, tmp_name = tempfile.mkstemp(prefix=f'gemini-bus-{task_id}-', suffix=ext, dir=str(tmp_dir))
    script_path = Path(tmp_name)
    with os.fdopen(fd, 'wb') as tf:
        tf.write(raw_script)
    return script_path


def run_task_process(
    row: dict,
    log_path: Path,
    max_log_bytes: int,
    on_started,
    is_cancelled,
    *,
    registry_path: list[str] | None = None,
    require_existing_channel: bool = False,
) -> dict:
    """Execute one host command or script with bounded-memory pipe draining & Job Object kill verification."""
    cwd = Path(row['cwd'])
    temp_script: Path | None = None
    proc = None
    job = None
    reader_handle: int | None = None
    start_mono = time.monotonic()

    def _cancelled_result() -> dict:
        return {
            'status': 'cancelled',
            'exit_code': -15,
            'elapsed': time.monotonic() - start_mono,
            'log_bytes': 0,
            'log_capped': False,
            'output_lines': 0,
            'termination_verified': True,
        }

    if is_cancelled():
        return _cancelled_result()

    def _close_job() -> None:
        nonlocal job
        handle, job = job, None
        if handle is not None:
            handle.close()

    stats_lock = threading.Lock()
    stats = {'bytes': 0, 'lines': 0, 'capped': False, 'drain_error': ''}
    drain_abort = threading.Event()
    log_lock = threading.Lock()
    reader_closed = False

    def _close_reader_handle() -> None:
        nonlocal reader_handle, reader_closed
        with stats_lock:
            reader_closed = True
            handle, reader_handle = reader_handle, None
        if handle and _kernel32 is not None:
            _kernel32.CloseHandle(handle)

    log_file = _open_safe_log_file(log_path, require_existing_channel=require_existing_channel)
    try:
        if row['kind'] == 'script':
            temp_script = _write_temp_script(row['id'], row['engine'], row['script'])

        argv, env = build_argv(row, temp_script, registry_path=registry_path)
        if row['kind'] == 'cmd' and row.get('shell') == 'cmd':
            executable, cmdline, env = _build_cmd_cmdline(argv[0], row['cmd'], env)
        else:
            executable, cmdline = argv[0], subprocess.list2cmdline(argv)
            if row['kind'] == 'cmd' and len(cmdline) > _MAX_PWSH_CMDLINE_CHARS:
                # Transparently execute oversized/quote-heavy PowerShell commands via temp .ps1
                # so CreateProcessW never hits the 32,767-char WinError 206 ceiling.
                temp_script = _write_temp_script(row['id'], 'powershell', row['cmd'])
                script_row = {**row, 'kind': 'script', 'engine': 'powershell', 'script': row['cmd']}
                argv, env = build_argv(script_row, temp_script, registry_path=registry_path)
                executable, cmdline = argv[0], subprocess.list2cmdline(argv)
        if is_cancelled():
            return _cancelled_result()
        job = create_kill_job()

        def _before_resume(spawned_proc, assigned_job) -> bool:
            if on_started(spawned_proc, assigned_job) is False:
                return False
            return not is_cancelled()

        try:
            proc, job_assigned = _spawn_task_process(
                cmdline, executable=executable, cwd=cwd, env=env, job=job, before_resume=_before_resume,
            )
        except _CancelledBeforeResume:
            _close_job()
            return _cancelled_result()
        except OSError:
            if is_cancelled():
                _close_job()
                return _cancelled_result()
            raise

        def drain():
            nonlocal reader_handle
            assert proc.stdout is not None
            if os.name == 'nt' and _kernel32 is not None:
                h_thread = _kernel32.OpenThread(_THREAD_TERMINATE, False, _kernel32.GetCurrentThreadId())
                if h_thread:
                    with stats_lock:
                        if reader_closed:
                            _kernel32.CloseHandle(h_thread)
                        else:
                            reader_handle = h_thread
            read_fn = getattr(proc.stdout, 'read1', proc.stdout.read)
            decoder = codecs.getincrementaldecoder('utf-8')('replace')
            ansi_carry = ''
            cr_carry = ''
            local_bytes = 0
            local_lines = 0
            local_capped = False
            local_drain_error = ''

            def _emit(segment: str, *, final: bool = False) -> None:
                nonlocal cr_carry, local_bytes, local_lines, local_capped, local_drain_error
                clean = cr_carry + strip_ansi(segment)
                cr_carry = ''
                if not final and clean.endswith('\r'):
                    cr_carry = '\r'
                    clean = clean[:-1]
                if not clean:
                    return
                clean = clean.replace('\r\n', '\n').replace('\r', '\n')
                local_lines += clean.count('\n')
                enc = clean.encode('utf-8', 'replace')
                with log_lock:
                    if drain_abort.is_set() or log_file.closed:
                        return
                    if not local_capped:
                        rem = max_log_bytes - local_bytes
                        if len(enc) > rem:
                            enc = _safe_utf8_prefix(enc[:rem]) if rem > 0 else b''
                            local_capped = True
                        try:
                            if enc:
                                log_file.write(enc)
                                local_bytes += len(enc)
                                log_file.flush()
                        except OSError as exc:
                            local_capped = True
                            local_drain_error = f'{type(exc).__name__}: {exc}'
                with stats_lock:
                    stats['bytes'] = local_bytes
                    stats['lines'] = local_lines
                    stats['capped'] = local_capped
                    if local_drain_error and not stats['drain_error']:
                        stats['drain_error'] = local_drain_error

            read_error = ''
            try:
                while not drain_abort.is_set():
                    try:
                        chunk = read_fn(4096)
                    except (OSError, ValueError) as exc:
                        if not drain_abort.is_set():
                            read_error = f'{type(exc).__name__}: {exc}'
                        break
                    if not chunk:
                        break
                    decoded = ansi_carry + decoder.decode(chunk, final=False)
                    ready, ansi_carry = _split_incomplete_ansi(decoded)
                    _emit(ready)
                tail = ansi_carry + decoder.decode(b'', final=True)
                _emit(tail, final=True)
                if read_error:
                    local_capped = True
                    if not local_drain_error:
                        local_drain_error = read_error
                    with stats_lock:
                        stats['capped'] = True
                        if not stats['drain_error']:
                            stats['drain_error'] = local_drain_error
            finally:
                with suppress(OSError, ValueError, RuntimeError):
                    proc.stdout.close()
                try:
                    with log_lock:
                        if not log_file.closed:
                            log_file.close()
                except OSError as exc:
                    with stats_lock:
                        stats['capped'] = True
                        if not stats['drain_error']:
                            stats['drain_error'] = f'{type(exc).__name__}: {exc}'

        reader = threading.Thread(target=drain, name=f"gemini-drain-{row['id']}", daemon=True)
        reader.start()

        deadline = start_mono + float(row['timeout_seconds'])
        timed_out = False
        killed_by_cancel = False
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                timed_out = True
                terminate_tree(job if job_assigned else None, proc)
                break
            if is_cancelled():
                killed_by_cancel = True
                terminate_tree(job if job_assigned else None, proc)
                break
            time.sleep(0.05)

        termination_verified = True
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            terminate_tree(job if job_assigned else None, proc)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                termination_verified = False

        cancelled = killed_by_cancel or bool(is_cancelled())
        forced = timed_out or cancelled
        if job_assigned and job is not None:
            if not forced:
                reader.join(timeout=1.0)
                if reader.is_alive():
                    terminate_tree(job, proc)
            # A child may outlive the parent even after closing its copy of stdout.
            active_n = job_active_processes(job)
            if active_n is not None and active_n > 0:
                terminate_tree(job, proc)
                verify_end = time.monotonic() + 2.0
                while time.monotonic() < verify_end:
                    active_n = job_active_processes(job)
                    if active_n is None or active_n == 0:
                        break
                    time.sleep(0.1)
            if active_n != 0:
                termination_verified = False
            _close_job()
            if forced:
                reader.join(timeout=3.0)
            elif reader.is_alive():
                reader.join(timeout=2.0)
            if active_n == 0 and reader.is_alive():
                # Job accounting verified zero live processes; allow extra flush grace for transient AV/disk stalls.
                reader.join(timeout=2.0)
        else:
            # Without an assigned Job Object, descendants that close stdout cannot be verified dead.
            termination_verified = False
            if forced:
                _close_job()
            reader.join(timeout=3.0)
        if reader.is_alive():
            termination_verified = False
            drain_abort.set()
            with stats_lock:
                h_thread = reader_handle
            if h_thread and _kernel32 is not None:
                for _ in range(3):
                    _kernel32.CancelSynchronousIo(h_thread)
                    reader.join(timeout=0.2)
                    if not reader.is_alive():
                        break
            if reader.is_alive() and os.name == 'nt' and _kernel32 is not None:
                with suppress(OSError, ValueError, RuntimeError):
                    h_pipe = msvcrt.get_osfhandle(proc.stdout.fileno())
                    _kernel32.CancelIoEx(h_pipe, None)
                reader.join(timeout=0.2)

        rc = proc.returncode if proc.returncode is not None else -15
        if cancelled or bool(is_cancelled()):
            status, rc = 'cancelled', -15
        elif timed_out:
            status, rc = 'timed_out', -9
        elif rc == 0:
            status = 'completed'
        else:
            status = 'failed'

        with stats_lock:
            log_bytes = stats['bytes']
            log_capped = stats['capped']
            output_lines = stats['lines']
            drain_error = stats['drain_error']

        return {
            'status': status,
            'exit_code': rc,
            'elapsed': time.monotonic() - start_mono,
            'log_bytes': log_bytes,
            'log_capped': log_capped,
            'output_lines': output_lines,
            'termination_verified': termination_verified,
            'drain_error': drain_error,
        }
    finally:
        _close_job()
        _close_reader_handle()
        if proc is not None:
            try:
                running = proc.poll() is None
            except OSError:
                running = True
            if running:
                with suppress(OSError):
                    proc.kill()
                with suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=2)
            with suppress(OSError):
                proc.close()
        drain_abort.set()
        with log_lock, suppress(OSError, ValueError, RuntimeError):
            if not log_file.closed:
                log_file.close()
        if proc is not None and proc.stdout is not None:
            with suppress(OSError, ValueError, RuntimeError):
                proc.stdout.close()
        if temp_script is not None:
            with suppress(OSError):
                st = temp_script.lstat()
                readonly = getattr(st, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_READONLY
                if readonly and not is_name_surrogate_reparse(st):
                    os.chmod(temp_script, stat.S_IWRITE)
            with suppress(OSError):
                retry_fs(temp_script.unlink, missing_ok=True)
