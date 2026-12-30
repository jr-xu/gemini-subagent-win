"""Isolated MCP stdio JSON-RPC 2.0 protocol, framing, concurrency, and launcher tests."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import unittest
from unittest import mock

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gemini_bus
import gemini_bus.cli as cli
import gemini_bus.config as cfg_mod
import gemini_bus.db as db_mod
import gemini_bus.dock as dock_mod
import gemini_bus.mcp_server as mcp_mod

from tests._helpers import (
    CMD, REPO_ROOT, FakeFastSubmitDriver, MCPCase, init_git_dir, seed_bus_db,
)


class _DummyServer:
    captured_svcs: list[dock_mod.GeminiDockService] = []

    def __init__(self, *, service, stdin=None, stdout=None):
        self.service = service
        self.stdin = stdin
        self.stdout = stdout
        self.captured_svcs.append(service)

    def serve_forever(self) -> int:
        return 0

    def shutdown_cleanup(self) -> None:
        pass


class TestMCPServer(MCPCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(os, 'fsync', lambda _fd: None))
        self.proj = self.tmp / 'demo_proj'
        init_git_dir(self.proj)
        (self.proj / 'README.md').write_text('# Demo\n', encoding='utf-8')
        seed_bus_db(self.state / 'bus.db')
        self.db = db_mod.BusDB(self.state / 'bus.db')
        self.db._conn.execute('PRAGMA synchronous = OFF')
        self.addCleanup(self.db.close)
        self.driver = FakeFastSubmitDriver()
        self.driver.on_fast_submit = lambda rec: rec['result_path'].write_text('FILE_REPLY_OK\nDONE\n', encoding='utf-8')
        self.cfg = cfg_mod.normalize_config()
        self.svc = dock_mod.GeminiDockService(db=self.db, driver=self.driver, cfg=self.cfg)
        orig_sync = dock_mod.sync_channel
        synced_channels: dict[tuple[str, tuple[tuple[str, object], ...]], object] = {}

        def cached_sync(channel, **kwargs):
            key = (os.path.normcase(os.path.abspath(str(channel))), tuple(sorted(kwargs.items())))
            if key in synced_channels and Path(channel).is_dir():
                return synced_channels[key]
            res = orig_sync(channel, **kwargs)
            synced_channels[key] = res
            return res

        self.enterContext(mock.patch.object(dock_mod, 'sync_channel', side_effect=cached_sync))

    def test_f02_stdio_refuses_unsafe_acl_without_stdout(self):
        for denied in (self.state, self.bus):
            stdout = io.TextIOWrapper(io.BytesIO(), encoding='utf-8', write_through=True)
            with (
                self.subTest(denied=denied),
                stdout,
                mock.patch('sys.stdout', stdout),
                mock.patch('sys.stderr', io.StringIO()) as err,
                mock.patch.object(cfg_mod, 'ensure_private_dir_acl', side_effect=lambda d: {'ok': d != denied}),
                mock.patch.object(mcp_mod, 'MCPServer', side_effect=AssertionError('MCP should not start')),
            ):
                self.assertEqual(mcp_mod.run_mcp_stdio(), 1)
                self.assertIn(str(denied), err.getvalue())
                self.assertIn('ACL', err.getvalue())
                self.assertEqual(stdout.buffer.getvalue(), b'')

    def test_run_mcp_stdio_tightens_broad_runtime_dir_acl_with_real_icacls(self):
        icacls = cfg_mod._system32_exe('icacls.exe')
        self.assertIsNotNone(icacls, 'Expected system icacls.exe on Windows')
        self.state.mkdir(parents=True, exist_ok=True)
        self.bus.mkdir(parents=True, exist_ok=True)
        grant = subprocess.run(
            [str(icacls), str(self.state), '/grant', '*S-1-1-0:(OI)(CI)M'],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(grant.returncode, 0, grant.stderr or grant.stdout)
        self.assertFalse(cfg_mod.check_dir_acl(self.state)['ok'])

        _DummyServer.captured_svcs.clear()
        svc = mock.Mock(spec=dock_mod.GeminiDockService)
        svc.db = mock.Mock()
        svc.has_active_primary_cloak.return_value = False
        svc.has_active_tasks.return_value = False
        svc.cancel_task.return_value = {'ok': True, 'status': 'idle', 'cancelled': False}
        with (
            mock.patch.object(mcp_mod, '_isolate_stdio', return_value=nullcontext((None, None))),
            mock.patch.object(mcp_mod, 'GeminiDockService', return_value=svc),
            mock.patch.object(mcp_mod, 'MCPServer', _DummyServer),
        ):
            rc = mcp_mod.run_mcp_stdio()
        self.assertEqual(rc, 0)
        self.assertTrue(cfg_mod.check_dir_acl(self.state)['ok'], cfg_mod.check_dir_acl(self.state))
        self.assertTrue(cfg_mod.check_dir_acl(self.bus)['ok'], cfg_mod.check_dir_acl(self.bus))

    def test_f04_shutdown_cancels_inflight_on_broken_pipe_and_eof_timeout(self):
        request = json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'wait'}},
        }).encode() + b'\n'
        for broken in (True, False):
            with self.subTest(broken_pipe=broken):
                started = threading.Event()
                cancelled = threading.Event()
                service = mock.Mock(spec=dock_mod.GeminiDockService)
                service.has_active_primary_cloak.return_value = False
                service.has_active_tasks.return_value = False

                def run_task(prompt, *, cancel_event, on_task_created, **kwargs):
                    on_task_created('in-flight')
                    started.set()
                    if cancel_event.wait(2):
                        cancelled.set()
                    return {'ok': False, 'status': 'cancelled'}

                def readline(_limit=-1):
                    if not stdin.tell():
                        return stdin.read()
                    self.assertTrue(started.wait(2))
                    if broken:
                        raise BrokenPipeError()
                    return b''

                service.run_task.side_effect = run_task
                stdin = io.BytesIO(request)
                server = mcp_mod.MCPServer(service=service, stdin=stdin, stdout=io.BytesIO(), stderr=io.StringIO())
                server._EOF_DRAIN_TIMEOUT = 0.02
                server._SHUTDOWN_CANCEL_TIMEOUT = 2
                with mock.patch.object(stdin, 'readline', side_effect=readline):
                    self.assertEqual(server.serve_forever(), 0)
                self.assertEqual(server._pipe_closed, broken)
                self.assertTrue(cancelled.is_set())
                self.assertFalse(server._inflight)
                service.cancel_task.assert_called_once_with('in-flight')
                service.emergency_uncloak.assert_called_once_with()

    def test_f56_broken_output_pipe_cancels_running_task_and_exits(self):
        self.driver.on_fast_submit = None
        with self._mcp_pipe(self.svc) as (srv, send, _, client_r, thread):
            send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                  'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'slow'}}})
            self.assertTrue(self.driver.wait_started.wait(3))
            tid = self.db.list_active_dock_tasks(statuses=('running',), include_unconfirmed_cancelled=False)[0]['task_id']
            client_r.close()
            with mock.patch.object(srv, '_cancel_inflight', wraps=srv._cancel_inflight) as cancel:
                send({'jsonrpc': '2.0', 'id': 2, 'method': 'ping'})
                self.assertTrue(self.driver.stop_called.wait(3))
                thread.join(4)
                self.assertFalse(thread.is_alive())
                cancel.assert_any_call()
            self.assertTrue(srv._pipe_closed)
            self.assertFalse(srv._inflight)
            self.assertEqual(self.db.get_dock_task(tid)['status'], 'cancelled')
            self.assertIn(('emergency_uncloak_primary', True), self.driver.calls)

    def test_f56_notification_before_task_creation_dispatches_cancel_once(self):
        entered, release, cancelled = threading.Event(), threading.Event(), threading.Event()
        service = mock.Mock(spec=dock_mod.GeminiDockService)
        service.has_active_primary_cloak.return_value = False
        service.has_active_tasks.return_value = False

        def delayed_run(prompt, *, on_task_created, **kwargs):
            entered.set()
            if release.wait(8):
                on_task_created('late-task')
            return {'ok': False, 'status': 'cancelled'}

        service.run_task.side_effect = delayed_run
        service.cancel_task.side_effect = lambda tid: cancelled.set()
        with self._mcp_pipe(service, release) as (srv, send, recv, _, _):
            with mock.patch.object(srv, '_spawn_cancel_worker', wraps=srv._spawn_cancel_worker) as spawn:
                send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                      'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'wait'}}})
                self.assertTrue(entered.wait(3))
                entry = srv._inflight[mcp_mod._req_key(1)]
                send({'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': 1}})
                self.assertTrue(entry['cancel_event'].wait(3))
                self.assertIsNone(entry['task_id'])
                spawn.assert_not_called()
                release.set()
                self.assertTrue(cancelled.wait(3))
                self._wait_until(lambda: not srv._inflight, 'Request did not drain')
                spawn.assert_called_once_with('late-task', req_id=1)
                service.cancel_task.assert_called_once_with('late-task')
                send({'jsonrpc': '2.0', 'id': 2, 'method': 'ping'})
                self.assertEqual(recv(), {'jsonrpc': '2.0', 'id': 2, 'result': {}})

    def test_f56_lsp_byte_lengths_truncation_and_bad_headers(self):
        def exchange(raw):
            out = io.BytesIO()
            srv = mcp_mod.MCPServer(service=self.svc, stdin=io.BytesIO(raw), stdout=out, stderr=io.StringIO())
            self.assertEqual(srv.serve_forever(), 0)
            return out.getvalue(), srv

        def frame(body):
            return f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii') + body

        text = json.dumps({'jsonrpc': '2.0', 'id': '测试🚀', 'method': 'ping'}, ensure_ascii=False)
        body = text.encode('utf-8')
        self.assertGreater(len(body), len(text))
        ok_raw, _ = exchange(frame(body))
        header, response = ok_raw.split(b'\r\n\r\n', 1)
        self.assertGreater(len(response), len(response.decode('utf-8')))
        self.assertEqual(header, f'Content-Length: {len(response)}'.encode('ascii'))
        self.assertEqual(json.loads(response), {'jsonrpc': '2.0', 'id': '测试🚀', 'result': {}})
        trunc_raw, _ = exchange(b'Content-Length: 500\r\n\r\n{"jsonrpc"')
        self.assertEqual(trunc_raw, b'')

        # Bad LSP framing with attached body + smuggled JSONL + trailing valid LSP frame
        # must emit one LSP -32700 and disconnect immediately without processing trailing bytes.
        smuggled = b'prefix\n{"jsonrpc":"2.0","id":999,"method":"ping"}\n'
        bad_frames = [
            ('non_digit', b'Content-Length: abc\r\n\r\n'),
            ('zero', b'Content-Length: 0\r\n\r\n'),
            ('negative', b'Content-Length: -5\r\n\r\n'),
            ('non_ascii', b'Content-Length: 4\xff0\r\n\r\n'),
            ('duplicate_length', b'Content-Length: 40\r\nContent-Length: 40\r\n\r\n'),
            ('missing_colon', b'Content-Length: 40\r\nBogusHeader\r\n\r\n'),
            ('space_before_colon', b'Content-Type: application/json\r\nContent-Length : 40\r\n\r\n'),
            ('leading_space_second_header', b'Content-Type: application/json\r\n  Content-Length: 40\r\n\r\n'),
        ]
        for label, bad_header in bad_frames:
            with self.subTest(case=label):
                raw = bad_header + smuggled + frame(body)
                out_bytes, srv = exchange(raw)
                self.assertTrue(srv._pipe_closed)
                first, rest = out_bytes.split(b'\r\n\r\n', 1)
                size = int(first.split(b':')[1])
                self.assertEqual(len(rest), size, f'Unexpected trailing output: {rest[size:]!r}')
                self.assertEqual(json.loads(rest)['error']['code'], -32700)

    def test_f56_invalid_notification_and_internal_error_leave_server_usable(self):
        messages = [
            {'id': 1, 'method': 'notifications/cancelled', 'params': {'requestId': 2}},
            {'id': 2, 'method': 'tools/call', 'params': {'name': 'gemini_list_sessions', 'arguments': {}}},
            {'id': 3, 'method': 'ping'},
        ]
        raw = b''.join(json.dumps(dict(jsonrpc='2.0', **msg)).encode() + b'\n' for msg in messages)
        out = io.BytesIO()
        srv = mcp_mod.MCPServer(service=self.svc, stdin=io.BytesIO(raw), stdout=out, stderr=io.StringIO())
        with mock.patch.object(self.svc, 'list_sessions', side_effect=RuntimeError('test failure')):
            self.assertEqual(srv.serve_forever(), 0)
        bad, failed, ping = map(json.loads, out.getvalue().splitlines())
        self.assertEqual((bad['id'], bad['error']['code']), (1, -32600))
        self.assertEqual((failed['id'], failed['error']['code']), (2, -32603))
        self.assertEqual(ping, {'jsonrpc': '2.0', 'id': 3, 'result': {}})

    def test_mcp_server_all_methods_all_6_tools_errors_and_framing(self):
        # Test both newline-delimited JSON-RPC AND Content-Length framing in-process
        def run_rpc_session(messages: list[dict | str], *, framing: str = 'jsonl') -> list[dict]:
            with self._mcp_pipe(self.svc, framing=framing) as (_, send, receive, _, _):
                for item in messages:
                    send(item)
                return [receive() for item in messages if isinstance(item, str) or 'id' in item]

        # 1. Core JSON-RPC + tools/list + dock_info + run_task + task_status (JSONL)
        with self._mcp_pipe(self.svc, framing='jsonl') as (_, send, receive, _, _):
            inputs = [
                {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26'}},
                {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'ping'},
                {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'},
                {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'gemini_dock_info', 'arguments': {}}},
                {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'Hello MCP', 'new_chat': True}}},
                # Error cases
                {'jsonrpc': '2.0', 'id': 8, 'method': 'tools/call', 'params': {'name': 'nonexistent_tool', 'arguments': {}}},
                {'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'hi', 'bogus_arg': 1}}},
                {'jsonrpc': '2.0', 'id': 10, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'hi', 'timeout': -5}}},
                {'jsonrpc': '2.0', 'id': 11, 'method': 'unknown/method'},
                '{not valid json',
            ]
            for item in inputs:
                send(item)
            resps = [receive() for item in inputs if isinstance(item, str) or 'id' in item]
            by_id = {r.get('id'): r for r in resps if 'id' in r and r['id'] is not None}
            run_payload = json.loads(by_id[5]['result']['content'][0]['text'])
            send({'jsonrpc': '2.0', 'id': 12, 'method': 'tools/call', 'params': {'name': 'gemini_task_status', 'arguments': {'task_id': run_payload['task_id'], 'wait_seconds': 5}}})
            done_first = json.loads(receive()['result']['content'][0]['text'])
            self.assertEqual((done_first['status'], done_first['turns']), ('completed', 1))

        # notifications/initialized produces NO response -> 10 responses for 11 inputs
        self.assertEqual(len(resps), 10)
        self.assertEqual(by_id[1]['result']['protocolVersion'], '2025-03-26')
        self.assertEqual(by_id[1]['result']['serverInfo']['version'], gemini_bus.__version__)
        self.assertEqual(by_id[2]['result'], {})
        tool_names = {t['name'] for t in by_id[3]['result']['tools']}
        self.assertEqual(tool_names, {
            'gemini_run_task',
            'gemini_followup',
            'gemini_task_status',
            'gemini_list_sessions',
            'gemini_dock_info',
            'gemini_cancel_task',
        })
        dock_info_payload = json.loads(by_id[4]['result']['content'][0]['text'])
        self.assertTrue(dock_info_payload['ok'])

        self.assertTrue(run_payload['ok'])
        self.assertEqual(run_payload['status'], 'running')
        self.assertFalse(by_id[5]['result']['isError'])
        sess_id = run_payload['session_id']
        task_id = run_payload['task_id']

        # After run_task completes, list_sessions & cancel_task (with explicit cancel_all=true) return deterministic results,
        # while empty arguments {} are rejected (-32602) to prevent accidental batch cancellation.
        post_resps = run_rpc_session([
            {'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call', 'params': {'name': 'gemini_list_sessions', 'arguments': {'limit': 5}}},
            {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'name': 'gemini_cancel_task', 'arguments': {'cancel_all': True}}},
            {'jsonrpc': '2.0', 'id': 71, 'method': 'tools/call', 'params': {'name': 'gemini_cancel_task', 'arguments': {}}},
        ], framing='jsonl')
        post_by_id = {r['id']: r for r in post_resps}
        list_payload = json.loads(post_by_id[6]['result']['content'][0]['text'])
        self.assertEqual(list_payload['count'], 1)
        cancel_payload = json.loads(post_by_id[7]['result']['content'][0]['text'])
        self.assertTrue(cancel_payload['ok'])
        self.assertEqual(post_by_id[71]['error']['code'], -32602)

        # Error codes
        self.assertEqual(by_id[8]['error']['code'], -32602)
        self.assertEqual(by_id[9]['error']['code'], -32602)
        self.assertEqual(by_id[10]['error']['code'], -32602)
        self.assertEqual(by_id[11]['error']['code'], -32601)
        parse_errs = [r for r in resps if r.get('id') is None and r.get('error', {}).get('code') == -32700]
        self.assertEqual(len(parse_errs), 1)

        # 2. Follow-up + task status over Content-Length framing (match responses by JSON-RPC id)
        with self._mcp_pipe(self.svc, framing='lsp') as (_, send, receive, _, _):
            send({'jsonrpc': '2.0', 'id': 20, 'method': 'tools/call', 'params': {'name': 'gemini_followup', 'arguments': {'session_id': sess_id, 'prompt': 'Follow-up via LSP'}}})
            fol_resp = receive()
            self.assertEqual(fol_resp['id'], 20)
            fol_payload = json.loads(fol_resp['result']['content'][0]['text'])
            self.assertTrue(fol_payload['ok'])
            self.assertEqual(fol_payload['session_id'], sess_id)
            self.assertEqual(fol_payload['status'], 'running')
            send({'jsonrpc': '2.0', 'id': 21, 'method': 'tools/call', 'params': {'name': 'gemini_task_status', 'arguments': {'task_id': fol_payload['task_id'], 'wait_seconds': 5}}})
            st_resp = receive()
            self.assertEqual(st_resp['id'], 21)
            st_payload = json.loads(st_resp['result']['content'][0]['text'])
            self.assertTrue(st_payload['found'])
            self.assertEqual((st_payload['status'], st_payload['turns']), ('completed', 2))

        # Exercise both write methods with the opposite framing too.
        for framing, name, args in (
            ('lsp', 'gemini_run_task', {'cwd': str(self.proj), 'prompt': 'Run over LSP'}),
            ('jsonl', 'gemini_followup', {'session_id': sess_id, 'prompt': 'Follow up over JSONL'}),
        ):
            with self._mcp_pipe(self.svc, framing=framing) as (_, send, receive, _, _):
                send({'jsonrpc': '2.0', 'id': 22, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}})
                response = receive()
                self.assertFalse(response['result']['isError'])
                dispatched = json.loads(response['result']['content'][0]['text'])
                self.assertEqual(dispatched['status'], 'running')
                send({'jsonrpc': '2.0', 'id': 23, 'method': 'tools/call', 'params': {'name': 'gemini_task_status', 'arguments': {'task_id': dispatched['task_id'], 'wait_seconds': 5}}})
                done = json.loads(receive()['result']['content'][0]['text'])
                self.assertEqual(done['status'], 'completed')

    def test_real_gemini_bus_mcp_cmd_subprocess_zero_stray_stdout(self):
        cmd_file = REPO_ROOT / 'gemini-subagent-mcp.cmd'
        self.assertTrue(cmd_file.is_file())
        env = os.environ.copy()
        py_link = self.tmp / 'python'
        self._mk_junction(py_link, Path(sys.executable).parent)
        env['PATH'] = os.pathsep.join((str(py_link), str(Path(CMD).parent)))
        requests = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'ping'},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'gemini_task_status', 'arguments': {'task_id': 'nonexistent-check-id'}}},
            {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {'name': 'invalid_tool_xyz', 'arguments': {}}},
        ]
        stdin_bytes = b''.join((json.dumps(r) + '\n').encode('utf-8') for r in requests)
        # Exercise a pristine copy first so any fallback to the install tree is
        # observable without reading the host worker's live state or channel.
        install = self.tmp / 'install'
        package = install / 'gemini_bus'
        package.mkdir(parents=True)
        for name in ('gemini-bus.cmd', 'gemini-subagent-mcp.cmd'):
            shutil.copyfile(REPO_ROOT / name, install / name)
        for source in (REPO_ROOT / 'gemini_bus').iterdir():
            if source.suffix in ('.py', '.cs'):
                shutil.copyfile(source, package / source.name)

        def launch(launcher, name):
            state = self.tmp / name / 'state'
            bus = self.tmp / name / 'bus'
            proc = subprocess.run(
                [CMD, '/d', '/c', str(launcher)], input=stdin_bytes, capture_output=True,
                env=dict(env, GEMINI_BUS_STATE_DIR=str(state), GEMINI_BUS_CENTRAL_DIR=str(bus)),
                cwd=launcher.parent, timeout=25.0, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((state / 'config.json').is_file())
            self.assertTrue((state / 'bus.db').is_file())
            self.assertTrue(bus.is_dir())
            return proc

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_probe = pool.submit(launch, install / cmd_file.name, 'probe')
            f_real = pool.submit(launch, cmd_file, 'real')
            f_probe.result(timeout=25.0)
            proc = f_real.result(timeout=25.0)
        self.assertFalse((install / 'state').exists())
        self.assertFalse((install / 'bus').exists())
        self.assertTrue(proc.stdout.startswith(b'{'), f'Stray stdout bytes detected: {proc.stdout[:120]!r}')
        lines = proc.stdout.decode('utf-8').splitlines()
        self.assertTrue(all(line.startswith('{') and line.endswith('}') for line in lines))
        self.assertEqual(len(lines), 5, f'Expected 5 responses (excluding notification), got {len(lines)}: {lines!r}')
        by_id = {reply['id']: reply for reply in map(json.loads, lines)}
        self.assertEqual(set(by_id), {1, 2, 3, 4, 5})
        self.assertEqual(by_id[1]['result']['serverInfo']['version'], gemini_bus.__version__)
        self.assertEqual(by_id[1]['result']['serverInfo']['name'], 'gemini-subagent')
        self.assertEqual(by_id[2]['result'], {})
        self.assertEqual(len(by_id[3]['result']['tools']), 6)
        self.assertTrue(by_id[4]['result']['isError'])
        self.assertEqual(by_id[5]['error']['code'], -32602)

    def test_wait_schema_defaults_and_strict_boolean_validation(self):
        service = mock.Mock(spec=dock_mod.GeminiDockService)
        server = mcp_mod.MCPServer(service=service)
        definitions = {t['name']: t for t in mcp_mod.TOOL_DEFINITIONS}
        # Write tools are strictly fast-return async (no 'wait' parameter).
        for name, fn, args in (
            ('gemini_run_task', service.run_task, dict(cwd=str(self.proj), prompt='task')),
            ('gemini_followup', service.followup, dict(session_id='one', prompt='followup')),
        ):
            schema = definitions[name]['inputSchema']
            self.assertNotIn('wait', schema['properties'])
            fn.return_value = dict(ok=True, status='running')
            bad_msg = dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(name=name, arguments={**args, 'wait': True}))
            self.assertEqual(server.handle_request(bad_msg)['error']['code'], -32602)
            fn.assert_not_called()
            ok_msg = dict(jsonrpc='2.0', id=2, method='tools/call', params=dict(name=name, arguments=args))
            self.assertFalse(server.handle_request(ok_msg)['result']['isError'])
            self.assertIs(fn.call_args.kwargs['wait'], False)

        # Read tool gemini_task_status owns bounded wait_seconds (0..165, default 0).
        st_schema = definitions['gemini_task_status']['inputSchema']
        self.assertNotIn('wait_seconds', st_schema['required'])
        wprop = st_schema['properties']['wait_seconds']
        self.assertEqual(wprop['type'], 'number')
        self.assertEqual(wprop['default'], 0)
        for invalid in (None, True, False, -1, -0.1, float('inf'), float('nan'), '10', [], {}):
            res = server.handle_request(dict(
                jsonrpc='2.0', id=3, method='tools/call',
                params=dict(name='gemini_task_status', arguments=dict(task_id='t1', wait_seconds=invalid)),
            ))
            self.assertEqual(res['error']['code'], -32602)
        service.get_task_status.return_value = dict(found=True, status='running', ok=True)
        service.wait_task_status.return_value = dict(found=True, status='completed', ok=True)
        self.assertFalse(server.handle_request(dict(
            jsonrpc='2.0', id=4, method='tools/call',
            params=dict(name='gemini_task_status', arguments=dict(task_id='t1', wait_seconds=0)),
        ))['result']['isError'])
        service.get_task_status.assert_called_once_with('t1')
        service.wait_task_status.assert_not_called()
        self.assertFalse(server.handle_request(dict(
            jsonrpc='2.0', id=5, method='tools/call',
            params=dict(name='gemini_task_status', arguments=dict(task_id='t1', wait_seconds=999)),
        ))['result']['isError'])
        self.assertEqual(service.wait_task_status.call_args.kwargs['wait_seconds'], mcp_mod.MCP_MAX_WAIT_SECONDS)
        for term in ('stop_confirmed', 'result.md', 'queued', 'running', 'needs_approval', 'unconfirmed cancelled'):
            self.assertIn(term, definitions['gemini_task_status']['description'])

    def test_async_mcp_detaches_finished_rpc_and_joins_watchers_on_eof(self):
        self.driver.on_fast_submit = None
        with self._mcp_pipe(self.svc) as (server, send, receive, _, _):
            def call(number, tool, **args):
                send(dict(jsonrpc='2.0', id=number, method='tools/call', params=dict(name=tool, arguments=args)))
                response = receive()
                self.assertEqual(response['id'], number)
                self.assertFalse(response['result']['isError'], response)
                return json.loads(response['result']['content'][0]['text'])

            first = call(1, 'gemini_run_task', prompt='first', cwd=str(self.proj))
            self.assertEqual(first['status'], 'running')
            self._wait_until(lambda: not server._inflight, 'submit RPC did not finish')
            send(dict(jsonrpc='2.0', method='notifications/cancelled', params=dict(requestId=1)))
            self.assertFalse(call(2, 'gemini_task_status', task_id=first['task_id'])['stop_confirmed'])
            Path(first['result_path']).write_bytes(b'complete\nDONE\n')
            done = call(3, 'gemini_task_status', task_id=first['task_id'], include_reply=True)
            self.assertEqual((done['reply_text'], done['turns'], done['stop_confirmed']), ('complete\nDONE', 1, True))
            self.assertFalse(self.driver.stop_conv_calls)
            follow = call(4, 'gemini_followup', prompt='next', session_id=first['session_id'])
            self.assertEqual((follow['status'], follow['turns']), ('running', 1))
            self.assertTrue(call(5, 'gemini_cancel_task', task_id=follow['task_id'])['stop_confirmed'])
            last = call(6, 'gemini_run_task', prompt='last', cwd=str(self.proj))
            self._wait_until(lambda: not server._inflight, 'last RPC did not finish')
            watcher = self.svc._watchers[last['task_id']]
        self.assertFalse(watcher.is_alive())
        self.assertFalse(self.svc.has_active_tasks())
        self.assertFalse(self.svc._watchers)
        self.assertEqual(self.driver.stop_conv_calls, [first['conversation_id'], last['conversation_id']])
        self.assertTrue(self.db.get_dock_task(last['task_id'])['finished_at'])

    def test_async_notification_during_fast_submit_still_cancels(self):
        entered, release = threading.Event(), threading.Event()

        def submit(record):
            entered.set()
            release.wait(5)

        self.driver.on_fast_submit = submit
        with self._mcp_pipe(self.svc, release) as (server, send, receive, _, _):
            send(dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(
                name='gemini_run_task', arguments=dict(prompt='slow submit', cwd=str(self.proj)),
            )))
            self.assertTrue(entered.wait(3))
            entry = server._inflight[mcp_mod._req_key(1)]
            send(dict(jsonrpc='2.0', method='notifications/cancelled', params=dict(requestId=1)))
            self.assertTrue(entry['cancel_event'].wait(2))
            release.set()
            self._wait_until(lambda: not server._inflight, 'cancelled submit did not drain')
            send(dict(jsonrpc='2.0', id=2, method='ping'))
            self.assertEqual(receive()['id'], 2)
            self.assertFalse(self.svc._watchers)
            status = self.svc.get_task_status(entry['task_id'])
            self.assertEqual((status['status'], status['stop_confirmed']), ('cancelled', True))
            self.assertEqual(self.driver.stop_conv_calls, [self.driver.fast_submits[0]['conv_id']])

    def test_mcp_requires_project_and_rejects_removed_options(self):
        server = mcp_mod.MCPServer(service=self.svc, stdin=io.BytesIO(), stdout=io.BytesIO(), stderr=io.StringIO())
        response = server.handle_request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        schemas = {tool['name']: tool['inputSchema'] for tool in response['result']['tools']}
        self.assertEqual(schemas['gemini_run_task']['required'], ['prompt', 'cwd'])
        for name in ('gemini_run_task', 'gemini_followup'):
            self.assertIs(schemas[name]['additionalProperties'], False)
            self.assertNotIn('mode', schemas[name]['properties'])
            self.assertNotIn('use_bus', schemas[name]['properties'])
            self.assertNotIn('wait', schemas[name]['properties'])
            required = {'cwd': str(self.proj)} if name == 'gemini_run_task' else {'session_id': 'sid'}
            for extra in ({}, {**required, 'mode': 'chat'}, {**required, 'mode': 'task'},
                          {**required, 'use_bus': True}, {**required, 'use_bus': False},
                          {**required, 'wait': True}, {**required, 'wait': False}):
                with self.subTest(name=name, extra=extra):
                    response = server.handle_request({
                        'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                        'params': {'name': name, 'arguments': {'prompt': 'hi', **extra}},
                    })
                    self.assertEqual(response['error']['code'], -32602)
        self.assertFalse(self.driver.calls)

    def test_lightweight_status_reconciles_disk_and_keeps_full_reply_available(self):
        server = mcp_mod.MCPServer(service=self.svc)
        text = '第一行\nsecond line\nDONE'
        path = self.proj / 'result.md'
        path.write_bytes(text.encode('utf-8'))
        self.db.create_dock_session(dict(session_id='session', cwd=str(self.proj)))
        self.db.create_dock_task(dict(task_id='pending', session_id='session', status='running',
                                      cwd=str(self.proj), result_path=str(path)))

        def status(**options):
            response = server.handle_request(dict(
                jsonrpc='2.0', id=1, method='tools/call',
                params=dict(name='gemini_task_status', arguments=dict(task_id='pending', **options)),
            ))
            self.assertFalse(response['result']['isError'], response)
            return json.loads(response['result']['content'][0]['text'])

        light = status()
        self.assertNotIn('reply_text', light)
        self.assertIs(light['reply_omitted'], True)
        self.assertEqual(light['reply_chars'], len(text))
        self.assertEqual((light['status'], light['ok'], light['turns']), ('completed', True, 1))
        self.assertEqual(light['summary'], '第一行 second line DONE')
        self.assertNotIn('reply_source', light)
        self.assertNotIn('mode', light)
        self.assertEqual(status(include_reply=False), light)
        self.assertFalse(self.svc._find_busy_session_task('session'))
        path.unlink()
        full = self.svc.get_task_status('pending')
        self.assertEqual(full['reply_text'], text)
        self.assertEqual(status(include_reply=True), full)

    def test_status_reconciliation_does_not_block_ping_or_cancel(self):
        path = self.proj / 'result.md'
        path.write_bytes(b'pending reply\nDONE\n')
        self.db.create_dock_task(dict(task_id='pending', status='queued', cwd=str(self.proj), result_path=str(path)))
        entered, release = threading.Event(), threading.Event()
        read = dock_mod._read_result_file_checked

        def slow_read(*args, **kwargs):
            entered.set()
            release.wait(8)
            return read(*args, **kwargs)

        with (
            mock.patch.object(dock_mod, '_read_result_file_checked', side_effect=slow_read),
            self._mcp_pipe(self.svc, release) as (_, send, receive, _, _),
        ):
            send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                'name': 'gemini_task_status', 'arguments': {'task_id': 'pending'},
            }})
            self.assertTrue(entered.wait(3))
            send({'jsonrpc': '2.0', 'id': 2, 'method': 'ping'})
            send({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
                'name': 'gemini_cancel_task', 'arguments': {'task_id': 'pending'},
            }})
            replies = {r['id']: r['result'] for r in (receive(3), receive(3))}
            self.assertEqual(replies[2], {})
            self.assertTrue(json.loads(replies[3]['content'][0]['text'])['stop_confirmed'])
            release.set()
            status = receive()
            self.assertEqual(status['id'], 1)
            self.assertEqual(json.loads(status['result']['content'][0]['text'])['status'], 'cancelled')

    def test_cancel_all_skips_finalized_local_entries_and_excludes_finished_extras(self):
        for mixed in (True, False):
            with self.subTest(mixed=mixed):
                server = mcp_mod.MCPServer(service=self.svc)
                self.svc._active_tasks.clear()
                ids = [f'{name}-{mixed}' for name in ('done', 'queued', 'draining')]
                for i, tid in enumerate(ids):
                    status = 'queued' if i == 1 else 'completed'
                    self.db.create_dock_task(dict(task_id=tid, status=status,
                                                  finished_at='' if i == 1 else cfg_mod.utc_now()))
                    entry = server._register_request(i, 'gemini_run_task', 'jsonl', threaded=True)
                    entry['task_id'] = tid
                    if i == 0 or (mixed and i == 1):
                        self.svc._active_tasks[tid] = dict(
                            task_id=tid, status=status, submitted=False, cancel_event=entry['cancel_event'],
                        )
                with mock.patch.object(self.svc, 'cancel_task', wraps=self.svc.cancel_task) as cancel:
                    result = server._cancel_server_tasks(None)
                expected = [mock.call('')] + ([] if mixed else [mock.call(ids[1])]) + [mock.call(ids[2])]
                self.assertEqual(cancel.call_args_list, expected)
                self.assertTrue(result['cancelled'])
                self.assertEqual(result['task_id'], ids[1])
                self.assertNotIn('task_ids', result)
                self.assertNotIn('finalized_task_ids', result)

    def test_mcp_nonblocking_cancel_and_protocol_hardening(self):
        # 1. Real pipe-backed concurrent MCP test:
        #    (a) gemini_run_task returns task_id immediately;
        #    (b) while gemini_task_status(wait_seconds=30) is long-polling, ping responds immediately;
        #    (c) notifications/cancelled on gemini_task_status stops ONLY waiting without killing the task;
        #    (d) explicit gemini_cancel_task cancels the running task.
        self.driver.on_fast_submit = None

        with self._mcp_pipe(self.svc) as (srv, send_line, recv_line, _, _):
            send_line({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}})
            init_resp = recv_line()
            self.assertEqual(init_resp['id'], 1)

            send_line({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'Long MCP task', 'new_chat': True}}})
            run_resp = recv_line()
            self.assertEqual(run_resp['id'], 2)
            task_id = json.loads(run_resp['result']['content'][0]['text'])['task_id']
            self.assertTrue(self.driver.wait_started.wait(timeout=3.0))

            # Long-poll status (id=30); while blocked, ping (id=3) MUST respond immediately!
            send_line({'jsonrpc': '2.0', 'id': 30, 'method': 'tools/call', 'params': {'name': 'gemini_task_status', 'arguments': {'task_id': task_id, 'wait_seconds': 30}}})
            self._wait_until(lambda: mcp_mod._req_key(30) in srv._inflight, 'status long-poll not registered')
            send_line({'jsonrpc': '2.0', 'id': 3, 'method': 'ping'})
            ping_resp = recv_line()
            self.assertEqual(ping_resp['id'], 3)
            self.assertEqual(ping_resp['result'], {})

            # Cancel the status wait via notifications/cancelled -> stops waiting ONLY; task stays running!
            send_line({'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': 30}})
            self._wait_until(lambda: mcp_mod._req_key(30) not in srv._inflight, 'status wait did not drain')
            self.assertFalse(self.driver.stop_called.is_set())
            self.assertEqual(self.db.get_dock_task(task_id)['status'], 'running')

            # Explicit gemini_cancel_task cancels the running task cleanly.
            send_line({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'gemini_cancel_task', 'arguments': {'task_id': task_id}}})
            cancel_resp = recv_line()
            self.assertEqual(cancel_resp['id'], 4)
            self.assertTrue(json.loads(cancel_resp['result']['content'][0]['text'])['stop_confirmed'])
            self.assertTrue(self.driver.stop_called.is_set())
            self.assertEqual(self.db.get_dock_task(task_id)['status'], 'cancelled')

        # 2. Content-Type-first LSP framing + NaN/invalid-id/limit<=0 validation
        body = json.dumps({'jsonrpc': '2.0', 'id': 50, 'method': 'ping'}).encode('utf-8')
        lsp_in = io.BytesIO(
            f'Content-Type: application/vscode-jsonrpc; charset=utf-8\r\nContent-Length: {len(body)}\r\n\r\n'.encode('ascii')
            + body
        )
        lsp_out = io.BytesIO()
        srv2 = mcp_mod.MCPServer(service=self.svc, stdin=lsp_in, stdout=lsp_out, stderr=io.StringIO())
        self.assertEqual(srv2.serve_forever(), 0)
        self.assertIn(b'"id":50', lsp_out.getvalue())

        bad_in = io.BytesIO(
            b'{"jsonrpc":"2.0","id":60,"method":"tools/call","params":{"name":"gemini_run_task","arguments":{"prompt":"x","timeout":NaN}}}\n'
            b'{"jsonrpc":"2.0","id":true,"method":"ping"}\n'
            b'{"jsonrpc":"2.0","id":61,"method":"tools/call","params":{"name":"gemini_list_sessions","arguments":{"limit":0}}}\n'
        )
        bad_out = io.BytesIO()
        srv3 = mcp_mod.MCPServer(service=self.svc, stdin=bad_in, stdout=bad_out, stderr=io.StringIO())
        self.assertEqual(srv3.serve_forever(), 0)
        bad_resps = [json.loads(ln) for ln in bad_out.getvalue().decode('utf-8').splitlines() if ln.strip()]
        codes = [r['error']['code'] for r in bad_resps]
        self.assertEqual(codes, [-32700, -32600, -32602])

    def test_mcp_stdio_registers_and_unregisters_exit_cleanup(self):
        _DummyServer.captured_svcs.clear()
        with (
            mock.patch.object(cfg_mod, 'ensure_private_dir_acl', return_value={'ok': True}),
            mock.patch.object(mcp_mod, 'MCPServer', _DummyServer),
            mock.patch.object(mcp_mod.atexit, 'register') as register,
            mock.patch.object(mcp_mod.atexit, 'unregister') as unregister,
        ):
            rc = mcp_mod.run_mcp_stdio()
        register.assert_called_once()
        unregister.assert_called_once_with(register.call_args.args[0])
        self.assertEqual(rc, 0)
        self.assertEqual(len(_DummyServer.captured_svcs), 1)
        self.assertFalse(_DummyServer.captured_svcs[0]._cfg_explicit)
        self.assertIsNone(_DummyServer.captured_svcs[0].db._conn)
        _DummyServer.captured_svcs[0].db.close()

    def test_mcp_cancelled_notification_type_safety_and_queued_only_cancel(self):
        # Deterministic gate holding active Request A (id=1) while testing:
        # (a) requestId: true and requestId: "1" do NOT cancel int id=1;
        # (b) cancelling queued Request B (id=2) cancels ONLY B and lets A complete cleanly!
        gate_a = threading.Event()
        a_entered_wait = threading.Event()

        def gated_submit(rec):
            a_entered_wait.set()
            if gate_a.wait(8):
                rec['result_path'].write_text('finished A\nDONE\n', encoding='utf-8')

        self.driver.on_fast_submit = gated_submit

        with self._mcp_pipe(self.svc, gate_a) as (srv, send_line, recv_line, _, _):
            # 1. Start active Request A with integer id=1
            send_line({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'Active Task A', 'new_chat': True}}})
            self.assertTrue(a_entered_wait.wait(timeout=3.0))

            # 2. Send notifications/cancelled with boolean true and string "1" — MUST NOT cancel id=1!
            send_line({'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': True}})
            send_line({'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': '1'}})
            send_line({'jsonrpc': '2.0', 'id': 90, 'method': 'ping'})
            ping90 = recv_line()
            self.assertEqual(ping90['id'], 90)
            self.assertFalse(srv._inflight[mcp_mod._req_key(1)]['cancel_event'].is_set())
            self.assertFalse(self.driver.stop_called.is_set())

            # 3. Queue Request B with integer id=2 behind active Request A
            send_line({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'Queued Task B', 'new_chat': True}}})
            queued = self._wait_until(
                lambda: self.svc.db.list_active_dock_tasks(
                    statuses=('queued',), include_unconfirmed_cancelled=False, limit=10,
                ),
                'B was never queued',
            )
            self.assertEqual(len(queued), 1)
            tid = queued[0]['task_id']
            send_line({'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': 2}})
            self._wait_until(lambda: self.db.get_dock_task(tid)['status'] == 'cancelled', 'B was not cancelled')
            self._wait_until(lambda: mcp_mod._req_key(2) not in srv._inflight, 'B did not drain')
            self.assertFalse(self.driver.stop_called.is_set(), 'Cancelling queued B must not stop active A')
            send_line({'jsonrpc': '2.0', 'id': 91, 'method': 'ping'})
            self.assertEqual(recv_line(), {'jsonrpc': '2.0', 'id': 91, 'result': {}})

            # 5. Release Request A and verify it submits cleanly and completes via watcher!
            gate_a.set()
            resp_a = recv_line()
            self.assertEqual(resp_a['id'], 1)
            self.assertFalse(resp_a['result']['isError'])
            payload_a = json.loads(resp_a['result']['content'][0]['text'])
            self.assertTrue(payload_a['ok'])
            self.assertEqual(payload_a['status'], 'running')
            send_line({'jsonrpc': '2.0', 'id': 92, 'method': 'tools/call', 'params': {'name': 'gemini_task_status', 'arguments': {'task_id': payload_a['task_id'], 'wait_seconds': 5}}})
            done_a = json.loads(recv_line()['result']['content'][0]['text'])
            self.assertEqual(done_a['status'], 'completed')

        self.assertEqual(len(self.driver.fast_submits), 1)
        self.assertIn('Active Task A', self.driver.fast_submits[0]['text'])

    def test_mcp_and_cli_model_schema_dispatch_and_db_migration(self):
        # 1. Idempotent DB migration on legacy schema missing `model` column
        legacy_db_path = self.tmp / 'legacy_bus.db'
        with closing(sqlite3.connect(str(legacy_db_path))) as conn:
            conn.execute(
                """
                CREATE TABLE dock_sessions (
                    session_id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    conversation_url TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    cwd TEXT NOT NULL DEFAULT '',
                    turns INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_task_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE dock_tasks (
                    task_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    cwd TEXT NOT NULL DEFAULT '',
                    prompt_path TEXT NOT NULL DEFAULT '',
                    result_path TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    reply_text TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "INSERT INTO dock_sessions (session_id, conversation_id, created_at, updated_at) VALUES ('s_old', 'c_old', '2026-01-01', '2026-01-01')"
            )
            conn.commit()
        migrated = self.enterContext(db_mod.BusDB(legacy_db_path))
        migrated2 = self.enterContext(db_mod.BusDB(legacy_db_path))  # idempotent re-init
        row_old = migrated2.get_dock_session('s_old')
        self.assertEqual(row_old['model'], 'neon')
        migrated.create_dock_task({'task_id': 't_mig', 'session_id': 's_old', 'status': 'completed', 'model': 'neon'})
        row_task = migrated.get_dock_task('t_mig')
        self.assertEqual((row_task['model'], row_task['host_commands'], row_task['request_id']), ('neon', 1, ''))

        # 2. MCP schema + dispatch forwarding model
        srv = mcp_mod.MCPServer(service=self.svc, stdin=io.BytesIO(), stdout=io.BytesIO(), stderr=io.StringIO())
        tools_resp = srv.handle_request({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        tools_by_name = {t['name']: t for t in tools_resp['result']['tools']}
        for tname in ('gemini_run_task', 'gemini_followup'):
            mprop = tools_by_name[tname]['inputSchema']['properties']['model']
            self.assertEqual(mprop['type'], 'string')
            self.assertEqual(mprop['enum'], ['neon', 'carbon', 'helium', 'auto'])
            self.assertIn('neon', mprop['description'].lower())
        model = tools_by_name['gemini_run_task']['inputSchema']['properties']['model']
        self.assertNotIn('default', model)
        self.assertIn('new conversations default to "neon"', model['description'].lower())
        self.assertRegex(model['description'].lower(), r'continuing .*session_id.*inherit the saved model')
        self.assertNotIn('default', tools_by_name['gemini_followup']['inputSchema']['properties']['model'])

        info_resp = srv.handle_request({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'gemini_dock_info', 'arguments': {}}})
        info_data = json.loads(info_resp['result']['content'][0]['text'])
        self.assertEqual(info_data['default_model'], 'neon')
        self.assertEqual(info_data['current_model'], 'neon')

        run_def = srv.handle_request({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'MCP default', 'new_chat': True}}})
        run_def_data = json.loads(run_def['result']['content'][0]['text'])
        self.assertTrue(run_def_data['ok'])
        self.assertEqual(run_def_data['model'], 'neon')

        run_ov = srv.handle_request({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'MCP carbon', 'new_chat': True, 'model': 'carbon'}}})
        run_ov_data = json.loads(run_ov['result']['content'][0]['text'])
        self.assertTrue(run_ov_data['ok'])
        self.assertEqual(run_ov_data['model'], 'carbon')
        self.svc.join_watchers(timeout=5)

        # The desktop picker may have changed since this session's last turn.
        self.driver.current_model = 'neon'
        resumed = srv.handle_request({
            'jsonrpc': '2.0', 'id': 'resume', 'method': 'tools/call',
            'params': {'name': 'gemini_run_task', 'arguments': {
                'session_id': run_ov_data['session_id'], 'prompt': 'Continue with saved model', 'cwd': str(self.proj),
            }},
        })
        saved = json.loads(resumed['result']['content'][0]['text'])
        self.assertTrue(saved['ok'], saved)
        self.assertEqual(saved['conversation_id'], run_ov_data['conversation_id'])
        self.assertEqual(saved['model'], 'carbon')
        self.assertEqual(self.driver.current_model, 'carbon')
        self.svc.join_watchers(timeout=5)

        fol_ov = srv.handle_request({'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {'name': 'gemini_followup', 'arguments': {'session_id': run_ov_data['session_id'], 'prompt': 'MCP followup helium', 'model': 'helium'}}})
        fol_ov_data = json.loads(fol_ov['result']['content'][0]['text'])
        self.assertTrue(fol_ov_data['ok'])
        self.assertEqual(fol_ov_data['model'], 'helium')
        self.svc.join_watchers(timeout=5)

        bad_mod = srv.handle_request({'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'Bad', 'model': 'bogus'}}})
        self.assertTrue(bad_mod['result']['isError'])
        self.assertEqual(json.loads(bad_mod['result']['content'][0]['text'])['error_code'], 'invalid_model')

        bad_type = srv.handle_request({'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'cwd': str(self.proj), 'prompt': 'Bad', 'model': 123}}})
        self.assertEqual(bad_type['error']['code'], -32602)

        # 3. CLI --model flag and text/JSON output for status, run, followup, sessions
        with mock.patch.object(cli, '_build_dock_service', return_value=self.svc):
            buf = io.StringIO()
            with mock.patch('sys.stdout', buf):
                self.assertEqual(cli.main(['dock', 'run', 'CLI carbon', '--cwd', str(self.proj), '--new-chat', '--model', 'carbon', '--json']), 0)
            cli_run = json.loads(buf.getvalue())
            self.assertEqual(cli_run['model'], 'carbon')

            buf = io.StringIO()
            with mock.patch('sys.stdout', buf):
                self.assertEqual(cli.main(['dock', 'followup', cli_run['session_id'], 'CLI helium', '--model', 'helium']), 0)
            self.assertIn('model=helium', buf.getvalue())

            buf = io.StringIO()
            with mock.patch('sys.stdout', buf):
                self.assertEqual(cli.main(['dock', 'status']), 0)
            status_txt = buf.getvalue()
            self.assertIn('current_model   : helium', status_txt)
            self.assertIn('default_model   : neon', status_txt)

            buf = io.StringIO()
            with mock.patch('sys.stdout', buf):
                self.assertEqual(cli.main(['dock', 'sessions']), 0)
            self.assertIn('model=helium', buf.getvalue())

            with mock.patch('sys.stderr', io.StringIO()):
                with self.assertRaises(SystemExit):
                    cli.main(['dock', 'run', 'Bad', '--cwd', str(self.proj), '--model', 'invalid'])

    def test_mcp_concurrent_stdio_out_of_order(self):
        drv = FakeFastSubmitDriver()
        svc = dock_mod.GeminiDockService(db=self.db, driver=drv, cfg=self.cfg)

        submits_seen: list[dict] = []
        both_submitted = threading.Event()

        def on_sub(rec: dict) -> None:
            submits_seen.append(rec)
            if len(submits_seen) >= 2:
                both_submitted.set()

        drv.on_fast_submit = on_sub
        with self._mcp_pipe(svc) as (srv, send_rpc, recv_rpc, _, _):
            send_rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'prompt': 'RPC A', 'cwd': str(self.proj), 'new_chat': True}}})
            send_rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'prompt': 'RPC B', 'cwd': str(self.proj), 'new_chat': True}}})
            r1, r2 = recv_rpc(), recv_rpc()
            by_id = {r1['id']: json.loads(r1['result']['content'][0]['text']), r2['id']: json.loads(r2['result']['content'][0]['text'])}
            self.assertTrue(both_submitted.wait(timeout=3.0))
            tid_a, tid_b = by_id[1]['task_id'], by_id[2]['task_id']

            # Long-poll both tasks concurrently and finish B FIRST to prove out-of-order read-wait completion!
            send_rpc({'jsonrpc': '2.0', 'id': 101, 'method': 'tools/call', 'params': {'name': 'gemini_task_status', 'arguments': {'task_id': tid_a, 'wait_seconds': 10, 'include_reply': True}}})
            send_rpc({'jsonrpc': '2.0', 'id': 102, 'method': 'tools/call', 'params': {'name': 'gemini_task_status', 'arguments': {'task_id': tid_b, 'wait_seconds': 10, 'include_reply': True}}})
            self._wait_until(
                lambda: mcp_mod._req_key(101) in srv._inflight and mcp_mod._req_key(102) in srv._inflight,
                'Expected both status long-polls in flight',
            )
            rec_a = next(r for r in submits_seen if 'RPC A' in r['text'])
            rec_b = next(r for r in submits_seen if 'RPC B' in r['text'])
            rec_b['result_path'].write_text('MCP_CONC_B\nDONE\n', encoding='utf-8')
            first_resp = recv_rpc()
            self.assertEqual(first_resp['id'], 102)
            p_b = json.loads(first_resp['result']['content'][0]['text'])
            self.assertTrue(p_b['ok'])
            self.assertNotIn('mode', p_b)
            self.assertNotIn('reply_source', p_b)
            self.assertEqual(p_b['model'], 'neon')
            self.assertEqual(p_b['reply_text'], 'MCP_CONC_B\nDONE')

            rec_a['result_path'].write_text('MCP_CONC_A\nDONE\n', encoding='utf-8')
            second_resp = recv_rpc()
            self.assertEqual(second_resp['id'], 101)
            p_a = json.loads(second_resp['result']['content'][0]['text'])
            self.assertTrue(p_a['ok'])
            self.assertNotIn('mode', p_a)
            self.assertNotIn('reply_source', p_a)
            self.assertEqual(p_a['model'], 'neon')
            self.assertEqual(p_a['reply_text'], 'MCP_CONC_A\nDONE')
            self.assertNotEqual(p_a['conversation_id'], p_b['conversation_id'])

    def test_mcp_cancel_and_notification_no_deadlock_during_submit(self):
        drv = FakeFastSubmitDriver()
        svc = dock_mod.GeminiDockService(db=self.db, driver=drv, cfg=self.cfg)

        submits: list[dict] = []
        entered = threading.Event()
        release = threading.Event()

        def on_submit(rec):
            submits.append(rec)
            if len(submits) == 3:
                entered.set()
                if release.wait(8):
                    rec['result_path'].write_text('done\nDONE\n', encoding='utf-8')

        drv.on_fast_submit = on_submit
        with self._mcp_pipe(svc, release) as (srv, send_rpc, recv_rpc_timeout, _, _):
            # 1. Start two concurrent fast-submit tasks (returns task_ids immediately while watchers run).
            send_rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'prompt': 'Fast A', 'cwd': str(self.proj), 'new_chat': True}}})
            tid_a = json.loads(recv_rpc_timeout(3.0)['result']['content'][0]['text'])['task_id']
            send_rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'gemini_run_task', 'arguments': {'prompt': 'Fast B', 'cwd': str(self.proj), 'new_chat': True}}})
            tid_b = json.loads(recv_rpc_timeout(3.0)['result']['content'][0]['text'])['task_id']

            # Long-poll both tasks while a third submission holds the dispatch lock.
            send_rpc({'jsonrpc': '2.0', 'id': 10, 'method': 'tools/call', 'params': {'name': 'gemini_task_status', 'arguments': {'task_id': tid_a, 'wait_seconds': 15}}})
            send_rpc({'jsonrpc': '2.0', 'id': 11, 'method': 'tools/call', 'params': {'name': 'gemini_task_status', 'arguments': {'task_id': tid_b, 'wait_seconds': 15}}})
            self._wait_until(
                lambda: mcp_mod._req_key(10) in srv._inflight and mcp_mod._req_key(11) in srv._inflight,
                'Expected both status long-polls active',
            )
            send_rpc({'jsonrpc': '2.0', 'id': 20, 'method': 'tools/call', 'params': {
                'name': 'gemini_run_task', 'arguments': {'prompt': 'Blocking submit', 'cwd': str(self.proj)},
            }})
            self.assertTrue(entered.wait(3))
            # Explicit cancel of task A + notification cancel of status wait id=11 (must NOT kill task B) + ping!
            send_rpc({'jsonrpc': '2.0', 'id': 30, 'method': 'tools/call', 'params': {'name': 'gemini_cancel_task', 'arguments': {'task_id': tid_a}}})
            send_rpc({'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': 11}})
            send_rpc({'jsonrpc': '2.0', 'id': 99, 'method': 'ping'})

            seen_ids: dict[int, dict] = {}
            while 99 not in seen_ids:
                resp = recv_rpc_timeout(2.0)
                self.assertNotIn(resp['id'], seen_ids)
                seen_ids[resp['id']] = resp
            self.assertEqual(seen_ids[99]['result'], {})

            release.set()
            expected = {10, 20, 30, 99}
            while not expected.issubset(seen_ids):
                resp = recv_rpc_timeout(5.0)
                self.assertNotIn(resp['id'], seen_ids)
                seen_ids[resp['id']] = resp
            self.assertEqual(json.loads(seen_ids[10]['result']['content'][0]['text'])['status'], 'cancelled')
            self.assertEqual(json.loads(seen_ids[20]['result']['content'][0]['text'])['status'], 'running')
            self.assertTrue(json.loads(seen_ids[30]['result']['content'][0]['text'])['ok'])
            # Cancelling status long-poll id=11 must leave task B running untouched!
            self.assertEqual(self.db.get_dock_task(tid_b)['status'], 'running')
            self._wait_until(lambda: not srv._inflight, 'MCP requests did not drain')
            send_rpc({'jsonrpc': '2.0', 'id': 100, 'method': 'ping'})
            sentinel = recv_rpc_timeout()
            seen_ids[sentinel['id']] = sentinel
            self.assertNotIn(11, seen_ids)
            self.assertEqual(set(seen_ids), expected | {100})
            self.assertEqual(sentinel, {'jsonrpc': '2.0', 'id': 100, 'result': {}})

    def test_mcp_launcher_refuses_old_python_without_stdout(self):
        # Probe the launcher's real version check and a uv tree containing only a pre-3.11 candidate.
        launcher = (REPO_ROOT / 'gemini-bus.cmd').read_text(encoding='ascii')
        check = re.search(r'-I -B -c "([^"]*sys\.version_info[^"]*)"', launcher)
        self.assertIsNotNone(check)
        probe = subprocess.run(
            [sys.executable, '-I', '-B', '-c', 'import sys; sys.version_info = (3, 10, 13); ' + check[1]],
            cwd=self.tmp, capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual((probe.returncode, probe.stdout, probe.stderr), (1, b'', b''))
        appdata = self.tmp / 'appdata-old'
        old = appdata / 'uv/python/cpython-3.10.13-windows-x86_64-none'
        old.parent.mkdir(parents=True)
        self._mk_junction(old, Path(sys.executable).parent)
        env_old = dict(os.environ)
        env_old['APPDATA'] = str(appdata)
        env_old['GEMINI_BUS_STATE_DIR'] = str(self.tmp / 'mcp_sub_state')
        env_old['GEMINI_BUS_CENTRAL_DIR'] = str(self.tmp / 'mcp_sub_bus')
        env_old['PATH'] = str(Path(CMD).parent)
        proc_old = subprocess.run(
            [CMD, '/d', '/c', str(REPO_ROOT / 'gemini-subagent-mcp.cmd')],
            input=b'', capture_output=True, env=env_old, cwd=str(REPO_ROOT),
            timeout=15.0, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(proc_old.returncode, 1)
        self.assertEqual(proc_old.stdout, b'', f'Expected zero stdout when Python < 3.11, got {proc_old.stdout!r}')
        self.assertIn(b'Python 3.11+', proc_old.stderr)

    def test_list_tools_byte_budget_and_p1_p2_b_schema_validation(self):
        payload = json.dumps({'tools': mcp_mod.TOOL_DEFINITIONS}, ensure_ascii=False).encode('utf-8')
        self.assertLessEqual(len(payload), 4000, f'ListToolsResult too large: {len(payload)} bytes')
        service = mock.Mock(spec=dock_mod.GeminiDockService)
        server = mcp_mod.MCPServer(service=service)
        for name, fn, base_args in (
            ('gemini_run_task', service.run_task, dict(cwd=str(self.proj), prompt='task')),
            ('gemini_followup', service.followup, dict(session_id='sid', prompt='next')),
        ):
            fn.return_value = dict(ok=True, status='completed')
            for invalid_hc in (None, 0, 1, 'false', []):
                res = server.handle_request(dict(
                    jsonrpc='2.0', id=1, method='tools/call',
                    params=dict(name=name, arguments={**base_args, 'host_commands': invalid_hc}),
                ))
                self.assertEqual(res['error']['code'], -32602)
            for invalid_req in (None, '', '   ', 123, []):
                res = server.handle_request(dict(
                    jsonrpc='2.0', id=2, method='tools/call',
                    params=dict(name=name, arguments={**base_args, 'request_id': invalid_req}),
                ))
                self.assertEqual(res['error']['code'], -32602)
            fn.assert_not_called()
            # Write tools always pass wait=False (fast-return) with host_commands & request_id.
            res_fast = server.handle_request(dict(
                jsonrpc='2.0', id=3, method='tools/call',
                params=dict(name=name, arguments={**base_args, 'host_commands': False, 'request_id': 'req-1'}),
            ))
            self.assertFalse(res_fast['result']['isError'])
            self.assertIs(fn.call_args.kwargs['host_commands'], False)
            self.assertEqual(fn.call_args.kwargs['request_id'], 'req-1')
            self.assertIs(fn.call_args.kwargs['wait'], False)
            self.assertNotIn('sync_wait_cap', fn.call_args.kwargs)


if __name__ == '__main__':
    unittest.main()
