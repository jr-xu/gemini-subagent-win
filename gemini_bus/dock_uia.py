"""Windows UI Automation driver for the primary Gemini Desktop."""
from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from contextlib import ExitStack, contextmanager, suppress
import datetime as dt
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time
from urllib.parse import urlsplit

from . import dock_uia_win32
from .config import (
    STATE_DIR,
    BusBusy,
    _RESERVED_APP_SEGMENTS,
    _extract_conversation_id,
    _is_pid_alive_win32,
    _process_token_win32,
    _same_conv_id,
    _strip_extended_prefix,
    atomic_write,
    check_dir_acl,
    default_user_gemini_dir,
    default_user_local_gemini_dir,
    ensure_real_dir,
    load_json,
    retry_fs,
    single_instance_lock,
    utc_now,
)
from .dock_uia_win32 import (
    _UiaDotnetMissingError,
    _UiaHelperUnsafeError,
    _assert_not_reparse_regular,
    _assert_real_existing_dir,
    _find_csc,
    _helper_sha_path,
    _is_window_win32,
    _spawn_detached_win32,
    _uncloak_hwnd_win32_fallback,
    _window_pid_win32,
    verify_helper_integrity_locked,
)

_BARE_APP_URL_RE = re.compile(r'^https://gemini\.google\.com(?:/u/\d+)?/app/?(?:[?#]|$)', re.IGNORECASE)
_SHELL_APP_SEGMENTS = _RESERVED_APP_SEGMENTS - {'signin', 'login', 'logout', 'auth', 'mini'}
_APP_VER_RE = re.compile(r'^app-(\d+(?:\.\d+)*)$', re.IGNORECASE)
_GEMINI_NOT_FOUND = (
    '未在 %LOCALAPPDATA%\\Google\\Gemini 下找到 Gemini.exe。'
    '如安装在其他目录，请设置 GEMINI_DESKTOP_EXE。'
)
_CANONICAL_MODELS = frozenset({'auto', 'helium', 'neon', 'carbon'})
_CANONICAL_UI_MODES = frozenset({'task', 'chat'})
_HELPER_FAIL_TTL_SEC = 30.0
_HELPER_ERRORS = ('uia_dotnet_missing', 'uia_compile_failed', 'uia_helper_unsafe', 'uia_exec_failed')
_MODAL_MESSAGE = 'Gemini Desktop 有阻塞对话框，请先手动处理后重试。'
_DRAFT_MESSAGE = 'Gemini Desktop 输入框中有未发送的草稿，请先保存或清空草稿后重试。'
_RETRYABLE_OPEN_CONV_ERRORS = (
    'conversation_not_found', 'open_conversation_invoke_failed', 'open_conversation_not_navigated',
)
_OPEN_CONV_NO_CLICK_ERRORS = (
    'conversation_not_found', 'open_conversation_invoke_failed',
    'user_draft_present', 'invalid_conversation_id', 'needs_login', 'needs_approval',
)
_NEW_CHAT_NO_CLICK_ERRORS = (
    'new_chat_not_found', 'new_chat_invoke_failed',
    'user_draft_present', 'needs_login', 'needs_approval',
)


def _is_cancelled(cancel_event: threading.Event | None) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def _remaining(seconds: float, deadline: float | None) -> float:
    return seconds if deadline is None else max(0.0, min(seconds, deadline - time.monotonic()))


def _deadline_expired(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _helper_budget(seconds: float, deadline: float | None) -> float:
    """Skip CLR startup when a bounded recovery has less than half a second left."""
    remaining = _remaining(seconds, deadline)
    return remaining if deadline is None or remaining >= 0.5 else 0.0


def _wait_or_cancel(seconds: float, cancel_event: threading.Event | None = None) -> bool:
    wait_s = max(0.0, float(seconds))
    if cancel_event is not None:
        return bool(cancel_event.wait(wait_s))
    if wait_s > 0:
        time.sleep(wait_s)
    return False


def _normalize_ui_mode(raw: str) -> str:
    tok = raw.strip().lower() if isinstance(raw, str) else ''
    if tok in ('tasks', '任务'):
        return 'task'
    if tok == '对话':
        return 'chat'
    return tok if tok in _CANONICAL_UI_MODES else ''


def _normalize_model(raw: str) -> str:
    if not isinstance(raw, str):
        return ''
    tok = raw.strip().lower()
    if tok == '自动':
        return 'auto'
    return tok if tok in _CANONICAL_MODELS else ''


HELPER_CS = Path(__file__).with_name('dock_uia_helper.cs')
HELPER_CS_FILES = (
    HELPER_CS,
    Path(__file__).with_name('dock_uia_selectors.cs'),
    Path(__file__).with_name('dock_uia_win32.cs'),
)
_HELPER_CS = HELPER_CS.read_text(encoding='utf-8')
_DEFAULT_HELPER_CS = _HELPER_CS


def _norm_path(path: Path | str) -> str:
    cleaned = _strip_extended_prefix(str(path).strip())
    if not cleaned:
        return ''
    resolved = _strip_extended_prefix(str(Path(cleaned).resolve(strict=False))).casefold()
    return resolved if re.fullmatch(r'[a-z]:\\', resolved) else resolved.rstrip('\\')


def _is_abs_local_or_unc(raw: str) -> bool:
    cleaned = _strip_extended_prefix(raw.strip())
    p = Path(cleaned)
    return bool(p.drive and p.root)


def _is_bare_app_url(url: str) -> bool:
    raw = (url or '').strip()
    if not _BARE_APP_URL_RE.match(raw):
        return False
    try:
        parts = urlsplit(raw)
        return (parts.scheme == 'https' and parts.hostname == 'gemini.google.com' and parts.port is None
                and bool(re.fullmatch(r'(?:/u/\d+)?/app/?', parts.path, re.IGNORECASE)))
    except ValueError:
        return False


def _gemini_shell_path(url: str) -> str:
    """Return the non-composer Gemini route without query or fragment."""
    try:
        parts = urlsplit(url.strip())
        if (parts.scheme != 'https' or parts.hostname != 'gemini.google.com'
                or parts.port not in (None, 443) or parts.username is not None):
            return ''
    except ValueError:
        return ''
    if re.match(r'^(?:/u/\d+)?/(?:app|signin|login|mini)(?:/|$)', parts.path, re.IGNORECASE):
        route = re.fullmatch(r'(?:/u/\d+)?/app/([^/]+)(?:/.*)?', parts.path)
        if not route or route[1].lower() not in _SHELL_APP_SEGMENTS:
            return ''
    return parts.path.rstrip('/') or '/'


_URL_SCHEME_RE = re.compile(r'^([A-Za-z][A-Za-z0-9+.-]*):')


def _redact_diagnostic_url(raw_url: str) -> str:
    """Defense-in-depth URL redaction matching C# RedactUrl (strips userinfo, query, fragment, and opaque schemes)."""
    raw = (raw_url or '').strip()
    if not raw:
        return ''
    if raw == '<invalid-url>':
        return raw
    match = _URL_SCHEME_RE.match(raw)
    if not match:
        return '<invalid-url>'
    scheme = match.group(1).lower()
    if scheme not in ('http', 'https', 'app'):
        return f'{scheme}://<redacted>'
    if raw.casefold() == f'{scheme}://<redacted>':
        return f'{scheme}://<redacted>'
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return f'{scheme}://<redacted>'
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return f'{scheme}://<redacted>'
    if not host or any(ch.isspace() or ch in '<>' for ch in host):
        return f'{scheme}://<redacted>'
    if port is not None and not (1 <= port <= 65535):
        return f'{scheme}://<redacted>'
    host_out = f'[{host}]' if ':' in host else host
    default_port = (scheme == 'http' and port == 80) or (scheme == 'https' and port == 443)
    authority = f'{host_out}:{port}' if (port is not None and not default_port) else host_out
    return f'{scheme}://{authority}{parts.path}'


_SAFE_CONTROLS_SUMMARY_KEYS = (
    'edits', 'buttons', 'hyperlinks', 'has_quill', 'has_new_chat',
    'has_mode_picker', 'has_ui_mode_toggle', 'has_account', 'modal_blocked',
)
_DIAG_CANDIDATE_KEYS = ('score', 'offscreen', 'has_valid_bounds', 'url_kind', 'url', 'selected')


def _sanitize_controls_summary(raw_summary) -> dict:
    if not isinstance(raw_summary, dict):
        return {}
    clean: dict = {}
    for key in _SAFE_CONTROLS_SUMMARY_KEYS:
        if key not in raw_summary:
            continue
        val = raw_summary[key]
        if key in ('edits', 'buttons', 'hyperlinks'):
            if type(val) is int:
                clean[key] = val
        elif isinstance(val, bool):
            clean[key] = val
    return clean


def _wake_stalled(state: dict) -> bool:
    if state.get('modal_blocked'):
        return False
    if state.get('iconic'):
        return True
    cs = _sanitize_controls_summary(state.get('controls_summary'))
    return bool(
        state.get('has_doc') and not state.get('has_quill')
        and cs.get('edits') == 0 and cs.get('hyperlinks') == 0
        and not any(cs.get(key) for key in ('has_quill', 'has_new_chat', 'has_account'))
    )


def _startup_cancelled(result: dict) -> dict:
    return {**result, 'ok': False, 'cancelled': True, 'error': 'cancelled',
            'message': '已取消等待 Gemini Desktop 启动。'}


def _startup_deadline(result: dict) -> dict:
    return {**result, 'error': 'timed_out', 'message': '等待 Gemini Desktop 就绪已超时。'}


def _needs_startup_wake(state: dict, hidden_or_iconic: bool, skipped_fg_wake: bool) -> bool:
    if state.get('needs_approval') or state.get('modal_blocked'):
        return False
    if not _inspect_error(state) and state.get('logged_in') and state.get('has_quill'):
        return False
    return hidden_or_iconic or (state.get('has_doc') is False and not skipped_fg_wake)


def _startup_ready(last_state: dict, result: dict, root_pid: int | None, cookie_grace_until: float) -> dict | None:
    if _inspect_error(last_state):
        return None
    raw_url = str(last_state.get('url') or '')
    cs = last_state.get('controls_summary') if isinstance(last_state.get('controls_summary'), dict) else {}
    result.update(
        alive=True, pid=root_pid, url=_redact_diagnostic_url(raw_url),
        logged_in=bool(last_state.get('logged_in')), needs_login=bool(last_state.get('needs_login')),
        busy=bool(last_state.get('busy')), needs_approval=bool(last_state.get('needs_approval')),
        approval_buttons=_approval_buttons(last_state), conversation_id=_state_conversation_id(last_state),
        current_model=str(last_state.get('current_model') or ''), ui_mode=str(last_state.get('ui_mode') or ''),
    )
    result.update(modal_blocked=bool(last_state.get('modal_blocked')), modal_buttons=_modal_buttons(last_state))
    if result['modal_blocked']:
        return {**result, 'ok': False, 'error': 'modal_blocked', 'message': _MODAL_MESSAGE}
    if result['needs_login']:
        if 'accounts.google.com' in raw_url.lower() or '/signin' in raw_url.lower() or time.monotonic() >= cookie_grace_until:
            return {**result, 'ok': True, 'logged_in': False}
    elif result['needs_approval']:
        return {**result, 'ok': True}
    elif result['logged_in'] and cs.get('has_new_chat') and _gemini_shell_path(raw_url):
        return {**result, 'ok': True}
    elif result['logged_in'] and last_state.get('has_quill') and (
        cs.get('has_new_chat') or cs.get('has_ui_mode_toggle') or int(cs.get('buttons') or 0) >= 5
    ):
        return {**result, 'ok': True}
    return None


def _startup_timeout(state: dict, timeout: float, *, suspended: bool = False) -> dict:
    iconic = bool(state.get('iconic'))
    has_doc = bool(state.get('has_doc'))
    has_quill = bool(state.get('has_quill'))
    blocked = bool(state.get('modal_blocked'))
    summary = _sanitize_controls_summary(state.get('controls_summary'))
    if blocked:
        message = _MODAL_MESSAGE
    elif iconic or suspended:
        message = 'Gemini Desktop 窗口仍处于最小化或挂起状态，请手动还原窗口，待输入框加载后重试。'
    elif has_doc and not has_quill:
        message = 'Gemini Desktop 已打开页面但未找到输入框，请切换到对话页面后重试。'
    else:
        message = f'Gemini Desktop 未能在 {timeout:.0f} 秒内加载完成。'
    return {
        'error': 'startup_timeout', 'message': message, 'iconic': iconic,
        'has_doc': has_doc, 'has_quill': has_quill,
        'controls_summary': summary, 'modal_blocked': blocked, 'modal_buttons': _modal_buttons(state),
        'webview_blank': not (iconic or suspended or blocked or has_quill) and has_doc
                         and all(summary.get(key) == 0 for key in ('edits', 'buttons', 'hyperlinks')),
    }


def _sanitize_doc_candidates(raw_candidates) -> list[dict]:
    if not isinstance(raw_candidates, list):
        return []
    out: list[dict] = []
    for item in raw_candidates:
        if not isinstance(item, dict):
            continue
        entry = {k: item[k] for k in _DIAG_CANDIDATE_KEYS if k in item}
        if 'url' in entry:
            entry['url'] = _redact_diagnostic_url(str(entry['url'] or ''))
        out.append(entry)
    return out


def _approval_buttons(state: dict) -> list[str]:
    buttons = state.get('approval_buttons')
    summary = state.get('controls_summary')
    if buttons is None and isinstance(summary, dict):
        buttons = summary.get('approval_buttons')
    return [s for s in buttons if isinstance(s, str)] if isinstance(buttons, list) else []


def _modal_buttons(state: dict) -> list[str]:
    buttons = state.get('modal_buttons')
    summary = state.get('controls_summary')
    if buttons is None and isinstance(summary, dict):
        buttons = summary.get('modal_buttons')
    return [s for s in buttons if isinstance(s, str)] if isinstance(buttons, list) else []


def _state_conversation_id(state: dict) -> str:
    return str(state.get('conversation_id') or _extract_conversation_id(str(state.get('url') or '')))


def _sidebar_expanded(state: object) -> bool:
    return isinstance(state, dict) and bool(state.get('sidebar_expanded'))


def _selection_may_have_changed(state: dict) -> bool:
    if 'clicked' in state:
        return bool(state['clicked'])
    if state.get('ok') and not state.get('uia_error'):
        return not state.get('already_selected')
    # A timeout or an unreadable reply can follow a successful click.
    return state.get('error') not in (
        *_HELPER_ERRORS, 'no_main_doc', 'mode_button_not_found', 'invalid_mode',
        'mode_picker_not_found', 'invalid_model', 'model_option_not_found',
        'user_draft_present', 'needs_login', 'needs_approval', 'dock_busy', 'cancelled',
    )


def _other_tab_approval(initial: dict, *, submitting: bool) -> dict:
    url = str(initial.get('url') or '')
    return {
        'ok': False, 'error': 'window_blocked_by_approval',
        'blocked_url': _redact_diagnostic_url(url), 'blocked_conversation_id': _state_conversation_id(initial),
        'needs_login': False, 'needs_approval': submitting, 'approval_buttons': _approval_buttons(initial),
        'message': '请先在 Gemini Desktop 的另一个标签页处理授权请求。',
    }


def _nav_failed_without_leaving_origin(
    state: dict, orig_conv_id: str, no_click_errors: tuple[str, ...], orig_url: str = '',
) -> bool:
    if state.get('uia_error'):
        return False
    opened_id = _state_conversation_id(state)
    raw_url = str(state.get('url') or '')
    if not orig_conv_id and not opened_id and raw_url and (origin := _gemini_shell_path(orig_url)):
        # Even a successful click can leave the shell on its original route.
        return _gemini_shell_path(raw_url) == origin
    err_code = str(state.get('error') or '')
    if state.get('clicked') or err_code not in no_click_errors:
        return False
    stayed_on_orig = (
        _same_conv_id(opened_id, orig_conv_id)
        or (not orig_conv_id and not opened_id and _is_bare_app_url(raw_url))
    )
    return stayed_on_orig or not (opened_id or raw_url)


def _default_error_message(code: str) -> str:
    if code == 'dock_not_running':
        return 'Gemini Desktop 未运行。'
    return f'Gemini Desktop 操作失败，错误码为 {code}。'


def _inspect_error(state: dict) -> dict:
    has_explicit_error = bool(state.get('error') or state.get('uia_error'))
    if not has_explicit_error and (state.get('ok') is not False or state.get('has_doc') is False):
        return {}
    code = str(state.get('error') or 'uia_inspect_failed')
    return {'ok': False, 'error': code,
            'message': str(state.get('message') or state.get('uia_error') or _default_error_message(code))}


def _composer_error(state: dict, missing: str = 'no_main_doc', *, allow_busy: bool = False) -> dict:
    """Check the composer before changing its mode or sending a prompt."""
    if error := _inspect_error(state):
        if state.get('modal_blocked'):
            error.update(modal_blocked=True, modal_buttons=_modal_buttons(state))
        return error
    if state.get('needs_login'):
        code, message = 'needs_login', '请在 Gemini Desktop 中登录 Google 账号。'
    elif state.get('needs_approval'):
        code, message = 'needs_approval', '请在 Gemini Desktop 中处理授权请求。'
    elif state.get('modal_blocked'):
        code, message = 'modal_blocked', _MODAL_MESSAGE
    elif state.get('busy') and not allow_busy:
        code, message = 'dock_busy', 'Gemini Desktop 正在生成回复。'
    elif not state.get('ok') or state.get('has_doc') is False:
        code = str(state.get('error') or missing)
        message = str(state.get('message') or (
            '发送前无法读取 Gemini 对话状态。' if missing == 'pre_poll_failed'
            else 'Gemini 主窗口尚未就绪。'
        ))
    else:
        return {}
    error = {
        'ok': False, 'error': code, 'message': message,
        'needs_login': code == 'needs_login', 'needs_approval': code == 'needs_approval',
    }
    if error['needs_approval']:
        error['approval_buttons'] = _approval_buttons(state)
    if code == 'modal_blocked':
        error.update(modal_blocked=True, modal_buttons=_modal_buttons(state))
    return error


def _b64(text: str) -> str:
    return base64.b64encode(text.encode('utf-8')).decode('ascii')


def _current_helper_digest() -> str:
    if _HELPER_CS != _DEFAULT_HELPER_CS:
        return hashlib.sha256(_HELPER_CS.encode('utf-8')).hexdigest()[:12]
    key = []
    for source in HELPER_CS_FILES:
        path = Path(os.path.abspath(source))
        _assert_real_existing_dir(path.parent)
        st = _assert_not_reparse_regular(path)
        if st is None:
            raise FileNotFoundError(str(path))
        key.append((str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns))
    return _cached_source_digest(tuple(key))


@lru_cache(maxsize=1)
def _cached_source_digest(key: tuple) -> str:
    sources = dock_uia_win32.load_helper_sources([Path(entry[0]) for entry in key])
    return dock_uia_win32.helper_sources_digest(sources)


def _ensure_compiled_helper(
    cache_dir: Path | None = None, *, expected_sha: str = '', lock_timeout: float = 30.0,
    helper_cs_files: Sequence[Path] | None = None,
) -> tuple[Path, str]:
    if helper_cs_files is None and _HELPER_CS != _DEFAULT_HELPER_CS:
        return dock_uia_win32.ensure_compiled_helper(
            cache_dir or STATE_DIR, helper_cs=_HELPER_CS, find_csc=_find_csc,
            expected_sha=expected_sha, lock_timeout=lock_timeout,
        )
    return dock_uia_win32.ensure_compiled_helper(
        cache_dir or STATE_DIR, helper_cs_files=helper_cs_files or HELPER_CS_FILES, find_csc=_find_csc,
        expected_sha=expected_sha, lock_timeout=lock_timeout,
    )


def _version_sort_key(app_dir_name: str) -> tuple[int, ...]:
    m = _APP_VER_RE.match(app_dir_name)
    if not m:
        return (0,)
    return tuple(int(part) for part in m.group(1).split('.'))


class GeminiDockDriver:
    """Temporarily borrow the primary Gemini Desktop composer via Windows UIA."""

    _PRIMARY_CLOAK_STATE_NAME = 'primary_cloak.json'
    _PRIMARY_CLOAK_WATCHDOG_LEASE_SEC = 90
    _PRIMARY_CLOAK_STALE_SEC = 180.0

    def __init__(self, *, state_dir: Path | str | None = None, startup_timeout: float = 60.0,
                 recover_on_init: bool = True):
        self.state_dir = Path(state_dir) if state_dir is not None else STATE_DIR
        self._cloak_lock = threading.RLock()
        self._cloak_cond = threading.Condition(self._cloak_lock)
        self._cloak_transitioning = False
        self._cloak_owner_tid: int | None = None
        self._primary_cloak_depth = 0
        self._primary_cloak_woke_window = False
        self.startup_timeout = max(5.0, float(startup_timeout))
        self._helper_lock = threading.Lock()
        with self._helper_lock:
            self._helper_exe: Path | None = None
            self._helper_sha256: str = ''
        self.reset_helper_breaker()
        self._pid_cache = threading.local()
        self._last_pid_lookup_error: dict | None = None
        self._init_cloak_recovery: dict | None = None
        if recover_on_init:
            self._init_cloak_recovery = self._recover_stale_cloak_if_present()

    @property
    def is_primary_cloaked(self) -> bool:
        with self._cloak_lock:
            return self._primary_cloak_depth > 0 or self._cloak_transitioning

    def _helper(self, *, lock_timeout: float = 30.0) -> Path:
        lock_deadline = time.monotonic() + max(0.0, float(lock_timeout))
        digest = _current_helper_digest()
        expected_name = f'dock_uia_helper_{digest}.exe'
        with self._helper_lock:
            exe, sha = self._helper_exe, self._helper_sha256
        if exe is not None and exe.name == expected_name:
            ok, _ = verify_helper_integrity_locked(
                exe, _helper_sha_path(exe), expected_sha=sha,
                retry_timeout=max(0.0, lock_deadline - time.monotonic()), raise_on_busy=True,
            )
            if ok:
                return exe
            # Another process can rebuild identical source with a different binary digest.
            # Check directory ACL read-only first; never auto-tighten and trust a drifted binary.
            dir_acl = check_dir_acl(self.state_dir)
            if isinstance(dir_acl, dict) and dir_acl.get('ok') is True:
                ok, actual = verify_helper_integrity_locked(
                    exe, _helper_sha_path(exe),
                    retry_timeout=max(0.0, lock_deadline - time.monotonic()), raise_on_busy=True,
                )
                if ok:
                    with self._helper_lock:
                        if self._helper_exe == exe:
                            self._helper_sha256 = actual
                    return exe
        exe, sha = _ensure_compiled_helper(
            self.state_dir, lock_timeout=max(0.0, lock_deadline - time.monotonic()),
        )
        with self._helper_lock:
            self._helper_exe, self._helper_sha256 = exe, sha
        return exe

    def reset_helper_breaker(self) -> None:
        with self._helper_lock:
            self._helper_fail_until = 0.0
            self._helper_fail_error = ''
            self._helper_fail_message = ''

    def _helper_failure(self, error: str, exc: Exception) -> dict:
        with self._helper_lock:
            self._helper_fail_message = str(exc)
            self._helper_fail_error = error
            self._helper_fail_until = time.monotonic() + _HELPER_FAIL_TTL_SEC
        return {'ok': False, 'error': error, 'message': str(exc)}

    def _run_helper(self, *args: str, timeout: float = 20.0, stdin_text: str | None = None,
                    deadline: float | None = None) -> dict:
        started = time.monotonic()
        with self._helper_lock:
            fail_error, fail_message, fail_until = self._helper_fail_error, self._helper_fail_message, self._helper_fail_until
        is_cloak_end = args[:2] == ('primary_cloak', 'end')
        recovering = is_cloak_end and fail_error in ('uia_exec_failed', 'uia_compile_failed')
        if fail_error and not recovering and started < fail_until:
            return {'ok': False, 'error': fail_error, 'message': fail_message}
        allow_cleanup_grace = is_cloak_end and deadline is None
        helper_lock_timeout = 30.0 if allow_cleanup_grace else _helper_budget(min(30.0, max(0.05, timeout)), deadline)
        if not helper_lock_timeout:
            return {'ok': False, 'error': 'timed_out'}
        try:
            exe = self._helper(lock_timeout=helper_lock_timeout)
        except _UiaDotnetMissingError as exc:
            return self._helper_failure('uia_dotnet_missing', exc)
        except (_UiaHelperUnsafeError, ValueError) as exc:
            return {'ok': False, 'error': 'uia_helper_unsafe', 'message': str(exc)}
        except BusBusy as exc:
            return {'ok': False, 'error': 'uia_timeout', 'clicked': False, 'message': f'等待界面自动化助手编译锁超时: {exc}'}
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
            return self._helper_failure('uia_compile_failed', exc)

        elapsed = max(0.0, time.monotonic() - started)
        remaining = _helper_budget(timeout - elapsed, deadline)
        if remaining <= 0:
            if not allow_cleanup_grace:
                return {'ok': False, 'error': 'uia_timeout', 'clicked': False,
                        'message': f'等待界面自动化助手准备已超过 {timeout:.1f} 秒。'}
            remaining = max(1.0, min(timeout, 5.0))

        argv = [str(exe), *args]
        if args and args[:2] != ('primary_cloak', 'watchdog') and not any(a.startswith('--timeout-ms=') for a in args):
            margin = min(1.5, remaining * 0.15)
            soft_ms = max(50, int((remaining - margin) * 1000))
            argv.append(f'--timeout-ms={soft_ms}')

        try:
            res = subprocess.run(
                argv,
                cwd=str(self.state_dir),
                **({'input': stdin_text} if stdin_text is not None else {'stdin': subprocess.DEVNULL}),
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=remaining,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        except subprocess.TimeoutExpired:
            return {'ok': False, 'error': 'uia_timeout', 'ambiguous': True,
                    'message': f'等待界面自动化助手响应已超过 {timeout:.1f} 秒。'}
        except OSError as exc:
            if (isinstance(exc, (FileNotFoundError, PermissionError))
                    or getattr(exc, 'winerror', None) in (2, 5, 225, 1260) or not exe.is_file()):
                with self._helper_lock:
                    if self._helper_exe == exe:
                        self._helper_exe = None
                return self._helper_failure('uia_exec_failed', exc)
            return {'ok': False, 'error': 'uia_exec_failed', 'message': str(exc)}
        self.reset_helper_breaker()
        raw = (res.stdout or '').strip()
        if not raw:
            err = (res.stderr or '').strip()
            return {'ok': False, 'error': 'uia_empty_output', 'ambiguous': True,
                    'message': err or f'界面自动化助手未返回结果，退出码为 {res.returncode}。'}
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get('uia_error'):
                return {**data, **_inspect_error(data)}
            return data if isinstance(data, dict) else {
                'ok': False, 'error': 'uia_invalid_json', 'ambiguous': True, 'message': raw[:200],
            }
        except json.JSONDecodeError as exc:
            return {'ok': False, 'error': 'uia_invalid_json', 'ambiguous': True, 'message': f'{exc}: {raw[:200]}'}

    # Concurrent cancellation and reply polling must not clear another thread's lookup error.
    @property
    def _last_pid_lookup_error(self) -> dict | None:
        return getattr(self._pid_cache, 'lookup_error', None)

    @_last_pid_lookup_error.setter
    def _last_pid_lookup_error(self, error: dict | None) -> None:
        self._pid_cache.lookup_error = error

    @contextmanager
    def _reuse_primary_pids(self, root_pid: int | None, pids: list[int]):
        previous = getattr(self._pid_cache, 'entry', None)
        entry = (root_pid, tuple(pids))
        self._pid_cache.entry = entry
        try:
            yield
        finally:
            if previous is None:
                self._pid_cache.entry = None
            elif getattr(self._pid_cache, 'entry', None) == entry:
                self._pid_cache.entry = previous

    def _find_primary_pids(self, *, fresh: bool = False, timeout: float = 10.0) -> tuple[int | None, list[int]]:
        cached = getattr(self._pid_cache, 'entry', None)
        if not fresh and cached and cached[1]:
            self._last_pid_lookup_error = None
            return cached[0], list(cached[1])
        res = self._run_helper('find_primary_pids', timeout=timeout)
        if not res.get('ok'):
            self._last_pid_lookup_error = {
                'error': str(res.get('error') or 'process_query_failed'),
                'message': str(res.get('message') or ''),
            }
            return None, []
        self._last_pid_lookup_error = None
        pids = [int(p) for p in (res.get('pids') or []) if int(p) > 0]
        root = int(res.get('root_pid') or 0) or (pids[0] if pids else None)
        if fresh and cached is not None:
            self._pid_cache.entry = (root, tuple(pids))
        return root, pids

    def _pid_error(self) -> dict:
        err = self._last_pid_lookup_error or {}
        code = err.get('error') or 'dock_not_running'
        return {'ok': False, 'error': code, 'message': err.get('message') or _default_error_message(code)}

    def _cloak_state_path(self) -> Path:
        return self.state_dir / self._PRIMARY_CLOAK_STATE_NAME

    def _cloak_state_lock_path(self) -> Path:
        return self.state_dir / 'primary_cloak.lock'

    @contextmanager
    def _cloak_file_lock(self, timeout: float = 5.0):
        ensure_real_dir(self.state_dir)
        with single_instance_lock(self._cloak_state_lock_path(), exclusive=True, retry_timeout=timeout):
            yield

    def _read_cloak_state(self) -> dict | None:
        path = self._cloak_state_path()
        try:
            if not os.path.lexists(path):
                return None
            ensure_real_dir(self.state_dir)
            if _assert_not_reparse_regular(path) is None:
                return None
            state = load_json(path, limit=65536)
            return state if isinstance(state, dict) else None
        except (OSError, ValueError, RecursionError):
            return None

    def _write_cloak_state(self, state: dict, *, lock_timeout: float = 5.0) -> Path:
        path = self._cloak_state_path()
        with self._cloak_file_lock(timeout=lock_timeout):
            _assert_not_reparse_regular(path)
            active = state['state'] == 'active'
            if active and (self._read_cloak_state() or {}).get('token') != state['token']:
                raise FileExistsError('Cloak ownership changed')
            atomic_write(path, state, replace=active)
        return path

    def _clear_cloak_state_locked(self, expected_token: str | None) -> None:
        path = self._cloak_state_path()
        if not os.path.lexists(path):
            return
        ensure_real_dir(self.state_dir)
        st = _assert_not_reparse_regular(path)
        if st is None:
            return
        if expected_token is not None:
            state = self._read_cloak_state()
            if not state or (state.get('token') or '') != expected_token:
                return
        current = _assert_not_reparse_regular(path)
        if current is not None and os.path.samestat(st, current):
            retry_fs(path.unlink, missing_ok=True)

    def _clear_cloak_state(self, expected_token: str = '', *, lock_timeout: float = 5.0) -> None:
        with suppress(BusBusy, OSError, ValueError), self._cloak_file_lock(timeout=lock_timeout):
            self._clear_cloak_state_locked(expected_token)

    def _spawn_cloak_watchdog(
        self, *, owner_pid: int, cloak_path: Path, max_lease_sec: int, token: str,
        deadline: float | None = None,
    ) -> bool:
        with self._helper_lock:
            exe, sha = self._helper_exe, self._helper_sha256
        if os.name != 'nt' or exe is None:
            return False
        if deadline is not None and time.monotonic() >= deadline:
            raise BusBusy('deadline_expired')
        ok, actual = verify_helper_integrity_locked(
            exe, _helper_sha_path(exe), retry_timeout=_remaining(4.0, deadline), raise_on_busy=True,
        )
        if not ok:
            raise _UiaHelperUnsafeError(f'Watchdog helper failed SHA-256 or ACL verification: {exe}')
        if actual != sha:
            dir_acl = check_dir_acl(self.state_dir)
            if not isinstance(dir_acl, dict) or dir_acl.get('ok') is not True:
                warnings = dir_acl.get('warnings') if isinstance(dir_acl, dict) else None
                detail = '; '.join(map(str, warnings)) if isinstance(warnings, list) else str(warnings or '')
                raise _UiaHelperUnsafeError(
                    f'Refusing to spawn watchdog helper after SHA drift in unsafe directory ({self.state_dir}): '
                    f'{detail or "ACL not verified"}'
                )
            with self._helper_lock:
                if self._helper_exe == exe:
                    self._helper_sha256 = actual
        _spawn_detached_win32(
            [str(exe), 'primary_cloak', 'watchdog', str(owner_pid), str(cloak_path), str(max_lease_sec), token],
            self.state_dir, show_window=0, create_no_window=True,
        )
        return True

    def _uncloak_with_retry_and_fallback(
        self, *, orig_ex: int, prev_fg: int, hwnd: int, was_iconic: bool, was_visible: bool, fallback_pids: list[int],
        was_topmost: bool = False, restore_maximized: bool = False, orig_prev_hwnd: int = 0,
        allowed_pids: set[int] | None = None, deadline: float | None = None,
    ) -> dict:
        def is_confirmed(res) -> bool:
            return isinstance(res, dict) and (
                bool(res.get('ok')) or bool(res.get('already_uncloaked')) or res.get('error') in ('no_window', 'invalid_hwnd')
            )

        flags = []
        if was_iconic:
            flags.append('--was-iconic')
        if not was_visible:
            flags.append('--was-hidden')
        if hwnd > 0:
            flags.append(f'--hwnd={hwnd}')
        if was_topmost:
            flags.append('--was-topmost')
        if restore_maximized:
            flags.append('--restore-maximized')
        if orig_prev_hwnd > 0:
            flags.append(f'--prev-hwnd={orig_prev_hwnd}')
        end_pids = list(fallback_pids)
        budget = {'deadline': deadline} if deadline is not None else {}
        res = {'ok': False, 'error': 'timed_out'}
        for attempt in range(2):
            if not _helper_budget(15.0, deadline):
                break
            if attempt:
                time.sleep(_remaining(0.1, deadline))
                if not _helper_budget(10.0, deadline):
                    break
            if attempt or not end_pids:
                with suppress(Exception):
                    _, refreshed = self._find_pids_before(deadline, fresh=True)
                    if allowed_pids:
                        refreshed = [p for p in refreshed if p in allowed_pids]
                    end_pids = refreshed or end_pids
            timeout = _helper_budget(15.0, deadline)
            if not timeout:
                break
            try:
                res = self._run_helper(
                    'primary_cloak', 'end', str(orig_ex), str(prev_fg), *flags, *map(str, end_pids),
                    timeout=timeout, **budget,
                )
            except Exception as exc:
                res = {'ok': False, 'error': 'restore_failed', 'message': str(exc)}
            if is_confirmed(res):
                return {**res, 'confirmed': True}
        if hwnd > 0 and os.name == 'nt':
            try:
                res = _uncloak_hwnd_win32_fallback(
                    hwnd, orig_ex, was_iconic, was_visible, set(end_pids), prev_fg=prev_fg,
                    was_topmost=was_topmost, restore_maximized=restore_maximized, orig_prev_hwnd=orig_prev_hwnd,
                )
            except Exception as exc:
                res = {'ok': False, 'error': 'restore_failed', 'message': str(exc)}
        if not isinstance(res, dict):
            res = {'ok': False, 'error': 'restore_failed'}
        return {**res, 'confirmed': is_confirmed(res)}

    def emergency_uncloak_primary(
        self, *, force: bool = False, _ignore_transitioning: bool = False, deadline: float | None = None,
    ) -> dict:
        """Recover a previous owner's cloak without disturbing a live, unexpired lease."""
        def _parse_restore_fields(st: dict) -> tuple[list[int], int, int, int, int, bool, bool, dict]:
            p_pids = [p for p in (st.get('pids') or []) if type(p) is int and p > 0]
            o_ex = int(st.get('orig_ex_style', -1))
            p_fg = int(st.get('prev_fg') or 0)
            h_win = int(st.get('hwnd') or 0)
            o_prev = int(st.get('orig_prev_hwnd') or 0)
            w_iconic = bool(st.get('was_iconic', False))
            w_vis = st.get('was_visible') is not False
            place = dict(
                prev_fg=p_fg, was_topmost=bool(st.get('was_topmost')),
                restore_maximized=bool(st.get('restore_maximized')), orig_prev_hwnd=o_prev,
            )
            return p_pids, o_ex, p_fg, h_win, o_prev, w_iconic, w_vis, place

        path = self._cloak_state_path()
        if not os.path.lexists(path):
            return {'ok': True, 'recovered': False, 'reason': 'no_state_file'}
        try:
            with self._cloak_file_lock(timeout=_remaining(5.0, deadline)):
                if not os.path.lexists(path):
                    return {'ok': True, 'recovered': False, 'reason': 'no_state_file'}
                state = self._read_cloak_state()
                try:
                    if not state:
                        raise ValueError('Missing cloak state')
                    token = state.get('token') or ''
                    if not isinstance(token, str):
                        raise ValueError('Invalid cloak token')
                    owner_pid = int(state.get('owner_pid') or 0)
                    owner_token = str(state.get('owner_token') or '')
                    persisted_pids, _oex, _pfg, hwnd, _oprev, _wi, _wv, _pl = _parse_restore_fields(state)
                except (ValueError, TypeError, OverflowError):
                    if force:
                        with suppress(OSError, ValueError):
                            self._clear_cloak_state_locked(None)
                        if not os.path.lexists(path):
                            return {'ok': True, 'recovered': False, 'reason': 'invalid_state_removed'}
                    return {'ok': False, 'recovered': False, 'error': 'invalid_cloak_state'}

            if owner_pid == os.getpid():
                with self._cloak_lock:
                    active = self._primary_cloak_depth > 0 or (not _ignore_transitioning and self._cloak_transitioning)
                if not force and active:
                    return {'ok': True, 'recovered': False, 'reason': 'active_in_current_process'}
            elif owner_pid > 0 and _is_pid_alive_win32(owner_pid, owner_token):
                stale = False
                with suppress(ValueError, TypeError, OverflowError, OSError):
                    created = dt.datetime.fromisoformat(state.get('updated_at') or state.get('created_at', ''))
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=dt.timezone.utc)
                    lease = min(3700, int(state.get('lease_seconds') or 0))
                    stale = time.time() - created.timestamp() >= max(self._PRIMARY_CLOAK_STALE_SEC, lease)
                if not stale:
                    return {'ok': True, 'recovered': False, 'reason': 'owned_by_live_process'}

            if not _helper_budget(10.0, deadline):
                # Use the same locked, live-PID-checked Win32 path as a failed helper lookup.
                live_pids = []
                lookup_error = {'ok': False, 'error': 'timed_out'}
            else:
                try:
                    _, live_pids = self._find_pids_before(deadline, fresh=True)
                    lookup_error = self._pid_error() if not live_pids and self._last_pid_lookup_error else None
                except (OSError, ValueError, RuntimeError) as exc:
                    live_pids = []
                    lookup_error = {'ok': False, 'error': 'process_query_failed', 'message': str(exc)}
            if hwnd <= 0 and deadline is not None and time.monotonic() >= deadline:
                return {'ok': False, 'recovered': False, 'error': 'timed_out'}
            if lookup_error and os.name != 'nt':
                return {**lookup_error, 'recovered': False}

            with self._cloak_file_lock(timeout=_remaining(5.0, deadline)):
                current = self._read_cloak_state()
                if not current or (current.get('token') or '') != token:
                    return {'ok': True, 'recovered': False, 'reason': 'cleared_or_replaced'}
                try:
                    cur_owner_pid = int(current.get('owner_pid') or 0)
                    cur_owner_token = str(current.get('owner_token') or '')
                    persisted_pids, orig_ex, _pfg, hwnd, _oprev, was_iconic, was_visible, placement = _parse_restore_fields(current)
                except (ValueError, TypeError, OverflowError) as exc:
                    return {'ok': False, 'recovered': False, 'error': 'invalid_cloak_state', 'message': str(exc)}
                if lookup_error:
                    raw_tokens = current.get('pid_tokens')
                    pid_tokens = raw_tokens if isinstance(raw_tokens, dict) else {}
                    pids = [p for p in persisted_pids if _is_pid_alive_win32(p, str(pid_tokens.get(str(p)) or ''))]
                    if not pids and persisted_pids and (hwnd <= 0 or not _is_window_win32(hwnd)):
                        self._clear_cloak_state_locked(token)
                        return {'ok': True, 'recovered': False, 'reason': 'gemini_not_running', 'confirmed': True}
                    if not pids or hwnd <= 0:
                        return {**lookup_error, 'recovered': False}
                    try:
                        res = _uncloak_hwnd_win32_fallback(hwnd, orig_ex, was_iconic, was_visible, set(pids), **placement)
                    except Exception as exc:
                        res = {'ok': False, 'error': 'restore_failed', 'message': str(exc)}
                    confirmed = bool(
                        res.get('ok') or res.get('already_uncloaked') or res.get('error') in ('no_window', 'invalid_hwnd')
                    )
                    recycled_non_gemini = False
                elif not live_pids:
                    self._clear_cloak_state_locked(token)
                    return {'ok': True, 'recovered': False, 'reason': 'gemini_not_running', 'confirmed': True}
                else:
                    persisted_set = set(persisted_pids)
                    target_pids = [p for p in live_pids if p in persisted_set] if persisted_set else list(live_pids)
                    if persisted_set and not target_pids:
                        self._clear_cloak_state_locked(token)
                        return {'ok': True, 'recovered': False, 'reason': 'gemini_not_running', 'confirmed': True}
                    res = self._uncloak_with_retry_and_fallback(
                        orig_ex=orig_ex, hwnd=hwnd, was_iconic=was_iconic, was_visible=was_visible,
                        fallback_pids=target_pids, allowed_pids=persisted_set or None, deadline=deadline, **placement,
                    )
                    confirmed = bool(res.get('confirmed'))
                    recycled_non_gemini = False
                    if not confirmed and hwnd > 0 and res.get('error') == 'pid_mismatch':
                        owner_dead = (
                            cur_owner_pid <= 0
                            or (cur_owner_pid != os.getpid() and not _is_pid_alive_win32(cur_owner_pid, cur_owner_token))
                        )
                        if owner_dead:
                            win_pid = _window_pid_win32(hwnd)
                            if win_pid == 0 or (win_pid not in live_pids and win_pid not in persisted_set):
                                recycled_non_gemini = True
                                confirmed = True
                if confirmed:
                    if recycled_non_gemini:
                        self._clear_cloak_state_locked(token)
                    else:
                        with suppress(OSError, ValueError):
                            self._clear_cloak_state_locked(token)
            extra = {'cleared_stale_state': True} if recycled_non_gemini else {}
            return {**res, **extra, 'confirmed': confirmed, 'ok': confirmed, 'recovered': bool(res.get('restored', res.get('ok')))}
        except BusBusy:
            if deadline is not None and time.monotonic() >= deadline:
                return {'ok': False, 'recovered': False, 'error': 'timed_out'}
            return {'ok': False, 'recovered': False, 'error': 'cloak_lock_timeout'}
        except (OSError, ValueError) as exc:
            return {'ok': False, 'recovered': False, 'error': 'invalid_cloak_state', 'message': str(exc)}

    def _recover_stale_cloak_if_present(self, *, deadline: float | None = None) -> dict | None:
        with self._cloak_lock:
            if self._primary_cloak_depth or self._cloak_transitioning:
                return None
        if os.path.lexists(self._cloak_state_path()):
            with suppress(Exception):
                if deadline is not None:
                    return self.emergency_uncloak_primary(force=False, deadline=deadline)
                return self.emergency_uncloak_primary(force=False)
        return None

    def _end_primary_cloak(self, state: dict, *, allow_missing_state: bool = False) -> None:
        token, pids = state['token'], state['pids']
        try:
            with self._cloak_file_lock(timeout=20.0):
                current = self._read_cloak_state()
                if current is not None:
                    if (current.get('token') or '') != token:
                        return
                elif not allow_missing_state or os.path.lexists(self._cloak_state_path()):
                    return
                res = self._uncloak_with_retry_and_fallback(
                    orig_ex=state['orig_ex_style'], prev_fg=state['prev_fg'], hwnd=state['hwnd'],
                    was_iconic=state['was_iconic'], was_visible=state['was_visible'], fallback_pids=pids,
                    was_topmost=state['was_topmost'], restore_maximized=state['restore_maximized'],
                    orig_prev_hwnd=state['orig_prev_hwnd'], allowed_pids=set(pids) or None,
                )
                if res.get('confirmed'):
                    with suppress(OSError, ValueError):
                        self._clear_cloak_state_locked(token)
        except (BusBusy, OSError, ValueError):
            return

    def _begin_primary_cloak(self, state: dict, deadline: float | None) -> dict:
        token, pids = state['token'], state['pids']
        if os.path.lexists(self._cloak_state_path()):
            rec_kwargs = {'deadline': deadline} if deadline is not None else {}
            rec = self.emergency_uncloak_primary(force=False, _ignore_transitioning=True, **rec_kwargs)
            if deadline is not None and (rec.get('error') == 'timed_out' or time.monotonic() >= deadline):
                return {'ok': False, 'cloaked': False, 'error': 'timed_out'}
        if _deadline_expired(deadline):
            return {'ok': False, 'cloaked': False, 'error': 'timed_out'}
        try:
            write_kwargs = {'lock_timeout': _remaining(5.0, deadline)} if deadline is not None else {}
            cloak_path = self._write_cloak_state(state, **write_kwargs)
        except (FileExistsError, BusBusy) as exc:
            if isinstance(exc, BusBusy) and _deadline_expired(deadline):
                return {'ok': False, 'cloaked': False, 'error': 'timed_out'}
            return {'ok': False, 'cloaked': False, 'error': 'cloak_recovery_pending'}

        try:
            begin_timeout = _remaining(15.0, deadline)
            if begin_timeout <= 0:
                self._clear_cloak_state(token, lock_timeout=max(1.0, _remaining(5.0, deadline)))
                return {'ok': False, 'cloaked': False, 'error': 'timed_out'}
            begin = self._run_helper('primary_cloak', 'begin', *map(str, pids), timeout=begin_timeout)
            cloaked = bool(begin.get('cloaked'))
            if cloaked:
                hwnd = begin.get('hwnd')
                state.update(
                    hwnd=hwnd if type(hwnd) is int and hwnd > 0 else 0,
                    orig_ex_style=int(begin.get('orig_ex_style', -1)), prev_fg=int(begin.get('prev_fg') or 0),
                    was_iconic=bool(begin.get('was_iconic', False)), was_visible=begin.get('was_visible') is not False,
                    was_topmost=bool(begin.get('was_topmost')), restore_maximized=bool(begin.get('restore_maximized')),
                    orig_prev_hwnd=max(0, int(begin.get('orig_prev_hwnd') or 0)),
                )
                if begin.get('ok'):
                    if _deadline_expired(deadline):
                        self._end_primary_cloak(state, allow_missing_state=True)
                        return {'ok': False, 'cloaked': False, 'error': 'timed_out'}
                    state.update(state='active', updated_at=utc_now())
                    try:
                        write_kwargs = {'lock_timeout': _remaining(5.0, deadline)} if deadline is not None else {}
                        self._write_cloak_state(state, **write_kwargs)
                    except (FileExistsError, BusBusy) as exc:
                        self._end_primary_cloak(state, allow_missing_state=True)
                        if isinstance(exc, BusBusy) and _deadline_expired(deadline):
                            return {'ok': False, 'cloaked': False, 'error': 'timed_out'}
                        return {'ok': False, 'cloaked': False, 'error': 'cloak_recovery_pending'}
                    if state['hwnd'] > 0:
                        try:
                            wd_kwargs = {'deadline': deadline} if deadline is not None else {}
                            wd_started = self._spawn_cloak_watchdog(
                                owner_pid=state['owner_pid'], cloak_path=cloak_path,
                                max_lease_sec=state['lease_seconds'], token=token, **wd_kwargs,
                            )
                        except Exception as exc:
                            if isinstance(exc, (_UiaHelperUnsafeError, ValueError)):
                                failure = {'error': 'uia_helper_unsafe', 'message': str(exc)}
                            elif isinstance(exc, BusBusy) and _deadline_expired(deadline):
                                failure = {'error': 'timed_out', 'watchdog_error': str(exc)}
                            else:
                                failure = {'error': 'watchdog_start_failed', 'message': str(exc), 'watchdog_error': str(exc)}
                        else:
                            if wd_started:
                                return {**begin, 'watchdog_started': True}
                            failure = {'error': 'watchdog_start_failed', 'message': '无法启动隐身看门狗进程。',
                                       'watchdog_error': 'helper_unavailable'}
                        self._end_primary_cloak(state, allow_missing_state=True)
                        return {'ok': False, 'cloaked': False, 'watchdog_started': False, **failure}
                    return begin
        except BaseException:
            self._end_primary_cloak(state, allow_missing_state=True)
            raise
        if cloaked or begin.get('error') in ('uia_timeout', 'uia_empty_output', 'uia_invalid_json'):
            self._end_primary_cloak(state, allow_missing_state=True)
        else:
            self._clear_cloak_state(token, lock_timeout=max(1.0, _remaining(5.0, deadline)))
        if begin.get('error') == 'uia_timeout' and _deadline_expired(deadline):
            return {'ok': False, 'cloaked': False, 'error': 'timed_out'}
        return begin

    @contextmanager
    def temporary_primary_cloak(self, *, lease_seconds: float | None = None, deadline: float | None = None):
        """Keep a background primary window renderable for the duration of a UI operation."""
        tid = threading.get_ident()
        timed_out_waiting = False
        nested = False
        with self._cloak_cond:
            while self._cloak_transitioning or (self._primary_cloak_depth > 0 and self._cloak_owner_tid != tid):
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self._cloak_cond.wait(timeout=rem)
                else:
                    self._cloak_cond.wait()
            nested = self._primary_cloak_depth > 0 and self._cloak_owner_tid == tid
            if self._cloak_transitioning or (not nested and (self._primary_cloak_depth > 0 or _deadline_expired(deadline))):
                timed_out_waiting = True
            elif nested:
                self._primary_cloak_depth += 1
            else:
                self._cloak_transitioning = True
                self._cloak_owner_tid = tid
        if timed_out_waiting:
            yield {'ok': False, 'cloaked': False, 'error': 'timed_out'}
            return
        if nested:
            try:
                yield {'ok': True, 'cloaked': False, 'skipped': True}
            finally:
                with self._cloak_cond:
                    self._primary_cloak_depth -= 1
                    if self._primary_cloak_depth == 0:
                        self._cloak_owner_tid = None
                    self._cloak_cond.notify_all()
            return

        entered = False
        cloaked = False
        try:
            if _deadline_expired(deadline):
                root_pid, pids = None, []
                begin = {'ok': False, 'cloaked': False, 'error': 'timed_out'}
            else:
                root_pid, pids = self._find_pids_before(deadline)
                if _deadline_expired(deadline):
                    begin = {'ok': False, 'cloaked': False, 'error': 'timed_out'}
                elif pids:
                    lease = (self._PRIMARY_CLOAK_WATCHDOG_LEASE_SEC if lease_seconds is None
                             else max(1, min(3700, math.ceil(lease_seconds))))
                    state = {
                        'state': 'pending', 'token': secrets.token_hex(16), 'owner_pid': os.getpid(), 'pids': list(pids),
                        'owner_token': _process_token_win32(os.getpid()) or '',
                        'pid_tokens': {str(p): token for p in pids if (token := _process_token_win32(p))},
                        'hwnd': 0, 'orig_ex_style': -1, 'prev_fg': 0, 'was_iconic': False, 'was_visible': True,
                        'was_topmost': False, 'restore_maximized': False, 'orig_prev_hwnd': 0, 'lease_seconds': lease,
                        'created_at': utc_now(), 'updated_at': utc_now(),
                    }
                    begin = self._begin_primary_cloak(state, deadline)
                else:
                    begin = {'cloaked': False, **self._pid_error()}
            entered = bool(begin.get('ok'))
            cloaked = entered and bool(begin.get('cloaked'))
        finally:
            with self._cloak_cond:
                if cloaked:
                    self._primary_cloak_depth += 1
                    self._primary_cloak_woke_window = state['was_iconic'] or not state['was_visible']
                else:
                    self._cloak_owner_tid = None
                self._cloak_transitioning = False
                self._cloak_cond.notify_all()

        if not entered:
            yield begin
            return
        if not cloaked:
            with self._reuse_primary_pids(root_pid, pids):
                yield begin
            return
        try:
            with self._reuse_primary_pids(root_pid, pids):
                yield begin
        finally:
            with self._cloak_cond:
                self._cloak_transitioning = True
            try:
                self._end_primary_cloak(state)
            finally:
                with self._cloak_cond:
                    self._primary_cloak_depth -= 1
                    if self._primary_cloak_depth == 0:
                        self._cloak_owner_tid = None
                        self._primary_cloak_woke_window = False
                    self._cloak_transitioning = False
                    self._cloak_cond.notify_all()

    def discover_gemini_exe(self) -> Path | None:
        """Auto-discover the newest official Windows Gemini Desktop executable under %LOCALAPPDATA%\\Google\\Gemini."""
        def _is_valid_exe(path: Path) -> bool:
            if not path.is_absolute():
                return False
            try:
                _assert_real_existing_dir(path.parent)
                return _assert_not_reparse_regular(path) is not None
            except (OSError, ValueError):
                return False

        override = os.environ.get('GEMINI_DESKTOP_EXE', '').strip()
        if override:
            cand = Path(override)
            if _is_valid_exe(cand):
                return cand
        raw_local = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData/Local')
        local_app = Path(raw_local)
        if not local_app.is_absolute():
            return None
        gemini_root = local_app / 'Google' / 'Gemini'
        try:
            _assert_real_existing_dir(gemini_root)
        except (OSError, ValueError):
            return None
        matches: list[tuple[tuple[int, ...], int, Path]] = []
        try:
            entries = list(gemini_root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            with suppress(OSError, ValueError):
                if not entry.is_dir() or not entry.name.lower().startswith('app-'):
                    continue
                exe = entry / 'Gemini.exe'
                if _is_valid_exe(exe):
                    matches.append((_version_sort_key(entry.name), exe.stat().st_mtime_ns, exe))
        if matches:
            matches.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return matches[0][2]
        direct = gemini_root / 'Gemini.exe'
        return direct if _is_valid_exe(direct) else None

    def _find_pids_before(self, deadline: float | None, *, fresh: bool = False) -> tuple[int | None, list[int]]:
        kwargs: dict = {'fresh': True} if fresh else {}
        if deadline is None:
            return self._find_primary_pids(**kwargs)
        timeout = _remaining(10.0, deadline)
        if not timeout:
            self._last_pid_lookup_error = {'error': 'timed_out'}
            return None, []
        return self._find_primary_pids(timeout=timeout, **kwargs)

    def _run_before_deadline(self, *args: str, timeout: float, deadline: float | None) -> dict:
        timeout = _remaining(timeout, deadline)
        if timeout <= 0:
            return {'ok': False, 'error': 'timed_out', 'clicked': False}
        state = self._run_helper(*args, timeout=timeout)
        if args[0] == 'stop_gen' and state.get('modal_blocked'):
            return state
        if state.get('ok') and not state.get('uia_error'):
            return state
        if deadline is not None and time.monotonic() >= deadline:
            if args[0] in ('set_mode', 'set_model') and not _selection_may_have_changed(state):
                return {'ok': False, 'error': 'timed_out', 'clicked': False}
            if args[0] in ('open_conv', 'new_chat') and state.get('sidebar_expanded'):
                return {'ok': False, 'error': 'timed_out', 'sidebar_expanded': True}
            return {'ok': False, 'error': 'timed_out'}
        if state.get('uia_error'):
            return {**state, **_inspect_error(state)}
        return state

    def ensure_running(self, visible: bool = False, *, cancel_event: threading.Event | None = None,
                       deadline: float | None = None) -> dict:
        """Attach to or launch the primary desktop and wait for the composer or sign-in UI."""
        result = {
            'ok': False, 'alive': False, 'pid': None, 'launched': False,
            'logged_in': False, 'needs_login': False, 'url': '', 'conversation_id': '',
            'current_model': '', 'ui_mode': '', 'modal_blocked': False, 'modal_buttons': [],
        }

        if deadline is not None and time.monotonic() >= deadline:
            return _startup_deadline(result)
        if _is_cancelled(cancel_event):
            return _startup_cancelled(result)
        if deadline is not None:
            self._recover_stale_cloak_if_present(deadline=deadline)
        else:
            self._recover_stale_cloak_if_present()
        if deadline is not None and time.monotonic() >= deadline:
            return _startup_deadline(result)
        if _is_cancelled(cancel_event):
            return _startup_cancelled(result)
        root_pid, pids = self._find_pids_before(deadline)
        if deadline is not None and time.monotonic() >= deadline:
            return _startup_deadline(result)
        if _is_cancelled(cancel_event):
            return _startup_cancelled(result)
        if not pids:
            if self._last_pid_lookup_error:
                return {**result, **self._pid_error()}
            exe = self.discover_gemini_exe()
            if deadline is not None and time.monotonic() >= deadline:
                return _startup_deadline(result)
            if exe is None:
                return {**result, 'error': 'gemini_not_found', 'message': _GEMINI_NOT_FOUND}
            try:
                root_pid = _spawn_detached_win32(
                    [str(exe), '--force-renderer-accessibility'], exe.parent,
                    show_window=1 if visible else 4,
                )
            except OSError as exc:
                return {**result, 'error': 'launch_failed', 'message': f'无法启动 Gemini.exe。{exc}'}
            result['launched'] = True

        return self._wait_for_startup(result, root_pid, pids, visible, cancel_event, deadline)

    def _enter_startup_cloak(self, stack: ExitStack, lease: float, deadline: float | None) -> dict:
        kwargs = {'deadline': deadline} if deadline is not None else {}
        if lease > self._PRIMARY_CLOAK_WATCHDOG_LEASE_SEC:
            kwargs['lease_seconds'] = lease
        with ExitStack() as pending:
            cloak = pending.enter_context(self.temporary_primary_cloak(**kwargs)) or {}
            if cloak.get('ok') is not False and cloak.get('cloaked') is not False:
                stack.enter_context(pending.pop_all())
            return cloak

    def _wait_for_startup(self, result: dict, root_pid: int | None, pids: list[int], visible: bool,
                          cancel_event: threading.Event | None, deadline: float | None) -> dict:
        start = time.monotonic()
        wait_deadline = start + self.startup_timeout
        if deadline is not None:
            wait_deadline = min(wait_deadline, deadline)
        budget_end = wait_deadline if deadline is not None else None
        grace_s = min(40.0, max(5.0, self.startup_timeout - 5.0))
        cookie_grace_until = start + (grace_s if result['launched'] else 0.0)
        with self._cloak_lock:
            cloaked_for_ready = (
                self._primary_cloak_depth > 0 and self._cloak_owner_tid == threading.get_ident()
            )
            # A task can already hold the cloak across both readiness and submission.
            if cloaked_for_ready and self._primary_cloak_woke_window:
                result['was_cloaked_for_ready'] = True
        last_state: dict = {}
        stalled_since = None
        skipped_fg_wake = False
        reuse_entered = False

        def inspect_window(stack: ExitStack, lease: float) -> dict | None:
            nonlocal last_state, skipped_fg_wake, reuse_entered, cloaked_for_ready
            pid_args = [str(p) for p in pids]
            inspected = self._run_before_deadline('inspect', *pid_args, timeout=15.0, deadline=budget_end)
            if inspected.get('error') == 'timed_out':
                return {'error': 'timed_out'}
            last_state = inspected
            if last_state.get('error') in _HELPER_ERRORS:
                return {**result, **last_state}
            hidden_or_iconic = bool(last_state.get('iconic') or last_state.get('window_visible') is False)
            if hidden_or_iconic:
                skipped_fg_wake = False
            if (not visible and not result['launched'] and not cloaked_for_ready
                    and _needs_startup_wake(last_state, hidden_or_iconic, skipped_fg_wake)):
                if _is_cancelled(cancel_event):
                    return _startup_cancelled(result)
                if not reuse_entered:
                    stack.enter_context(self._reuse_primary_pids(root_pid, pids))
                    reuse_entered = True
                elif getattr(self._pid_cache, 'entry', None) is not None:
                    self._pid_cache.entry = (root_pid, tuple(pids))
                cloak = self._enter_startup_cloak(stack, lease, budget_end)
                if _deadline_expired(budget_end):
                    return {'error': 'timed_out'}
                if cloak.get('ok') is False:
                    return {**result, **cloak}
                if cloak.get('cloaked') is False:
                    skipped_fg_wake = bool(cloak.get('already_foreground'))
                else:
                    cloaked_for_ready = True
                    result['was_cloaked_for_ready'] = True
                if _is_cancelled(cancel_event):
                    return _startup_cancelled(result)
                inspected = self._run_before_deadline('inspect', *pid_args, timeout=15.0, deadline=budget_end)
                if inspected.get('error') == 'timed_out':
                    return {'error': 'timed_out'}
                last_state = inspected

            if _is_cancelled(cancel_event):
                return _startup_cancelled(result)
            if last_state.get('error') in _HELPER_ERRORS:
                return {**result, **last_state}
            return None

        with ExitStack() as stack:
            while (now := time.monotonic()) < wait_deadline:
                if _is_cancelled(cancel_event):
                    return _startup_cancelled(result)
                if not pids:
                    root_pid, pids = self._find_pids_before(budget_end, fresh=True)
                    if _deadline_expired(budget_end):
                        break
                    if not pids:
                        if self._last_pid_lookup_error:
                            return {**result, **self._pid_error()}
                        if result['launched'] and time.monotonic() < start + 5.0:
                            if _wait_or_cancel(_remaining(0.3, budget_end), cancel_event):
                                return _startup_cancelled(result)
                            continue
                        return {**result, 'alive': False, 'pid': None, 'error': 'process_exited',
                                'message': 'Gemini Desktop 在启动完成前退出。'}
                error = inspect_window(stack, wait_deadline - now + 60.0)
                if error:
                    if error.get('error') == 'timed_out':
                        break
                    return error
                if ready := _startup_ready(last_state, result, root_pid, cookie_grace_until):
                    return ready
                if result.get('was_cloaked_for_ready') and _wake_stalled(last_state):
                    observed = time.monotonic()
                    if stalled_since is None:
                        stalled_since = observed
                    elif observed - stalled_since >= 15.0:
                        return {**result, **_startup_timeout(last_state, self.startup_timeout, suspended=True)}
                else:
                    stalled_since = None
                if _wait_or_cancel(_remaining(0.5, budget_end), cancel_event):
                    return _startup_cancelled(result)
                root_pid, pids = self._find_pids_before(budget_end, fresh=True)
                if _deadline_expired(budget_end):
                    break
                if not pids and self._last_pid_lookup_error:
                    return {**result, **self._pid_error()}
        if deadline is not None and deadline <= start + self.startup_timeout:
            return _startup_deadline(result)
        return {**result, 'alive': bool(pids), 'pid': root_pid,
                **_startup_timeout(last_state, self.startup_timeout, suspended=stalled_since is not None)}

    def inspect_state(self) -> dict:
        """Return live UIA state of the primary Gemini Desktop."""
        self._recover_stale_cloak_if_present()
        root_pid, pids = self._find_primary_pids()
        if not pids:
            return {
                'alive': False,
                'pid': None,
                'has_doc': False,
                'iconic': False,
                'logged_in': False,
                'ui_mode': '',
                'approval_buttons': [],
                'modal_blocked': False, 'modal_buttons': [],
                'needs_login': False,
                'busy': False,
                'needs_approval': False,
                'url': '',
                'conversation_id': '',
                'current_model': '',
                'has_input': False,
                'input_has_draft': False,
                'input_draft_len': 0,
                'has_send': False,
                'controls_summary': {},
                **(self._pid_error() if self._last_pid_lookup_error else {}),
            }
        raw: dict = {}
        pid_args = [str(p) for p in pids]
        for attempt in range(4):
            raw = self._run_helper('inspect', *pid_args, timeout=15.0)
            if raw.get('error') in _HELPER_ERRORS:
                return {**raw, 'alive': True, 'pid': root_pid, 'has_doc': False, 'ok': False,
                        'modal_blocked': False, 'modal_buttons': []}
            if attempt == 3 or (not _inspect_error(raw) and (raw.get('has_doc') or raw.get('iconic'))):
                break
            time.sleep(0.8)
        if error := _inspect_error(raw):
            return {'alive': True, 'pid': root_pid, 'has_doc': False, 'modal_blocked': False, 'modal_buttons': [], **error}
        raw_url = str(raw.get('url') or '')
        return {
            'alive': True,
            'pid': root_pid,
            'has_doc': bool(raw.get('has_doc', False)),
            'iconic': bool(raw.get('iconic', False)),
            'ui_mode': str(raw.get('ui_mode') or ''),
            'approval_buttons': _approval_buttons(raw),
            'logged_in': bool(raw.get('logged_in', False)),
            'needs_login': bool(raw.get('needs_login', False)),
            'busy': bool(raw.get('busy', False)),
            'needs_approval': bool(raw.get('needs_approval', False)),
            'modal_blocked': bool(raw.get('modal_blocked')), 'modal_buttons': _modal_buttons(raw),
            'url': _redact_diagnostic_url(raw_url),
            'conversation_id': str(raw.get('conversation_id') or _extract_conversation_id(raw_url)),
            'current_model': str(raw.get('current_model') or ''),
            'has_input': bool(raw.get('has_input', False)),
            'input_has_draft': bool(raw.get('input_has_draft')),
            'input_draft_len': int(raw.get('input_draft_len') or 0),
            'has_send': bool(raw.get('has_send', False)),
            'controls_summary': _sanitize_controls_summary(raw.get('controls_summary')),
        }

    def diagnose_uia(self, timeout: float = 15.0) -> dict:
        """Read-only landmark diagnostic snapshot (no cloak, no tab switch, no message content)."""
        eff_timeout = max(1.0, float(timeout))
        deadline = time.monotonic() + eff_timeout
        base = {
            'ok': False,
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
            'modal_blocked': False, 'modal_buttons': [],
            'doc_candidates': [],
            'landmarks': {},
        }
        root_pid, pids = self._find_pids_before(deadline, fresh=True)
        if not pids:
            return {**base, **self._pid_error()}
        remaining = _remaining(eff_timeout, deadline)
        if remaining <= 0:
            return {
                **base, 'alive': True, 'pid': root_pid,
                'error': 'uia_timeout', 'message': f'等待界面自动化助手诊断已超过 {eff_timeout:.1f} 秒。',
            }
        raw = self._run_helper('diagnose_uia', *(str(p) for p in pids), timeout=remaining)
        if raw.get('error') in _HELPER_ERRORS:
            return {
                **base, 'alive': True, 'pid': root_pid,
                'error': str(raw.get('error')), 'message': str(raw.get('message') or ''),
            }
        if error := _inspect_error(raw):
            return {**base, 'alive': True, 'pid': root_pid, **error}
        url = _redact_diagnostic_url(str(raw.get('url') or ''))
        has_doc = bool(raw.get('has_doc', False))
        return {
            'ok': bool(raw.get('ok', has_doc)),
            'alive': True,
            'pid': root_pid,
            'has_doc': has_doc,
            'url': url,
            'window_visible': bool(raw.get('window_visible', False)),
            'iconic': bool(raw.get('iconic', False)),
            'logged_in': bool(raw.get('logged_in', False)),
            'needs_login': bool(raw.get('needs_login', False)),
            'needs_approval': bool(raw.get('needs_approval', False)),
            'modal_blocked': bool(raw.get('modal_blocked')), 'modal_buttons': _modal_buttons(raw),
            'ui_mode': str(raw.get('ui_mode') or ''),
            'model_label': str(raw.get('model_label') or ''),
            'doc_candidates': _sanitize_doc_candidates(raw.get('doc_candidates')),
            'landmarks': raw.get('landmarks') if isinstance(raw.get('landmarks'), dict) else {},
        }

    def list_mounted_folders(self) -> list[str]:
        """List the primary account's folder grants in their original display order."""
        local = default_user_local_gemini_dir()
        try:
            data = load_json(local / 'connected_folders.json')
            if not isinstance(data, dict):
                return []
            accounts = data.get('accounts')
            if isinstance(accounts, dict):
                entries = list(accounts.items())
            elif isinstance(accounts, list):
                entries = [('', entry) for entry in accounts]
            else:
                entries = []
            entries = [(key, entry) for key, entry in entries if isinstance(entry, dict)]
            sources = [data]
            if entries:
                active_keys = ('activeAccount', 'active_account', 'activeAccountId', 'active_account_id',
                               'currentAccount', 'current_account')
                account_keys = ('id', 'accountId', 'account_id', 'email', 'userEmail', 'userAlias', 'gaiaId', 'sub')
                hints: set[str] = set()

                def add_hint(value) -> None:
                    if isinstance(value, dict):
                        for key in account_keys:
                            add_hint(value.get(key))
                    elif isinstance(value, (str, int)) and not isinstance(value, bool):
                        hint = str(value).strip()
                        if hint and '://' not in hint:
                            hints.add(hint.casefold())
                            hints.add(hashlib.sha256(hint.encode('utf-8')).hexdigest())
                            hints.add(hashlib.sha256(hint.casefold().encode('utf-8')).hexdigest())

                for key in active_keys:
                    add_hint(data.get(key))
                if not hints:
                    for path in (default_user_gemini_dir() / 'settings.json', local / 'settings.json'):
                        try:
                            settings = load_json(path)
                        except (OSError, ValueError, RecursionError):
                            continue
                        if not isinstance(settings, dict):
                            continue
                        for key in active_keys + ('selectedAccount', 'lastActiveAccount', 'email', 'userEmail',
                                                'user_email', 'accountEmail', 'accountId'):
                            add_hint(settings.get(key))
                        if isinstance(settings.get('account'), dict):
                            add_hint(settings['account'])
                        if hints:
                            break

                active = [a for _, a in entries if a.get('active') is True or a.get('isActive') is True]
                if hints:
                    def matches_hint(value) -> bool:
                        raw = str(value).strip() if value is not None else ''
                        return bool(raw) and (raw.casefold() in hints or any(
                            hashlib.sha256(v.encode('utf-8')).hexdigest() in hints for v in {raw, raw.casefold()}
                        ))

                    sources = [
                        entry for key, entry in entries
                        if matches_hint(key) or any(matches_hint(entry.get(field)) for field in account_keys)
                    ] or active or [data]
                else:
                    sources = active or [data, *(a for _, a in entries)]

            folders: list[str] = []
            seen: set[str] = set()
            for source in sources:
                mounted = source.get('mounted')
                if not isinstance(mounted, list):
                    continue
                for entry in mounted:
                    path = entry.get('path') if isinstance(entry, dict) else entry
                    if not isinstance(path, str) or not _is_abs_local_or_unc(path):
                        continue
                    display = os.path.normpath(_strip_extended_prefix(path.strip()))
                    key = _norm_path(display)
                    if key not in seen:
                        seen.add(key)
                        folders.append(display)
            return folders
        except (OSError, ValueError, RecursionError):
            return []

    def is_folder_mounted(self, cwd: Path | str) -> bool:
        """Check whether a folder grant covers this path or one of its parents."""
        if not isinstance(cwd, (str, Path)) or not _is_abs_local_or_unc(str(cwd)):
            return False
        try:
            target = _norm_path(cwd)
            for path in self.list_mounted_folders():
                m_norm = _norm_path(path)
                prefix = m_norm if m_norm.endswith('\\') else m_norm + '\\'
                if target == m_norm or target.startswith(prefix):
                    return True
        except (OSError, ValueError, RecursionError):
            pass
        return False

    @staticmethod
    def _clean_composer(state: dict) -> bool:
        controls = state.get('controls_summary') or {}
        return bool(
            state.get('ok') and not state.get('uia_error') and state.get('has_doc') is not False
            and not _state_conversation_id(state) and _is_bare_app_url(str(state.get('url') or ''))
            and not state.get('busy') and not state.get('needs_login') and not state.get('needs_approval')
            and not state.get('modal_blocked')
            and not state.get('input_has_draft') and not state.get('has_folder_selection') and state.get('has_quill')
            and state.get('resp_count') == 0 and not state.get('has_response_actions')
            and controls.get('has_ui_mode_toggle', True)
        )

    def _new_chat(self, pid_args: list[str], *, cancel_event: threading.Event | None = None,
                  deadline: float | None = None) -> dict:
        clicked = False
        sidebar: dict[str, bool] = {}

        def finish(payload: dict, *, mark_clicked: bool = True) -> dict:
            out = {**payload, **sidebar} if sidebar else dict(payload)
            if mark_clicked and clicked and not out.get('clicked'):
                out['clicked'] = True
            return out

        for attempt in range(3):
            if _is_cancelled(cancel_event):
                return finish({'ok': False, 'cancelled': True, 'error': 'cancelled'})
            state = self._run_before_deadline('new_chat', *pid_args, timeout=15.0, deadline=deadline)
            if state.get('sidebar_expanded'):
                sidebar['sidebar_expanded'] = True
            if state.get('ok'):
                clicked = True
                break
            if state.get('error') == 'new_chat_not_navigated' or state.get('clicked'):
                clicked = True
            if attempt == 2 or state.get('error') not in ('new_chat_not_found', 'new_chat_not_navigated'):
                return finish(state)
            if _wait_or_cancel(_remaining(0.4, deadline), cancel_event):
                return finish({'ok': False, 'cancelled': True, 'error': 'cancelled'})

        # A route change can precede the new composer's controls and response reset.
        nav_deadline = time.monotonic() + 6.0
        eff_deadline = nav_deadline if deadline is None else min(nav_deadline, deadline)
        transient_inspect_failures = 0
        while not self._clean_composer(state):
            if _is_cancelled(cancel_event):
                return finish({'ok': False, 'cancelled': True, 'error': 'cancelled'})
            if state.get('error') in _HELPER_ERRORS or state.get('error') == 'timed_out':
                return finish(state)
            if error := _inspect_error(state):
                if state.get('modal_blocked'):
                    error.update(modal_blocked=True, modal_buttons=_modal_buttons(state))
                retryable = (
                    error['error'] == 'uia_timeout'
                    or (error['error'] == 'uia_inspect_failed' and transient_inspect_failures < 2)
                )
                if not retryable:
                    return finish(error)
                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    return finish({'ok': False, 'error': 'timed_out'})
                if now >= nav_deadline:
                    return finish(error)
                if error['error'] == 'uia_inspect_failed':
                    transient_inspect_failures += 1
            else:
                transient_inspect_failures = 0
                if state.get('input_has_draft'):
                    return finish({'ok': False, 'error': 'user_draft_present', 'message': _DRAFT_MESSAGE})
                if state.get('needs_login') or state.get('needs_approval') or state.get('modal_blocked'):
                    return finish({**state, **_composer_error(state)})
                if time.monotonic() >= nav_deadline:
                    return finish({'ok': False, 'error': 'new_chat_not_navigated',
                                   'message': '未能打开空白的新对话。'})
            if _wait_or_cancel(_remaining(0.3, eff_deadline), cancel_event):
                return finish({'ok': False, 'cancelled': True, 'error': 'cancelled'})
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                return finish({'ok': False, 'error': 'timed_out'})
            if now >= nav_deadline:
                if error := _inspect_error(state):
                    return finish(error)
                return finish({'ok': False, 'error': 'new_chat_not_navigated', 'message': '未能打开空白的新对话。'})
            state = self._run_before_deadline('inspect', *pid_args, timeout=12.0, deadline=eff_deadline)
            if state.get('error') == 'timed_out' and (deadline is None or time.monotonic() < deadline):
                return finish({'ok': False, 'error': 'new_chat_not_navigated', 'message': '未能打开空白的新对话。'})
        return finish(state, mark_clicked=False)

    def _open_conversation(
        self, pid_args: list[str], conv_id: str, *, cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> dict:
        # The helper confirms the route. Sidebar links may still be reordering after a send.
        clicked = False
        sidebar = {}
        for attempt in range(4):
            if _is_cancelled(cancel_event):
                return {'ok': False, 'cancelled': True, 'error': 'cancelled', **sidebar, **({'clicked': True} if clicked else {})}
            state = self._run_before_deadline('open_conv', _b64(conv_id), *pid_args, timeout=15.0, deadline=deadline)
            if state.get('sidebar_expanded'):
                sidebar['sidebar_expanded'] = True
            if sidebar:
                state = {**state, **sidebar}
            if state.get('ok'):
                if not _same_conv_id(_state_conversation_id(state), conv_id):
                    return {**state, 'ok': False, 'error': 'conversation_switch_mismatch'}
                return state
            error = state.get('error')
            if error == 'open_conversation_not_navigated' or state.get('clicked'):
                clicked = True
            if error not in _RETRYABLE_OPEN_CONV_ERRORS or attempt == 3:
                return {**state, 'clicked': True} if clicked and not state.get('clicked') else state
            if _wait_or_cancel(_remaining(1.5 if error == 'conversation_not_found' else 0.55, deadline), cancel_event):
                return {'ok': False, 'cancelled': True, 'error': 'cancelled', **sidebar, **({'clicked': True} if clicked else {})}
        return {'ok': False, 'error': 'conversation_switch_failed', **sidebar, **({'clicked': True} if clicked else {})}

    def _select_mode(
        self, pid_args: list[str], mode: str, known_state: dict, *, cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> dict:
        if deadline is not None and time.monotonic() >= deadline:
            return {'ok': False, 'error': 'timed_out', 'clicked': False}
        if known_state.get('ui_mode') == mode:
            return {**known_state, 'already_selected': True}
        for attempt in range(3):
            if _is_cancelled(cancel_event):
                return {'ok': False, 'cancelled': True, 'error': 'cancelled'}
            state = self._run_before_deadline('set_mode', mode, *pid_args, timeout=15.0, deadline=deadline)
            if state.get('error') not in ('no_main_doc', 'mode_button_not_found') or attempt == 2:
                break
            if _wait_or_cancel(_remaining(0.3, deadline), cancel_event):
                return {'ok': False, 'cancelled': True, 'error': 'cancelled'}
        if state.get('ok') and state.get('ui_mode') != mode:
            return {**state, 'ok': False, 'error': 'mode_select_failed'}
        return state

    def _select_model(
        self, pid_args: list[str], model: str, known_state: dict, *, cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> dict:
        if deadline is not None and time.monotonic() >= deadline:
            return {'ok': False, 'error': 'timed_out', 'clicked': False}
        if known_state.get('current_model') == model:
            return {**known_state, 'already_selected': True}
        for attempt in range(3):
            if _is_cancelled(cancel_event):
                return {'ok': False, 'cancelled': True, 'error': 'cancelled'}
            state = self._run_before_deadline('set_model', model, *pid_args, timeout=15.0, deadline=deadline)
            if state.get('error') not in ('no_main_doc', 'mode_picker_not_found') or attempt == 2:
                break
            if _wait_or_cancel(_remaining(0.3, deadline), cancel_event):
                return {'ok': False, 'cancelled': True, 'error': 'cancelled'}
        if state.get('ok') and state.get('current_model') != model:
            return {**state, 'ok': False, 'error': 'model_select_failed'}
        return state

    def _select_folder(
        self, pid_args: list[str], cwd: Path | str, *, cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> dict:
        if deadline is not None and time.monotonic() >= deadline:
            return {'ok': False, 'error': 'timed_out'}
        if _is_cancelled(cancel_event):
            return {'ok': False, 'cancelled': True, 'error': 'cancelled'}
        return self._run_before_deadline('set_folder', _b64(_norm_path(cwd)), *pid_args, timeout=15.0, deadline=deadline)

    def _stop_generation(self, pid_args: list[str], conv_id: str, *, deadline: float | None = None) -> dict:
        if deadline is None:
            return self._run_helper('stop_gen', f'--conversation={conv_id}', *pid_args, timeout=10.0)
        return self._run_before_deadline('stop_gen', f'--conversation={conv_id}', *pid_args,
                                         timeout=10.0, deadline=deadline)

    def _poll_before_send(self, pid_args: list[str], *, cancel_event: threading.Event | None = None,
                          deadline: float | None = None) -> dict:
        pre: dict = {}
        for attempt in range(5):
            if _is_cancelled(cancel_event):
                return {'ok': False, 'cancelled': True, 'error': 'cancelled'}
            pre = self._run_before_deadline('poll', *pid_args, timeout=15.0, deadline=deadline)
            if pre.get('error') in _HELPER_ERRORS or pre.get('error') == 'timed_out':
                break
            if not _inspect_error(pre) and (
                pre.get('needs_login') or pre.get('needs_approval') or pre.get('modal_blocked')
                or pre.get('busy') or pre.get('has_quill')
            ):
                break
            if attempt < 4 and _wait_or_cancel(_remaining(0.6, deadline), cancel_event):
                return {'ok': False, 'cancelled': True, 'error': 'cancelled'}
        if error := _inspect_error(pre):
            return error
        if pre.get('input_has_draft'):
            return {'ok': False, 'error': 'user_draft_present', 'message': _DRAFT_MESSAGE}
        error = _composer_error(pre, 'pre_poll_failed')
        if error:
            return {
                **error, 'url': str(pre.get('url') or ''),
                'conversation_id': '' if error['needs_login'] else str(pre.get('conversation_id') or ''),
            }
        return pre

    def _restore_after_borrow(
        self,
        pid_args: list[str],
        orig_conv_id: str,
        orig_ui_mode: str,
        *,
        orig_model: str = '',
        restore_navigation: bool = True,
        collapse_sidebar: bool = False,
        observed_needs_approval: bool = False,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> None:
        """Navigate back without interacting with approval cards, then restore composer settings."""
        known_state: dict = {}
        try:
            budget = {'deadline': deadline} if deadline is not None else {}
            if restore_navigation:
                if (_is_cancelled(cancel_event) or observed_needs_approval
                        or (deadline is not None and deadline - time.monotonic() < 3.0)):
                    # One short cleanup attempt even when too little time remains to start the CLR.
                    if orig_conv_id:
                        known_state = self._run_helper('open_conv', _b64(orig_conv_id), *pid_args, timeout=3.0)
                    else:
                        known_state = self._run_helper('new_chat', *pid_args, timeout=3.0)
                elif orig_conv_id:
                    known_state = self._open_conversation(pid_args, orig_conv_id, cancel_event=cancel_event, **budget)
                else:
                    known_state = self._new_chat(pid_args, cancel_event=cancel_event, **budget)
                collapse_sidebar |= bool(known_state.get('sidebar_expanded'))
                if any(known_state.get(k) for k in ('input_has_draft', 'needs_approval', 'needs_login', 'modal_blocked')):
                    return
                if (not known_state.get('ok') or known_state.get('uia_error')
                        or (orig_conv_id and not _same_conv_id(_state_conversation_id(known_state), orig_conv_id))):
                    if (not orig_conv_id or observed_needs_approval or _is_cancelled(cancel_event)
                            or known_state.get('error') in ('user_draft_present', 'needs_approval', 'needs_login')):
                        return
                    # The original chat may have fallen out of the sidebar. Leave a blank composer instead.
                    remaining = _remaining(3.0, deadline)
                    fallback_state = None
                    if remaining >= 3.0:
                        fallback_state = self._new_chat(pid_args, cancel_event=cancel_event, **budget)
                    elif remaining > 0:
                        fallback_state = self._run_helper('new_chat', *pid_args, timeout=remaining)
                    collapse_sidebar |= _sidebar_expanded(fallback_state)
                    return
            elif observed_needs_approval:
                return

            if _is_cancelled(cancel_event):
                return
            if deadline is not None:
                budget['deadline'] = max(deadline, time.monotonic() + 4.0)
            mode = _normalize_ui_mode(orig_ui_mode)
            model = _normalize_model(orig_model)
            model_state = known_state
            if mode:
                with suppress(Exception):
                    sel = self._select_mode(pid_args, mode, known_state, cancel_event=cancel_event, **budget)
                    if sel.get('ok'):
                        model_state = sel
            if model and not _is_cancelled(cancel_event):
                self._select_model(pid_args, model, model_state, cancel_event=cancel_event, **budget)
        except Exception:
            pass
        finally:
            if (collapse_sidebar and not observed_needs_approval and not _is_cancelled(cancel_event)
                    and not known_state.get('needs_approval') and not known_state.get('modal_blocked')):
                with suppress(Exception):
                    self._run_helper('collapse_sidebar', *pid_args, timeout=3.0)

    def _inspect_before_borrow(self, pid_args: list[str], *, deadline: float | None = None) -> dict:
        state = self._run_before_deadline('inspect', *pid_args, timeout=15.0, deadline=deadline)
        if state.get('error') in _HELPER_ERRORS or state.get('error') == 'timed_out':
            return state
        if _inspect_error(state) or (
            not state.get('has_doc') and not (state.get('needs_login') or state.get('needs_approval') or state.get('busy'))
        ):
            time.sleep(_remaining(0.3, deadline))
            state = self._run_before_deadline('inspect', *pid_args, timeout=15.0, deadline=deadline)
        return state

    def fast_submit_task(
        self, text: str, *, new_conversation: bool = True, conversation_id: str = '',
        model: str = 'neon', return_to_original: bool = True,
        cwd: Path | str | None = None, pointer_text: str = '',
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
    ) -> dict:
        """Borrow the composer until Gemini assigns a conversation or starts the follow-up."""
        target_model = _normalize_model(model)
        result = {
            'ok': False, 'url': '', 'conversation_id': '', 'model': target_model, 'ui_mode': '',
            'baseline_reply': '', 'baseline_resp_count': 0, 'baseline_response_action_count': 0,
            'orig_conversation_id': '', 'borrow_seconds': 0.0, 'needs_login': False, 'needs_approval': False,
            'approval_buttons': [], 'error': '', 'message': '', 'submitted': False, 'folder_bound': False,
            'send_invoked_at': '', 'ambiguous': False,
        }

        def fail(code: str, state: dict | None = None) -> dict:
            if code == 'cancelled':
                if result['submitted'] and new_conversation and not result['conversation_id']:
                    self._recover_cancelled_submission_id(pid_args, result)
                result['cancelled'] = True
                state = {'message': '已取消提交任务。'}
            state = state or {}
            if state.get('uia_error'):
                state = _inspect_error(state)
            if state.get('needs_login'):
                code = 'needs_login'
            elif state.get('needs_approval'):
                code = 'needs_approval'
            else:
                code = str(state.get('error') or code)
            result.update(
                ok=False, error=code, message=str(state.get('message') or _default_error_message(code)),
                needs_login=code == 'needs_login', needs_approval=code == 'needs_approval',
                approval_buttons=_approval_buttons(state),
            )
            if state.get('modal_blocked'):
                result.update(modal_blocked=True, modal_buttons=_modal_buttons(state))
            if state.get('concurrent_user_input'):
                result.update(concurrent_user_input=True, input_draft_len=int(state.get('input_draft_len') or 0))
            return result

        if _is_cancelled(cancel_event):
            return fail('cancelled')
        if _deadline_expired(deadline):
            return fail('timed_out')
        if not isinstance(text, str) or not text.strip():
            return fail('empty_message')
        if not target_model:
            return fail('invalid_model')
        target_conv_id = ''
        if not new_conversation:
            target_conv_id = _extract_conversation_id(conversation_id) if isinstance(conversation_id, str) else ''
            if not target_conv_id:
                return fail('invalid_conversation_id')
        root_pid, pids = self._find_pids_before(deadline)
        if _deadline_expired(deadline):
            return fail('timed_out')
        budget = {'deadline': deadline} if deadline is not None else {}
        if not pids:
            return fail('dock_not_running', self._last_pid_lookup_error)
        pid_args = [str(p) for p in pids]
        borrow_start = time.monotonic()
        try:
            if _is_cancelled(cancel_event):
                return fail('cancelled')
            cloak_kwargs: dict = {}
            if deadline is not None:
                cloak_kwargs['deadline'] = deadline
                lease = max(self._PRIMARY_CLOAK_WATCHDOG_LEASE_SEC, min(3600, math.ceil(_remaining(180.0, deadline) + 60.0)))
                if lease > self._PRIMARY_CLOAK_WATCHDOG_LEASE_SEC:
                    cloak_kwargs['lease_seconds'] = lease
            with self._reuse_primary_pids(root_pid, pids), self.temporary_primary_cloak(**cloak_kwargs) as cloak:
                if _is_cancelled(cancel_event):
                    return fail('cancelled')
                if cloak and cloak.get('ok') is False:
                    return fail('cloak_failed', cloak)
                initial = self._inspect_before_borrow(pid_args, **budget)
                if error := self._check_submit_origin(
                    initial, target_conv_id, cancel_event, result, fail,
                    already_foreground=bool(cloak and cloak.get('already_foreground')),
                ):
                    return error
                return self._submit_from_composer(
                    pid_args, initial, target_conv_id, result, fail, text, pointer_text, cwd,
                    return_to_original=return_to_original, cancel_event=cancel_event, deadline=deadline,
                )
        finally:
            result['borrow_seconds'] = round(time.monotonic() - borrow_start, 3)

    def _recover_cancelled_submission_id(self, pid_args: list[str], result: dict) -> None:
        # Even a cancelled send needs a conversation ID for a targeted stop.
        until = time.monotonic() + 2.5
        for _ in range(13):
            remaining = until - time.monotonic()
            if remaining <= 0:
                break
            state = self._run_helper('poll', *pid_args, timeout=min(2.5, remaining))
            if self._capture_submission_id(state, result):
                break
            time.sleep(_remaining(0.2, until))

    @staticmethod
    def _capture_submission_id(state: dict, result: dict) -> bool:
        if not state.get('ok') or state.get('uia_error') or not _state_conversation_id(state):
            return False
        result.update(
            conversation_id=_state_conversation_id(state),
            url=_redact_diagnostic_url(str(state.get('url') or '')) or result['url'],
        )
        return True

    @staticmethod
    def _check_submit_origin(
        initial: dict, target_conv_id: str, cancel_event, result: dict, fail: Callable, *, already_foreground: bool,
    ) -> dict | None:
        if _is_cancelled(cancel_event):
            return fail('cancelled')
        if error := _inspect_error(initial):
            return fail(error['error'], error)
        if initial.get('input_has_draft'):
            result['input_draft_len'] = int(initial.get('input_draft_len') or 0)
            return fail('user_draft_present', {'message': _DRAFT_MESSAGE})
        switching_away = not target_conv_id or not _same_conv_id(_state_conversation_id(initial), target_conv_id)
        if initial.get('needs_approval') and switching_away:
            result.update(_other_tab_approval(initial, submitting=True))
            return result
        error = _composer_error(initial, allow_busy=not already_foreground and switching_away)
        if error:
            return fail(error['error'], error)
        if not initial.get('has_doc'):
            return fail('no_main_doc')
        return None

    def _submit_from_composer(
        self, pid_args: list[str], initial: dict, target_conv_id: str, result: dict, fail: Callable,
        text: str, pointer_text: str, cwd: Path | str | None, *, return_to_original: bool,
        cancel_event: threading.Event | None, deadline: float | None,
    ) -> dict:
        new_conversation = not target_conv_id
        budget = {'deadline': deadline} if deadline is not None else {}
        orig_conv_id = _state_conversation_id(initial)
        orig_ui_mode = str(initial.get('ui_mode') or '')
        orig_model = str(initial.get('current_model') or '')
        result['orig_conversation_id'] = orig_conv_id
        known_state = initial
        dirty_nav = dirty_mode = dirty_model = dirty_folder = sidebar_expanded = False

        def navigate() -> dict | None:
            nonlocal dirty_nav, known_state, sidebar_expanded
            if new_conversation and not self._clean_composer(initial):
                dirty_nav = True
                known_state = self._new_chat(pid_args, cancel_event=cancel_event, **budget)
                sidebar_expanded = bool(known_state.get('sidebar_expanded'))
            elif not new_conversation and not _same_conv_id(orig_conv_id, target_conv_id):
                dirty_nav = True
                known_state = self._open_conversation(pid_args, target_conv_id, cancel_event=cancel_event, **budget)
                sidebar_expanded = bool(known_state.get('sidebar_expanded'))
            if known_state.get('cancelled') or _is_cancelled(cancel_event):
                return fail('cancelled')
            if not known_state.get('ok') or known_state.get('uia_error'):
                errors = _NEW_CHAT_NO_CLICK_ERRORS if new_conversation else _OPEN_CONV_NO_CLICK_ERRORS
                dirty_nav = not _nav_failed_without_leaving_origin(
                    known_state, orig_conv_id, errors, str(initial.get('url') or ''),
                )
                return fail('new_chat_failed' if new_conversation else 'conversation_switch_failed', known_state)
            if known_state.get('input_has_draft'):
                return fail('user_draft_present', {'message': _DRAFT_MESSAGE})
            return None

        def configure() -> dict | None:
            nonlocal dirty_mode, dirty_model
            controls = known_state.get('controls_summary') or {}
            toggle = known_state.get('has_ui_mode_toggle', controls.get('has_ui_mode_toggle'))
            if not new_conversation and toggle is False and known_state.get('ui_mode') != 'chat':
                selected = {**known_state, 'ok': True, 'already_selected': True}
            else:
                selected = self._select_mode(pid_args, 'task', known_state, cancel_event=cancel_event, **budget)
            if selected.get('cancelled') or _is_cancelled(cancel_event):
                return fail('cancelled')
            dirty_mode = _selection_may_have_changed(selected)
            if selected.get('uia_error'):
                return fail('mode_select_failed', selected)
            if selected.get('ok'):
                model_state = selected
            elif not new_conversation and selected.get('error') == 'mode_button_not_found':
                # Existing Task Mode conversations often hide the Chat/Task toggle.
                model_state = known_state
            else:
                return fail('mode_select_failed', selected)
            if _is_cancelled(cancel_event):
                return fail('cancelled')
            # Switching modes can reset the model picker.
            selected_model = self._select_model(pid_args, result['model'], model_state, cancel_event=cancel_event, **budget)
            if selected_model.get('cancelled') or _is_cancelled(cancel_event):
                return fail('cancelled')
            dirty_model = _selection_may_have_changed(selected_model)
            if not selected_model.get('ok') or selected_model.get('uia_error'):
                return fail('model_select_failed', selected_model)
            if _is_cancelled(cancel_event):
                return fail('cancelled')
            return None

        def restore() -> None:
            restore_navigation = dirty_nav or (dirty_folder and not orig_conv_id)
            reset_composer = restore_navigation and not orig_conv_id
            self._restore_after_borrow(
                pid_args, orig_conv_id, orig_ui_mode if dirty_mode or reset_composer else '',
                orig_model=orig_model if dirty_model or dirty_mode or reset_composer else '',
                restore_navigation=restore_navigation, observed_needs_approval=result['needs_approval'],
                collapse_sidebar=sidebar_expanded,
                cancel_event=cancel_event, **budget,
            )

        try:
            if error := navigate():
                return error
            if error := configure():
                return error
            if new_conversation and cwd and self.is_folder_mounted(cwd):
                selected_folder = self._select_folder(pid_args, cwd, cancel_event=cancel_event, **budget)
                dirty_folder = self._folder_changed(selected_folder)
                if error := self._check_folder_selection(selected_folder, result, fail, cancel_event):
                    return error

            # A follow-up always needs a fresh response baseline from its own conversation.
            pre = known_state
            if not new_conversation or dirty_mode or dirty_model or dirty_folder:
                pre = self._poll_before_send(pid_args, cancel_event=cancel_event, **budget)
            if error := self._check_submit_baseline(pre, target_conv_id, result, fail, cancel_event):
                return error
            send_text = text
            if pointer_text:
                accessible = result['folder_bound'] if new_conversation else bool(cwd) and self.is_folder_mounted(cwd)
                if accessible:
                    send_text = pointer_text
            if _is_cancelled(cancel_event):
                return fail('cancelled')
            send_timeout = _remaining(20.0, deadline)
            if send_timeout <= 0:
                return fail('timed_out')
            dirty_nav = dirty_nav or new_conversation
            return self._send_task(
                pid_args, target_conv_id, send_text, send_timeout, pre, result, fail, cancel_event, deadline,
            )
        finally:
            if return_to_original and any((dirty_nav, dirty_mode, dirty_model, dirty_folder, sidebar_expanded)):
                restore()

    @staticmethod
    def _folder_changed(selected_folder: dict) -> bool:
        if 'clicked' in selected_folder:
            return bool(selected_folder['clicked'])
        return bool(
            (selected_folder.get('bound') and not selected_folder.get('already_selected'))
            or selected_folder.get('reason') == 'folder_select_unconfirmed'
            or selected_folder.get('error') in ('uia_timeout', 'timed_out', 'uia_empty_output', 'uia_invalid_json')
        )

    @staticmethod
    def _check_folder_selection(selected_folder: dict, result: dict, fail: Callable, cancel_event) -> dict | None:
        if selected_folder.get('cancelled') or _is_cancelled(cancel_event):
            return fail('cancelled')
        if selected_folder.get('error') == 'user_draft_present' or selected_folder.get('input_has_draft'):
            result['input_draft_len'] = int(selected_folder.get('input_draft_len') or 0)
            return fail('user_draft_present', {'message': _DRAFT_MESSAGE})
        if (not selected_folder.get('ok') or selected_folder.get('uia_error') or selected_folder.get('error')
                or selected_folder.get('needs_login') or selected_folder.get('needs_approval')):
            return fail('folder_select_failed', selected_folder)
        result['folder_bound'] = bool(selected_folder.get('bound'))
        return None

    @staticmethod
    def _check_submit_baseline(pre: dict, target_conv_id: str, result: dict, fail: Callable, cancel_event) -> dict | None:
        new_conversation = not target_conv_id
        if pre.get('cancelled') or _is_cancelled(cancel_event):
            return fail('cancelled')
        if not pre.get('ok') or pre.get('uia_error'):
            return fail('pre_poll_failed', pre)
        pre_resp_count = int(pre.get('resp_count') or 0)
        pre_reply = str(pre.get('last_reply') or '')
        result['baseline_response_action_count'] = int(pre.get('response_action_count') or 0)
        if not new_conversation:
            result['baseline_reply'] = pre_reply
            result['baseline_resp_count'] = pre_resp_count
        pre_url = str(pre.get('url') or '')
        pre_id = _state_conversation_id(pre)
        # Check the route both here and in the helper immediately before writing.
        if (new_conversation and (pre_id or not _is_bare_app_url(pre_url))) or (
            not new_conversation and not _same_conv_id(pre_id, target_conv_id)
        ):
            return fail('conversation_switch_mismatch')
        if pre.get('ui_mode') and pre['ui_mode'] != 'task':
            return fail('mode_select_failed')
        result['ui_mode'] = 'task'
        return None

    def _send_task(
        self, pid_args: list[str], target_conv_id: str, send_text: str, send_timeout: float,
        pre: dict, result: dict, fail: Callable, cancel_event: threading.Event | None, deadline: float | None,
    ) -> dict:
        result['send_invoked_at'] = utc_now()
        sent = self._run_helper('send', '-', f'--conversation={target_conv_id}', *pid_args,
                                timeout=send_timeout, stdin_text=send_text)
        if sent.get('error') == 'conversation_switch_mismatch':
            result['url'] = _redact_diagnostic_url(str(sent.get('url') or ''))
            result['conversation_id'] = _state_conversation_id(sent)
            if sent.get('invoked'):
                result['ambiguous'] = True
            return fail('conversation_switch_mismatch', sent)
        sent_ok = sent.get('ok') and not sent.get('uia_error')
        helper_ambiguous = bool(sent.get('ambiguous'))
        if sent_ok or sent.get('invoked') or helper_ambiguous:
            result['submitted'] = True
            result['url'] = _redact_diagnostic_url(str(sent.get('url') or pre.get('url') or ''))
            result['conversation_id'] = _state_conversation_id(sent) or _state_conversation_id(pre) or target_conv_id
        if not sent_ok:
            if sent.get('concurrent_user_input'):
                return fail('user_draft_present', sent)
            if sent.get('invoked') or helper_ambiguous:
                result['ambiguous'] = True
            if deadline is not None and time.monotonic() >= deadline:
                return fail('timed_out')
            return fail('send_failed', sent)
        if target_conv_id or not result['conversation_id']:
            error = self._confirm_submission(pid_args, target_conv_id, result, fail, cancel_event, deadline)
            if error:
                if not error.get('cancelled') and not error.get('needs_login') and not error.get('needs_approval'):
                    result['ambiguous'] = True
                return error
        if _is_cancelled(cancel_event):
            return fail('cancelled')
        result['ok'] = True
        return result

    @staticmethod
    def _followup_started(state: dict, result: dict) -> bool:
        cur_reply = str(state.get('last_reply') or '')
        actions = state.get('response_action_count')
        return bool(
            state.get('busy') or int(state.get('resp_count') or 0) > result['baseline_resp_count']
            or (cur_reply and cur_reply != result['baseline_reply'])
            or (type(actions) is int and actions > result['baseline_response_action_count'])
        )

    def _confirm_submission(
        self, pid_args: list[str], target_conv_id: str, result: dict, fail: Callable,
        cancel_event: threading.Event | None, deadline: float | None,
    ) -> dict | None:
        post_start = time.monotonic()
        post_deadline = post_start + 25.0
        if deadline is not None:
            post_deadline = min(post_deadline, max(post_start + 2.5, deadline))
        transient_inspect_failures = 0
        while (remaining := post_deadline - time.monotonic()) > 0:
            if _is_cancelled(cancel_event):
                return fail('cancelled')
            state = self._run_helper('poll', *pid_args, timeout=min(15.0, remaining))
            if _is_cancelled(cancel_event):
                if not target_conv_id:
                    self._capture_submission_id(state, result)
                return fail('cancelled')
            if state.get('error') in _HELPER_ERRORS:
                return fail('send_failed', state)
            if error := _inspect_error(state):
                retryable = (
                    error['error'] == 'uia_timeout'
                    or (error['error'] == 'uia_inspect_failed' and transient_inspect_failures < 3)
                )
                rem_after = post_deadline - time.monotonic()
                if not retryable or rem_after <= 0:
                    if deadline is not None and time.monotonic() >= deadline:
                        return fail('timed_out')
                    if state.get('modal_blocked'):
                        error.update(modal_blocked=True, modal_buttons=_modal_buttons(state))
                    return fail(error['error'], error)
                if error['error'] == 'uia_inspect_failed':
                    transient_inspect_failures += 1
                if _wait_or_cancel(min(0.35, max(0.0, rem_after)), cancel_event):
                    return fail('cancelled')
                continue
            transient_inspect_failures = 0
            confirmed, error = self._check_post_send(state, target_conv_id, result, fail)
            if confirmed or error:
                return error
            if _wait_or_cancel(_remaining(0.35, post_deadline), cancel_event):
                return fail('cancelled')
        if _is_cancelled(cancel_event):
            return fail('cancelled')
        if deadline is not None and post_deadline >= deadline:
            return fail('timed_out')
        return fail('response_start_timeout' if target_conv_id else 'conversation_id_timeout')

    def _check_post_send(self, state: dict, target_conv_id: str, result: dict, fail: Callable) -> tuple[bool, dict | None]:
        if state.get('needs_login') or state.get('needs_approval') or state.get('modal_blocked'):
            result['url'] = _redact_diagnostic_url(str(state.get('url') or '')) or result['url']
            result['conversation_id'] = _state_conversation_id(state) or result['conversation_id']
            if state.get('modal_blocked') and not (state.get('needs_login') or state.get('needs_approval')):
                return False, fail('modal_blocked', {**state, 'message': state.get('message') or _MODAL_MESSAGE})
            return False, fail('send_failed', state)
        if state.get('ok') and state.get('has_doc') is not False:
            current_id = _state_conversation_id(state)
            if target_conv_id and current_id and not _same_conv_id(current_id, target_conv_id):
                return False, fail('conversation_switch_mismatch')
            result['url'] = _redact_diagnostic_url(str(state.get('url') or '')) or result['url']
            result['conversation_id'] = current_id or result['conversation_id']
            return (self._followup_started(state, result) if target_conv_id else bool(current_id)), None
        return False, None

    def inspect_conversation(
        self, conversation_id: str, *, return_to_original: bool = True,
        cancel_event: threading.Event | None = None, deadline: float | None = None,
    ) -> dict:
        """Read one conversation without waiting for its generation to finish."""
        return self._visit_conversation(
            conversation_id, stop=False, return_to_original=return_to_original,
            cancel_event=cancel_event, deadline=deadline,
        )

    def stop_conversation(
        self, conversation_id: str, *, return_to_original: bool = True,
        cancel_event: threading.Event | None = None, deadline: float | None = None,
    ) -> dict:
        """Stop generation only after the requested conversation has been opened."""
        return self._visit_conversation(
            conversation_id, stop=True, return_to_original=return_to_original,
            cancel_event=cancel_event, deadline=deadline,
        )

    def _visit_conversation(
        self, conversation_id: str, *, stop: bool, return_to_original: bool,
        cancel_event: threading.Event | None = None, deadline: float | None = None,
    ) -> dict:
        target = _extract_conversation_id(conversation_id) if isinstance(conversation_id, str) else ''
        result = {'ok': False, 'conversation_id': target, 'url': ''}
        if stop:
            result['stopped'] = False
        else:
            result.update(busy=False, needs_login=False, needs_approval=False, approval_buttons=[],
                          last_reply='', resp_count=0, error='', message='')

        def fail(code: str, state: dict | None = None) -> dict:
            if code == 'cancelled':
                result['cancelled'] = True
                state = {'message': '已取消访问对话。'}
            state = state or {}
            if state.get('modal_blocked'):
                result.update(modal_blocked=True, modal_buttons=_modal_buttons(state))
            code = str(state.get('error') or code)
            result.update(error=code, message=str(state.get('message') or _default_error_message(code)))
            if not stop:
                result.update(needs_login=bool(state.get('needs_login')), needs_approval=bool(state.get('needs_approval')),
                              approval_buttons=_approval_buttons(state))
            return result

        if _is_cancelled(cancel_event):
            return fail('cancelled')
        if _deadline_expired(deadline):
            return fail('timed_out')
        if not target:
            return fail('invalid_conversation_id')
        root_pid, pids = self._find_pids_before(deadline)
        if _is_cancelled(cancel_event):
            return fail('cancelled')
        if _deadline_expired(deadline):
            return fail('timed_out')
        if not pids:
            return fail('dock_not_running', self._last_pid_lookup_error)
        pid_args = [str(p) for p in pids]
        budget = {'deadline': deadline} if deadline is not None else {}
        with self._reuse_primary_pids(root_pid, pids), self.temporary_primary_cloak(**budget) as cloak:
            if _is_cancelled(cancel_event):
                return fail('cancelled')
            if cloak and cloak.get('ok') is False:
                return fail('cloak_failed', cloak)
            initial = self._inspect_before_borrow(pid_args, **budget)
            if _is_cancelled(cancel_event):
                return fail('cancelled')
            if initial.get('error') == 'timed_out' or _deadline_expired(deadline):
                return fail('timed_out')
            if error := _inspect_error(initial):
                return fail(error['error'], error)
            if initial.get('needs_login'):
                return fail('needs_login', initial)
            return self._visit_target(pid_args, initial, target, result, fail, stop=stop,
                                      return_to_original=return_to_original, cancel_event=cancel_event, deadline=deadline)

    def _visit_target(self, pid_args: list[str], initial: dict, target: str, result: dict, fail: Callable,
                      *, stop: bool, return_to_original: bool, cancel_event: threading.Event | None,
                      deadline: float | None) -> dict:
        budget = {'deadline': deadline} if deadline is not None else {}
        orig_conv_id = _state_conversation_id(initial)
        orig_ui_mode = str(initial.get('ui_mode') or '')
        switching = not _same_conv_id(target, orig_conv_id)
        if initial.get('modal_blocked') and (switching or not stop):
            return fail('modal_blocked', initial)
        if switching and initial.get('input_has_draft'):
            return fail('user_draft_present', {'message': _DRAFT_MESSAGE})
        if switching and initial.get('needs_approval'):
            result.update(_other_tab_approval(initial, submitting=False))
            return result
        if not initial.get('ok') or not initial.get('has_doc'):
            return fail('no_main_doc', initial)
        state = initial
        switched_away = sidebar_expanded = False
        try:
            if switching:
                if _is_cancelled(cancel_event):
                    return fail('cancelled')
                switched_away = True
                state = self._open_conversation(pid_args, target, cancel_event=cancel_event, **budget)
                sidebar_expanded = bool(state.get('sidebar_expanded'))
                if state.get('cancelled') or _is_cancelled(cancel_event):
                    return fail('cancelled')
                if not state.get('ok') or state.get('uia_error'):
                    if _nav_failed_without_leaving_origin(
                        state, orig_conv_id, _OPEN_CONV_NO_CLICK_ERRORS, str(initial.get('url') or ''),
                    ):
                        switched_away = False
                    return fail('conversation_switch_failed', state)
            result['url'] = _redact_diagnostic_url(str(state.get('url') or ''))
            if _is_cancelled(cancel_event):
                return fail('cancelled')
            if stop:
                state = self._stop_generation(pid_args, target, **budget)
                return self._stopped_result(state, target, result, fail)

            state = self._poll_visited_conversation(pid_args, target, switching, cancel_event, deadline)
            if state.get('cancelled') or _is_cancelled(cancel_event):
                return fail('cancelled')
            return self._visited_result(state, target, result, fail)
        finally:
            if return_to_original and (switched_away or sidebar_expanded):
                reset_composer = switched_away and not orig_conv_id
                self._restore_after_borrow(
                    pid_args, orig_conv_id, orig_ui_mode if reset_composer else '',
                    orig_model=str(initial.get('current_model') or '') if reset_composer else '',
                    restore_navigation=switched_away, collapse_sidebar=sidebar_expanded,
                    observed_needs_approval=bool(state.get('needs_approval')),
                    cancel_event=cancel_event,
                    **budget,
                )

    @staticmethod
    def _stopped_result(state: dict, target: str, result: dict, fail: Callable) -> dict:
        if not state.get('ok') or state.get('uia_error'):
            return fail('stop_failed', state)
        stopped_id = _state_conversation_id(state)
        if not _same_conv_id(stopped_id, target):
            return fail('conversation_switch_mismatch', state)
        result.update(
            ok=True, stopped=bool(state.get('stopped')),
            url=_redact_diagnostic_url(str(state.get('url') or '')) or result['url'],
        )
        return result

    def _poll_visited_conversation(self, pid_args: list[str], target: str, switching: bool,
                                   cancel_event: threading.Event | None, deadline: float | None) -> dict:
        state = self._run_before_deadline('poll', *pid_args, timeout=15.0, deadline=deadline)
        if (switching and not _inspect_error(state) and _same_conv_id(_state_conversation_id(state), target)
                and not int(state.get('resp_count') or 0) and not state.get('busy')
                and not state.get('needs_approval') and not state.get('needs_login') and not state.get('modal_blocked')):
            if _wait_or_cancel(_remaining(0.35, deadline), cancel_event):
                return {'cancelled': True}
            state = self._run_before_deadline('poll', *pid_args, timeout=15.0, deadline=deadline)
        return state

    @staticmethod
    def _visited_result(state: dict, target: str, result: dict, fail: Callable) -> dict:
        if state.get('error') == 'timed_out':
            return fail('timed_out')
        if state.get('modal_blocked'):
            return fail('modal_blocked', state)
        if error := _inspect_error(state):
            return fail(error['error'], error)
        if not state.get('ok') or state.get('has_doc') is False:
            return fail('poll_failed', state)
        current_id = _state_conversation_id(state)
        if not _same_conv_id(current_id, target):
            if state.get('needs_approval'):
                result.update(_other_tab_approval(state, submitting=False))
                return result
            return fail('conversation_switch_mismatch', state)
        result.update(
            ok=True, busy=state.get('busy'), needs_login=bool(state.get('needs_login')),
            needs_approval=bool(state.get('needs_approval')), approval_buttons=_approval_buttons(state),
            last_reply=str(state.get('last_reply') or ''), resp_count=int(state.get('resp_count') or 0),
            has_response_actions=bool(state.get('has_response_actions')),
            response_truncated=bool(state.get('response_truncated')),
            response_action_count=state.get('response_action_count'),
            url=_redact_diagnostic_url(str(state.get('url') or '')) or result['url'],
        )
        return result
