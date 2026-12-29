"""Exercise protocol lifetime and real Windows launcher behavior."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from unittest import mock

from gemini_bus import cli, config as cfg, db, dock, mcp_server as mcp
from tests._helpers import (
    CMD,
    REPO_ROOT,
    FakeFastSubmitDriver,
    IsolatedBusTestCase,
    MCPCase,
    PollClock,
    init_git_dir,
    launcher_python,
)


def call(number, tool, **arguments):
    return dict(jsonrpc='2.0', id=number, method='tools/call', params=dict(name=tool, arguments=arguments))


class TestMCP(MCPCase):
    def setUp(self):
        super().setUp()
        self.service = mock.Mock(spec=dock.GeminiDockService)
        self.service.has_active_primary_cloak.return_value = False
        self.service.has_active_tasks.return_value = False
        self.service.cancel_task.return_value = dict(ok=True, status='idle', cancelled=False)

    def test_cancel_without_id_signals_before_and_after_task_registration(self):
        ready = threading.Barrier(3)
        seen = []

        def run(prompt, *, cancel_event, on_task_created, **kwargs):
            if prompt == 'queued':
                on_task_created('queued-id')
            ready.wait(4)
            if cancel_event.wait(4):
                seen.append(prompt)
            return dict(ok=False, status='cancelled')

        self.service.run_task.side_effect = run
        with self._mcp_pipe(self.service) as (server, send, receive, _, _):
            for i, prompt in enumerate(('queued', 'pre-submit')):
                send(call(i, 'gemini_run_task', cwd=str(self.tmp), prompt=prompt))
            ready.wait(4)
            send(call(2, 'gemini_cancel_task', cancel_all=True))
            replies = {reply['id']: reply for reply in (receive(), receive(), receive())}
            self.assertFalse(replies[2]['result']['isError'])
            self.assertCountEqual(seen, ['queued', 'pre-submit'])
            self.service.cancel_task.assert_any_call('')
            self.service.cancel_task.assert_any_call('queued-id')
            self._wait_until(lambda: not server._inflight, 'undrained requests')

    def test_duplicate_id_cannot_displace_original(self):
        release = threading.Event()
        entered = threading.Event()

        def run(*args, **kwargs):
            entered.set()
            return dict(ok=release.wait(5), reply_text='original')

        self.service.run_task.side_effect = run
        with self._mcp_pipe(self.service, release) as (server, send, receive, _, _):
            request = call(9, 'gemini_run_task', cwd=str(self.tmp), prompt='hold')
            send(request)
            self.assertTrue(entered.wait(3))
            first = server._inflight[mcp._req_key(9)]
            send(request)
            self.assertEqual(receive()['error']['code'], -32600)
            self.assertIs(server._inflight[mcp._req_key(9)], first)
            release.set()
            self.assertEqual(json.loads(receive()['result']['content'][0]['text'])['reply_text'], 'original')
            self.service.run_task.assert_called_once()
            self._wait_until(lambda: not server._inflight, 'original request orphaned')

    def test_eof_cancels_running_tools_and_drains_control(self):
        for name, arguments in [('gemini_run_task', dict(cwd=str(self.tmp))), ('gemini_followup', dict(session_id='s'))]:
            long_entered = threading.Event()
            long_cancelled = threading.Event()
            ctrl_entered = threading.Event()
            ctrl_release = threading.Event()
            ctrl_finished = threading.Event()
            ctrl_cancelled_before_drain = []

            def run(*args, cancel_event, **kwargs):
                long_entered.set()
                if cancel_event.wait(4):
                    long_cancelled.set()
                    ctrl_release.set()
                return dict(ok=False, status='cancelled')

            self.service.run_task.side_effect = self.service.followup.side_effect = run
            with self.subTest(phase='drain', name=name), self._mcp_pipe(self.service) as (server, send, _, _, _):
                self.assertEqual(server._EOF_DRAIN_TIMEOUT, 2.0)

                def dock_info():
                    ctrl_entered.set()
                    ctrl_release.wait(4)
                    entry = server._inflight.get(mcp._req_key(2))
                    ctrl_cancelled_before_drain.append(bool(entry and entry['cancel_event'].is_set()))
                    ctrl_finished.set()
                    return dict(ok=True, alive=True)

                self.service.dock_info.side_effect = dock_info
                send(call(1, name, prompt='wait', **arguments))
                self.assertTrue(long_entered.wait(3))
                send(call(2, 'gemini_dock_info'))
                self.assertTrue(ctrl_entered.wait(3))
            self.assertTrue(long_cancelled.is_set())
            self.assertTrue(ctrl_finished.is_set())
            self.assertEqual(ctrl_cancelled_before_drain, [False])
            self.assertFalse(server._inflight)

        # Stuck control tool must be force-cancelled once _EOF_DRAIN_TIMEOUT expires.
        ctrl_entered = threading.Event()
        forced_cancelled = threading.Event()
        with self.subTest(phase='timeout_forced_cancel'), self._mcp_pipe(self.service) as (server, send, _, _, _):
            server._EOF_DRAIN_TIMEOUT = 0.05

            def stuck_dock_info():
                entry = server._inflight[mcp._req_key(2)]
                ctrl_entered.set()
                if entry['cancel_event'].wait(4):
                    forced_cancelled.set()
                return dict(ok=True, alive=True)

            self.service.dock_info.side_effect = stuck_dock_info
            send(call(2, 'gemini_dock_info'))
            self.assertTrue(ctrl_entered.wait(3))
        self.assertTrue(forced_cancelled.is_set())
        self.assertFalse(server._inflight)

    def test_status_reports_query_success_independently_of_task_outcome(self):
        server = mcp.MCPServer(service=self.service)
        for status in ('cancelled', 'timed_out', 'failed', 'interrupted', 'missing'):
            self.service.get_task_status.return_value = dict(found=status != 'missing', status=status, ok=False)
            response = server.handle_request(call(1, 'gemini_task_status', task_id='id'))
            self.assertIs(response['result']['isError'], status == 'missing')

    def test_status_include_reply_schema_validation_and_copy(self):
        server = mcp.MCPServer(service=self.service)
        name = 'gemini_task_status'
        schema = next(t['inputSchema'] for t in mcp.TOOL_DEFINITIONS if t['name'] == name)
        self.assertNotIn('include_reply', schema['required'])
        prop = schema['properties']['include_reply']
        self.assertEqual(prop['type'], 'boolean')
        self.assertIs(prop['default'], False)
        for invalid in (None, 0, 1, 'false', [], {}):
            response = server.handle_request(call(1, name, task_id='id', include_reply=invalid))
            self.assertEqual(response['error']['code'], -32602)
        self.service.get_task_status.assert_not_called()
        original = dict(found=True, status='running', query_error=True, reply_text='secret')
        self.service.get_task_status.return_value = original.copy()
        default_res = server.handle_request(call(1, name, task_id='id'))['result']
        self.assertFalse(default_res['isError'])
        self.assertEqual(json.loads(default_res['content'][0]['text']), dict(
            found=True, status='running', query_error=True, reply_omitted=True, reply_chars=6,
        ))
        self.assertEqual(self.service.get_task_status.return_value, original)
        explicit_full = server.handle_request(call(3, name, task_id='id', include_reply=True))['result']
        self.assertEqual(json.loads(explicit_full['content'][0]['text'])['reply_text'], 'secret')
        self.service.get_task_status.return_value = dict(found=False, error_code='task_not_found')
        missing = server.handle_request(call(2, name, task_id='absent', include_reply=False))['result']
        self.assertTrue(missing['isError'])
        self.assertEqual(json.loads(missing['content'][0]['text']), self.service.get_task_status.return_value)

    def test_lsp_missing_or_oversized_length_and_lf_separator(self):
        body = b'{"jsonrpc":"2.0","method":"ping","id":4}'
        # LF-only separator remains accepted on valid LSP frames.
        out_ok = io.BytesIO()
        srv_ok = mcp.MCPServer(
            service=self.service,
            stdin=io.BytesIO(b'Content-Length: %d\n\n' % len(body) + body),
            stdout=out_ok,
        )
        self.assertEqual(srv_ok.serve_forever(), 0)
        srv_ok.stdin = io.BytesIO(out_ok.getvalue())
        self.assertEqual(json.loads(srv_ok._read_message()[0]), {'jsonrpc': '2.0', 'id': 4, 'result': {}})

        # Bad LSP frames (with real body + smuggled JSONL + trailing valid LSP frame)
        # must emit one LSP -32700 error and disconnect without falling through to JSONL.
        smuggled_body = b'prefix\n{"jsonrpc":"2.0","id":999,"method":"ping"}\n'
        trailing_lsp = b'Content-Length: %d\n\n' % len(body) + body
        bad_headers = [
            ('missing_length', b'Content-Type: application/json'),
            ('max_plus_one', f'Content-Length: {mcp.MAX_MESSAGE_BYTES + 1}'.encode('ascii')),
            ('overflow_1e20', f'Content-Length: {10**20}'.encode('ascii')),
            ('oversized_first_header', b'Content-Length: ' + b'9' * (mcp.MAX_HEADER_LINE_BYTES + 64)),
            ('oversized_extra_header', b'Content-Length: 39\nX-Pad: ' + b'a' * (mcp.MAX_HEADER_LINE_BYTES + 64)),
            ('too_many_headers', b'Content-Length: 39\n' + b'X-H: 1\n' * (mcp.MAX_HEADERS + 2)),
            ('missing_colon', b'Content-Length: 39\nMalformedHeaderWithoutColon'),
            ('non_ascii_length', b'Content-Length: 4\xff0'),
            ('control_char_header', b'Content-Length: 39\nX-Ctrl: a\x00b'),
            ('duplicate_length', b'Content-Length: 39\nContent-Length: 39'),
            ('space_before_colon', b'Content-Type: application/json\nContent-Length : 39'),
            ('leading_space_header', b'Content-Type: application/json\n  Content-Length: 39'),
        ]
        for label, header in bad_headers:
            with self.subTest(case=label):
                data = header + b'\n\n' + smuggled_body + trailing_lsp
                out = io.BytesIO()
                server = mcp.MCPServer(service=self.service, stdin=io.BytesIO(data), stdout=out)
                self.assertEqual(server.serve_forever(), 0)
                self.assertTrue(server._pipe_closed)
                raw_out = out.getvalue()
                head, rest = raw_out.split(b'\r\n\r\n', 1)
                size = int(head.split(b':')[1])
                self.assertEqual(len(rest), size, f'Unexpected trailing output: {rest[size:]!r}')
                self.assertEqual(json.loads(rest)['error']['code'], -32700)

        # Leading whitespace on first line must NOT enter LSP framing.
        lead_in = b'  Content-Length: %d\r\n\r\n' % len(body) + body
        lead_out = io.BytesIO()
        lead_srv = mcp.MCPServer(service=self.service, stdin=io.BytesIO(lead_in), stdout=lead_out)
        self.assertEqual(lead_srv.serve_forever(), 0)
        self.assertNotIn(b'Content-Length:', lead_out.getvalue())
        lead_lines = [json.loads(ln) for ln in lead_out.getvalue().splitlines() if ln.strip()]
        self.assertEqual(lead_lines[0]['error']['code'], -32700)

        # Oversized JSONL line returns explicit max-length Parse error and drains cleanly.
        oversized_jsonl = b'{"jsonrpc":"2.0","id":1,"data":"' + b'x' * 2048 + b'"}\n'
        valid_jsonl = b'{"jsonrpc":"2.0","method":"ping","id":5}\n'
        out = io.BytesIO()
        server = mcp.MCPServer(service=self.service, stdin=io.BytesIO(oversized_jsonl + valid_jsonl), stdout=out)
        server.MAX_MESSAGE_BYTES = 1024
        self.assertEqual(server.serve_forever(), 0)
        lines = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]['error']['code'], -32700)
        self.assertIn('Message exceeds maximum length', lines[0]['error']['message'])
        self.assertEqual(lines[1], {'jsonrpc': '2.0', 'id': 5, 'result': {}})

        # Unexpected OverflowError from _read_message is caught cleanly by serve_forever.
        server = mcp.MCPServer(service=self.service, stdin=io.BytesIO(b''), stdout=io.BytesIO())
        with mock.patch.object(server, '_read_message', side_effect=OverflowError('too big')):
            self.assertEqual(server.serve_forever(), 0)
        self.assertTrue(server._pipe_closed)

    def test_a3_07_cancel_server_tasks_distinguishes_completed_and_pre_task_inflight(self):
        server = mcp.MCPServer(service=self.service)
        # 1. Completed task with task_id still in _inflight must NOT be misreported as cancelling.
        done_entry = {
            'tool_name': 'gemini_run_task', 'cancel_event': threading.Event(),
            'task_id': 't-done', 'cancel_dispatched': False, 'cancelled_by_notification': False,
        }
        server._inflight[mcp._req_key(1)] = done_entry
        self.service.cancel_task.side_effect = [
            {'ok': True, 'cancelled': False, 'status': 'idle'},
            {'ok': True, 'cancelled': False, 'status': 'completed', 'task_id': 't-done'},
        ]
        res_done = server._cancel_server_tasks(None)
        self.assertFalse(res_done['cancelled'])
        self.assertEqual(res_done['status'], 'idle')
        self.assertNotIn('cancelled_inflight_requests', res_done)

        # Even if cancel_dispatched was already True on the draining completed entry, stay idle.
        self.service.cancel_task.side_effect = None
        self.service.cancel_task.return_value = {'ok': True, 'cancelled': False, 'status': 'idle'}
        res_dispatched = server._cancel_server_tasks(None)
        self.assertFalse(res_dispatched['cancelled'])
        self.assertEqual(res_dispatched['status'], 'idle')

        # 2. Pre-task request (task_id is None) must rewrite idle -> cancelling with pre_task count only.
        pre_entry = {
            'tool_name': 'gemini_run_task', 'cancel_event': threading.Event(),
            'task_id': None, 'cancel_dispatched': False, 'cancelled_by_notification': False,
        }
        server._inflight[mcp._req_key(2)] = pre_entry
        status = server._register_request(3, 'gemini_task_status', 'jsonl', threaded=True)
        res_pre = server._cancel_server_tasks(None)
        self.assertTrue(res_pre['cancelled'])
        self.assertEqual(res_pre['status'], 'cancelling')
        self.assertEqual(res_pre['cancelled_inflight_requests'], 1)
        self.assertTrue(pre_entry['cancel_event'].is_set())
        self.assertFalse(status['cancel_event'].is_set())

    def test_shutdown_cleanup_uses_public_has_active_tasks(self):
        server = mcp.MCPServer(service=self.service)
        self.service.has_active_tasks.return_value = True
        server.shutdown_cleanup()
        self.service.has_active_tasks.assert_called_once_with()
        self.service.cancel_task.assert_called_once_with('')

    def test_write_message_handles_short_writes_and_non_progressing_raw_io(self):
        class _ChunkedRawIO(io.RawIOBase):
            def __init__(self, chunk_size: int):
                self.chunk_size = chunk_size
                self.buf = bytearray()
                self.calls = 0

            def writable(self) -> bool:
                return True

            def write(self, b) -> int:
                self.calls += 1
                data = bytes(b)[:self.chunk_size]
                self.buf.extend(data)
                return len(data)

        for framing in ('lsp', 'jsonl'):
            with self.subTest(framing=framing):
                raw_out = _ChunkedRawIO(7)
                server = mcp.MCPServer(service=self.service, stdin=io.BytesIO(b''), stdout=raw_out)
                payload = {'jsonrpc': '2.0', 'id': 1, 'result': {'data': 'x' * 64}}
                self.assertTrue(server._write_message(payload, framing))
                self.assertGreater(raw_out.calls, 5)
                if framing == 'lsp':
                    head, body = bytes(raw_out.buf).split(b'\r\n\r\n', 1)
                    self.assertEqual(len(body), int(head.split(b':')[1]))
                    self.assertEqual(json.loads(body), payload)
                else:
                    self.assertTrue(bytes(raw_out.buf).endswith(b'\n'))
                    self.assertEqual(json.loads(bytes(raw_out.buf)), payload)

        for bad_return in (0, None):
            with self.subTest(bad_return=bad_return):
                class _StalledRawIO(io.RawIOBase):
                    def writable(self) -> bool:
                        return True

                    def write(self, b):
                        return bad_return

                server = mcp.MCPServer(service=self.service, stdin=io.BytesIO(b''), stdout=_StalledRawIO())
                ev = threading.Event()
                server._inflight[mcp._req_key(1)] = {
                    'tool_name': 'gemini_run_task', 'cancel_event': ev,
                    'task_id': None, 'cancel_dispatched': False, 'cancelled_by_notification': False,
                }
                self.assertFalse(server._write_message({'jsonrpc': '2.0', 'id': 1, 'result': {}}, 'lsp'))
                self.assertTrue(server._pipe_closed)
                self.assertTrue(ev.is_set())

    def test_cancel_exception_rolls_back_cancel_dispatched_for_retry(self):
        stderr = io.StringIO()
        server = mcp.MCPServer(service=self.service, stdin=io.BytesIO(b''), stdout=io.BytesIO(), stderr=stderr)
        e1 = {
            'tool_name': 'gemini_run_task', 'cancel_event': threading.Event(),
            'task_id': 't-exc-1', 'cancel_dispatched': False, 'cancelled_by_notification': False,
        }
        e2 = {
            'tool_name': 'gemini_run_task', 'cancel_event': threading.Event(),
            'task_id': 't-exc-2', 'cancel_dispatched': False, 'cancelled_by_notification': False,
        }
        server._inflight[mcp._req_key(1)] = e1
        server._inflight[mcp._req_key(2)] = e2

        # 1. Exception in cancel_task('') rolls back cancel_dispatched on all entries.
        self.service.cancel_task.side_effect = RuntimeError('db busy')
        with self.assertRaises(RuntimeError):
            server._cancel_server_tasks(None)
        self.assertFalse(e1['cancel_dispatched'])
        self.assertFalse(e2['cancel_dispatched'])

        # 2. Exception on extra task_id keeps already-confirmed base task dispatched and rolls back remaining.
        self.service.cancel_task.side_effect = [
            {'ok': True, 'cancelled': True, 'stop_confirmed': True, 'task_id': 't-exc-1'},
            RuntimeError('driver error'),
        ]
        with self.assertRaises(RuntimeError):
            server._cancel_server_tasks(None)
        self.assertTrue(e1['cancel_dispatched'])
        self.assertFalse(e2['cancel_dispatched'])

        # 3. Synchronous _cancel_inflight rolls back failed entry and continues cancelling remaining entries.
        e1['cancel_dispatched'] = False
        e2['cancel_dispatched'] = False
        self.service.cancel_task.side_effect = [
            RuntimeError('boom'),
            {'ok': True, 'cancelled': True, 'stop_confirmed': True, 'task_id': 't-exc-2'},
        ]
        server._cancel_inflight(synchronous=True)
        self.assertFalse(e1['cancel_dispatched'])
        self.assertTrue(e2['cancel_dispatched'])
        self.assertIn('t-exc-1', stderr.getvalue())

    def test_cancel_task_distinguishes_omitted_none_from_empty_string(self):
        server = mcp.MCPServer(service=self.service)
        for bad_args in (
            {},
            {'task_id': None},
            {'cancel_all': False},
            {'cancel_all': 'yes'},
            {'task_id': ''},
            {'task_id': '   '},
            {'task_id': 123},
            {'task_id': False},
            {'task_id': 't1', 'cancel_all': True},
        ):
            with self.subTest(args=bad_args):
                req = dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(name='gemini_cancel_task', arguments=bad_args))
                resp = server.handle_request(req)
                self.assertEqual(resp['error']['code'], -32602)
        self.service.cancel_task.assert_not_called()

        for args in ({'cancel_all': True}, {'task_id': None, 'cancel_all': True}):
            with self.subTest(args=args):
                self.service.cancel_task.reset_mock()
                req = dict(jsonrpc='2.0', id=2, method='tools/call', params=dict(name='gemini_cancel_task', arguments=args))
                resp = server.handle_request(req)
                self.assertFalse(resp['result']['isError'])
                self.service.cancel_task.assert_called_once_with('')

    def test_isolate_stdio_dup_oserror_preserves_original_stdout(self):
        orig_stdout = sys.stdout
        with mock.patch.object(os, 'dup', side_effect=OSError('bad fd')):
            with mcp._isolate_stdio() as (proto_in, proto_out):
                self.assertIsNone(proto_in)
                self.assertIsNone(proto_out)
                self.assertIs(sys.stdout, orig_stdout)
        self.assertIs(sys.stdout, orig_stdout)

    def test_cancel_worker_retries_only_lock_timeouts_with_a_bound(self):
        timeout = dict(ok=False, stop_confirmed=False, error_code='stop_lock_timeout')
        confirmed = dict(ok=True, stop_confirmed=True)
        for replies, shutdown, attempts, warn in (
            ([timeout, timeout, confirmed], False, 3, False),
            ([timeout] * 3, False, 3, True),
            ([timeout], True, 1, True),
        ):
            with self.subTest(shutdown=shutdown, attempts=attempts, warn=warn):
                log = io.StringIO()
                server = mcp.MCPServer(service=self.service, stderr=log)
                entry = server._register_request(1, 'gemini_run_task', 'jsonl', threaded=True)
                entry.update(task_id='retry', cancel_dispatched=True)
                self.service.cancel_task.reset_mock()
                self.service.cancel_task.side_effect = replies
                if shutdown:
                    server.shutdown_cleanup()
                server._spawn_cancel_worker('retry', req_id=1)
                self.assertFalse(server._join_workers(time.monotonic() + 3))
                self.assertEqual(self.service.cancel_task.call_args_list, [mock.call('retry')] * attempts)
                self.assertIs(entry['cancel_dispatched'], not warn)
                self.assertEqual('stop_lock_timeout' in log.getvalue(), warn)

    def test_cancel_workers_share_id_dedup_and_have_a_separate_cap(self):
        release = threading.Event()
        entered = {tid: threading.Event() for tid in ('a', 'b')}

        def cancel(task_id):
            entered[task_id].set()
            release.wait(5)
            return dict(ok=True, cancelled=True, stop_confirmed=True, task_id=task_id)

        self.service.cancel_task.side_effect = cancel
        with self._mcp_pipe(self.service, release) as (server, send, receive, _, _):
            self.assertEqual(server.MAX_CANCEL_WORKERS, 16)
            server.MAX_CANCEL_WORKERS = 2
            server.MAX_CONCURRENT_WORKERS = 1
            send(call(1, 'gemini_cancel_task', task_id=' a '))
            self.assertTrue(entered['a'].wait(3))
            server._spawn_cancel_worker('a')
            send(call(2, 'gemini_cancel_task', task_id='a'))
            self.assertIn('already in progress', receive()['error']['message'])
            server._spawn_cancel_worker(' b ')
            self.assertTrue(entered['b'].wait(3))
            server._spawn_cancel_worker('b')
            send(call(3, 'gemini_cancel_task', task_id=' b'))
            self.assertIn('already in progress', receive()['error']['message'])
            send(call(4, 'gemini_cancel_task', task_id='c'))
            rejected = receive()
            self.assertEqual((rejected['id'], rejected['error']['code']), (4, -32603))
            self.assertIn('limit', rejected['error']['message'])
            server._spawn_cancel_worker('c')
            self.assertEqual(server._active_cancel_task_ids, {'a', 'b'})
            self.assertEqual(self.service.cancel_task.call_args_list, [mock.call('a'), mock.call('b')])
            release.set()
            self.assertEqual(receive()['id'], 1)
            self.assertFalse(server._join_workers(time.monotonic() + 3))
            self.assertFalse(server._active_cancel_task_ids)
            send(call(5, 'gemini_cancel_task', task_id='a'))
            self.assertFalse(receive()['result']['isError'])
        self.assertFalse(server._inflight)
        self.assertFalse(server._active_cancel_task_ids)

    def test_cancel_worker_start_failure_releases_id_for_retry(self):
        server = mcp.MCPServer(service=self.service, stdout=io.BytesIO(), stderr=io.StringIO())
        with mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError('no threads')):
            server._spawn_cancel_worker('a')
            server._dispatch_message(call(1, 'gemini_cancel_task', task_id='b'), 'jsonl')
        self.assertFalse(server._active_cancel_task_ids)
        self.assertFalse(server._inflight)
        self.service.cancel_task.assert_not_called()
        server._spawn_cancel_worker('a')
        server._dispatch_message(call(1, 'gemini_cancel_task', task_id='b'), 'jsonl')
        self.assertFalse(server._join_workers(time.monotonic() + 3))
        self.assertCountEqual(self.service.cancel_task.call_args_list, [mock.call('a'), mock.call('b')])

    def test_worker_limit_rejects_only_excess_requests_and_allows_cancellation(self):
        entered, release = threading.Event(), threading.Event()

        def run(prompt, *, on_task_created, cancel_event, **kwargs):
            on_task_created('active')
            entered.set()
            release.wait(5)
            return dict(ok=not cancel_event.is_set())

        self.service.run_task.side_effect = run
        self.service.dock_info.return_value = dict(ok=True)
        with self._mcp_pipe(self.service, release) as (server, send, receive, _, _):
            server.MAX_CONCURRENT_WORKERS = 1
            send(call(1, 'gemini_run_task', cwd=str(self.tmp), prompt='long'))
            self.assertTrue(entered.wait(3))
            send(call(2, 'gemini_dock_info'))
            rejected = receive()
            self.assertEqual((rejected['id'], rejected['error']['code']), (2, -32603))
            self.service.dock_info.assert_not_called()
            self.service.cancel_task.assert_not_called()
            send(call(2, 'gemini_cancel_task', task_id='other'))
            self.assertFalse(receive()['result']['isError'])
            self.service.cancel_task.assert_called_once_with('other')
            release.set()
            done = receive()
            self.assertEqual((done['id'], done['result']['isError']), (1, False))
            self.assertFalse(server._join_workers(time.monotonic() + 3))
            send(call(3, 'gemini_dock_info'))
            self.assertFalse(receive()['result']['isError'])
        self.assertFalse(server._inflight)

    def test_worker_start_failure_keeps_active_request_and_notification_cancel_available(self):
        entered, release = threading.Event(), threading.Event()

        def run(prompt, *, on_task_created, **kwargs):
            on_task_created('active')
            entered.set()
            release.wait(5)
            return dict(ok=False)

        self.service.run_task.side_effect = run
        with self._mcp_pipe(self.service, release, framing='lsp') as (server, send, receive, _, _):
            send(call(1, 'gemini_run_task', cwd=str(self.tmp), prompt='long'))
            self.assertTrue(entered.wait(3))
            with mock.patch.object(server, '_start_worker', side_effect=RuntimeError('no threads')):
                send(call(2, 'gemini_task_status', task_id='active'))
                failed = receive()
                self.assertEqual((failed['id'], failed['error']['code']), (2, -32603))
            send(dict(jsonrpc='2.0', id=2, method='ping'))
            self.assertEqual(receive()['result'], {})
            self.service.cancel_task.assert_not_called()
            self.assertFalse(server._inflight[mcp._req_key(1)]['cancel_event'].is_set())
            server.MAX_CONCURRENT_WORKERS = 1
            send(dict(jsonrpc='2.0', method='notifications/cancelled', params=dict(requestId=1)))
            self._wait_until(lambda: self.service.cancel_task.called, 'notification cancel was starved')
            self.service.cancel_task.assert_called_once_with('active')
        self.assertFalse(server._inflight)

    def test_invalid_blocking_requests_and_notifications_never_spawn_workers(self):
        invalid = []
        tools = ('gemini_run_task', 'gemini_followup', 'gemini_dock_info', 'gemini_cancel_task', 'gemini_task_status')
        for tool in tools:
            notification = call(1, tool)
            del notification['id']
            invalid.extend([notification, call(None, tool), call(True, tool), call([], tool),
                            dict(call(1, tool), jsonrpc='1.0')])
        messages = [*invalid, dict(jsonrpc='2.0', method='ping', id=1)]
        source = io.BytesIO(b''.join((json.dumps(msg) + '\n').encode() for msg in messages))
        output = io.BytesIO()
        server = mcp.MCPServer(service=self.service, stdin=source, stdout=output)
        with mock.patch.object(server, '_start_worker') as spawn:
            self.assertEqual(server.serve_forever(), 0)
        spawn.assert_not_called()
        self.assertFalse(server._inflight)
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([msg['error']['code'] for msg in replies[:-1]], [-32600] * (4 * len(tools)))
        self.assertEqual(replies[-1], dict(jsonrpc='2.0', id=1, result={}))

    def test_unconfirmed_cancel_logs_warning_and_resets_for_retry(self):
        stderr = io.StringIO()
        server = mcp.MCPServer(service=self.service, stdin=io.BytesIO(b''), stdout=io.BytesIO(), stderr=stderr)
        entry = {
            'tool_name': 'gemini_run_task', 'cancel_event': threading.Event(),
            'task_id': 't-unconf', 'cancel_dispatched': False, 'cancelled_by_notification': False,
        }
        server._inflight[mcp._req_key(7)] = entry

        unconfirmed = {
            'ok': False, 'cancelled': True, 'stop_confirmed': False,
            'status': 'cancel_unconfirmed', 'error_code': 'window_blocked_by_approval',
            'blocked_url': 'https://user:secret@gemini.google.com/app/other99?token=leak#frag',
        }
        confirmed = {'ok': True, 'cancelled': True, 'stop_confirmed': True, 'status': 'cancelling'}
        self.service.cancel_task.side_effect = [unconfirmed, confirmed]

        server._handle_cancelled_notification({'requestId': 7})
        self._wait_until(lambda: not entry['cancel_dispatched'] and self.service.cancel_task.call_count == 1,
                         'unconfirmed cancel did not reset cancel_dispatched')
        log = stderr.getvalue()
        self.assertIn('t-unconf', log)
        self.assertIn('window_blocked_by_approval', log)
        self.assertIn('https://gemini.google.com/app/other99', log)
        self.assertNotIn('secret', log)
        self.assertNotIn('token=leak', log)
        self.assertNotIn('#frag', log)

        # Retry via second cancellation notification must now dispatch again.
        server._handle_cancelled_notification({'requestId': 7})
        self._wait_until(lambda: self.service.cancel_task.call_count == 2, 'retry cancel did not run')
        self.assertTrue(entry['cancel_dispatched'])

        # Worker start RuntimeError must also reset cancel_dispatched.
        entry['cancel_dispatched'] = True
        with mock.patch.object(server, '_start_worker', side_effect=RuntimeError('no threads')):
            server._spawn_cancel_worker('t-unconf', req_id=7)
        self.assertFalse(entry['cancel_dispatched'])
        self.assertIn('Could not start cancellation', stderr.getvalue())

    def test_a3_06_truncated_lsp_eof_marks_unclean_and_skips_drain(self):
        req_body = json.dumps(call(1, 'gemini_dock_info')).encode('utf-8')
        req_frame = f'Content-Length: {len(req_body)}\r\n\r\n'.encode('ascii') + req_body
        cases = [
            ('mid_header', b'Content-Length: 40\r\n'),
            ('mid_body', b'Content-Length: 500\r\n\r\n{"jsonrpc"'),
        ]
        for label, trunc in cases:
            with self.subTest(case=label):
                ctrl_entered = threading.Event()
                cancelled_fast = threading.Event()
                out = io.BytesIO()
                r_fd, w_fd = os.pipe()
                stdin = os.fdopen(r_fd, 'rb')
                writer = os.fdopen(w_fd, 'wb')
                server = mcp.MCPServer(service=self.service, stdin=stdin, stdout=out, stderr=io.StringIO())
                server._EOF_DRAIN_TIMEOUT = 10.0

                def blocking_dock_info():
                    entry = server._inflight[mcp._req_key(1)]
                    ctrl_entered.set()
                    if entry['cancel_event'].wait(4):
                        cancelled_fast.set()
                    return dict(ok=True, alive=True)

                self.service.dock_info.side_effect = blocking_dock_info
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                try:
                    writer.write(req_frame)
                    writer.flush()
                    self.assertTrue(ctrl_entered.wait(3))
                    t0 = time.monotonic()
                    writer.write(trunc)
                    writer.flush()
                    writer.close()
                    t.join(timeout=4.0)
                    elapsed = time.monotonic() - t0
                finally:
                    with mock.patch('builtins.print'):
                        try:
                            writer.close()
                        except Exception:
                            pass
                        try:
                            stdin.close()
                        except Exception:
                            pass
                self.assertFalse(t.is_alive())
                self.assertTrue(server._pipe_closed)
                self.assertTrue(cancelled_fast.is_set(), 'Truncated LSP EOF must cancel control tool immediately')
                self.assertLess(elapsed, 2.5, 'Truncated LSP EOF must not wait _EOF_DRAIN_TIMEOUT')
                self.assertEqual(out.getvalue(), b'')

    def test_shutdown_waits_for_unwind_before_emergency_cleanup(self):
        server = mcp.MCPServer(service=self.service)
        self.service.has_active_primary_cloak.side_effect = [True, True, False]
        with mock.patch.object(mcp, 'time', wraps=time) as clock:
            clock.sleep.return_value = None
            server.shutdown_cleanup()
            server.shutdown_cleanup()
        self.assertEqual(clock.sleep.call_count, 2)
        self.assertEqual(self.service.method_calls[-1], mock.call.emergency_uncloak())
        self.service.emergency_uncloak.assert_called_once()

    def test_stdio_signal_handlers_restored(self):
        signals = [signal.SIGTERM]
        if hasattr(signal, 'SIGBREAK'):
            signals.append(signal.SIGBREAK)
        before = {sig: signal.getsignal(sig) for sig in signals}
        installed = {}

        def serve():
            installed.update({sig: signal.getsignal(sig) for sig in signals})
            return 0

        svc = mock.Mock(spec=dock.GeminiDockService)
        svc.db = mock.Mock()
        svc.has_active_primary_cloak.return_value = False
        svc.has_active_tasks.return_value = False
        svc.cancel_task.return_value = dict(ok=True, status='idle', cancelled=False)
        with (
            mock.patch.object(mcp, '_isolate_stdio', return_value=nullcontext((None, None))),
            mock.patch.object(mcp, '_enforce_private_runtime_dirs', return_value=(True, '')),
            mock.patch.object(mcp, 'GeminiDockService', return_value=svc),
            mock.patch.object(mcp.MCPServer, 'serve_forever', side_effect=serve),
        ):
            self.assertEqual(mcp.run_mcp_stdio(), 0)
        for sig in signals:
            self.assertTrue(callable(installed[sig]))
            self.assertIsNot(installed[sig], before[sig])
            self.assertEqual(signal.getsignal(sig), before[sig])

    def test_stdio_signal_handler_triggers_clean_shutdown_and_reentrancy_guard(self):
        before = signal.getsignal(signal.SIGTERM)
        created = []
        second_call_raised = []

        def serve(server_self):
            created.append(server_self)
            handler = signal.getsignal(signal.SIGTERM)
            try:
                handler(signal.SIGTERM, None)
            except mcp._ShutdownSignal:
                # Re-entrant signal while already shutting down must be a no-op.
                try:
                    handler(signal.SIGTERM, None)
                except BaseException as exc:
                    second_call_raised.append(exc)
                raise
            self.fail('on_shutdown did not raise _ShutdownSignal')

        svc = mock.Mock(spec=dock.GeminiDockService)
        svc.db = mock.Mock()
        svc.has_active_primary_cloak.return_value = False
        svc.has_active_tasks.return_value = False
        svc.cancel_task.return_value = dict(ok=True, status='idle', cancelled=False)
        with (
            mock.patch.object(mcp, '_isolate_stdio', return_value=nullcontext((None, None))),
            mock.patch.object(mcp, '_enforce_private_runtime_dirs', return_value=(True, '')),
            mock.patch.object(mcp, 'GeminiDockService', return_value=svc),
            mock.patch.object(mcp.MCPServer, 'serve_forever', autospec=True, side_effect=serve),
            mock.patch.object(mcp.MCPServer, 'shutdown_cleanup', autospec=True) as cleanup_mock,
        ):
            self.assertEqual(mcp.run_mcp_stdio(), 0)
        self.assertEqual(second_call_raised, [])
        self.assertEqual(len(created), 1)
        cleanup_mock.assert_called_once_with(created[0])
        svc.db.close.assert_called_once()
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

        # Signal arriving after cleanup already started must also be ignored.
        def serve_after_cleanup(server_self):
            server_self._cleanup_started = True
            handler = signal.getsignal(signal.SIGTERM)
            self.assertIsNone(handler(signal.SIGTERM, None))
            return 0

        svc2 = mock.Mock(spec=dock.GeminiDockService)
        svc2.db = mock.Mock()
        svc2.has_active_primary_cloak.return_value = False
        svc2.has_active_tasks.return_value = False
        with (
            mock.patch.object(mcp, '_isolate_stdio', return_value=nullcontext((None, None))),
            mock.patch.object(mcp, '_enforce_private_runtime_dirs', return_value=(True, '')),
            mock.patch.object(mcp, 'GeminiDockService', return_value=svc2),
            mock.patch.object(mcp.MCPServer, 'serve_forever', autospec=True, side_effect=serve_after_cleanup),
        ):
            self.assertEqual(mcp.run_mcp_stdio(), 0)
        svc2.db.close.assert_called_once()
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)

    def test_stdio_isolation_real_descriptors(self):
        code = """
import os, subprocess, sys
sys.path.insert(0, sys.argv[1])
from gemini_bus.mcp_server import _isolate_stdio
with _isolate_stdio() as (reader, writer):
    assert sys.stdout is sys.stderr and os.read(0, 1) == b''
    print('stray')
    os.write(1, b'raw')
    subprocess.run([sys.executable, '-I', '-B', '-c', "print('child')"], stdout=1, check=True)
    writer.write(reader.readline())
"""
        proc = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(REPO_ROOT)], cwd=self.tmp,
                              input=b'protocol\n', capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, b'protocol\n')
        for marker in (b'stray', b'raw', b'child'):
            self.assertIn(marker, proc.stderr)


class TestCLI(IsolatedBusTestCase):
    def invoke(self, *args):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_prompt_file_and_stdin_exact_text(self):
        text = '中文 & | > %TEMP% "quotes"\nnext'
        path = self.tmp / 'prompt & more.txt'
        path.write_bytes(text.encode('utf-8-sig'))
        run = ['dock', 'run', '--cwd', str(self.tmp)]
        with mock.patch.object(cli, '_build_dock_service') as build:
            service = build.return_value
            service.run_task.return_value = service.followup.return_value = {'ok': True}
            for source in (str(path), '-'):
                stdin_stream = io.TextIOWrapper(io.BytesIO(text.encode('utf-8-sig')), encoding='utf-8')
                with mock.patch('sys.stdin', stdin_stream):
                    self.assertEqual(self.invoke(*run, '--prompt-file', source)[0], 0)
                self.assertEqual(service.run_task.call_args.args, (text,))
            self.assertEqual(self.invoke('dock', 'followup', 'sid', '--prompt-file', str(path))[0], 0)
            self.assertEqual(service.followup.call_args.args, ('sid', text))
            build.reset_mock()
            # Invalid UTF-8 bytes on real sys.stdin.buffer and in a file must both be rejected.
            bad_stdin = io.TextIOWrapper(io.BytesIO(b'\xff\xfeinvalid'), encoding='utf-8')
            with mock.patch('sys.stdin', bad_stdin):
                rc, out, err = self.invoke(*run, '--prompt-file', '-', '--json')
            self.assertEqual(rc, 1, err)
            self.assertEqual(json.loads(out)['error_code'], 'invalid_dock_options')
            bad_file = self.tmp / 'bad_utf8.txt'
            bad_file.write_bytes(b'\xff\xfeinvalid')
            rc, out, err = self.invoke(*run, '--prompt-file', str(bad_file), '--json')
            self.assertEqual(rc, 1, err)
            self.assertEqual(json.loads(out)['error_code'], 'invalid_dock_options')
            path.write_bytes(b' \n')
            for extra in ([], [''], ['--prompt-file', str(path)], ['both', '--prompt-file', str(path)]):
                rc, out, err = self.invoke(*run, *extra, '--json')
                self.assertEqual(rc, 1, err)
                self.assertEqual(json.loads(out)['error_code'], 'invalid_dock_options')
            build.assert_not_called()

    def test_read_only_doctor_warns_about_missing_attached_project_without_detaching(self):
        present = self.tmp / 'present'
        present.mkdir()
        missing = self.tmp / 'gone project'
        cfg.save_config({'attached_projects': [str(present), str(missing)]})
        before = cfg.CONFIG_FILE.read_bytes()
        with mock.patch.object(cli, 'save_config') as save:
            rc, out, err = self.invoke('doctor', '--read-only', '--json')
            self.assertEqual(rc, 0, err)
            warnings = [w for w in json.loads(out)['warnings'] if 'attached_projects' in w]
            self.assertEqual(len(warnings), 1)
            self.assertIn(f'gemini-bus.cmd detach "{missing}"', warnings[0])
            self.assertNotIn(str(present), warnings[0])
            rc, out, err = self.invoke('doctor', '--read-only')
            self.assertEqual(rc, 0, err)
            self.assertIn(warnings[0], out)
            save.assert_not_called()
        self.assertEqual(cfg.CONFIG_FILE.read_bytes(), before)
        self.assertFalse(missing.exists())

    def test_help_and_read_only_doctor_do_not_initialize_state(self):
        self.state.rmdir()
        with self.assertRaises(SystemExit) as err:
            self.invoke('--help')
        self.assertEqual(err.exception.code, 0)
        self.assertFalse(self.state.exists())
        report = dict(ok=False, remediation='fix installation', warnings=['unsafe'])
        with mock.patch.object(cfg, 'check_app_root_acl', return_value=report):
            rc, out, err = self.invoke('doctor', '--read-only', '--json')
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertFalse(data['app_root_acl_ok'])
        self.assertEqual(data['app_root_acl_remediation'], report['remediation'])
        self.assertFalse(self.state.exists())

    def test_start_waits_for_positive_pid_and_reports_sync_error(self):
        with (
            mock.patch.object(cli, 'worker_is_alive', return_value=(False, {})) as alive,
            mock.patch.object(cli, 'sync_channel', side_effect=OSError('sync failed')) as sync,
            mock.patch.object(subprocess, 'Popen') as spawn,
            mock.patch.object(cli, 'time', wraps=time) as clock,
        ):
            rc, _, err = self.invoke('start')
            self.assertEqual(rc, 1)
            self.assertIn('sync failed', err)
            spawn.assert_not_called()
            sync.side_effect = None
            alive.side_effect = [(False, {}), (True, {}), (True, {'pid': -1}), (True, {'pid': '5'}), (True, {'pid': 123})]
            spawn.return_value.poll.return_value = None
            clock.sleep.side_effect = lambda _: None
            rc, out, err = self.invoke('start')
            self.assertEqual(rc, 0, err)
            self.assertIn('123', out)
            self.assertEqual(spawn.return_value.poll.call_count, 3)

    def test_invalid_bounds_and_unlock_conflict(self):
        for args in (('status', '--limit', '0'), ('dock', 'sessions', '--limit', '-1'), ('logs', '--start', '-1')):
            with self.subTest(args=args), self.assertRaises(SystemExit) as exc:
                self.invoke(*args)
            self.assertEqual(exc.exception.code, 2)
        for args in (('logs', '--start', '10', '--end', '5'), ('unlock', str(self.tmp), '--all')):
            rc, _, err = self.invoke(*args)
            self.assertEqual(rc, 1)
            self.assertTrue(err)

    def test_db_errors_are_json(self):
        for args, fn, key in [(('logs', 'x'), '_open_db', 'error'), (('dock', 'status'), '_build_dock_service', 'error_code')]:
            with mock.patch.object(cli, fn, side_effect=sqlite3.Error('broken')):
                rc, out, err = self.invoke(*args, '--json')
            self.assertEqual(rc, 1, err)
            self.assertEqual(json.loads(out)[key], 'db_error')

    def test_readiness_resolves_path_command_and_detach_protects_unattached_project(self):
        cfg.atomic_write(Path.home() / '.gemini/config/mcp_config.json',
                         {'mcpServers': {'gemini-subagent': {'command': 'my-command'}}})
        with mock.patch.object(cli, '_primary_gemini_running', return_value=False), mock.patch.object(
            shutil, 'which', return_value='resolved'
        ) as which:
            self.assertTrue(self.real_dock_readiness()['mcp_command_exists'])
            which.assert_any_call('my-command')
        project = self.tmp / 'unattached'
        sentinel = project / '.gemini-bus/keep'
        cfg.atomic_write(sentinel, 'keep')
        self.assertEqual(self.invoke('detach', str(project), '--remove-files')[0], 1)
        self.assertEqual(sentinel.read_bytes(), b'keep')

    def test_clean_zero_and_utf8_suffix(self):
        for limit, expected in [(0, ''), (5, '文')]:
            cfg.WORKER_LOG.write_bytes('保留中文'.encode())
            rc, _, err = self.invoke('clean', '--service-logs', '--service-log-max-bytes', str(limit))
            self.assertEqual(rc, 0, err)
            self.assertEqual(cfg.WORKER_LOG.read_bytes().decode(), expected)

    def test_dock_diagnose_uia_cli_json_text_and_errors(self):
        payload = {
            'ok': True, 'alive': True, 'pid': 777, 'has_doc': True,
            'url': 'https://gemini.google.com/app/diag1', 'window_visible': True, 'iconic': False,
            'logged_in': True, 'needs_login': False, 'needs_approval': False,
            'ui_mode': 'task', 'model_label': 'Neon',
            'doc_candidates': [{'score': 110, 'offscreen': False, 'has_valid_bounds': True, 'url_kind': 'app'}],
            'landmarks': {
                'input_edit': {'found': True, 'count': 1, 'top_candidates': []},
                'send_button': {'found': False, 'count': 0, 'top_candidates': []},
            },
        }
        with mock.patch.object(cli, '_build_dock_service') as build:
            svc = build.return_value
            svc.diagnose_uia.return_value = payload
            rc, out, err = self.invoke('dock', 'diagnose-uia', '--json')
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out), payload)

            rc, out, err = self.invoke('dock', 'diagnose-uia')
            self.assertEqual(rc, 0, err)
            self.assertIn('alive=True', out)
            self.assertIn('input_edit', out)
            self.assertIn('doc_candidates  : 1', out)

            # Borrow in progress succeeds cleanly without colliding with active task.
            svc.diagnose_uia.return_value = {
                **payload, 'has_doc': False, 'borrow_in_progress': True,
                'doc_candidates': [], 'landmarks': {}, 'message': '窗口借用中',
            }
            rc, out, err = self.invoke('dock', 'diagnose-uia', '--json')
            self.assertEqual(rc, 0, err)
            self.assertTrue(json.loads(out)['borrow_in_progress'])
            rc, out, err = self.invoke('dock', 'diagnose-uia')
            self.assertEqual(rc, 0, err)
            self.assertIn('borrow_in_progress: True', out)

            # Driver error returns exit code 1 with structured JSON or stderr message.
            svc.diagnose_uia.return_value = {
                'ok': False, 'alive': False, 'has_doc': False, 'iconic': False,
                'doc_candidates': [], 'landmarks': {},
                'error_code': 'dock_not_running', 'error_message': 'Gemini 未运行',
            }
            rc, out, err = self.invoke('dock', 'diagnose-uia', '--json')
            self.assertEqual(rc, 1, err)
            self.assertEqual(json.loads(out)['error_code'], 'dock_not_running')
            rc, out, err = self.invoke('dock', 'diagnose-uia')
            self.assertEqual(rc, 1)
            self.assertIn('Gemini 未运行', err)

        # Structured JSON error contract on DB/IO exceptions.
        for exc, code in [(sqlite3.Error('broken'), 'db_error'), (OSError('denied'), 'io_error')]:
            with mock.patch.object(cli, '_build_dock_service', side_effect=exc):
                rc, out, err = self.invoke('dock', 'diagnose-uia', '--json')
            self.assertEqual(rc, 1, err)
            self.assertEqual(json.loads(out)['error_code'], code)

    def test_dock_smoke_cli_json_text_and_errors(self):
        ok_payload = {
            'ok': True, 'alive': True, 'pid': 900, 'bus_worker_alive': True,
            'logged_in': True, 'needs_login': False, 'needs_approval': False,
            'has_doc': True, 'iconic': False, 'ui_mode': 'task', 'current_model': 'neon',
            'borrow_in_progress': False, 'test_cloak': False,
            'checks': {
                'dock_info': {'ok': True},
                'diagnose_uia': {'ok': True},
                'cloak_roundtrip': {'ok': True, 'skipped': True, 'reason': 'not_requested'},
            },
            'warnings': ['landmark_missing: send_button'],
            'elapsed_ms': 12.5,
        }
        with mock.patch.object(cli, '_build_dock_service') as build:
            svc = build.return_value
            svc.smoke_check.return_value = ok_payload
            rc, out, err = self.invoke('dock', 'smoke', '--json')
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out), ok_payload)
            svc.smoke_check.assert_called_with(test_cloak=False)

            cloak_payload = {
                **ok_payload, 'test_cloak': True,
                'checks': {
                    **ok_payload['checks'],
                    'cloak_roundtrip': {'ok': True, 'cloaked': True, 'already_foreground': False,
                                        'is_primary_cloaked_after': False},
                },
            }
            svc.smoke_check.return_value = cloak_payload
            rc, out, err = self.invoke('dock', 'smoke', '--test-cloak', '--json')
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out), cloak_payload)
            svc.smoke_check.assert_called_with(test_cloak=True)

            svc.smoke_check.return_value = ok_payload
            rc, out, err = self.invoke('dock', 'smoke')
            self.assertEqual(rc, 0, err)
            self.assertIn('ok=True', out)
            self.assertIn('SKIP (not_requested)', out)
            self.assertIn('landmark_missing: send_button', out)

            fail_payload = {
                **ok_payload, 'ok': False, 'test_cloak': True,
                'checks': {
                    **ok_payload['checks'],
                    'cloak_roundtrip': {'ok': False, 'error_code': 'cloak_not_released'},
                },
                'error_code': 'cloak_not_released', 'error_message': '退出隐身借用后仍处于隐身状态。',
            }
            svc.smoke_check.return_value = fail_payload
            rc, out, err = self.invoke('dock', 'smoke', '--test-cloak', '--json')
            self.assertEqual(rc, 1, err)
            self.assertEqual(json.loads(out)['error_code'], 'cloak_not_released')
            rc, out, err = self.invoke('dock', 'smoke', '--test-cloak')
            self.assertEqual(rc, 1)
            self.assertIn('FAIL (cloak_not_released)', out)
            self.assertIn('退出隐身借用后仍处于隐身状态', err)

        for exc, code in [
            (sqlite3.Error('broken'), 'db_error'),
            (OSError('denied'), 'io_error'),
            (RuntimeError('unexpected'), 'dock_error'),
        ]:
            with mock.patch.object(cli, '_build_dock_service', side_effect=exc):
                rc, out, err = self.invoke('dock', 'smoke', '--json')
            self.assertEqual(rc, 1, err)
            self.assertEqual(json.loads(out)['error_code'], code)


class TestLaunchers(IsolatedBusTestCase):
    def test_caret_in_install_and_path_and_filtered_local_python(self):
        install = self.tmp / 'dir^caret'
        install.mkdir()
        wrappers = ('gemini-bus.cmd', 'gemini-subagent-mcp.cmd')
        for name in wrappers:
            shutil.copyfile(REPO_ROOT / name, install / name)
        shutil.copytree(REPO_ROOT / 'gemini_bus', install / 'gemini_bus', ignore=shutil.ignore_patterns('__pycache__'))
        env = os.environ.copy()
        env['PATH'] = launcher_python(self.tmp / 'py^thon')
        request = b'{"jsonrpc":"2.0","method":"ping","id":1}\n'
        env_venv = {**env, 'PATH': launcher_python(self.tmp / '.venv/Scripts')}
        env_node = {**env, 'PATH': launcher_python(self.tmp / 'node_modules/.bin')}

        def run_wrapper(name):
            cmd = f'"{install / name}"' + (' mcp' if name == wrappers[0] else '')
            return subprocess.run(
                f'{CMD} /d /s /c "{cmd}"', input=request, env=env, capture_output=True, cwd=self.tmp,
                creationflags=subprocess.CREATE_NO_WINDOW, timeout=15,
            )

        def run_filtered(filtered_env):
            return subprocess.run(
                [CMD, '/d', '/c', str(REPO_ROOT / wrappers[0]), 'status'], env=filtered_env,
                capture_output=True, cwd=self.tmp, creationflags=subprocess.CREATE_NO_WINDOW, timeout=10,
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            wrapper_procs = [pool.submit(run_wrapper, name) for name in wrappers]
            filtered_procs = [pool.submit(run_filtered, e) for e in (env_venv, env_node)]
            for fut in wrapper_procs:
                proc = fut.result()
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), dict(jsonrpc='2.0', id=1, result={}))
            for fut in filtered_procs:
                proc = fut.result()
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(b'Python 3.11+', proc.stderr)
                self.assertEqual(proc.stdout, b'')

    def test_negative_ntstatus_propagation(self):
        (self.app / 'gemini-bus.cmd').write_bytes(b'@echo off\r\nexit /b -1073741515\r\n')
        for name in ('一键启用.cmd', '一键停用.cmd'):
            shutil.copyfile(REPO_ROOT / name, self.app / name)
            proc = subprocess.run([CMD, '/d', '/c', name], cwd=self.app, input=b'\n', capture_output=True,
                                  timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(proc.returncode & 0xffffffff, -1073741515 & 0xffffffff, proc.stdout)


class TestDockOrchestrationRegressions(IsolatedBusTestCase):
    def setUp(self):
        super().setUp()
        self.project = self.tmp / 'project'
        init_git_dir(self.project)
        self.db = self.enterContext(db.BusDB(cfg.DB_FILE))
        self.driver = FakeFastSubmitDriver()
        self.service = dock.GeminiDockService(db=self.db, driver=self.driver, cfg={'max_timeout': 120})
        self.service._DISK_POLL_INTERVAL = 0.02
        self.service._BORROW_PROBE_TIMEOUT = 0.02

    def test_f04_followup_empty_baseline_rejects_old_bubble_and_expired_enforces_action_growth(self):
        PollClock(self)
        self.service._DISK_POLL_INTERVAL = 0.5
        self.driver.on_fast_submit = lambda rec: rec['result_path'].write_text('FULL_REPORT_IN_FILE\nDONE\n', encoding='utf-8')
        first = self.service.run_task('turn 1', cwd=str(self.project), cancel_event=threading.Event())
        self.assertTrue(first['ok'], first)
        conv = first['conversation_id']
        self.driver.on_fast_submit = None
        # Simulate UIA missing baseline_reply before send while chat bubble is a short summary != result.md.
        self.driver.last_replies[conv] = ''
        self.driver.next_inspect_conv[conv] = {
            'ok': True, 'busy': False, 'has_response_actions': True,
            'resp_count': 1, 'response_action_count': 1, 'last_reply': 'Short old bubble',
        }
        stale = self.service.followup(first['session_id'], 'turn 2', timeout=2, cancel_event=threading.Event())
        self.assertEqual(stale['status'], 'timed_out')
        self.assertEqual(self.driver.stop_conv_calls, [conv])

        # With UIA baseline present, expired follow-up with unchanged action_count and < 3 stable hits must time out.
        self.driver.stop_conv_calls.clear()
        self.driver.last_replies[conv] = 'Short old bubble'
        count = len(self.driver.conversations[conv])
        self.driver.next_inspect_conv[conv] = {
            'ok': True, 'busy': False, 'has_response_actions': True,
            'resp_count': count, 'response_action_count': count, 'last_reply': 'Half written text',
        }
        truncated = self.service.followup(first['session_id'], 'turn 2b', timeout=2, cancel_event=threading.Event())
        self.assertEqual(truncated['status'], 'timed_out')
        self.assertEqual(self.driver.stop_conv_calls, [conv])

        # Even when response_action_count grows in chat, without Turn 2 result.md + DONE it MUST time out.
        self.driver.stop_conv_calls.clear()
        self.driver.last_replies[conv] = ''
        count = len(self.driver.conversations[conv])
        self.driver.next_inspect_conv[conv] = {
            'ok': True, 'busy': False, 'has_response_actions': True,
            'resp_count': count + 1, 'response_action_count': count + 1, 'last_reply': 'Genuine turn 2 reply',
        }
        res = self.service.followup(first['session_id'], 'turn 2c', timeout=2, cancel_event=threading.Event())
        self.assertEqual((res['status'], res['error_code']), ('timed_out', 'timed_out'))
        self.assertEqual(self.driver.stop_conv_calls, [conv])

    def test_f05_post_submit_failure_stops_generation_and_handles_concurrent_cancel(self):
        # Case 1: ok=False with submitted=True & valid conv_id stops background generation after releasing locks.
        self.driver.next_fast_submit_result = {
            'ok': False, 'submitted': True, 'error': 'response_start_timeout',
            'conversation_id': 'convfail01', 'url': 'https://gemini.google.com/app/convfail01',
            'message': 'Response did not start in time.',
        }
        res = self.service.run_task('run', cwd=str(self.project), new_chat=True)
        self.assertEqual((res['status'], res['error_code']), ('failed', 'response_start_timeout'))
        self.assertEqual(self.driver.stop_conv_calls, ['convfail01'])
        self.assertEqual(self.db.get_dock_session(res['session_id'])['conversation_id'], 'convfail01')

        # Case 2: concurrent cancel during ok=False, submitted=True stops & finalizes finished_at (no 900s lockup).
        self.driver.stop_conv_calls.clear()
        cancel_ev = threading.Event()

        def submit_with_cancel(*args, **kwargs):
            cancel_ev.set()
            return {
                'ok': False, 'submitted': True, 'error': 'uia_inspect_failed',
                'conversation_id': 'convfail02', 'url': 'https://gemini.google.com/app/convfail02',
            }

        with mock.patch.object(self.driver, 'fast_submit_task', side_effect=submit_with_cancel):
            res2 = self.service.run_task('run2', cwd=str(self.project), new_chat=True, cancel_event=cancel_ev)
        self.assertEqual(res2['status'], 'cancelled')
        self.assertEqual(self.driver.stop_conv_calls, ['convfail02'])
        self.assertTrue(self.db.get_dock_task(res2['task_id'])['finished_at'])
        self.assertFalse(self.service._find_busy_session_task(res2['session_id']))

    def test_f16_unconfirmed_cancelled_visible_in_dock_info_and_reaped_on_status(self):
        self.db.create_dock_session(dict(session_id='s16', cwd=str(self.project), conversation_id='c16'))
        self.db.create_dock_task(dict(
            task_id='t16_live', session_id='s16', status='cancelled', finished_at='',
            owner_pid=os.getpid(), owner_token=self.service._owner_token,
        ))
        info = self.service.dock_info()
        self.assertIn('t16_live', info['active_task_ids'])
        self.assertIn('t16_live', info['db_active_task_ids'])
        old = '2000-01-01T00:00:00+00:00'
        self.assertTrue(self.db.touch_dock_task_heartbeat('t16_live', timestamp=old))
        live = self.service.get_task_status('t16_live')
        self.assertEqual((live['status'], live['heartbeat_at'], live['finished_at']), ('cancelled', old, ''))
        self.assertIs(live['stop_confirmed'], False)
        self.assertEqual(self.service.followup('s16', 'busy')['error_code'], 'session_busy')

        self.db.create_dock_task(dict(
            task_id='t16_dead', session_id='s16', status='cancelled', finished_at='',
            owner_pid=0x7fffffff, owner_token='filetime:0000',
        ))
        status = self.service.get_task_status('t16_dead')
        self.assertEqual((status['status'], status['error_code']), ('interrupted', 'owner_exited'))
        self.assertTrue(status['finished_at'])
        self.assertIs(status['stop_confirmed'], False)

    def test_f29_periodic_lock_contention_near_deadline_still_runs_final_inspection(self):
        now = [100.0]
        seen_deadlines = []
        self.service._MOUNTED_HEALTH_CHECK_AFTER = 1.0
        self.service._MOUNTED_HEALTH_RECHECK_INTERVAL = 1.0
        self.driver.on_fast_submit = None

        def fake_wait(event, seconds):
            now[0] += max(0.0, seconds)
            return False

        orig_dispatch = self.service._acquire_dispatch_lock
        lock_calls = [0]

        def contended_lock(*args, **kwargs):
            lock_calls[0] += 1
            if lock_calls[0] == 2:
                # Periodic check lock wait contends past deadline.
                now[0] = 102.5
                raise TimeoutError('dispatch_lock_timeout')
            return orig_dispatch(*args, **kwargs)

        def inspect_conv(conv_id, *, return_to_original=True, cancel_event=None, deadline=None):
            seen_deadlines.append(deadline)
            self.driver.fast_submits[-1]['result_path'].write_text('RECOVERED_AT_FINAL_CHECK\nDONE\n', encoding='utf-8')
            return {'ok': True, 'busy': False, 'has_response_actions': True}

        with (
            mock.patch.object(dock, 'time', wraps=time) as clock,
            mock.patch.object(dock._CombinedCancelEvent, 'wait', fake_wait),
            mock.patch.object(self.service, '_acquire_dispatch_lock', side_effect=contended_lock),
            mock.patch.object(self.driver, 'inspect_conversation', side_effect=inspect_conv),
        ):
            clock.monotonic.side_effect = lambda: now[0]
            res = self.service.run_task('near deadline', cwd=str(self.project), timeout=2.0, cancel_event=threading.Event())
        self.assertEqual((res['status'], res['reply_text']), ('completed', 'RECOVERED_AT_FINAL_CHECK\nDONE'))
        self.assertEqual(seen_deadlines, [None])

    def test_f30_cross_process_cancel_waits_for_dock_lock_before_missing_conv_id(self):
        # Case A: owner holds dock.lock, marks finished_at on abort, then releases lock -> confirmed cancel.
        self.db.create_dock_session(dict(session_id='s30a', cwd=str(self.project), conversation_id=''))
        self.db.create_dock_task(dict(
            task_id='t30a', session_id='s30a', status='running',
            owner_pid=os.getpid(), owner_token=self.service._owner_token,
        ))
        other_svc = dock.GeminiDockService(db=self.db, driver=self.driver, cfg={'max_timeout': 120})
        held = threading.Event()
        cancel_seen = threading.Event()

        def hold_and_abort():
            with cfg.single_instance_lock(self.service._dock_lock_path()):
                held.set()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if self.db.get_dock_task('t30a')['status'] == 'cancelled':
                        cancel_seen.set()
                        self.db.update_dock_task('t30a', expected_status='cancelled', finished_at=cfg.utc_now())
                        return
                    time.sleep(0.01)

        t = threading.Thread(target=hold_and_abort, daemon=True)
        t.start()
        self.assertTrue(held.wait(3))
        res_a = other_svc.cancel_task('t30a')
        t.join(timeout=3)
        self.assertTrue(cancel_seen.is_set())
        self.assertTrue(res_a['ok'])
        self.assertTrue(res_a['stop_confirmed'])
        self.assertEqual(self.driver.stop_conv_calls, [])

        # Case B: owner persists conversation_id before releasing dock.lock -> cross-process cancel stops it.
        self.db.create_dock_session(dict(session_id='s30b', cwd=str(self.project), conversation_id=''))
        self.db.create_dock_task(dict(
            task_id='t30b', session_id='s30b', status='running',
            owner_pid=os.getpid(), owner_token=self.service._owner_token,
        ))
        held.clear()

        def hold_and_bind_conv():
            with cfg.single_instance_lock(self.service._dock_lock_path()):
                held.set()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if self.db.get_dock_task('t30b')['status'] == 'cancelled':
                        self.db.update_dock_session('s30b', conversation_id='conv30b')
                        return
                    time.sleep(0.01)

        t2 = threading.Thread(target=hold_and_bind_conv, daemon=True)
        t2.start()
        self.assertTrue(held.wait(3))
        res_b = other_svc.cancel_task('t30b')
        t2.join(timeout=3)
        self.assertTrue(res_b['ok'], res_b)
        self.assertTrue(res_b['stop_confirmed'])
        self.assertEqual(self.driver.stop_conv_calls, ['conv30b'])
        self.assertTrue(self.db.get_dock_task('t30b')['finished_at'])

    def test_f32_dock_info_reports_borrow_in_progress_on_cross_process_lock(self):
        other = dock.GeminiDockService(db=self.db, driver=self.driver, cfg={'max_timeout': 120})
        other._BORROW_PROBE_TIMEOUT = 0.02
        with cfg.single_instance_lock(self.service._dock_lock_path()):
            info = other.dock_info()
        self.assertTrue(info['ok'])
        self.assertTrue(info.get('borrow_in_progress'))
        self.assertFalse(self.driver.calls)

    def test_f60_explicit_cfg_does_not_requarantine_live_requests_on_second_run(self):
        self.driver.on_fast_submit = lambda rec: rec['result_path'].write_text('ok\nDONE\n', encoding='utf-8')
        first = self.service.run_task('first', cwd=str(self.project), new_chat=True)
        self.assertTrue(first['ok'], first)
        live_req = self.project / '.gemini-bus' / 'in' / 'live1.json'
        cfg.atomic_write(live_req, {'id': 'live1', 'cwd': str(self.project), 'cmd': 'echo hi'})
        second = self.service.run_task('second', cwd=str(self.project), new_chat=True)
        self.assertTrue(second['ok'], second)
        self.assertTrue(live_req.is_file(), 'Live request was wrongly quarantined on second run')

    def test_diagnose_uia_service_delegates_whitelists_and_handles_errors(self):
        landmarks = {
            'input_edit': {'found': True, 'count': 1, 'top_candidates': [{'control_type': 'Edit', 'score': 100}]},
            'send_button': {'found': True, 'count': 1, 'top_candidates': []},
        }
        candidates = [{'score': 110, 'offscreen': False, 'has_valid_bounds': True, 'url_kind': 'app'}]
        raw = {
            'ok': True, 'alive': True, 'pid': 4242, 'has_doc': True,
            'url': 'https://gemini.google.com/app/abc123', 'window_visible': True, 'iconic': False,
            'logged_in': True, 'needs_login': False, 'needs_approval': False,
            'ui_mode': 'task', 'model_label': 'Neon',
            'doc_candidates': candidates, 'landmarks': landmarks,
            # Stray sensitive fields must never leak through service output.
            'last_reply': 'SECRET_REPLY', 'reply_text': 'SECRET_BODY', 'input_text': 'SECRET_DRAFT',
        }
        with mock.patch.object(self.driver, 'diagnose_uia', return_value=raw) as diag:
            res = self.service.diagnose_uia()
        diag.assert_called_once()
        self.assertTrue(res['ok'])
        self.assertEqual((res['alive'], res['pid'], res['has_doc']), (True, 4242, True))
        self.assertEqual((res['ui_mode'], res['model_label']), ('task', 'Neon'))
        self.assertEqual(res['doc_candidates'], candidates)
        self.assertEqual(res['landmarks'], landmarks)
        for forbidden in ('last_reply', 'reply_text', 'input_text'):
            self.assertNotIn(forbidden, res)

        # Minimized no-doc snapshot without error remains ok=True with alive=True, iconic=True.
        with mock.patch.object(
            self.driver, 'diagnose_uia',
            return_value={'ok': False, 'has_doc': False, 'iconic': True, 'window_visible': False},
        ):
            minimized = self.service.diagnose_uia()
        self.assertTrue(minimized['ok'])
        self.assertTrue(minimized['alive'])
        self.assertFalse(minimized['has_doc'])
        self.assertTrue(minimized['iconic'])

        # Driver error and exception both map to ok=False with structured error_code.
        with mock.patch.object(
            self.driver, 'diagnose_uia',
            return_value={'ok': False, 'alive': False, 'error': 'dock_not_running', 'message': '未运行'},
        ):
            not_running = self.service.diagnose_uia()
        self.assertFalse(not_running['ok'])
        self.assertFalse(not_running['alive'])
        self.assertEqual((not_running['error_code'], not_running['error_message']), ('dock_not_running', '未运行'))

        with mock.patch.object(self.driver, 'diagnose_uia', side_effect=RuntimeError('boom')):
            failed = self.service.diagnose_uia()
        self.assertFalse(failed['ok'])
        self.assertEqual(failed['error_code'], 'diagnose_failed')
        self.assertIn('boom', failed['error_message'])

        # Config error fails closed without invoking driver.
        bad_svc = dock.GeminiDockService(db=self.db, driver=self.driver, cfg={'_config_error': 'broken config'})
        with mock.patch.object(self.driver, 'diagnose_uia') as diag_bad:
            cfg_res = bad_svc.diagnose_uia()
        self.assertFalse(cfg_res['ok'])
        self.assertEqual(cfg_res['error_code'], 'config_error')
        diag_bad.assert_not_called()

    def test_diagnose_uia_reports_borrow_in_progress_on_inprocess_and_cross_process_locks(self):
        with (
            mock.patch.object(self.driver, 'diagnose_uia') as diag,
            self.service._dispatch_lock,
        ):
            res_local = self.service.diagnose_uia()
        self.assertTrue(res_local['ok'])
        self.assertTrue(res_local['alive'])
        self.assertTrue(res_local.get('borrow_in_progress'))
        diag.assert_not_called()

        other = dock.GeminiDockService(db=self.db, driver=self.driver, cfg={'max_timeout': 120})
        other._BORROW_PROBE_TIMEOUT = 0.02
        with (
            mock.patch.object(self.driver, 'diagnose_uia') as diag_xproc,
            cfg.single_instance_lock(self.service._dock_lock_path()),
        ):
            res_xproc = other.diagnose_uia()
        self.assertTrue(res_xproc['ok'])
        self.assertTrue(res_xproc['alive'])
        self.assertTrue(res_xproc.get('borrow_in_progress'))
        diag_xproc.assert_not_called()

    def test_smoke_cloak_watchdog_failure_only_fails_a_cloaked_window(self):
        for cloaked, started in ((True, False), (True, True), (False, False)):
            opened = dict(ok=True, cloaked=cloaked, already_foreground=not cloaked, watchdog_started=started)
            if not started:
                opened['watchdog_error'] = 'watchdog unavailable'
            with (
                self.subTest(cloaked=cloaked, started=started),
                mock.patch.object(self.driver, 'temporary_primary_cloak', return_value=nullcontext(opened)),
            ):
                res = self.service.smoke_check(test_cloak=True)
                check = res['checks']['cloak_roundtrip']
                self.assertIs(check['watchdog_started'], started)
                self.assertEqual(check.get('watchdog_error'), opened.get('watchdog_error'))
                self.assertIs(check['ok'], not cloaked or started)
                self.assertIs(res['ok'], check['ok'])
                if not check['ok']:
                    self.assertEqual(res['error_code'], 'cloak_watchdog_failed')
                    self.assertIn(opened['watchdog_error'], res['error_message'])

    def test_smoke_check_non_destructive_all_branches(self):
        diag_ok = {
            'ok': True, 'alive': True, 'pid': 4242, 'has_doc': True,
            'url': 'https://gemini.google.com/app/smoke1', 'window_visible': True, 'iconic': False,
            'logged_in': True, 'needs_login': False, 'needs_approval': False,
            'ui_mode': 'task', 'model_label': 'Neon',
            'doc_candidates': [{'score': 110, 'offscreen': False, 'has_valid_bounds': True, 'url_kind': 'app'}],
            'landmarks': {
                'input_edit': {'found': True, 'count': 1, 'top_candidates': []},
                'send_button': {'found': True, 'count': 1, 'top_candidates': []},
            },
        }
        # 1. Healthy default smoke_check (test_cloak=False) skips cloak and never mutates chats.
        with (
            mock.patch.object(dock, 'worker_is_alive', return_value=(True, {})),
            mock.patch.object(self.driver, 'diagnose_uia', return_value=diag_ok),
            mock.patch.object(self.driver, 'temporary_primary_cloak', wraps=self.driver.temporary_primary_cloak) as cloak,
        ):
            res = self.service.smoke_check(test_cloak=False)
        self.assertTrue(res['ok'], res)
        self.assertTrue(res['checks']['dock_info']['ok'])
        self.assertTrue(res['checks']['diagnose_uia']['ok'])
        self.assertTrue(res['checks']['cloak_roundtrip']['skipped'])
        self.assertEqual(res['checks']['cloak_roundtrip']['reason'], 'not_requested')
        self.assertEqual(res['warnings'], [])
        self.assertIsInstance(res['elapsed_ms'], float)
        cloak.assert_not_called()
        self.assertFalse(self.driver.fast_submits)

        # 2. test_cloak=True runs clean temporary_primary_cloak roundtrip and verifies is_primary_cloaked is False.
        with (
            mock.patch.object(dock, 'worker_is_alive', return_value=(True, {})),
            mock.patch.object(self.driver, 'diagnose_uia', return_value=diag_ok),
            mock.patch.object(self.driver, 'temporary_primary_cloak', wraps=self.driver.temporary_primary_cloak) as cloak,
        ):
            res_cloak = self.service.smoke_check(test_cloak=True)
        self.assertTrue(res_cloak['ok'], res_cloak)
        self.assertTrue(res_cloak['test_cloak'])
        self.assertTrue(res_cloak['checks']['cloak_roundtrip']['ok'])
        self.assertTrue(res_cloak['checks']['cloak_roundtrip']['cloaked'])
        self.assertFalse(res_cloak['checks']['cloak_roundtrip']['is_primary_cloaked_after'])
        self.assertFalse(self.driver.is_primary_cloaked)
        cloak.assert_called_once()

        # 3. Cloak roundtrip failure (still cloaked after exit) & already_foreground & exception branches.
        def stuck_cloak(**kwargs):
            self.driver.is_primary_cloaked = True
            return nullcontext({'ok': True, 'cloaked': True})

        with (
            mock.patch.object(dock, 'worker_is_alive', return_value=(True, {})),
            mock.patch.object(self.driver, 'diagnose_uia', return_value=diag_ok),
            mock.patch.object(self.driver, 'temporary_primary_cloak', side_effect=stuck_cloak),
        ):
            try:
                res_stuck = self.service.smoke_check(test_cloak=True)
            finally:
                self.driver.is_primary_cloaked = False
        self.assertFalse(res_stuck['ok'])
        self.assertEqual(res_stuck['error_code'], 'cloak_not_released')
        self.assertTrue(res_stuck['checks']['cloak_roundtrip']['is_primary_cloaked_after'])

        with (
            mock.patch.object(dock, 'worker_is_alive', return_value=(True, {})),
            mock.patch.object(self.driver, 'diagnose_uia', return_value=diag_ok),
            mock.patch.object(
                self.driver, 'temporary_primary_cloak',
                return_value=nullcontext({'ok': True, 'cloaked': False, 'already_foreground': True}),
            ),
        ):
            res_fg = self.service.smoke_check(test_cloak=True)
        self.assertTrue(res_fg['ok'])
        self.assertTrue(res_fg['checks']['cloak_roundtrip']['already_foreground'])
        self.assertFalse(res_fg['checks']['cloak_roundtrip']['cloaked'])

        with (
            mock.patch.object(dock, 'worker_is_alive', return_value=(True, {})),
            mock.patch.object(self.driver, 'diagnose_uia', return_value=diag_ok),
            mock.patch.object(self.driver, 'temporary_primary_cloak', side_effect=RuntimeError('cloak boom')),
        ):
            res_exc = self.service.smoke_check(test_cloak=True)
        self.assertFalse(res_exc['ok'])
        self.assertEqual(res_exc['error_code'], 'cloak_exception')
        self.assertIn('cloak boom', res_exc['error_message'])

        # 4. Active borrow skips diagnose_uia & cloak_roundtrip without colliding.
        with (
            mock.patch.object(dock, 'worker_is_alive', return_value=(True, {})),
            mock.patch.object(self.driver, 'diagnose_uia') as diag_mock,
            mock.patch.object(self.driver, 'temporary_primary_cloak') as cloak_mock,
            self.service._dispatch_lock,
        ):
            res_busy = self.service.smoke_check(test_cloak=True)
        self.assertTrue(res_busy['ok'])
        self.assertTrue(res_busy['borrow_in_progress'])
        self.assertEqual(res_busy['checks']['diagnose_uia']['reason'], 'borrow_in_progress')
        self.assertEqual(res_busy['checks']['cloak_roundtrip']['reason'], 'borrow_in_progress')
        diag_mock.assert_not_called()
        cloak_mock.assert_not_called()

        # 5. Not running fails diagnose_uia, skips cloak_roundtrip cleanly, and warns.
        with (
            mock.patch.object(dock, 'worker_is_alive', return_value=(False, {})),
            mock.patch.object(self.driver, 'inspect_state', return_value={'alive': False}),
            mock.patch.object(
                self.driver, 'diagnose_uia',
                return_value={'ok': False, 'alive': False, 'error': 'dock_not_running', 'message': '未运行'},
            ),
            mock.patch.object(self.driver, 'temporary_primary_cloak') as cloak_not_run,
        ):
            res_down = self.service.smoke_check(test_cloak=True)
        self.assertFalse(res_down['ok'])
        self.assertFalse(res_down['alive'])
        self.assertEqual(res_down['error_code'], 'dock_not_running')
        self.assertEqual(res_down['checks']['cloak_roundtrip']['reason'], 'not_running')
        self.assertTrue(any('gemini_not_running' in w for w in res_down['warnings']))
        self.assertTrue(any('bus_worker_not_running' in w for w in res_down['warnings']))
        cloak_not_run.assert_not_called()

        # 6. Missing landmark emits warning; config error fails closed without invoking driver.
        diag_missing = {
            **diag_ok,
            'landmarks': {'input_edit': {'found': False, 'count': 0, 'top_candidates': []}},
        }
        with (
            mock.patch.object(dock, 'worker_is_alive', return_value=(True, {})),
            mock.patch.object(self.driver, 'diagnose_uia', return_value=diag_missing),
        ):
            res_warn = self.service.smoke_check()
        self.assertTrue(res_warn['ok'])
        self.assertIn('landmark_missing: input_edit', res_warn['warnings'])

        bad_svc = dock.GeminiDockService(db=self.db, driver=self.driver, cfg={'_config_error': 'bad cfg'})
        res_cfg = bad_svc.smoke_check(test_cloak=True)
        self.assertFalse(res_cfg['ok'])
        self.assertEqual(res_cfg['error_code'], 'config_error')
        self.assertEqual(res_cfg['checks']['diagnose_uia']['reason'], 'config_error')
        self.assertEqual(res_cfg['checks']['cloak_roundtrip']['reason'], 'config_error')

    def test_a3_02_cross_process_cancel_with_known_conv_rechecks_db_under_lock(self):
        self.db.create_dock_session(dict(session_id='s_a302', cwd=str(self.project), conversation_id='conv_a302'))
        self.db.create_dock_task(dict(
            task_id='t_a302', session_id='s_a302', status='running',
            owner_pid=os.getpid(), owner_token=self.service._owner_token,
        ))
        other_svc = dock.GeminiDockService(db=self.db, driver=self.driver, cfg={'max_timeout': 120})
        held = threading.Event()
        orig_fin = '2026-01-01T00:00:00.000+00:00'

        def hold_and_finalize():
            with cfg.single_instance_lock(self.service._dock_lock_path()):
                held.set()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if self.db.get_dock_task('t_a302')['status'] == 'cancelled':
                        self.db.update_dock_task(
                            't_a302', expected_status='cancelled', expected_finished_at='', finished_at=orig_fin,
                        )
                        return
                    time.sleep(0.01)

        t = threading.Thread(target=hold_and_finalize, daemon=True)
        t.start()
        self.assertTrue(held.wait(3))
        res = other_svc.cancel_task('t_a302')
        t.join(timeout=3)
        self.assertTrue(res['ok'], res)
        self.assertTrue(res['stop_confirmed'])
        self.assertEqual(self.driver.stop_conv_calls, [])
        self.assertEqual(self.db.get_dock_task('t_a302')['finished_at'], orig_fin)

    def test_a3_03_post_submit_approval_with_cancel_stops_and_missing_conv_finalizes(self):
        # 1. Submitted + needs_approval + concurrent cancel_event must sync conv_id, exit lock, and stop generation.
        cancel_ev = threading.Event()

        def submit_approval_and_cancel(*args, **kwargs):
            cancel_ev.set()
            return {
                'ok': False, 'submitted': True, 'needs_approval': True, 'error': 'needs_approval',
                'conversation_id': 'conv_a303', 'url': 'https://gemini.google.com/app/conv_a303',
            }

        with mock.patch.object(self.driver, 'fast_submit_task', side_effect=submit_approval_and_cancel):
            res = self.service.run_task(
                'run approval cancel', cwd=str(self.project), new_chat=True,
                cancel_event=cancel_ev,
            )
        self.assertEqual(res['status'], 'cancelled')
        self.assertEqual(self.driver.stop_conv_calls, ['conv_a303'])
        self.assertTrue(self.db.get_dock_task(res['task_id'])['finished_at'])
        self.assertFalse(self.service._find_busy_session_task(res['session_id']))
        self.assertEqual(self.db.get_dock_session(res['session_id'])['conversation_id'], 'conv_a303')

        # Follow-up with explicit model override + needs_approval + cancel must not overwrite saved session model.
        self.driver.stop_conv_calls.clear()
        cancel_ev2 = threading.Event()

        def followup_approval_and_cancel(*args, **kwargs):
            cancel_ev2.set()
            return {
                'ok': False, 'submitted': True, 'needs_approval': True, 'error': 'needs_approval',
                'conversation_id': 'conv_a303', 'url': 'https://gemini.google.com/app/conv_a303',
            }

        with mock.patch.object(self.driver, 'fast_submit_task', side_effect=followup_approval_and_cancel):
            res_fol = self.service.followup(
                res['session_id'], 'followup approval cancel', model='carbon', cancel_event=cancel_ev2,
            )
        self.assertEqual(res_fol['status'], 'cancelled')
        self.assertEqual(self.driver.stop_conv_calls, ['conv_a303'])
        self.assertTrue(self.db.get_dock_task(res_fol['task_id'])['finished_at'])
        self.assertEqual(self.db.get_dock_session(res['session_id'])['model'], 'neon')

        # 2. Submitted without conv_id + cancelled must finalize finished_at (no 900s uncancellable zombie).
        self.driver.stop_conv_calls.clear()
        self.driver.next_fast_submit_result = {
            'ok': False, 'cancelled': True, 'submitted': True, 'conversation_id': '',
        }
        res_noid = self.service.run_task('new chat lost id', cwd=str(self.project), new_chat=True)
        tid_noid = res_noid['task_id']
        self.assertEqual(res_noid['status'], 'cancelled')
        self.assertTrue(res_noid['finished_at'])
        self.assertIn('未获取到对话 ID', res_noid['error_message'])
        self.assertTrue(self.db.get_dock_task(tid_noid)['finished_at'])
        self.assertFalse(self.service._find_busy_session_task(res_noid['session_id']))
        again = self.service.cancel_task(tid_noid)
        self.assertTrue(again['ok'])
        self.assertFalse(again['cancelled'])

        # 3. Concurrent cancel_task() while submitting followed by submitted=True & conv_id='' still finalizes DB.
        entered = threading.Event()
        release = threading.Event()
        created_tid: list[str] = []

        def slow_no_id(*args, **kwargs):
            entered.set()
            release.wait(4)
            return {'ok': False, 'cancelled': True, 'submitted': True, 'conversation_id': ''}

        with (
            mock.patch.object(self.driver, 'fast_submit_task', side_effect=slow_no_id),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            fut_run = pool.submit(
                self.service.run_task, 'race no id', cwd=str(self.project), new_chat=True,
                on_task_created=created_tid.append,
            )
            self.assertTrue(entered.wait(3))
            fut_cancel = pool.submit(self.service.cancel_task, created_tid[0])
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and self.db.get_dock_task(created_tid[0])['status'] != 'cancelled':
                time.sleep(0.01)
            release.set()
            run_out = fut_run.result(5)
            fut_cancel.result(5)
        self.assertEqual(run_out['status'], 'cancelled')
        self.assertTrue(self.db.get_dock_task(created_tid[0])['finished_at'])
        self.assertIn('未获取到对话 ID', self.db.get_dock_task(created_tid[0])['error_message'])
        self.assertFalse(self.service._find_busy_session_task(run_out['session_id']))

    def test_a3_04_smoke_check_detects_leftover_cloak_state_file(self):
        diag_ok = {
            'ok': True, 'alive': True, 'pid': 4242, 'has_doc': True,
            'url': 'https://gemini.google.com/app/smoke4', 'window_visible': True, 'iconic': False,
            'logged_in': True, 'needs_login': False, 'needs_approval': False,
            'ui_mode': 'task', 'model_label': 'Neon',
            'doc_candidates': [{'score': 110, 'offscreen': False, 'has_valid_bounds': True, 'url_kind': 'app'}],
            'landmarks': {},
        }
        state_path = self.state / 'primary_cloak.json'

        def cloak_leaving_state_file(**kwargs):
            state_path.write_text('{"state":"active"}', encoding='utf-8')
            return nullcontext({'ok': True, 'cloaked': True})

        with (
            mock.patch.object(dock, 'worker_is_alive', return_value=(True, {})),
            mock.patch.object(self.driver, 'diagnose_uia', return_value=diag_ok),
            mock.patch.object(self.driver, 'temporary_primary_cloak', side_effect=cloak_leaving_state_file),
        ):
            res = self.service.smoke_check(test_cloak=True)
        self.assertFalse(res['ok'])
        self.assertEqual(res['error_code'], 'cloak_not_released')
        self.assertTrue(res['checks']['cloak_roundtrip']['is_primary_cloaked_after'])
        self.assertTrue(res['checks']['cloak_roundtrip']['cloak_state_remaining'])

    def test_a3_07_driver_lazy_init_recovers_stale_cloak_outside_state_lock(self):
        svc = dock.GeminiDockService(db=self.db, driver=None, cfg={'max_timeout': 120})
        entered = threading.Event()
        lock_acquired_by_peer = threading.Event()
        recover_calls = [0]

        class _FakeRecoverDriver:
            _init_cloak_recovery = None

            def _recover_stale_cloak_if_present(self):
                recover_calls[0] += 1
                entered.set()
                self.peer_ok = lock_acquired_by_peer.wait(3)
                return {'ok': True, 'recovered': True}

        created_args: list[bool] = []
        fake_drv = _FakeRecoverDriver()

        def factory(*, recover_on_init: bool = True):
            created_args.append(recover_on_init)
            return fake_drv

        def peer_grab_state_lock():
            if entered.wait(3):
                if svc._state_lock.acquire(timeout=2.0):
                    try:
                        lock_acquired_by_peer.set()
                    finally:
                        svc._state_lock.release()

        with mock.patch.object(dock, '_create_default_driver', side_effect=factory):
            peer = threading.Thread(target=peer_grab_state_lock, daemon=True)
            peer.start()
            got = svc.driver
            peer.join(timeout=3)
            got2 = svc.driver
        self.assertIs(got, fake_drv)
        self.assertIs(got2, fake_drv)
        self.assertEqual(created_args, [False])
        self.assertTrue(lock_acquired_by_peer.is_set(), '_state_lock remained held during stale cloak recovery')
        self.assertTrue(getattr(fake_drv, 'peer_ok', False))
        self.assertEqual(recover_calls[0], 1)
        self.assertEqual(fake_drv._init_cloak_recovery, {'ok': True, 'recovered': True})

    def test_a3_08_followup_without_result_file_nudges_and_fails_missing_done_marker(self):
        PollClock(self)
        self.service._DISK_POLL_INTERVAL = 0.5
        self.service._MOUNTED_HEALTH_CHECK_AFTER = 0.0
        self.service._MOUNTED_HEALTH_RECHECK_INTERVAL = 0.0
        self.driver.on_fast_submit = lambda rec: rec['result_path'].write_text('Done.\nDONE\n', encoding='utf-8')
        first = self.service.run_task('turn 1', cwd=str(self.project), cancel_event=threading.Event())
        self.assertTrue(first['ok'], first)
        conv = first['conversation_id']
        self.driver.on_fast_submit = None
        self.driver.last_replies[conv] = 'Done.'
        count = len(self.driver.conversations[conv])
        self.driver.next_inspect_conv[conv] = {
            'ok': True, 'busy': False, 'has_response_actions': True,
            'resp_count': count, 'response_action_count': count + 1, 'last_reply': 'Done.',
        }
        res = self.service.followup(first['session_id'], 'turn 2', timeout=10, cancel_event=threading.Event())
        self.assertEqual((res['status'], res['error_code']), ('failed', 'missing_done_marker'))
        self.assertEqual(self.driver.stop_conv_calls, [])

    def test_a2_03_a2_04_ensure_bus_worker_running_rejects_stale_pid_and_handles_lock_errors(self):
        # A2-04: invalid lock file / permission errors return structured failure instead of crashing.
        for exc in (ValueError('invalid lock'), PermissionError('denied')):
            with (
                self.subTest(initial_exc=type(exc).__name__),
                mock.patch.object(dock, 'worker_is_alive', side_effect=exc),
            ):
                ok, err = dock.ensure_bus_worker_running(wait_seconds=0.1)
                self.assertFalse(ok)
                self.assertIn(str(exc), err)

        # A2-03: stale PID_FILE is unlinked and never trusted before a fresh valid PID appears.
        stale_meta = {'pid': 9999, 'token': 'stale-tok', 'started_at': '2026-01-01T00:00:00Z'}
        cfg.PID_FILE.write_text(json.dumps(stale_meta), encoding='utf-8')
        fake_entry = self.app / 'gemini_bus' / 'run.py'
        fake_entry.parent.mkdir(parents=True, exist_ok=True)
        fake_entry.write_text('# stub\n', encoding='utf-8')
        pid_existed_at_spawn: list[bool] = []

        def fake_spawn(*args, **kwargs):
            pid_existed_at_spawn.append(cfg.PID_FILE.exists())
            return 54321

        alive_calls = [0]
        seq = [
            (False, stale_meta),
            (True, {}),
            (True, stale_meta),
            (True, {'pid': 54321, 'token': 'fresh-tok', 'started_at': '2026-01-02T00:00:00Z'}),
        ]

        def fake_alive(*args, **kwargs):
            idx = alive_calls[0]
            alive_calls[0] += 1
            return seq[min(idx, len(seq) - 1)]

        with (
            mock.patch.object(dock, 'worker_is_alive', side_effect=fake_alive),
            mock.patch.object(dock, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(dock, '_spawn_detached_win32', side_effect=fake_spawn),
            mock.patch.object(dock, 'time', wraps=time) as clock,
        ):
            clock.sleep.return_value = None
            ok, err = dock.ensure_bus_worker_running(wait_seconds=1.0)
        self.assertTrue(ok, err)
        self.assertEqual(pid_existed_at_spawn, [False])
        self.assertEqual(alive_calls[0], 4)

        # Poll-time lock error returns failure cleanly.
        poll_seq = iter([(False, {}), ValueError('lock replaced')])

        def fake_alive_err(*args, **kwargs):
            item = next(poll_seq)
            if isinstance(item, Exception):
                raise item
            return item

        with (
            mock.patch.object(dock, 'worker_is_alive', side_effect=fake_alive_err),
            mock.patch.object(dock, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(dock, '_spawn_detached_win32', return_value=54321),
            mock.patch.object(dock, 'time', wraps=time) as clock,
        ):
            clock.sleep.return_value = None
            ok_err, msg_err = dock.ensure_bus_worker_running(wait_seconds=1.0)
        self.assertFalse(ok_err)
        self.assertIn('lock replaced', msg_err)

    def test_r3_01_ensure_bus_worker_running_preserves_live_pid_on_lock_contention(self):
        live_meta = {'pid': 77777, 'token': 'live-tok', 'started_at': '2026-01-03T00:00:00Z'}
        cfg.PID_FILE.write_text(json.dumps(live_meta), encoding='utf-8')
        fake_entry = self.app / 'gemini_bus' / 'run.py'
        fake_entry.parent.mkdir(parents=True, exist_ok=True)
        fake_entry.write_text('# stub\n', encoding='utf-8')

        alive_seq = iter([(False, {}), (True, live_meta)])
        with (
            cfg.single_instance_lock(cfg.LOCK_FILE, exclusive=True),
            mock.patch.object(dock, 'worker_is_alive', side_effect=lambda *a, **kw: next(alive_seq)),
            mock.patch.object(dock, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(dock, '_spawn_detached_win32') as spawn,
            mock.patch.object(dock, 'time', wraps=time) as clock,
        ):
            clock.sleep.return_value = None
            ok, err = dock.ensure_bus_worker_running(wait_seconds=1.0)
        self.assertTrue(ok, err)
        spawn.assert_not_called()
        self.assertTrue(cfg.PID_FILE.is_file(), 'Live worker PID_FILE must not be deleted while worker.lock is held')
        self.assertEqual(json.loads(cfg.PID_FILE.read_text(encoding='utf-8')), live_meta)

    def test_r3_02_stop_once_and_inprocess_cancel_recheck_db_and_finalize_inside_dock_lock(self):
        orig_lock = dock.single_instance_lock
        waiting_on_lock = threading.Event()

        @contextmanager
        def observe_busy(path, *args, **kwargs):
            try:
                with orig_lock(path, *args, **kwargs):
                    yield
            except cfg.BusBusy:
                waiting_on_lock.set()
                raise

        # 1. Process B finalizes T1 and launches newer T2 on the same session/conv while Process A's
        #    _stop_once waits for dock.lock -> Process A must NOT call stop_conversation and kill T2.
        self.db.create_dock_session(dict(session_id='s_r302', cwd=str(self.project), conversation_id='conv_r302'))
        self.db.create_dock_task(dict(
            task_id='t_r302_1', session_id='s_r302', status='cancelled', finished_at='',
            owner_pid=os.getpid(), owner_token=self.service._owner_token,
        ))
        entry = {
            'task_id': 't_r302_1', 'session_id': 's_r302', 'conversation_id': 'conv_r302',
            'status': 'running', 'submitted': True, 'submitting': False,
            'cancel_event': threading.Event(), 'stop_dispatched': False, 'stop_in_progress': False,
        }
        self.service._active_tasks['t_r302_1'] = entry
        self.assertTrue(self.service.has_active_tasks())
        orig_fin = '2026-01-01T00:00:00.000+00:00'
        held = threading.Event()
        release = threading.Event()

        def hold_and_replace():
            with orig_lock(self.service._dock_lock_path()):
                held.set()
                release.wait(3)
                self.db.update_dock_task(
                    't_r302_1', expected_status='cancelled', expected_finished_at='', finished_at=orig_fin,
                )
                self.db.create_dock_task(dict(
                    task_id='t_r302_2', session_id='s_r302', status='running',
                    owner_pid=os.getpid(), owner_token=self.service._owner_token,
                ))

        with mock.patch.object(dock, 'single_instance_lock', side_effect=observe_busy):
            holder = threading.Thread(target=hold_and_replace, daemon=True)
            holder.start()
            self.assertTrue(held.wait(3))
            stopper = threading.Thread(target=self.service._stop_once, args=(entry,), daemon=True)
            stopper.start()
            self.assertTrue(waiting_on_lock.wait(3), 'stopper never contended on dock.lock')
            release.set()
            holder.join(timeout=3)
            stopper.join(timeout=3)
        self.assertEqual(self.driver.stop_conv_calls, [])
        self.assertEqual(self.db.get_dock_task('t_r302_1')['finished_at'], orig_fin)
        self.service._active_tasks.pop('t_r302_1', None)
        self.assertFalse(self.service.has_active_tasks())

        # 2. In-process cancel_task writes finished_at BEFORE releasing dock.lock so a waiting
        #    cross-process canceller does not double-stop.
        self.db.create_dock_session(dict(session_id='s_r302b', cwd=str(self.project), conversation_id='conv_r302b'))
        self.db.create_dock_task(dict(
            task_id='t_r302b', session_id='s_r302b', status='running',
            owner_pid=os.getpid(), owner_token=self.service._owner_token,
        ))
        entry_b = {
            'task_id': 't_r302b', 'session_id': 's_r302b', 'conversation_id': 'conv_r302b',
            'status': 'running', 'submitted': True, 'submitting': False,
            'cancel_event': threading.Event(), 'stop_dispatched': False, 'stop_in_progress': False,
        }
        self.service._active_tasks['t_r302b'] = entry_b
        other_svc = dock.GeminiDockService(db=self.db, driver=self.driver, cfg={'max_timeout': 120})
        in_stop = threading.Event()
        release_stop = threading.Event()
        waiting_on_lock.clear()
        orig_stop = self.driver.stop_conversation

        def slow_stop(conv_id, **kwargs):
            in_stop.set()
            release_stop.wait(3)
            return orig_stop(conv_id, **kwargs)

        with (
            mock.patch.object(dock, 'single_instance_lock', side_effect=observe_busy),
            mock.patch.object(self.driver, 'stop_conversation', side_effect=slow_stop),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            fut_in = pool.submit(self.service.cancel_task, 't_r302b')
            self.assertTrue(in_stop.wait(3))
            fut_xproc = pool.submit(other_svc.cancel_task, 't_r302b')
            self.assertTrue(waiting_on_lock.wait(3), 'cross-process cancel never contended on dock.lock')
            release_stop.set()
            res_in = fut_in.result(5)
            res_xproc = fut_xproc.result(5)
        self.assertTrue(res_in['stop_confirmed'], res_in)
        self.assertTrue(res_xproc['stop_confirmed'], res_xproc)
        self.assertEqual(self.driver.stop_conv_calls, ['conv_r302b'])
        self.assertTrue(self.db.get_dock_task('t_r302b')['finished_at'])

    def test_local_reaped_task_does_not_supersede_stop_but_pending_cancel_does(self):
        self.db.create_dock_session(dict(session_id='session', conversation_id='conv123'))
        self.db.create_dock_task(dict(task_id='next', session_id='session', status='cancelled', finished_at=''))
        self.service._active_tasks['next'] = dict(
            session_id='session', conversation_id='conv123', status='running', cancel_event=threading.Event(),
        )
        target = dict(task_id='previous', session_id='', conversation_id='CONV123')
        self.assertTrue(self.service._has_newer_active_task_for_conv(**target))
        self.assertEqual(self.service._find_busy_session_task('session'), 'next')
        self.assertIn('next', self.service._active_tasks)
        self.db.update_dock_task('next', heartbeat_at='2000-01-01T00:00:00+00:00')
        self.db.reap_stale_dock_tasks()
        self.assertFalse(self.service._has_newer_active_task_for_conv(**target))
        self.assertNotIn('next', self.service._active_tasks)

    def test_a3_03_cancel_interrupted_task_stops_unless_superseded_or_missing_conv(self):
        # 1. Cross-process cancel on interrupted task with known conv_id and no takeover stops Gemini.
        self.db.create_dock_session(dict(session_id='s_int1', cwd=str(self.project), conversation_id='conv_int1'))
        path = self.project / 'result.md'
        reaped = self.db.create_dock_task(dict(
            task_id='t_int1', session_id='s_int1', status='interrupted', finished_at=cfg.utc_now(),
            error_code='owner_exited', cwd=str(self.project), result_path=str(path),
        ))
        self.assertFalse(self.service.get_task_status('t_int1')['stop_confirmed'])
        res1 = self.service.cancel_task('t_int1')
        self.assertTrue(res1['ok'], res1)
        self.assertTrue(res1['stop_confirmed'])
        self.assertEqual(res1['status'], 'interrupted')
        self.assertEqual(self.driver.stop_conv_calls, ['conv_int1'])
        stored = self.service.get_task_status('t_int1')
        self.assertEqual(stored['error_code'], 'interrupted_stopped')
        self.assertEqual(stored['finished_at'], reaped['finished_at'])
        self.assertIs(stored['stop_confirmed'], True)
        again = self.service.cancel_task('t_int1')
        self.assertEqual((again['cancelled'], again['stop_confirmed'], again['status']), (False, True, 'interrupted'))
        self.assertEqual(self.driver.stop_conv_calls, ['conv_int1'])
        path.write_bytes(b'late reply\nDONE\n')
        self.service._reconcile_result(reaped)  # A poll already in flight before the stop.
        with mock.patch.object(self.service, '_reconcile_result') as reconcile:
            after = self.service.get_task_status('t_int1')
            self.assertEqual(
                (after['status'], after['error_code'], after['finished_at'], after['stop_confirmed']),
                (stored['status'], stored['error_code'], stored['finished_at'], stored['stop_confirmed']),
            )
            reconcile.assert_not_called()

        # If driver stop fails on interrupted task, stop_confirmed must be False (never lied as True).
        self.db.create_dock_task(dict(task_id='t_fail', session_id='s_int1', status='interrupted',
                                      finished_at=cfg.utc_now(), error_code='stale_lease_expired'))
        with mock.patch.object(self.driver, 'stop_conversation', return_value={'ok': False, 'error': 'stop_failed'}):
            res_fail = self.service.cancel_task('t_fail')
        self.assertFalse(res_fail['ok'])
        self.assertIs(res_fail['stop_confirmed'], False)

        # 2. Interrupted task superseded by a newer active task must NOT stop Gemini and returns stop_confirmed=False.
        self.driver.stop_conv_calls.clear()
        self.db.create_dock_task(dict(
            task_id='t_int1_new', session_id='s_int1', status='running',
            owner_pid=os.getpid(), owner_token=self.service._owner_token,
        ))
        self.db.create_dock_task(dict(task_id='t_sup', session_id='s_int1', status='interrupted',
                                      finished_at=cfg.utc_now(), error_code='owner_exited'))
        res_sup = self.service.cancel_task('t_sup')
        self.assertFalse(res_sup['ok'])
        self.assertIs(res_sup['stop_confirmed'], False)
        self.assertEqual(res_sup['error_code'], 'superseded_by_new_task')
        self.assertEqual(self.driver.stop_conv_calls, [])

        # 3. Interrupted task with no conv_id returns stop_confirmed=False.
        self.db.create_dock_session(dict(session_id='s_int_noid', cwd=str(self.project), conversation_id=''))
        self.db.create_dock_task(dict(
            task_id='t_int_noid', session_id='s_int_noid', status='interrupted', finished_at=cfg.utc_now(),
        ))
        res_noid = self.service.cancel_task('t_int_noid')
        self.assertFalse(res_noid['ok'])
        self.assertIs(res_noid['stop_confirmed'], False)
        self.assertEqual(res_noid['error_code'], 'missing_conversation_id')

        # 4. In-process cancel when task was reaped to interrupted still stops Gemini if not superseded.
        self.db.create_dock_session(dict(session_id='s_int2', cwd=str(self.project), conversation_id='conv_int2'))
        self.db.create_dock_task(dict(
            task_id='t_int2', session_id='s_int2', status='interrupted', finished_at=cfg.utc_now(),
            owner_pid=os.getpid(), owner_token=self.service._owner_token,
        ))
        self.service._active_tasks['t_int2'] = {
            'task_id': 't_int2', 'session_id': 's_int2', 'conversation_id': 'conv_int2',
            'status': 'running', 'submitted': True, 'submitting': False,
            'cancel_event': threading.Event(), 'stop_dispatched': False, 'stop_in_progress': False,
        }
        res_in = self.service.cancel_task('t_int2')
        self.assertTrue(res_in['ok'], res_in)
        self.assertTrue(res_in['stop_confirmed'])
        self.assertEqual(self.db.get_dock_task('t_int2')['error_code'], 'interrupted_stopped')
        self.assertFalse(self.service.cancel_task('t_int2')['cancelled'])
        self.assertEqual(self.driver.stop_conv_calls, ['conv_int2'])

    def test_a3_04_late_cancel_preserves_completed_and_stops_submitted_blocked_outside_lock(self):
        # 1. Confirmed completed status must not be overwritten by late cancel_event.
        self.db.create_dock_session(dict(session_id='s_a304', cwd=str(self.project), conversation_id='conv_a304'))
        self.db.create_dock_task(dict(
            task_id='t_a304_done', session_id='s_a304', status='running',
            owner_pid=os.getpid(), owner_token=self.service._owner_token,
        ))
        late_cancel = threading.Event()
        late_cancel.set()
        session = self.db.get_dock_session('s_a304')
        self.service._active_tasks['t_a304_done'] = {
            'task_id': 't_a304_done', 'session_id': 's_a304', 'conversation_id': 'conv_a304',
            'status': 'running', 'submitted': True, 'submitting': False,
            'cancel_event': late_cancel, 'stop_dispatched': False, 'stop_in_progress': False,
        }
        done = self.service._finish_task(
            task_id='t_a304_done', session=session, status='completed',
            reply_text='CONFIRMED_REPLY', reply_source='result_file',
            increment_turn=True, task_cancel=late_cancel, cwd=self.project,
        )
        self.assertTrue(done['ok'], done)
        self.assertEqual((done['status'], done['reply_text']), ('completed', 'CONFIRMED_REPLY'))
        self.assertEqual(self.db.get_dock_task('t_a304_done')['status'], 'completed')

        # 2. Submitted needs_approval where cancel_event fires right at _finish_if_blocked runs
        #    _stop_once outside dock.lock and finalizes finished_at (no 900s session lockup).
        self.driver.stop_conv_calls.clear()
        cancel_ev = threading.Event()
        orig_blocked = self.service._finish_if_blocked

        saw_unlocked = []

        def race_cancel_in_blocked(sess, res, finish_fn, **kwargs):
            if res.get('needs_approval'):
                saw_unlocked.append(not self.service._dispatch_lock.locked())
                cancel_ev.set()
            return orig_blocked(sess, res, finish_fn, **kwargs)

        self.driver.next_fast_submit_result = {
            'ok': False, 'submitted': True, 'needs_approval': True, 'error': 'needs_approval',
            'conversation_id': 'conv_a304b', 'url': 'https://gemini.google.com/app/conv_a304b',
        }
        with mock.patch.object(self.service, '_finish_if_blocked', side_effect=race_cancel_in_blocked):
            out = self.service.run_task(
                'race blocked cancel', cwd=str(self.project), new_chat=True, cancel_event=cancel_ev,
            )
        self.assertEqual(saw_unlocked, [True])
        self.assertEqual(out['status'], 'cancelled')
        self.assertEqual(self.driver.stop_conv_calls, ['conv_a304b'])
        self.assertTrue(out['finished_at'])
        self.assertTrue(self.db.get_dock_task(out['task_id'])['finished_at'])
        self.assertFalse(self.service._find_busy_session_task(out['session_id']))

    def test_a3_05_dock_info_redacts_url_and_strips_sample_buttons(self):
        raw_state = {
            'ok': True, 'alive': True, 'pid': 1234, 'has_doc': True, 'logged_in': False, 'needs_login': True,
            'url': 'https://user:secret@accounts.google.com/v3/signin/identifier?client_id=tok&email=alice@example.com#frag',
            'controls_summary': {
                'edits': 1, 'buttons': 14, 'hyperlinks': 2,
                'has_quill': False, 'has_new_chat': False, 'has_mode_picker': False,
                'has_ui_mode_toggle': False, 'has_account': True,
                'sample_buttons': ['Google Account: Alice <alice@example.com>', 'Private Sidebar Chat'],
                'extra_text': 'should_be_dropped',
            },
        }
        with mock.patch.object(self.driver, 'inspect_state', return_value=raw_state):
            info = self.service.dock_info()
        self.assertEqual(info['url'], 'https://accounts.google.com/v3/signin/identifier')
        self.assertNotIn('secret', info['url'])
        self.assertNotIn('client_id', info['url'])
        self.assertNotIn('alice@example.com', json.dumps(info, ensure_ascii=False))
        self.assertEqual(info['controls_summary'], {
            'edits': 1, 'buttons': 14, 'hyperlinks': 2,
            'has_quill': False, 'has_new_chat': False, 'has_mode_picker': False,
            'has_ui_mode_toggle': False, 'has_account': True,
        })

    def test_run_task_passes_deadline_to_temporary_primary_cloak_and_maps_timeout(self):
        seen_kwargs: list[dict] = []

        def fake_cloak(*, lease_seconds=None, deadline=None):
            seen_kwargs.append({'lease_seconds': lease_seconds, 'deadline': deadline})
            return nullcontext({'ok': False, 'cloaked': False, 'error': 'timed_out'})

        with mock.patch.object(self.driver, 'temporary_primary_cloak', side_effect=fake_cloak):
            res = self.service.run_task('cloak timeout', cwd=str(self.project), timeout=5.0, new_chat=True)
        self.assertEqual(len(seen_kwargs), 1)
        self.assertIsNotNone(seen_kwargs[0]['deadline'])
        self.assertEqual((res['status'], res['error_code']), ('timed_out', 'timed_out'))

    def test_a3_01_ensure_bus_worker_running_requires_pid_serializes_and_retries_after_transient_lock(self):
        fake_entry = self.app / 'gemini_bus' / 'run.py'
        fake_entry.parent.mkdir(parents=True, exist_ok=True)
        fake_entry.write_text('# stub\n', encoding='utf-8')

        # 1. Initial alive=True with empty meta (e.g. worker in icacls) must poll until valid PID appears.
        seq1 = iter([(True, {}), (True, {'pid': 61234, 'token': 'tok1'})])
        with (
            mock.patch.object(dock, 'worker_is_alive', side_effect=lambda *a, **kw: next(seq1)),
            mock.patch.object(dock, '_spawn_detached_win32') as spawn1,
            mock.patch.object(dock, 'time', wraps=time) as clock,
        ):
            clock.sleep.return_value = None
            ok1, err1 = dock.ensure_bus_worker_running(wait_seconds=1.0)
        self.assertTrue(ok1, err1)
        spawn1.assert_not_called()

        # 2. Transient lock holder (alive=True, no PID) releases lock -> alive drops to False -> retries spawn once.
        seq2 = iter([(True, {}), (False, {}), (True, {'pid': 61235, 'token': 'tok2'})])
        with (
            mock.patch.object(dock, 'worker_is_alive', side_effect=lambda *a, **kw: next(seq2)),
            mock.patch.object(dock, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(dock, '_spawn_detached_win32', return_value=61235) as spawn2,
            mock.patch.object(dock, 'time', wraps=time) as clock,
        ):
            clock.sleep.return_value = None
            ok2, err2 = dock.ensure_bus_worker_running(wait_seconds=1.0)
        self.assertTrue(ok2, err2)
        spawn2.assert_called_once()

        # 3. Concurrent in-process cold starts serialize via _WORKER_START_LOCK and spawn only once.
        in_spawn = threading.Event()
        release_spawn = threading.Event()
        worker_ready = threading.Event()

        def alive_conc(*args, **kwargs):
            return (True, {'pid': 61236, 'token': 'tok3'}) if worker_ready.is_set() else (False, {})

        def slow_spawn(*args, **kwargs):
            in_spawn.set()
            release_spawn.wait(3)
            worker_ready.set()
            return 61236

        with (
            mock.patch.object(dock, 'worker_is_alive', side_effect=alive_conc),
            mock.patch.object(dock, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(dock, '_spawn_detached_win32', side_effect=slow_spawn) as spawn3,
            mock.patch.object(dock, 'time', wraps=time) as clock,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            clock.sleep.return_value = None
            f1 = pool.submit(dock.ensure_bus_worker_running, 1.0)
            self.assertTrue(in_spawn.wait(3))
            f2 = pool.submit(dock.ensure_bus_worker_running, 1.0)
            release_spawn.set()
            self.assertEqual(f1.result(5), (True, ''))
            self.assertEqual(f2.result(5), (True, ''))
        spawn3.assert_called_once()

        # 4. Repeated BusBusy inside the retry loop must still honor wait_seconds/deadline (no busy-spin).
        with (
            cfg.single_instance_lock(cfg.LOCK_FILE, exclusive=True),
            mock.patch.object(dock, 'worker_is_alive', return_value=(False, {})),
            mock.patch.object(dock, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(dock, '_spawn_detached_win32') as spawn4,
        ):
            t0 = time.monotonic()
            ok4, err4 = dock.ensure_bus_worker_running(wait_seconds=0.05)
            elapsed4 = time.monotonic() - t0
        self.assertFalse(ok4)
        self.assertIn('未在等待时间内就绪', err4)
        self.assertLess(elapsed4, 1.0)
        spawn4.assert_not_called()

    def test_a3_02_url_redaction_across_sync_blocked_cancel_and_diagnose(self):
        # 1. _sync_session_identity strips query & fragment while preserving /u/1/app/<id>.
        sess = self.db.create_dock_session(dict(session_id='s_red', cwd=str(self.project)))
        self.service._sync_session_identity(
            sess,
            conv_id='abcdef123456',
            conv_url='https://gemini.google.com/u/1/app/abcdef123456?token=secret#frag',
        )
        saved_sess = self.db.get_dock_session('s_red')
        self.assertEqual(saved_sess['conversation_url'], 'https://gemini.google.com/u/1/app/abcdef123456')

        # 2. _finish_if_blocked redacts blocked_url and needs_approval error_message URL.
        self.driver.next_fast_submit_result = {
            'ok': False, 'error': 'window_blocked_by_approval',
            'blocked_url': 'https://user:pw@gemini.google.com/app/other111?secret=1#frag',
            'url': 'https://user:pw@gemini.google.com/app/other111?secret=1#frag',
            'approval_buttons': ['Allow'],
        }
        r_other = self.service.run_task('other tab redaction', cwd=str(self.project), new_chat=True)
        self.assertEqual(r_other['blocked_url'], 'https://gemini.google.com/app/other111')
        self.assertNotIn('secret', json.dumps(r_other, ensure_ascii=False))

        self.driver.next_fast_submit_result = {
            'ok': False, 'needs_approval': True, 'error': 'needs_approval',
            'url': 'https://user:pw@gemini.google.com/app/same222?oauth=tok#frag',
            'approval_buttons': ['允许'],
        }
        r_same = self.service.run_task('same tab redaction', cwd=str(self.project), new_chat=True)
        self.assertIn('https://gemini.google.com/app/same222', r_same['error_message'])
        self.assertNotIn('oauth=tok', r_same['error_message'])
        self.assertNotIn('#frag', r_same['error_message'])
        self.assertNotIn('user:pw', r_same['error_message'])

        # 3. _cancel_unconfirmed redacts top-level blocked_url and nested driver url/blocked_url without mutating input.
        raw_stop = {
            'ok': False, 'error': 'window_blocked_by_approval',
            'url': 'https://user:pw@gemini.google.com/app/u1?k=v#f',
            'blocked_url': 'https://user:pw@gemini.google.com/app/b1?tok=leak#f',
        }
        unconf = self.service._cancel_unconfirmed('t_red', raw_stop)
        self.assertEqual(unconf['blocked_url'], 'https://gemini.google.com/app/b1')
        self.assertEqual(unconf['driver']['blocked_url'], 'https://gemini.google.com/app/b1')
        self.assertEqual(unconf['driver']['url'], 'https://gemini.google.com/app/u1')
        self.assertIn('tok=leak', raw_stop['blocked_url'])

        # 4. diagnose_uia redacts raw url and whitelists/redacts doc_candidates (defense-in-depth).
        raw_diag = {
            'ok': True, 'alive': True, 'pid': 123, 'has_doc': True,
            'url': 'https://user:pw@gemini.google.com/app/diag1?q=secret#frag',
            'doc_candidates': [{
                'score': 100, 'offscreen': False, 'has_valid_bounds': True, 'url_kind': 'app',
                'url': 'https://user:pw@gemini.google.com/app/cand1?secret=2#h',
                'selected': True, 'leaked_extra': 'must_drop',
            }],
            'landmarks': {},
        }
        with mock.patch.object(self.driver, 'diagnose_uia', return_value=raw_diag):
            diag = self.service.diagnose_uia()
        self.assertEqual(diag['url'], 'https://gemini.google.com/app/diag1')
        self.assertEqual(diag['doc_candidates'], [{
            'score': 100, 'offscreen': False, 'has_valid_bounds': True, 'url_kind': 'app',
            'url': 'https://gemini.google.com/app/cand1', 'selected': True,
        }])

    def test_a3_03_wait_for_result_completed_stops_and_refreshes_on_concurrent_cancel(self):
        self.driver.on_fast_submit = lambda rec: rec['result_path'].write_text('DONE_ON_DISK\nDONE\n', encoding='utf-8')
        orig_commit = self.service._commit_reply
        other_db = self.enterContext(db.BusDB(self.db.path))
        raced = [False]

        def race_cancel_before_complete(task_id, **kwargs):
            if not raced[0]:
                raced[0] = True
                # A second connection wins the CAS immediately before the reply transaction.
                other_db.update_dock_task(
                    task_id, expected_status='running', status='cancelled', finished_at='',
                    error_code='cancelled', error_message='已按请求取消任务。',
                )
            return orig_commit(task_id, **kwargs)

        with mock.patch.object(self.service, '_commit_reply', side_effect=race_cancel_before_complete):
            res = self.service.run_task('complete cancel race', cwd=str(self.project), new_chat=True)
        self.assertTrue(raced[0])
        self.assertEqual(res['status'], 'cancelled')
        self.assertTrue(res['finished_at'])
        self.assertEqual(self.driver.stop_conv_calls, [res['conversation_id']])
        self.assertTrue(self.db.get_dock_task(res['task_id'])['finished_at'])
        self.assertFalse(self.service._find_busy_session_task(res['session_id']))

    def test_a3_04_create_dock_task_db_failure_returns_failed_not_cancelled(self):
        with mock.patch.object(self.db, 'create_dock_task', side_effect=sqlite3.OperationalError('database is locked')):
            res = self.service.run_task('db fail on create', cwd=str(self.project), new_chat=True)
        self.assertFalse(res['ok'])
        self.assertEqual(res['status'], 'failed')
        self.assertEqual(res['error_code'], 'driver_exception')
        self.assertIn('database is locked', res['error_message'])

    def test_followup_exception_during_submit_stops_known_conversation(self):
        self.db.create_dock_session(dict(session_id='resumed', conversation_id='known123', cwd=str(self.project)))
        with mock.patch.object(self.driver, 'fast_submit_task', side_effect=RuntimeError('lost response')):
            out = self.service.followup('resumed', 'send', wait=False)
        self.assertEqual((out['status'], out['error_code']), ('failed', 'driver_exception'))
        self.assertEqual(self.driver.stop_conv_calls, ['known123'])
        self.assertFalse(self.service._find_busy_session_task('resumed'))

    def test_submit_exception_with_inflight_cancel_waits_for_stop(self):
        self.db.create_dock_session(dict(session_id='resumed', conversation_id='known123', cwd=str(self.project)))
        created, entered = [], threading.Event()

        def raise_after_cancel(*args, cancel_event, **kwargs):
            entered.set()
            cancel_event.wait(4)
            raise RuntimeError('send outcome unknown')

        with (
            mock.patch.object(self.driver, 'fast_submit_task', side_effect=raise_after_cancel),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            run = pool.submit(self.service.followup, 'resumed', 'send', on_task_created=created.append)
            self.assertTrue(entered.wait(3))
            self.assertTrue(self.service.cancel_task(created[0])['stop_confirmed'])
            self.assertEqual(run.result(4)['status'], 'cancelled')
        self.assertEqual(self.driver.stop_conv_calls, ['known123'])
        self.assertTrue(self.db.get_dock_task(created[0])['finished_at'])

    def test_followup_mismatch_never_stops_target_or_leaves_unconfirmed_cancel(self):
        self.db.create_dock_session(dict(session_id='resumed', conversation_id='target123', cwd=str(self.project)))
        for cancel in ('none', 'event', 'task', 'driver_mismatch'):
            entered, release, event = threading.Event(), threading.Event(), threading.Event()
            created = []

            def mismatch(*args, **kwargs):
                entered.set()
                release.wait(4)
                if cancel == 'driver_mismatch':
                    return dict(ok=False, submitted=True, conversation_id='target123', error='conversation_switch_mismatch')
                return dict(ok=True, submitted=True, conversation_id='unrelated456')

            with (
                self.subTest(cancel=cancel),
                mock.patch.object(self.driver, 'fast_submit_task', side_effect=mismatch),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                run = pool.submit(self.service.followup, 'resumed', 'send', cancel_event=event,
                                  on_task_created=created.append, wait=False)
                try:
                    self.assertTrue(entered.wait(3))
                    if cancel == 'task':
                        stop = pool.submit(self.service.cancel_task, created[0])
                        self._wait_until(lambda: self.db.get_dock_task(created[0])['status'] == 'cancelled',
                                         'cancel did not race the submit')
                    if cancel in ('event', 'driver_mismatch'):
                        event.set()
                finally:
                    release.set()
                result = run.result(4)
                if cancel == 'task':
                    self.assertTrue(stop.result(4)['stop_confirmed'])
                expected = 'conversation_switch_mismatch' if cancel == 'none' else 'cancelled'
                self.assertEqual(result['error_code'], expected)
                self.assertTrue(self.db.get_dock_task(created[0])['finished_at'])
                self.assertFalse(self.service._find_busy_session_task('resumed'))
                self.assertEqual(self.db.get_dock_session('resumed')['conversation_id'], 'target123')
                self.assertFalse(self.driver.stop_conv_calls)

    def test_a3_07_followup_base_exception_during_submit_still_stops_generation(self):
        self.driver.on_fast_submit = lambda rec: rec['result_path'].write_text('TURN1_OK\nDONE\n', encoding='utf-8')
        first = self.service.run_task('turn 1', cwd=str(self.project), new_chat=True)
        self.assertTrue(first['ok'], first)
        conv_id = first['conversation_id']
        self.driver.on_fast_submit = None
        self.driver.stop_conv_calls.clear()

        created_tids: list[str] = []
        with (
            mock.patch.object(self.driver, 'fast_submit_task', side_effect=KeyboardInterrupt()),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.service.followup(first['session_id'], 'turn 2 interrupted', on_task_created=created_tids.append)
        self.assertEqual(self.driver.stop_conv_calls, [conv_id])
        self.assertEqual(len(created_tids), 1)
        self.assertEqual(self.db.get_dock_task(created_tids[0])['status'], 'interrupted')

    def test_mcp_task_status_surfaces_file_truncated_for_oversized_result(self):
        oversized = self.project / 'oversized_mcp_result.md'
        oversized.write_bytes(b'y' * dock.MAX_RESULT_BYTES + b'\nDONE\n')
        self.db.create_dock_session({'session_id': 's_mcp_big', 'cwd': str(self.project)})
        self.db.create_dock_task({
            'task_id': 't_mcp_big', 'session_id': 's_mcp_big', 'status': 'timed_out', 'error_code': 'timed_out',
            'cwd': str(self.project), 'result_path': str(oversized), 'finished_at': cfg.utc_now(),
        })
        srv = mcp.MCPServer(service=self.service)
        resp = srv._dispatch_tool('gemini_task_status', {'task_id': 't_mcp_big'})
        self.assertFalse(resp['isError'])
        payload = json.loads(resp['content'][0]['text'])
        self.assertEqual(payload['status'], 'timed_out')
        self.assertIs(payload.get('file_truncated'), True)
        self.assertIs(payload.get('result_has_done'), False)
        self.assertNotIn('result_bytes', payload)
