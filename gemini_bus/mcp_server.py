"""Zero-dependency standard MCP stdio JSON-RPC 2.0 server for gemini-subagent-win."""
from __future__ import annotations

import atexit
from collections.abc import Callable
from contextlib import contextmanager, ExitStack, suppress
import inspect
import json
import math
import os
import signal
import sys
import threading
import time
import traceback
from typing import BinaryIO

from . import __version__
from . import config as _config_mod
from .dock import DEFAULT_STATUS_WAIT_CAP, GeminiDockService, _redact_dock_url

DEFAULT_PROTOCOL_VERSION = '2025-06-18'
SUPPORTED_PROTOCOL_VERSIONS = frozenset({'2024-11-05', '2025-03-26', '2025-06-18'})
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
MAX_HEADER_LINE_BYTES = 8 * 1024
MAX_HEADERS = 32
MCP_MAX_WAIT_SECONDS = DEFAULT_STATUS_WAIT_CAP

_TIMEOUT_PROPERTY = {
    'type': 'number',
    'description': 'Task timeout in seconds (default 300).',
}
_MODEL_PROPERTY = {
    'type': 'string',
    'enum': ['neon', 'carbon', 'helium', 'auto'],
    'description': 'New conversations default to "neon"; when continuing session_id omit to inherit the saved model.',
}
_HOST_COMMANDS_PROPERTY = {
    'type': 'boolean',
    'default': True,
    'description': 'Allow .gemini-bus/in/ host commands (false for read-only tasks).',
}
_REQUEST_ID_PROPERTY = {
    'type': 'string',
    'description': 'Optional idempotency key (1-128 chars).',
}

TOOL_DEFINITIONS: list[dict] = [
    {
        'name': 'gemini_run_task',
        'description': 'Submit a Task Mode job in primary Gemini Desktop (default model "neon") and return task_id immediately.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'prompt': {'type': 'string', 'description': 'Task instructions or question.'},
                'cwd': {'type': 'string', 'description': 'Absolute local project directory path.'},
                'session_id': {'type': 'string', 'description': 'Optional existing session_id to continue.'},
                'new_chat': {'type': 'boolean', 'description': 'Start a new independent conversation.'},
                'timeout': _TIMEOUT_PROPERTY,
                'model': _MODEL_PROPERTY,
                'host_commands': _HOST_COMMANDS_PROPERTY,
                'request_id': _REQUEST_ID_PROPERTY,
            },
            'required': ['prompt', 'cwd'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'gemini_followup',
        'description': 'Submit a follow-up in an existing Task Mode session (inherits cwd and model) and return task_id immediately.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'session_id': {'type': 'string', 'description': 'Existing dock session_id.'},
                'prompt': {'type': 'string', 'description': 'Follow-up instructions.'},
                'timeout': _TIMEOUT_PROPERTY,
                'model': _MODEL_PROPERTY,
                'host_commands': _HOST_COMMANDS_PROPERTY,
                'request_id': _REQUEST_ID_PROPERTY,
            },
            'required': ['session_id', 'prompt'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'gemini_task_status',
        'description': (
            'Get or long-poll (wait_seconds up to 165s) task status, stop_confirmed, summary and metadata. '
            'Auto-reconciles result.md for queued, running, needs_approval, timed_out, unconfirmed cancelled, '
            'ambiguous failed, and reaped interrupted tasks.'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'task_id': {'type': 'string', 'description': 'Dock task_id.'},
                'wait_seconds': {
                    'type': 'number',
                    'default': 0,
                    'description': 'Bounded long-poll wait in seconds (0..165, default 0). Cancelling only stops waiting.',
                },
                'include_reply': {
                    'type': 'boolean',
                    'default': False,
                    'description': 'Include full reply_text (default false; returns reply_chars + result_path).',
                },
            },
            'required': ['task_id'],
            'additionalProperties': False,
        },
    },
    {
        'name': 'gemini_list_sessions',
        'description': 'List tracked Gemini Desktop dock sessions and conversation URLs.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'limit': {'type': 'integer', 'description': 'Max sessions to return (default 20, >= 1).'},
                'cwd': {'type': 'string', 'description': 'Optional project directory filter.'},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'gemini_dock_info',
        'description': 'Inspect primary Gemini Desktop state, login/approval, default model (neon), active tasks, and mounted_folders.',
        'inputSchema': {
            'type': 'object',
            'properties': {},
            'additionalProperties': False,
        },
    },
    {
        'name': 'gemini_cancel_task',
        'description': 'Cancel a task by task_id, or pass cancel_all=true to cancel all active tasks in this server.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'task_id': {'type': 'string', 'description': 'Dock task_id to cancel.'},
                'cancel_all': {
                    'type': 'boolean',
                    'default': False,
                    'description': 'Set true (without task_id) to cancel all active tasks in this server.',
                },
            },
            'additionalProperties': False,
        },
    },
]

_TOOL_NAMES = frozenset(t['name'] for t in TOOL_DEFINITIONS)
_LONG_RUNNING_TOOLS = frozenset({'gemini_run_task', 'gemini_followup'})
_CONTROL_TOOLS = frozenset({'gemini_cancel_task', 'gemini_dock_info', 'gemini_task_status'})


class _RPCError(Exception):
    def __init__(self, code: int, message: str, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class _FramingError(Exception):
    def __init__(self, message: str, *, framing: str = 'lsp', fatal: bool = True):
        super().__init__(message)
        self.message = message
        self.framing = framing
        self.fatal = fatal


def _reject_non_finite(token: str):
    raise ValueError(f'Non-standard JSON constant not allowed: {token}')


def _is_valid_req_id(val) -> bool:
    return isinstance(val, (str, int)) and not isinstance(val, bool)


def _req_key(req_id) -> tuple[type, str | int]:
    return (type(req_id), req_id)


def _require_str(args: dict, key: str, *, allow_empty: bool = False) -> str:
    val = args.get(key)
    if not isinstance(val, str) or (not allow_empty and not val.strip()):
        raise _RPCError(-32602, f'Invalid params: "{key}" must be a non-empty string.')
    return val


def _optional_str(args: dict, key: str) -> str:
    val = args.get(key)
    if val is None:
        return ''
    if not isinstance(val, str):
        raise _RPCError(-32602, f'Invalid params: "{key}" must be a string.')
    return val


def _optional_bool(args: dict, key: str) -> bool | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, bool):
        raise _RPCError(-32602, f'Invalid params: "{key}" must be a boolean.')
    return val


def _optional_number(args: dict, key: str) -> float | None:
    val = args.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise _RPCError(-32602, f'Invalid params: "{key}" must be a number.')
    try:
        num = float(val)
    except OverflowError:
        raise _RPCError(-32602, f'Invalid params: "{key}" must be a finite number > 0.') from None
    if not math.isfinite(num) or num <= 0:
        raise _RPCError(-32602, f'Invalid params: "{key}" must be a finite number > 0.')
    return num


def _optional_int(args: dict, key: str, default: int) -> int:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise _RPCError(-32602, f'Invalid params: "{key}" must be an integer >= 1.')
    return val


def _enforce_private_runtime_dirs() -> tuple[bool, str]:
    ensure_acl = getattr(_config_mod, 'ensure_private_dir_acl', None)
    if not callable(ensure_acl):
        return True, ''
    for dir_path in (_config_mod.STATE_DIR, _config_mod.CENTRAL_BUS_DIR):
        try:
            _config_mod.ensure_real_dir(dir_path)
            acl_res = ensure_acl(dir_path)
        except (OSError, ValueError) as exc:
            return False, f'Cannot secure runtime directory ({os.fspath(dir_path)}): {exc}'
        if isinstance(acl_res, dict) and acl_res.get('ok') is False:
            warnings = '; '.join(str(w) for w in (acl_res.get('warnings') or ['unauthorized write permissions']))
            return False, f'Refusing to use runtime directory with unsafe ACL ({dir_path}): {warnings}'
    return True, ''


class MCPServer:
    """Standard non-blocking MCP stdio JSON-RPC 2.0 server (supports JSONL and Content-Length framing)."""

    MAX_MESSAGE_BYTES = MAX_MESSAGE_BYTES
    MAX_HEADER_LINE_BYTES = MAX_HEADER_LINE_BYTES
    MAX_HEADERS = MAX_HEADERS
    MAX_CONCURRENT_WORKERS = 32
    MAX_CANCEL_WORKERS = 16
    _EOF_DRAIN_TIMEOUT = 2.0
    _SHUTDOWN_CANCEL_TIMEOUT = 15.0
    _CLOAK_UNWIND_TIMEOUT = 5.0

    def __init__(
        self,
        service: GeminiDockService | None = None,
        *,
        stdin: BinaryIO | None = None,
        stdout: BinaryIO | None = None,
        stderr=None,
    ):
        self.service = service if service is not None else GeminiDockService()
        self.stdin: BinaryIO = stdin if stdin is not None else sys.stdin.buffer
        self.stdout: BinaryIO = stdout if stdout is not None else sys.stdout.buffer
        self.stderr = stderr if stderr is not None else sys.stderr
        self.protocol_version = DEFAULT_PROTOCOL_VERSION
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._inflight: dict = {}
        self._workers: dict[threading.Thread, str] = {}
        self._active_cancel_task_ids: set[str] = set()
        self._pipe_closed = False
        self._cleanup_started = False
        self._shutting_down = threading.Event()

    def _log(self, msg: str) -> None:
        try:
            self.stderr.write(f'[gemini-subagent] {msg}\n')
            self.stderr.flush()
        except Exception:
            pass

    def _read_line_chunk(self, limit: int) -> bytes:
        try:
            return self.stdin.readline(limit)
        except TypeError:
            return self.stdin.readline()

    def _drain_line(self) -> None:
        while True:
            part = self._read_line_chunk(65536)
            if not part or part.endswith(b'\n'):
                return

    def _readline_bounded(self, limit: int, *, drain: bool = True) -> tuple[bytes, bool]:
        """Read one line bounded by limit bytes (excluding trailing CRLF); optionally drain overflow."""
        line = self._read_line_chunk(limit + 2)
        if not line:
            return b'', False
        if line.endswith(b'\n'):
            raw_len = len(line) - (2 if line.endswith(b'\r\n') else 1)
            return line, raw_len > limit
        if len(line) < limit + 2:
            return line, len(line) > limit
        if drain:
            self._drain_line()
        return line, True

    def _read_exact(self, n: int) -> bytes | None:
        if n < 0 or n > self.MAX_MESSAGE_BYTES:
            raise ValueError(f'Message length out of bounds: {n}')
        chunks: list[bytes] = []
        remaining = n
        while remaining > 0:
            part = self.stdin.read(min(remaining, 1024 * 1024))
            if not part:
                return None
            chunks.append(part)
            remaining -= len(part)
        return b''.join(chunks)

    def _read_message(self) -> tuple[bytes | None, str]:
        """Read next JSON-RPC payload; returns (raw_bytes, framing) where framing is 'jsonl' or 'lsp'."""
        while True:
            line = self._read_line_chunk(self.MAX_HEADER_LINE_BYTES + 2)
            if not line:
                return None, 'jsonl'
            prefix = line.lower()
            if prefix.startswith(b'content-length:') or prefix.startswith(b'content-type:'):
                raw_line = line[:-2] if line.endswith(b'\r\n') else (line[:-1] if line.endswith(b'\n') else line)
                if len(raw_line) > self.MAX_HEADER_LINE_BYTES or (
                    not line.endswith(b'\n') and len(line) >= self.MAX_HEADER_LINE_BYTES + 2
                ):
                    raise _FramingError('LSP header line exceeds maximum length.')
                headers: dict[str, str] = {}
                header_count = 0
                cur_raw = raw_line
                while cur_raw:
                    header_count += 1
                    if header_count > self.MAX_HEADERS:
                        raise _FramingError('Too many LSP headers.')
                    if any((b < 0x20 and b != 0x09) or b >= 0x7F for b in cur_raw):
                        raise _FramingError('Invalid non-ASCII or control character in LSP header.')
                    if b':' not in cur_raw:
                        raise _FramingError('Malformed LSP header: missing ":".')
                    k_bytes, v_bytes = cur_raw.split(b':', 1)
                    if not k_bytes or any(b in (0x20, 0x09) for b in k_bytes):
                        raise _FramingError('Malformed LSP header name.')
                    k = k_bytes.decode('ascii').lower()
                    v = v_bytes.decode('ascii').strip()
                    if k == 'content-length' and k in headers:
                        raise _FramingError('Duplicate Content-Length header.')
                    headers[k] = v
                    nxt, nxt_too_long = self._readline_bounded(self.MAX_HEADER_LINE_BYTES, drain=False)
                    if not nxt:
                        return None, 'lsp'
                    if nxt_too_long:
                        raise _FramingError('LSP header line exceeds maximum length.')
                    cur_raw = nxt[:-2] if nxt.endswith(b'\r\n') else (nxt[:-1] if nxt.endswith(b'\n') else nxt)
                raw_len = headers.get('content-length', '')
                if not raw_len or not raw_len.isascii() or not raw_len.isdigit():
                    raise _FramingError('Invalid or missing Content-Length header.')
                if len(raw_len) > 16:
                    raise _FramingError('Content-Length exceeds maximum allowed size.')
                length = int(raw_len)
                if length <= 0 or length > self.MAX_MESSAGE_BYTES:
                    raise _FramingError('Content-Length out of bounds.')
                payload = self._read_exact(length)
                if payload is None:
                    return None, 'lsp'
                return payload, 'lsp'

            if not line.endswith(b'\n') and len(line) >= self.MAX_HEADER_LINE_BYTES + 2:
                extra_budget = self.MAX_MESSAGE_BYTES + 2 - len(line)
                if extra_budget > 0:
                    line += self._read_line_chunk(extra_budget)
            too_long = len(line.rstrip(b'\r\n')) > self.MAX_MESSAGE_BYTES or (
                not line.endswith(b'\n') and len(line) >= self.MAX_MESSAGE_BYTES + 2
            )
            if too_long:
                if not line.endswith(b'\n'):
                    self._drain_line()
                raise _FramingError('Message exceeds maximum length.', framing='jsonl', fatal=False)
            stripped = line.strip()
            if not stripped:
                continue
            return stripped, 'jsonl'

    def _write_message(self, payload: dict, framing: str) -> bool:
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
        frame = (
            f'Content-Length: {len(raw)}\r\n\r\n'.encode('ascii') + raw
            if framing == 'lsp'
            else raw + b'\n'
        )
        with self._write_lock:
            with self._state_lock:
                if self._pipe_closed:
                    return False
            try:
                view = memoryview(frame)
                written_total = 0
                while written_total < len(view):
                    written = self.stdout.write(view[written_total:])
                    if written is None or written <= 0:
                        raise OSError('Short or non-progressing write to MCP stdout.')
                    written_total += written
                self.stdout.flush()
                return True
            except (OSError, ValueError):
                with self._state_lock:
                    self._pipe_closed = True
        self._cancel_all_inflight()
        return False

    def _make_error(self, req_id, code: int, message: str, data=None) -> dict:
        err: dict = {'code': code, 'message': message}
        if data is not None:
            err['data'] = data
        return {'jsonrpc': '2.0', 'id': req_id, 'error': err}

    def _dispatch_tool(
        self,
        name: str,
        arguments: dict,
        *,
        cancel_event: threading.Event | None = None,
        on_task_created: Callable[[str], None] | None = None,
    ) -> dict:
        if name not in _TOOL_NAMES:
            raise _RPCError(-32602, f'Unknown tool: {name}')

        allowed_props = set(next(t['inputSchema']['properties'].keys() for t in TOOL_DEFINITIONS if t['name'] == name))
        unknown_keys = set(arguments.keys()) - allowed_props
        if unknown_keys:
            raise _RPCError(-32602, f'Invalid params for {name}: unexpected arguments {sorted(unknown_keys)}')

        if name in _LONG_RUNNING_TOOLS:
            host_commands = arguments.get('host_commands', True)
            if not isinstance(host_commands, bool):
                raise _RPCError(-32602, 'Invalid params: "host_commands" must be a boolean.')
            request_id = _optional_str(arguments, 'request_id')
            if 'request_id' in arguments and (arguments['request_id'] is None or not request_id.strip()):
                raise _RPCError(-32602, 'Invalid params: "request_id" must be a non-empty string.')
            prompt = _require_str(arguments, 'prompt')
            timeout = _optional_number(arguments, 'timeout')
            model = _optional_str(arguments, 'model')
            extra_kw: dict = {
                'host_commands': host_commands,
                'request_id': request_id.strip(),
            }
            if cancel_event is not None:
                extra_kw['cancel_event'] = cancel_event
            if on_task_created is not None:
                extra_kw['on_task_created'] = on_task_created
            if name == 'gemini_run_task':
                result = self.service.run_task(
                    prompt, cwd=_require_str(arguments, 'cwd'), session_id=_optional_str(arguments, 'session_id'),
                    new_chat=bool(_optional_bool(arguments, 'new_chat')),
                    timeout=timeout, model=model, wait=False, **extra_kw,
                )
            else:
                result = self.service.followup(
                    _require_str(arguments, 'session_id'), prompt,
                    timeout=timeout, model=model, wait=False, **extra_kw,
                )
            is_error = not bool(result.get('ok'))
        elif name == 'gemini_task_status':
            task_id = _require_str(arguments, 'task_id')
            include_reply = arguments.get('include_reply', False)
            if not isinstance(include_reply, bool):
                raise _RPCError(-32602, 'Invalid params: "include_reply" must be a boolean.')
            wait_seconds = 0.0
            if 'wait_seconds' in arguments:
                raw_wait = arguments['wait_seconds']
                if isinstance(raw_wait, bool) or not isinstance(raw_wait, (int, float)):
                    raise _RPCError(-32602, 'Invalid params: "wait_seconds" must be a non-negative number.')
                val = float(raw_wait)
                if not math.isfinite(val) or val < 0:
                    raise _RPCError(-32602, 'Invalid params: "wait_seconds" must be >= 0.')
                wait_seconds = min(val, MCP_MAX_WAIT_SECONDS)
            wait_fn = getattr(self.service, 'wait_task_status', None)
            if wait_seconds > 0 and callable(wait_fn):
                result = wait_fn(task_id, wait_seconds=wait_seconds, cancel_event=cancel_event)
            else:
                result = self.service.get_task_status(task_id)
            if not include_reply and isinstance(result, dict) and 'reply_text' in result:
                result = result.copy()
                reply_text = str(result.pop('reply_text') or '')
                result.update(reply_omitted=True, reply_chars=len(reply_text))
            is_error = not bool(result.get('found'))
        elif name == 'gemini_list_sessions':
            limit = _optional_int(arguments, 'limit', 20)
            cwd = _optional_str(arguments, 'cwd')
            result = self.service.list_sessions(limit=limit, cwd=cwd)
            is_error = not bool(result.get('ok'))
        elif name == 'gemini_dock_info':
            result = self.service.dock_info()
            is_error = not bool(result.get('ok'))
        elif name == 'gemini_cancel_task':
            raw_task_id = arguments.get('task_id')
            cancel_all = arguments.get('cancel_all', False)
            if not isinstance(cancel_all, bool):
                raise _RPCError(-32602, 'Invalid params: "cancel_all" must be a boolean.')
            if raw_task_id is not None:
                if cancel_all:
                    raise _RPCError(-32602, 'Invalid params: do not combine "task_id" with "cancel_all": true.')
                if not isinstance(raw_task_id, str) or not raw_task_id.strip():
                    raise _RPCError(-32602, 'Invalid params: "task_id" must be a non-empty string when provided.')
                result = self.service.cancel_task(raw_task_id.strip())
            elif cancel_all:
                result = self._cancel_server_tasks(cancel_event)
            else:
                raise _RPCError(
                    -32602,
                    'Invalid params: provide "task_id", or pass "cancel_all": true to cancel all active tasks.',
                )
            is_error = not bool(result.get('ok'))
        else:
            raise _RPCError(-32602, f'Unknown tool: {name}')

        return {
            'content': [
                {
                    'type': 'text',
                    'text': json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False),
                }
            ],
            'isError': is_error,
        }

    def _signal_server_tasks(self, cancel_event: threading.Event | None) -> tuple[int, list[tuple[str, dict]]]:
        pre_task_inflight = 0
        extra_entries: list[tuple[str, dict]] = []
        with self._state_lock:
            for entry in self._inflight.values():
                if entry['cancel_event'] is cancel_event or entry.get('tool_name') in _CONTROL_TOOLS:
                    continue
                entry['cancel_event'].set()
                if entry.get('task_id'):
                    if not entry.get('cancel_dispatched'):
                        entry['cancel_dispatched'] = True
                        extra_entries.append((entry['task_id'], entry))
                else:
                    pre_task_inflight += 1
        return pre_task_inflight, extra_entries

    @staticmethod
    def _already_finished(result: dict) -> bool:
        return result.get('cancelled') is False and result.get('ok') is True and result.get('stop_confirmed') is not False

    @staticmethod
    def _merge_cancel_result(result: dict, extra: dict) -> dict:
        if result.get('status') == 'cancel_unconfirmed':
            return result
        if extra.get('status') == 'cancel_unconfirmed' or (
            result.get('ok') and (not extra.get('ok') or (not result.get('cancelled') and extra.get('cancelled')))
        ):
            return dict(extra)
        return result

    def _cancel_server_tasks(self, cancel_event: threading.Event | None) -> dict:
        pre_task_inflight, extra_entries = self._signal_server_tasks(cancel_event)
        try:
            result = dict(self.service.cancel_task(''))
        except Exception:
            with self._state_lock:
                for _, entry in extra_entries:
                    entry['cancel_dispatched'] = False
            raise
        finalized = set(result.pop('finalized_task_ids', ()))
        if not pre_task_inflight and not extra_entries:
            return result
        # A queued request may already have an ID but not yet be active in the service.
        task_ids = list(result.get('task_ids') or [])
        if tid := result.get('task_id'):
            if self._already_finished(result):
                finalized.add(tid)
            elif tid not in task_ids:
                task_ids.append(tid)
        base_unconfirmed = not result.get('ok') or result.get('stop_confirmed') is False
        for idx, (tid, entry) in enumerate(extra_entries):
            if tid in finalized:
                continue
            if tid in task_ids:
                if base_unconfirmed:
                    with self._state_lock:
                        entry['cancel_dispatched'] = False
                continue
            try:
                extra = self.service.cancel_task(tid)
            except Exception:
                with self._state_lock:
                    for rem_tid, rem_entry in extra_entries[idx:]:
                        if rem_tid not in finalized and (base_unconfirmed or rem_tid not in task_ids):
                            rem_entry['cancel_dispatched'] = False
                raise
            if self._already_finished(extra):
                finalized.add(tid)
                continue
            if not extra.get('ok') or extra.get('stop_confirmed') is False:
                with self._state_lock:
                    entry['cancel_dispatched'] = False
            task_ids.append(tid)
            result = self._merge_cancel_result(result, extra)
        if len(task_ids) > 1:
            result['task_ids'] = task_ids
        if pre_task_inflight and not result.get('cancelled') and result.get('status') == 'idle':
            result.pop('message', None)
            result.update(ok=True, cancelled=True, stop_confirmed=True, status='cancelling',
                          cancelled_inflight_requests=pre_task_inflight)
        return result

    def _start_worker(self, t: threading.Thread, *, tool_name: str, cancel_task_id: str = '') -> None:
        with self._state_lock:
            self._workers = {worker: name for worker, name in self._workers.items() if worker.is_alive()}
            cancelling = sum(name == 'gemini_cancel_task' for name in self._workers.values())
            if tool_name == 'gemini_cancel_task':
                if cancel_task_id in self._active_cancel_task_ids:
                    raise RuntimeError('Cancellation already in progress for this task.')
                if cancelling >= self.MAX_CANCEL_WORKERS:
                    raise RuntimeError('Concurrent cancellation limit reached.')
            elif len(self._workers) - cancelling >= self.MAX_CONCURRENT_WORKERS:
                raise RuntimeError('Concurrent request limit reached.')
            t.start()
            self._workers[t] = tool_name
            # The worker releases its ID under the same lock, even if it finishes immediately.
            if cancel_task_id:
                self._active_cancel_task_ids.add(cancel_task_id)

    def _spawn_cancel_worker(self, task_id: str, *, req_id=None) -> None:
        task_id = task_id.strip()
        if not task_id:
            return

        def reset_dispatched() -> None:
            with self._state_lock:
                if _is_valid_req_id(req_id):
                    entry = self._inflight.get(_req_key(req_id))
                    if entry is not None and entry.get('task_id') == task_id:
                        entry['cancel_dispatched'] = False
                        return
                for entry in self._inflight.values():
                    if entry.get('task_id') == task_id:
                        entry['cancel_dispatched'] = False

        def try_cancel() -> None:
            try:
                res = self.service.cancel_task(task_id)
                for delay in (0.1, 0.2):
                    if not (isinstance(res, dict) and res.get('stop_confirmed') is False
                            and res.get('error_code') == 'stop_lock_timeout'):
                        break
                    if self._pipe_closed or self._shutting_down.wait(delay):
                        break
                    res = self.service.cancel_task(task_id)
            except Exception as exc:
                reset_dispatched()
                self._log(f'Error cancelling requestId={req_id!r} task_id={task_id}: {exc}')
                return
            if isinstance(res, dict) and (not res.get('ok') or res.get('stop_confirmed') is False):
                reset_dispatched()
                detail = f"error_code={res.get('error_code')!r}"
                if res.get('blocked_url'):
                    detail += f" blocked_url={_redact_dock_url(str(res['blocked_url']))!r}"
                self._log(
                    f'Unconfirmed cancel for requestId={req_id!r} task_id={task_id}: '
                    f'status={res.get("status")!r} {detail}'
                )

        def cancel() -> None:
            try:
                try_cancel()
            finally:
                with self._state_lock:
                    self._active_cancel_task_ids.discard(task_id)

        try:
            self._start_worker(
                threading.Thread(target=cancel, name='gemini-subagent-cancel', daemon=True),
                tool_name='gemini_cancel_task', cancel_task_id=task_id,
            )
        except RuntimeError as exc:
            reset_dispatched()
            self._log(f'Could not start cancellation for task_id={task_id}: {exc}')

    def _cancel_all_inflight(self, *, synchronous: bool = False) -> None:
        self._cancel_inflight(synchronous=synchronous)

    def _cancel_inflight(self, *, predicate=None, synchronous: bool = False) -> bool:
        signalled = False
        to_cancel: list[tuple[str, dict]] = []
        with self._state_lock:
            for entry in self._inflight.values():
                if predicate is not None and not predicate(entry):
                    continue
                signalled = True
                entry['cancel_event'].set()
                if entry.get('task_id') and not entry.get('cancel_dispatched'):
                    entry['cancel_dispatched'] = True
                    to_cancel.append((entry['task_id'], entry))
        for task_id, entry in to_cancel:
            if synchronous:
                try:
                    res = self.service.cancel_task(task_id)
                except Exception as exc:
                    with self._state_lock:
                        entry['cancel_dispatched'] = False
                    self._log(f'Error cancelling task_id={task_id}: {exc}')
                else:
                    if isinstance(res, dict) and (not res.get('ok') or res.get('stop_confirmed') is False):
                        with self._state_lock:
                            entry['cancel_dispatched'] = False
            else:
                self._spawn_cancel_worker(task_id)
        return signalled

    def _join_workers(self, deadline: float) -> list[threading.Thread]:
        # Request workers can register cancellation workers as they finish.
        while True:
            with self._state_lock:
                workers = [t for t in self._workers if t.is_alive()]
            if not workers or time.monotonic() >= deadline:
                return workers
            for t in workers:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                t.join(timeout=remaining)

    def shutdown_cleanup(self) -> None:
        with self._state_lock:
            if self._cleanup_started:
                return
            self._cleanup_started = True
            self._shutting_down.set()
        try:
            self._cancel_all_inflight(synchronous=True)
            has_active = getattr(self.service, 'has_active_tasks', None)
            active = has_active() if callable(has_active) else bool(getattr(self.service, '_active_tasks', None))
            if active:
                with suppress(Exception):
                    self.service.cancel_task('')
            join_watchers = getattr(self.service, 'join_watchers', None)
            if callable(join_watchers):
                join_watchers(timeout=self._SHUTDOWN_CANCEL_TIMEOUT)
            has_cloak = getattr(self.service, 'has_active_primary_cloak', None)
            deadline = time.monotonic() + self._CLOAK_UNWIND_TIMEOUT
            with suppress(Exception):
                while callable(has_cloak) and has_cloak():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.05, remaining))
        finally:
            fn = getattr(self.service, 'emergency_uncloak', None)
            if callable(fn):
                with suppress(Exception):
                    fn()

    def _handle_cancelled_notification(self, params: dict) -> None:
        req_id = params.get('requestId')
        if not _is_valid_req_id(req_id):
            return
        req_key = _req_key(req_id)
        task_id: str | None = None
        with self._state_lock:
            entry = self._inflight.get(req_key)
            if entry is None:
                return
            entry['cancelled_by_notification'] = True
            entry['cancel_event'].set()
            if entry.get('task_id') and not entry.get('cancel_dispatched'):
                task_id = entry['task_id']
                entry['cancel_dispatched'] = True
        if task_id:
            self._spawn_cancel_worker(task_id, req_id=req_id)

    def handle_request(
        self,
        msg: dict,
        *,
        cancel_event: threading.Event | None = None,
        on_task_created: Callable[[str], None] | None = None,
    ) -> dict | None:
        if not isinstance(msg, dict):
            return self._make_error(None, -32600, 'Invalid Request: expected JSON object.')

        has_id = 'id' in msg
        req_id = msg.get('id')
        if has_id and not _is_valid_req_id(req_id):
            return self._make_error(None, -32600, 'Invalid Request: "id" must be a string or integer.')

        if msg.get('jsonrpc') != '2.0':
            return self._make_error(req_id if has_id else None, -32600, 'Invalid Request: jsonrpc must be "2.0".')

        method = msg.get('method')
        if not isinstance(method, str) or not method:
            return self._make_error(req_id if has_id else None, -32600, 'Invalid Request: missing method.')

        is_notification = not has_id
        params = msg.get('params')
        if params is not None and not isinstance(params, dict):
            if is_notification:
                return None
            return self._make_error(req_id, -32602, 'Invalid params: expected JSON object.')
        params = params or {}

        if is_notification:
            if method == 'notifications/cancelled':
                self._handle_cancelled_notification(params)
            return None

        if method.startswith('notifications/'):
            return self._make_error(req_id, -32600, f'Invalid Request: notification "{method}" must not include "id".')

        try:
            if method == 'initialize':
                client_ver = params.get('protocolVersion')
                if isinstance(client_ver, str) and client_ver in SUPPORTED_PROTOCOL_VERSIONS:
                    self.protocol_version = client_ver
                else:
                    self.protocol_version = DEFAULT_PROTOCOL_VERSION
                result = {
                    'protocolVersion': self.protocol_version,
                    'capabilities': {
                        'tools': {'listChanged': False},
                    },
                    'serverInfo': {
                        'name': 'gemini-subagent',
                        'version': __version__,
                    },
                }
            elif method == 'ping':
                result = {}
            elif method == 'tools/list':
                result = {'tools': TOOL_DEFINITIONS}
            elif method == 'tools/call':
                tool_name = params.get('name')
                if not isinstance(tool_name, str) or not tool_name.strip():
                    raise _RPCError(-32602, 'Invalid params: tools/call requires non-empty "name".')
                raw_args = params.get('arguments')
                if raw_args is None:
                    tool_args: dict = {}
                elif isinstance(raw_args, dict):
                    tool_args = raw_args
                else:
                    raise _RPCError(-32602, 'Invalid params: "arguments" must be a JSON object.')
                result = self._dispatch_tool(
                    tool_name.strip(),
                    tool_args,
                    cancel_event=cancel_event,
                    on_task_created=on_task_created,
                )
            else:
                raise _RPCError(-32601, f'Method not found: {method}')
        except _RPCError as exc:
            return self._make_error(req_id, exc.code, exc.message, exc.data)
        except Exception as exc:
            self._log(f'Unhandled error in {method}: {exc}\n{traceback.format_exc()}')
            return self._make_error(req_id, -32603, f'Internal error: {type(exc).__name__}: {exc}')

        return {'jsonrpc': '2.0', 'id': req_id, 'result': result}

    def _register_request(self, req_id, tool_name: str, framing: str, *, threaded: bool) -> dict | None:
        req_key = _req_key(req_id)
        with self._state_lock:
            if self._pipe_closed:
                return None
            if req_key not in self._inflight:
                if not threaded:
                    return {}
                entry = {
                    'tool_name': tool_name, 'cancel_event': threading.Event(), 'task_id': None,
                    'cancel_dispatched': False, 'cancelled_by_notification': False,
                }
                self._inflight[req_key] = entry
                return entry
        error = self._make_error(req_id, -32600, f'Invalid Request: duplicate in-flight request id {req_id!r}.')
        self._write_message(error, framing)
        return None

    def _run_threaded_request(
        self,
        msg: dict,
        framing: str,
        req_key: tuple[type, str | int] | None = None,
        entry: dict | None = None,
    ) -> None:
        if req_key is None and isinstance(msg, dict) and 'id' in msg and _is_valid_req_id(msg.get('id')):
            req_key = _req_key(msg.get('id'))
            params = msg.get('params')
            name = params.get('name') if isinstance(params, dict) else None
            entry = self._register_request(msg['id'], name.strip() if isinstance(name, str) else '', framing, threaded=True)
            if entry is None:
                return
        cancel_event = entry['cancel_event'] if entry is not None else None
        on_task_created = None
        if entry is not None:
            def _on_task_created(task_id: str) -> None:
                with self._state_lock:
                    entry['task_id'] = task_id
                    dispatch = entry['cancel_event'].is_set() and not entry.get('cancel_dispatched')
                    if dispatch:
                        entry['cancel_dispatched'] = True
                if dispatch:
                    self._spawn_cancel_worker(task_id, req_id=msg.get('id'))

            on_task_created = _on_task_created
        try:
            resp = self.handle_request(
                msg,
                cancel_event=cancel_event,
                on_task_created=on_task_created,
            )
            if resp is not None:
                with self._state_lock:
                    if entry is not None and entry.get('cancelled_by_notification'):
                        return
                self._write_message(resp, framing)
        finally:
            if req_key is not None:
                with self._state_lock:
                    if self._inflight.get(req_key) is entry:
                        self._inflight.pop(req_key, None)
                    if entry and entry.get('cancel_task_id'):
                        self._active_cancel_task_ids.discard(entry['cancel_task_id'])

    def _dispatch_message(self, msg, framing: str) -> None:
        raw_tool_name = (
            msg['params'].get('name')
            if isinstance(msg, dict) and msg.get('method') == 'tools/call' and isinstance(msg.get('params'), dict)
            else None
        )
        tool_name = raw_tool_name.strip() if isinstance(raw_tool_name, str) else ''
        valid_id = isinstance(msg, dict) and 'id' in msg and _is_valid_req_id(msg.get('id'))
        is_blocking_tool = tool_name in _LONG_RUNNING_TOOLS or tool_name in _CONTROL_TOOLS
        should_thread = valid_id and is_blocking_tool and msg.get('jsonrpc') == '2.0'
        entry = None
        if valid_id:
            entry = self._register_request(msg['id'], tool_name, framing, threaded=should_thread)
            if entry is None:
                return
        if not should_thread:
            resp = self.handle_request(msg)
            if resp is not None:
                self._write_message(resp, framing)
            return

        req_key = _req_key(msg['id'])
        cancel_task_id = ''
        if tool_name == 'gemini_cancel_task':
            arguments = msg['params'].get('arguments')
            if isinstance(arguments, dict) and isinstance(arguments.get('task_id'), str):
                cancel_task_id = arguments['task_id'].strip()
                entry['cancel_task_id'] = cancel_task_id
        elif tool_name == 'gemini_task_status':
            arguments = msg['params'].get('arguments')
            if isinstance(arguments, dict):
                raw_w = arguments.get('wait_seconds')
                if not isinstance(raw_w, bool) and isinstance(raw_w, (int, float)) and math.isfinite(raw_w) and raw_w > 0:
                    entry['wait_polling'] = True
        t = threading.Thread(
            target=self._run_threaded_request,
            args=(msg, framing, req_key, entry),
            name='gemini-subagent-rpc',
            daemon=True,
        )
        try:
            self._start_worker(t, tool_name=tool_name, cancel_task_id=cancel_task_id)
        except Exception as exc:
            with self._state_lock:
                if self._inflight.get(req_key) is entry:
                    self._inflight.pop(req_key)
            if not isinstance(exc, RuntimeError):
                raise
            self._write_message(self._make_error(msg['id'], -32603, f'Could not start request: {exc}'), framing)

    def serve_forever(self) -> int:
        clean_eof = False
        try:
            while True:
                with self._state_lock:
                    if self._pipe_closed:
                        break
                try:
                    raw, framing = self._read_message()
                except _FramingError as exc:
                    self._write_message(
                        self._make_error(None, -32700, f'Parse error: {exc.message}'),
                        exc.framing,
                    )
                    if exc.fatal:
                        with self._state_lock:
                            self._pipe_closed = True
                        break
                    continue
                except (OSError, ValueError, OverflowError):
                    with self._state_lock:
                        self._pipe_closed = True
                    break
                if raw is None:
                    if framing == 'jsonl':
                        clean_eof = True
                    else:
                        with self._state_lock:
                            self._pipe_closed = True
                    break
                try:
                    msg = json.loads(raw.decode('utf-8-sig'), parse_constant=_reject_non_finite)
                except Exception as exc:
                    self._write_message(self._make_error(None, -32700, f'Parse error: {exc}'), framing)
                    continue

                self._dispatch_message(msg, framing)
        finally:
            self._shutting_down.set()
            try:
                with self._state_lock:
                    cancel = self._pipe_closed or not clean_eof
                if not cancel:
                    cancelled_long = self._cancel_inflight(
                        predicate=lambda entry: entry.get('tool_name') in _LONG_RUNNING_TOOLS or bool(entry.get('wait_polling')),
                    )
                    with self._state_lock:
                        drain = any(
                            e.get('tool_name') not in _LONG_RUNNING_TOOLS and not e.get('wait_polling')
                            for e in self._inflight.values()
                        )
                        if not cancelled_long:
                            drain = drain or any(t.is_alive() for t in self._workers)
                    if drain:
                        self._join_workers(time.monotonic() + self._EOF_DRAIN_TIMEOUT)
                    with self._state_lock:
                        cancel = cancelled_long or bool(self._inflight) or any(t.is_alive() for t in self._workers)
                if cancel:
                    self._cancel_all_inflight()
                    self._join_workers(time.monotonic() + self._SHUTDOWN_CANCEL_TIMEOUT)
            finally:
                self.shutdown_cleanup()
        return 0


@contextmanager
def _isolate_stdio():
    orig_stdout = sys.stdout
    for stream in (orig_stdout, sys.stderr):
        with suppress(Exception):
            stream.flush()

    def restore(saved: int, target: int) -> None:
        with suppress(OSError):
            os.dup2(saved, target)

    proto_in = proto_out = None
    with ExitStack() as stack:
        try:
            saved_stdin_fd = os.dup(0)
            stack.callback(os.close, saved_stdin_fd)
            saved_stdout_fd = os.dup(1)
            stack.callback(os.close, saved_stdout_fd)
            proto_in_fd = os.dup(saved_stdin_fd)
            stack.callback(os.close, proto_in_fd)
            proto_out_fd = os.dup(saved_stdout_fd)
            stack.callback(os.close, proto_out_fd)
        except OSError:
            stack.close()
            proto_in_fd = None
        else:
            null_fd = os.open(os.devnull, os.O_RDONLY)
            try:
                os.dup2(null_fd, 0)
                stack.callback(restore, saved_stdin_fd, 0)
            finally:
                os.close(null_fd)
            try:
                os.dup2(sys.stderr.fileno(), 1)
            except (AttributeError, OSError, ValueError):
                try:
                    os.dup2(2, 1)
                except OSError:
                    null_fd = os.open(os.devnull, os.O_WRONLY)
                    try:
                        os.dup2(null_fd, 1)
                    finally:
                        os.close(null_fd)
            stack.callback(restore, saved_stdout_fd, 1)
        try:
            if proto_in_fd is not None:
                proto_in = os.fdopen(proto_in_fd, 'rb', closefd=False)
                proto_out = os.fdopen(proto_out_fd, 'wb', buffering=0, closefd=False)
                sys.stdout = sys.stderr
            yield proto_in, proto_out
        finally:
            for stream in (proto_out, proto_in):
                if stream is not None:
                    with suppress(Exception):
                        stream.flush()
                    with suppress(Exception):
                        stream.close()
            sys.stdout = orig_stdout


class _ShutdownSignal(BaseException):
    pass


def run_mcp_stdio() -> int:
    with _isolate_stdio() as (proto_in, proto_out):
        ok, error = _enforce_private_runtime_dirs()
        if not ok:
            print(f'[gemini-subagent] {error}', file=sys.stderr, flush=True)
            return 1
        server = service = None
        triggered = False
        previous = {}

        def on_shutdown(signum, frame):
            nonlocal triggered
            if triggered or getattr(server, '_cleanup_started', False):
                return
            triggered = True
            raise _ShutdownSignal(signum)

        def cleanup() -> None:
            fn = getattr(server, 'shutdown_cleanup', None)
            if not callable(fn):
                fn = getattr(service, 'emergency_uncloak', None)
            if callable(fn):
                with suppress(Exception):
                    fn()

        try:
            if threading.current_thread() is threading.main_thread():
                for name in ('SIGTERM', 'SIGBREAK'):
                    sig = getattr(signal, name, None)
                    if sig is not None:
                        previous[sig] = signal.signal(sig, on_shutdown)
            service = GeminiDockService()
            streams = {}
            params = inspect.signature(MCPServer).parameters
            if proto_in is not None and ('stdin' in params or any(p.kind == p.VAR_KEYWORD for p in params.values())):
                streams = {'stdin': proto_in, 'stdout': proto_out}
            server = MCPServer(service=service, **streams)
            atexit.register(cleanup)
            return server.serve_forever()
        except _ShutdownSignal:
            return 0
        finally:
            try:
                cleanup()
                atexit.unregister(cleanup)
                if service is not None:
                    service.db.close()
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
