"""Isolated Windows file queue, worker, executor and Job Object integration tests."""
from __future__ import annotations

import _winapi
from concurrent.futures import ThreadPoolExecutor
import contextlib
import ctypes
from ctypes import wintypes
import datetime as dt
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gemini_bus
import gemini_bus.cli as cli
import gemini_bus.config as cfg_mod
import gemini_bus.db as db_mod
import gemini_bus.executor as exec_mod
import gemini_bus.logs as logs_mod
import gemini_bus.notify as notify_mod
import gemini_bus.shims as shims_mod
import gemini_bus.startup as startup_mod
import gemini_bus.worker as worker_mod

from tests._helpers import CMD, PS5, REPO_ROOT, IsolatedBusTestCase, init_git_dir, make_task_row

_REAL_SLEEP = time.sleep


class _FastStopEvent(threading.Event):
    """Keep real BusWorker poll loops responsive in tests without altering production backoff."""

    def wait(self, timeout=None):
        if timeout is not None and timeout > 0.003:
            timeout = 0.003
        return super().wait(timeout)


class TestGeminiBusWinEndToEnd(IsolatedBusTestCase):
    _host_tools: dict | None = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Probe host tools once for real via cfg_mod.detect_tools; worker tests reuse the real result.
        cls._host_tools = cfg_mod.detect_tools(registry_path=[])

    def setUp(self):
        super().setUp()
        if type(self)._host_tools is None:
            type(self)._host_tools = cfg_mod.detect_tools(registry_path=[])
        # Keep real time.monotonic() and real processes, only tighten executor poll sleep granularity.
        exec_clock = self.enterContext(mock.patch.object(exec_mod, 'time', wraps=time))
        exec_clock.sleep.side_effect = lambda s: _REAL_SLEEP(min(s, 0.002))
        self.enterContext(mock.patch.object(worker_mod, 'detect_tools', side_effect=lambda *a, **kw: dict(self._host_tools)))
        # Real os.fsync durability is exercised in tests/test_config_security.py; skip SSD flush on throwaway temp files here.
        self.enterContext(mock.patch.object(os, 'fsync'))
        self.proj_a = self.tmp / 'proj_a'
        self.proj_b = self.tmp / 'proj_b'
        for d in (self.proj_a, self.proj_b):
            d.mkdir()
        (self.proj_a / 'README.md').write_text('# Alpha\n', encoding='utf-8')
        (self.proj_b / 'README.md').write_text('# Beta\n', encoding='utf-8')
        # Keep these independent workspaces even when the temp tree is inside a Git checkout.
        init_git_dir(self.proj_a)
        init_git_dir(self.proj_b)

        self.bw: worker_mod.BusWorker | None = None
        self._bw_thread: threading.Thread | None = None

    def tearDown(self):
        self._stop_worker(timeout=5.0)
        super().tearDown()

    def _new_worker(self):
        worker = worker_mod.BusWorker()
        worker._stop_event = _FastStopEvent()
        self.addCleanup(worker.db.close)
        return worker

    @staticmethod
    def _start_worker_background(bw: worker_mod.BusWorker) -> threading.Thread:
        try:
            bw._ensure_private_dirs_acl()
            bw._reload_channels(force=True)
            bw.recover_on_start()
            bw._publish_state(alive=True)
            thread = threading.Thread(target=bw._loop, name='gemini-bus-worker', daemon=True)
            thread.start()
            return thread
        except BaseException:
            if not bw._has_live_threads():
                bw.db.close()
            raise

    def _stop_worker(self, timeout: float = 5.0) -> None:
        if self.bw is None:
            return
        bw, thread = self.bw, self._bw_thread
        self.bw = self._bw_thread = None
        bw._stop_event.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        bw.stop(timeout=timeout)

    def _start_worker(self, overrides: dict | None = None, *, verify_real_acl: bool = False) -> worker_mod.BusWorker:
        if overrides:
            cfg = cfg_mod.normalize_config(overrides)
            cfg_mod.save_config(cfg)
        self.bw = worker_mod.BusWorker()
        self.bw._stop_event = _FastStopEvent()
        if verify_real_acl:
            self._bw_thread = self._start_worker_background(self.bw)
        else:
            # Real icacls.exe enforcement is verified in test_config_security.py,
            # test_f02_worker_fails_closed_on_unsafe_runtime_dirs, test_crash_recovery, and test_zero_codex.
            with mock.patch.object(self.bw, '_ensure_private_dirs_acl'):
                self._bw_thread = self._start_worker_background(self.bw)
        return self.bw

    def _doctor(self, *args, unsafe_bus=False):
        def check_acl(d):
            ok = not (unsafe_bus and d == self.bus)
            return {'ok': ok, 'path': str(d), 'warnings': [] if ok else ['unsafe bus'],
                    'remediation': f'icacls "{d}"'}

        with (
            mock.patch.object(cli, 'check_dir_acl', side_effect=check_acl) as check,
            mock.patch.object(cfg_mod, 'check_app_root_acl', side_effect=check_acl),
            mock.patch('sys.stdout', io.StringIO()) as out,
        ):
            rc = cli.main(['doctor', '--json', *args])
        self.assertCountEqual(check.call_args_list, [mock.call(self.state), mock.call(self.bus)])
        report = json.loads(out.getvalue())
        self.assertTrue(report['db_ok'])
        self.assertTrue(report['state_acl_ok'])
        self.assertEqual(report['bus_acl_ok'], not unsafe_bus)
        self.assertEqual(report['acl_ok'], not unsafe_bus)
        self.assertIn(str(self.bus), report['bus_acl_remediation'])
        self.assertEqual(report['gemini_dock']['mcp_config_file'], str(self.tmp / 'mcp_config.json'))
        return rc, report

    def _assert_quarantined(self, channel: Path, task_id: str):
        reply = cfg_mod.load_json(channel / 'out' / f'{task_id}.json')
        self.assertEqual(reply['status'], 'rejected')
        self.assertEqual(reply['error'], 'preexisting_request_quarantined')
        self.assertFalse((channel / 'in' / f'{task_id}.json').exists())
        moved = list((channel / 'quarantined-in').glob(f'{task_id}-*.json'))
        self.assertEqual(len(moved), 1)
        self.assertEqual(cfg_mod.load_json(moved[0])['id'], task_id)

    def _wait_json(self, path, ready=lambda data: True):
        deadline = time.monotonic() + 15
        data = None
        while time.monotonic() < deadline:
            try:
                data = cfg_mod.load_json(path)
            except (FileNotFoundError, PermissionError):
                pass
            except ValueError as exc:
                if not str(exc).startswith('文件在读取时发生变化'):
                    raise
            else:
                if ready(data):
                    return data
            time.sleep(0.003)
        self.fail(f'Timed out waiting for {path}: {data!r}')

    def _submit(self, tid, *, channel=None, cwd=None, **payload):
        channel = channel or self.bus
        req_path = channel / 'in' / f'{tid}.json'
        if self.bw is not None and req_path.exists():
            deadline = time.monotonic() + 5.0
            while req_path.exists() and time.monotonic() < deadline:
                time.sleep(0.002)
        cfg_mod.atomic_write(req_path, {
            'id': tid, 'cwd': str(self.proj_a if cwd is None else cwd), **payload,
        })

    def _receipt(self, tid, channel=None):
        return self._wait_json((channel or self.bus) / 'out' / f'{tid}.json',
                               lambda r: r['status'] not in ('pending', 'running'))

    def _run_request(self, tid, *, channel=None, **payload):
        channel = channel or self.bus
        self._submit(tid, channel=channel, **payload)
        res = self._receipt(tid, channel)
        # Wait for worker._consume() to unlink in/<tid>.json after publishing out/<tid>.json
        # (replays publish before unlinking, so immediate same-name resubmission can otherwise race).
        req_path = channel / 'in' / f'{tid}.json'
        deadline = time.monotonic() + 5.0
        while req_path.exists() and time.monotonic() < deadline:
            time.sleep(0.002)
        return res

    def _cancel(self, tid):
        cfg_mod.atomic_write(self.bus / 'in' / f'cancel-{tid}.json', {'action': 'cancel', 'id': tid})
        ack = self._wait_json(self.bus / 'out' / f'cancel-{tid}.json')
        self.assertEqual((ack['action'], ack['target_id']), ('cancel', tid))
        self.assertIn(ack['status'], ('cancelling', 'cancelled'))
        return self._receipt(tid)

    def _ingest(self, bw, name, **payload):
        path = self.bus / 'in' / f'{name}.json'
        cfg_mod.atomic_write(path, {'cwd': str(self.proj_a), **payload})
        self.assertTrue(bw._ingest_request(self.bus, path))
        return bw.db.get(name)

    def _cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = cli.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_quarantine_preexisting_requests_is_project_only_and_can_suppress_receipts(self):
        channel = self.proj_a / '.gemini-bus'
        for directory in (channel, self.bus):
            (directory / 'in').mkdir(parents=True)
            self._submit('old', channel=directory, cmd='echo never')
        pending = channel / 'in/.tmp-pending.json'
        pending.write_bytes(b'partial')
        self.assertEqual(shims_mod.quarantine_preexisting_requests(self.bus), 0)
        self.assertTrue((self.bus / 'in/old.json').is_file())
        self.assertEqual(shims_mod.quarantine_preexisting_requests(channel, write_receipts=False), 1)
        self.assertFalse((channel / 'in/old.json').exists())
        self.assertFalse((channel / 'out/old.json').exists())
        self.assertEqual(len(list((channel / 'quarantined-in').glob('old-*.json'))), 1)
        self.assertEqual(shims_mod.quarantine_preexisting_requests(channel), 0)
        self.assertEqual(pending.read_bytes(), b'partial')

    def test_worker_quarantines_preexisting_requests_even_with_forged_project_state(self):
        channel = self.proj_a / '.gemini-bus'
        shims_mod.sync_channel(channel)
        cfg_mod.atomic_write(channel / 'state.json', {'worker_alive': True})
        self._submit('forged', channel=channel, cmd='echo never')
        self._start_worker({'attached_projects': [str(self.proj_a)]})
        self._assert_quarantined(channel, 'forged')
        self.assertIsNone(self.bw.db.get('forged'))
        self.assertIn('.gemini-bus/', (self.proj_a / '.git/info/exclude').read_text(encoding='utf-8'))

    def test_f02_worker_fails_closed_on_unsafe_runtime_dirs(self):
        for denied in (self.state, self.bus):
            with (
                self.subTest(denied=denied),
                mock.patch.object(cfg_mod, 'ensure_private_dir_acl', side_effect=lambda d: {'ok': d != denied}),
                mock.patch.object(worker_mod.BusWorker, '_loop', side_effect=AssertionError('worker started')),
                mock.patch('sys.stderr', io.StringIO()) as err,
            ):
                worker = self._new_worker()
                with self.assertRaises(PermissionError):
                    worker.run_forever()
                self.assertIsNone(worker.db._conn)
                self.assertEqual(cli.cmd_worker(None), 1)
                self.assertIn(str(denied), err.getvalue())
                self.assertIn('worker_start', cfg_mod.WORKER_LOG.read_text(encoding='utf-8'))

    def test_worker_closes_db_on_startup_interrupt_and_logs_unexpected_failure(self):
        worker = self._new_worker()
        with mock.patch.object(worker, '_ensure_private_dirs_acl', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                worker.run_forever()
        self.assertIsNone(worker.db._conn)
        with mock.patch.object(cli, 'BusWorker', side_effect=RuntimeError('startup error')):
            self.assertEqual(self._cli('worker')[0], 1)
        self.assertIn('startup error', cfg_mod.WORKER_LOG.read_text(encoding='utf-8'))

    def test_f05_powershell_ast_has_no_injected_commands(self):
        scripts = [
            notify_mod.STATIC_NOTIFICATION_SCRIPT,
            exec_mod._PS_SCRIPT_WRAPPER,
        ]
        # Transport the source as data so the outer parser cannot interpret the quotes.
        parser = r'''
            $ErrorActionPreference = 'Stop'
            if ($PSVersionTable.PSVersion.ToString(2) -ne '5.1') { throw 'Expected PS 5.1' }
            foreach ($src in (ConvertFrom-Json $env:TEST_SCRIPTS)) {
                $tokens = $errors = $null
                $ast = [System.Management.Automation.Language.Parser]::ParseInput($src, [ref]$tokens, [ref]$errors)
                $found = $ast.FindAll({
                    param($n)
                    $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Write-Output'
                }, $true)
                Write-Host "$($errors.Count),$($found.Count)"
            }
        '''
        proc = subprocess.run(
            [PS5, '-NoProfile', '-NonInteractive', '-Command', parser],
            env={**os.environ, 'TEST_SCRIPTS': json.dumps(scripts)}, cwd=self.tmp,
            capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [b'0,0'] * len(scripts))

    def test_f05_notification_uses_static_script_and_env(self):
        with (
            mock.patch.dict(os.environ, SECRET_TOKEN='test-only', OTHER_KEY='test-only'),
            mock.patch.object(notify_mod.threading, 'Thread') as thread,
            mock.patch.object(notify_mod.subprocess, 'run') as run,
        ):
            notify_mod.send_completion_notification('task_marker', 'completed', str(self.proj_a), 2.0)
            thread.return_value.start.assert_called_once()
            thread.call_args.kwargs['target']()
        run.assert_called_once()
        argv = run.call_args.args[0]
        env = run.call_args.kwargs['env']
        self.assertNotIn('SECRET_TOKEN', env)
        self.assertNotIn('OTHER_KEY', env)
        for key in ('SYSTEMROOT', 'TEMP', 'PATH'):
            self.assertEqual(env[key], os.environ[key])
        self.assertEqual(run.call_args.kwargs['timeout'], 8)
        self.assertRegex(argv[-1], r'\bStart-Sleep -Milliseconds 3000\b')
        self.assertNotRegex(argv[-1], r'\bStart-Sleep -Milliseconds 300\b')
        self.assertEqual(argv[-1], notify_mod.STATIC_NOTIFICATION_SCRIPT)
        for key, marker in [('GEMINI_NOTIFY_TITLE', self.proj_a.name), ('GEMINI_NOTIFY_BODY', 'task_marker')]:
            self.assertIn(marker, env[key])
            self.assertNotIn(marker, ' '.join(argv))
            self.assertIn(f'$env:{key}', argv[-1])

    def test_f05_powershell_executes_quoted_script_path_literally(self):
        folder = self.tmp / 'p\u2019+$(Write-Output PWNED)+\u2018'
        folder.mkdir()
        script = folder / 'quoted.ps1'
        script.write_text('Write-Output "SAFE"; exit 7', encoding='ascii')
        row = {
            'kind': 'script', 'engine': 'powershell', 'cwd': str(self.proj_a),
            'env_json': json.dumps({'gemini_bus_script_file': 'decoy.ps1'}),
        }
        with mock.patch.dict(os.environ, {'PATH': '', 'ProgramFiles': str(self.tmp)}):
            argv, env = exec_mod.build_argv(row, script, registry_path=[])
        self.assertEqual(Path(argv[0]), Path(PS5))
        self.assertEqual(argv[-1], exec_mod._PS_SCRIPT_WRAPPER)
        self.assertEqual([k for k in env if k.lower() == 'gemini_bus_script_file'], ['GEMINI_BUS_SCRIPT_FILE'])
        self.assertEqual(env['GEMINI_BUS_SCRIPT_FILE'], str(script))
        proc = subprocess.run(argv, env=env, cwd=self.proj_a, capture_output=True, timeout=10,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertEqual(proc.stdout.strip(), b'SAFE')
        self.assertNotIn(b'PWNED', proc.stdout + proc.stderr)

    def test_f09_project_channel_confines_cwd_cancel_and_state(self):
        projects = [str(self.proj_a), str(self.proj_b)]
        cfg_mod.save_config({'attached_projects': projects})
        worker = self._new_worker()
        worker._reload_channels(force=True)
        a, b = self.proj_a / '.gemini-bus', self.proj_b / '.gemini-bus'

        def ingest(channel, name, **payload):
            request = channel / 'in' / f'{name}.json'
            cfg_mod.atomic_write(request, payload)
            self.assertTrue(worker._ingest_request(channel, request))

        # Ingest synchronously to keep both owners' tasks pending throughout the cancel check.
        ingest(a, 'task-a', cwd=str(self.proj_a), cmd='echo a')
        ingest(b, 'task-b', cwd=str(self.proj_b), cmd='echo b')
        ingest(a, 'escape', cwd=str(self.proj_b), cmd='echo denied')
        ingest(a, 'cancel-b', action='cancel', id='task-b')
        for name, error in [('escape', 'cwd_not_allowed'), ('cancel-b', 'channel_not_allowed')]:
            reply = cfg_mod.load_json(a / 'out' / f'{name}.json')
            self.assertEqual(reply['status'], 'rejected')
            self.assertEqual(reply['error'], error)
        self.assertIsNone(worker.db.get('escape'))
        self.assertEqual(worker.db.get('task-b')['status'], 'pending')
        worker._publish_state()
        local = cfg_mod.load_json(a / 'state.json')
        central = cfg_mod.load_json(self.bus / 'state.json')
        self.assertEqual([t['id'] for t in local['recent_tasks']], ['task-a'])
        self.assertNotIn('attached_projects', local)
        self.assertCountEqual([t['id'] for t in central['recent_tasks']], ['task-a', 'task-b'])
        self.assertEqual(central['attached_projects'], projects)

    def test_f11_closed_job_handle_is_inert(self):
        job = exec_mod.create_kill_job()
        self.assertIsInstance(job, exec_mod._JobHandle)
        self.addCleanup(job.close)
        self.assertIsNotNone(job._handle)
        job.close()
        job.close()
        self.assertIsNone(job._handle)
        self.assertIs(job.terminate(), False)
        self.assertIsNone(job.active_processes())
        self.assertIsNone(exec_mod.job_active_processes(job))
        self.assertIsNone(exec_mod.job_active_processes(None))
        self.assertIsNone(exec_mod.terminate_tree(job, None))

    def test_f11_f28_worker_releases_handles_redacts_env_and_replays(self):
        bw = self._new_worker()
        tid = 'private-script'
        request = dict(engine='python', script='print(__file__)', timeout=8,
                       env={'API_KEY': 'secret123', 'TOKEN': 'xyz'})
        row = self._ingest(bw, tid, **request)
        self.assertEqual(json.loads(row['env_json']), request['env'])
        self.assertTrue(bw.db.update(tid, status='running'))
        active = bw._active[tid] = {'channel_dir': row['channel_dir']}
        job = exec_mod.create_kill_job()
        self.assertIsInstance(job, exec_mod._JobHandle)
        self.addCleanup(job.close)
        with mock.patch.object(exec_mod, 'create_kill_job', return_value=job):
            bw._execute_task(row)
        done = bw.db.get(tid)
        self.assertEqual(done['status'], 'completed', done)
        self.assertIsNone(job._handle)
        self.assertIsNone(active['job'])
        self.assertIsNone(active['proc'])
        self.assertNotIn(tid, bw._active)
        self.assertEqual(json.loads(done['env_json']), {'API_KEY': '<redacted>', 'TOKEN': '<redacted>'})
        self.assertEqual(done['payload_sha'], row['payload_sha'])
        script = Path((self.bus / 'logs' / f'{tid}.log').read_text(encoding='utf-8').strip())
        self.assertEqual(script.parent, self.state / 'tmp')
        self.assertFalse(script.exists())

        receipt = self.bus / 'out' / f'{tid}.json'
        receipt.unlink()
        self._ingest(bw, tid, **request)
        self.assertEqual(cfg_mod.load_json(receipt)['status'], 'completed')
        stale = script.parent / 'gemini-bus-stale-1.ps1'
        stale.touch()
        keep = script.parent / 'unrelated.ps1'
        keep.touch()
        bw.recover_on_start()
        self.assertFalse(stale.exists())
        self.assertTrue(keep.exists())

    def test_f12_cancel_kills_grandchild_and_closes_job(self):
        # Publish the PID only after the grandchild itself starts running.
        child = (
            'import os, time\nfrom pathlib import Path\n'
            'Path("child.tmp").write_text(str(os.getpid()))\n'
            'Path("child.tmp").replace("child.pid")\ntime.sleep(15)'
        )
        script = (
            'import subprocess, sys, time\n'
            f'subprocess.Popen([sys.executable, "-I", "-B", "-c", {child!r}], '
            'creationflags=subprocess.CREATE_NO_WINDOW)\n'
            'time.sleep(15)'
        )
        row = dict(id='tree', cwd=str(self.proj_a), kind='script', engine='python', script=script, timeout_seconds=8)
        pid_file = self.proj_a / 'child.pid'
        handle = None

        def cancel_when_ready():
            nonlocal handle
            if handle is None and pid_file.exists():
                try:
                    pid = int(pid_file.read_text(encoding='ascii'))
                except PermissionError:
                    return False  # Retry after the publisher releases the rename handle.
                handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 0x0001, False, pid)  # PROCESS_TERMINATE
                self.assertEqual(_winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_TIMEOUT)
            return handle is not None

        started = mock.Mock()
        try:
            with mock.patch.object(_winapi, 'CreateProcess', wraps=_winapi.CreateProcess) as spawn:
                result = exec_mod.run_task_process(row, self.bus / 'logs/tree.log', 4096, started, cancel_when_ready)
            self.assertTrue(spawn.call_args.args[5] & exec_mod._CREATE_SUSPENDED)
            self.assertEqual(result['status'], 'cancelled', result)
            self.assertIs(result['termination_verified'], True)
            job = started.call_args.args[1]
            self.assertIsInstance(job, exec_mod._JobHandle)
            self.assertIsNone(job._handle)
            self.assertEqual(_winapi.WaitForSingleObject(handle, 1000), _winapi.WAIT_OBJECT_0)
        finally:
            if handle is not None:
                try:
                    if _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT:
                        _winapi.TerminateProcess(handle, 1)
                finally:
                    _winapi.CloseHandle(handle)

    def test_python_script_fails_closed_without_trusted_console_python(self):
        row = dict(kind='script', engine='python', cwd=str(self.proj_a))
        script = self.proj_a / 'task.py'
        for candidate in (self.proj_a / 'python.exe', self.proj_b / 'pythonw.exe'):
            candidate.touch()
            with (
                self.subTest(candidate=candidate),
                mock.patch.object(sys, 'executable', str(candidate)),
                mock.patch.object(exec_mod, 'discover_python', return_value=candidate),
                mock.patch.object(exec_mod, '_trusted_search_dirs', return_value=[]),
                self.assertRaisesRegex(ValueError, r'python\.exe'),
            ):
                exec_mod.build_argv(row, script, registry_path=[])

    def test_project_python_normalizes_extended_resolved_path(self):
        py = self.proj_a / '.venv/Scripts/python.exe'
        py.parent.mkdir(parents=True)
        py.touch()
        with mock.patch.object(Path, 'resolve', return_value=Path('\\\\?\\' + str(py))) as resolve:
            self.assertEqual(exec_mod._project_python(self.proj_a, self.proj_a), py)
            resolve.assert_called_once_with(strict=True)
            resolve.return_value = Path('\\\\?\\' + str(self.proj_b / 'python.exe'))
            self.assertIsNone(exec_mod._project_python(self.proj_a, self.proj_a))

    def test_required_log_channel_replacement_and_pin_race(self):
        channel = self.proj_a / 'channel'
        log = channel / 'logs/task.log'
        channel.touch()
        with self.assertRaises(ValueError):
            exec_mod._open_safe_log_file(log, require_existing_channel=True)
        channel.unlink()
        self._mk_junction(channel, self.proj_b)
        with self.assertRaises(ValueError):
            exec_mod._open_safe_log_file(log, require_existing_channel=True)
        self.assertFalse((self.proj_b / 'logs').exists())
        channel.rmdir()
        channel.mkdir()
        with mock.patch.object(exec_mod, 'pin_dir_handles', return_value=False), self.assertRaises(ValueError):
            exec_mod._open_safe_log_file(log, require_existing_channel=True)
        with (
            mock.patch.object(exec_mod, 'pin_dir_handles', side_effect=FileNotFoundError),
            self.assertRaises(exec_mod.ChannelRemovedError),
        ):
            exec_mod._open_safe_log_file(log, require_existing_channel=True)
        self.assertFalse(log.parent.exists())

    def test_f56_node_execution_or_trusted_stub_argv(self):
        row = dict(id='node', kind='script', engine='node', cwd=str(self.proj_a),
                   script='console.log("NODE_OK")', timeout_seconds=10)
        dirs = exec_mod._trusted_search_dirs(self.proj_a, None)
        try:
            node = exec_mod._resolve_trusted_node(dirs, self.proj_a)
        except FileNotFoundError:
            trusted = self.tmp / 'trusted'
            trusted.mkdir()
            (trusted / 'node.exe').touch()
            script = self.tmp / 'node.cjs'
            argv, _ = exec_mod.build_argv(row, script, registry_path=[str(trusted)])
            self.assertEqual(argv, [str(trusted / 'node.exe'), str(script)])
            return
        self.assertFalse(Path(node).resolve().is_relative_to(self.proj_a))
        log = self.bus / 'logs/node.log'
        result = exec_mod.run_task_process(row, log, 4096, mock.Mock(), lambda: False)
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(log.read_text(encoding='utf-8').strip(), 'NODE_OK')

    def test_f56_grandchild_holds_stdout_after_exit_and_timeout(self):
        child = (
            'import os, time\nfrom pathlib import Path\n'
            'print("PIPE_OPEN", flush=True)\n'
            'Path("pipe.tmp").write_text(str(os.getpid()))\n'
            'Path("pipe.tmp").replace("pipe.pid")\ntime.sleep(20)'
        )
        parent = (
            'import sys, subprocess, time\nfrom pathlib import Path\n'
            f'subprocess.Popen([sys.executable, "-I", "-B", "-c", {child!r}], '
            'stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr, creationflags=subprocess.CREATE_NO_WINDOW)\n'
            'while not Path("release").exists(): time.sleep(0.005)\n'
        )
        pid_path = self.proj_a / 'pipe.pid'
        release = self.proj_a / 'release'
        log = self.bus / 'logs/pipe.log'
        for expected in ('completed', 'timed_out'):
            with self.subTest(expected=expected):
                pid_path.unlink(missing_ok=True)
                release.unlink(missing_ok=True)
                handle = None

                def observe_child():
                    nonlocal handle
                    if handle is None and pid_path.is_file():
                        try:
                            pid = int(pid_path.read_text(encoding='ascii'))
                        except PermissionError:
                            return False  # The atomic rename can still hold a sharing lock until the next poll.
                        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE | 1, False, pid)
                        self.assertEqual(_winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_TIMEOUT)
                        if expected == 'completed':
                            release.touch()
                    return False

                row = dict(id='pipe', cwd=str(self.proj_a), kind='script', engine='python',
                           script=parent, timeout_seconds=8)
                started = mock.Mock()
                real_thread = threading.Thread

                def _short_grace_thread(*a, **kw):
                    t = real_thread(*a, **kw)
                    orig_join = t.join

                    def _fast_grace_join(timeout=None):
                        # Shorten only the pre-kill 1.0s pipe grace wait; keep post-kill 2-3s join intact.
                        if timeout == 1.0:
                            timeout = 0.05
                        return orig_join(timeout=timeout)

                    t.join = _fast_grace_join
                    return t

                try:
                    # Advance the timeout only once the real grandchild owns the pipe.
                    with (
                        mock.patch.object(exec_mod.threading, 'Thread', side_effect=_short_grace_thread),
                        mock.patch.object(exec_mod, 'time', wraps=time) as clock,
                    ):
                        clock.sleep.side_effect = lambda s: _REAL_SLEEP(min(s, 0.002))
                        clock.monotonic.side_effect = lambda: time.monotonic() + (
                            10 if handle is not None and expected == 'timed_out' else 0
                        )
                        result = exec_mod.run_task_process(row, log, 4096, started, observe_child)
                    self.assertIsNotNone(handle)
                    self.assertEqual(result['status'], expected, result)
                    self.assertIs(result['termination_verified'], True)
                    self.assertIsNone(started.call_args.args[1]._handle)
                    self.assertEqual(_winapi.WaitForSingleObject(handle, 1000), _winapi.WAIT_OBJECT_0)
                    self.assertIn('PIPE_OPEN', log.read_text(encoding='utf-8'))
                finally:
                    if handle is not None:
                        try:
                            if _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT:
                                _winapi.TerminateProcess(handle, 1)
                        finally:
                            _winapi.CloseHandle(handle)

    def test_f56_stuck_pipe_reader_fails_closed(self):
        real_thread = threading.Thread

        def stuck_reader(**kwargs):
            reader = mock.Mock(wraps=real_thread(**kwargs))
            reader.is_alive.return_value = True
            return reader

        row = dict(id='stuck', cwd=str(self.proj_a), kind='cmd', shell='cmd', cmd='echo ok', timeout_seconds=5)
        with mock.patch.object(exec_mod.threading, 'Thread', side_effect=stuck_reader):
            result = exec_mod.run_task_process(row, self.bus / 'logs/stuck.log', 4096, mock.Mock(), lambda: False)
        self.assertEqual(result['exit_code'], 0)
        self.assertIs(result['termination_verified'], False)

    def test_f12_timeout_without_job_or_accounting_fails_closed(self):
        row = dict(id='timeout', cwd=str(self.proj_a), kind='script', engine='python',
                   script='import time; time.sleep(10)', timeout_seconds=0.05)
        for missing in ('create_kill_job', 'job_active_processes'):
            with self.subTest(missing=missing), mock.patch.object(exec_mod, missing, return_value=None) as unavailable:
                result = exec_mod.run_task_process(row, self.bus / 'logs/timeout.log', 4096, mock.Mock(), lambda: False)
                unavailable.assert_called_once()
                self.assertEqual(result['status'], 'timed_out')
                self.assertIs(result['termination_verified'], False)
                self.assertFalse(list((self.state / 'tmp').glob('gemini-bus-timeout-*.py')))

        bw = self._new_worker()
        task = self._ingest(bw, 'timeout', engine='python', script=row['script'])
        with mock.patch.object(worker_mod, 'run_task_process', return_value=result):
            bw._execute_task(task)
        self.assertEqual(bw.db.find_quarantine(task['workspace_key'])['task_id'], task['id'])

    def test_f18_prevalidation_and_cancel_preserve_existing_receipt(self):
        bw = self._new_worker()
        tid = 'dup-keep'
        self._ingest(bw, tid, cmd='echo original')
        bw.db.update(tid, status='completed')
        out = self.bus / 'out'
        original = out / f'{tid}.json'
        cfg_mod.atomic_write(original, {'id': tid, 'status': 'completed'})
        before = original.read_bytes()
        for name, request, suffix, error in (
            (tid, {}, 'error', 'invalid_parameters'),
            (tid.upper(), {'action': 'cancel', 'id': 'bad.'}, 'error', 'invalid_parameters'),
            (tid.upper(), {'action': 'cancel', 'target_id': tid}, 'error', 'invalid_parameters'),
            (tid.upper(), {'cmd': 'echo changed'}, 'conflict', 'request_id_conflict'),
        ):
            with self.subTest(request=request):
                self._ingest(bw, name, **request)
                self.assertEqual(original.read_bytes(), before)
                receipt = out / f'{tid}-{suffix}.json'
                reply = cfg_mod.load_json(receipt)
                self.assertEqual((reply['status'], reply['error'], reply['existing_id']), ('rejected', error, tid))
                receipt.unlink()

    def test_f24_cmd_and_pwsh_preserve_quotes_utf8_and_exit_status(self):
        tool = self.proj_a / 'dir with spaces' / 'my tool.cmd'
        tool.parent.mkdir()
        tool.write_bytes(b'@echo off\r\necho [%~1][%~2]\r\nexit /b 4\r\n')
        cases = (
            ('cmd', 'echo "hello world" 你好', 0, '"hello world" 你好'),
            ('cmd', f'"{tool}" "arg one" "arg two"', 4, '[arg one][arg two]'),
            ('pwsh', 'Write-Output "L1"\ncmd /c exit 5 # tail', 5, 'L1'),
            ('pwsh', 'Write-Error "boom"', 1, None),
        )
        rows = []
        for idx, (shell, cmd, code, output) in enumerate(cases):
            row = dict(id=f'shell-{idx}', cwd=str(self.proj_a), kind='cmd', shell=shell, cmd=cmd, timeout_seconds=10)
            if shell == 'cmd':
                row['env_json'] = json.dumps({'COMSPEC': str(self.proj_a / 'decoy.exe')})
            if shell == 'pwsh':
                argv, _ = exec_mod.build_argv(row, None)
                self.assertEqual(argv[argv.index('-ExecutionPolicy') + 1], 'Bypass')
            rows.append((shell, cmd, code, output, row, self.bus / f'logs/shell-{idx}.log'))

        def _exec(item):
            _, _, _, _, row, log = item
            res = exec_mod.run_task_process(row, log, 4096, mock.Mock(), lambda: False)
            return res, log.read_text(encoding='utf-8')

        with ThreadPoolExecutor(max_workers=len(rows)) as pool:
            results = list(pool.map(_exec, rows))
        for (shell, cmd, code, output, _, _), (res, content) in zip(rows, results):
            with self.subTest(shell=shell, cmd=cmd):
                self.assertEqual(res['exit_code'], code, content)
                self.assertEqual(res['status'], 'failed' if code else 'completed')
                if output is not None:
                    self.assertEqual(content.rstrip('\n'), output)

    def test_f27_log_junction_rejected_before_spawn(self):
        logs = self.bus / 'logs'
        victim = self.proj_b / 'victim.log'
        victim.write_bytes(b'keep')
        self._mk_junction(logs, self.proj_b)
        row = dict(id='victim', cwd=str(self.proj_a), kind='cmd', shell='cmd', cmd='echo test', timeout_seconds=1)
        with mock.patch.object(exec_mod, '_spawn_task_process') as spawn:
            with self.assertRaises(ValueError):
                exec_mod.run_task_process(row, logs / victim.name, 4096, mock.Mock(), lambda: False)
            spawn.assert_not_called()
        self.assertEqual(victim.read_bytes(), b'keep')

    def test_f30_stop_publish_cannot_be_undone_by_late_heartbeat(self):
        bw = self._new_worker()
        bw._reload_channels()
        state = self.bus / 'state.json'
        bw._publish_state(alive=True)
        self.assertTrue(cfg_mod.load_json(state)['worker_alive'])
        bw.stop()
        self.assertFalse(cfg_mod.load_json(state)['worker_alive'])
        bw._publish_state(alive=True)
        self.assertFalse(cfg_mod.load_json(state)['worker_alive'])

    def test_config_error_disables_published_state_until_recovery(self):
        bw = self._new_worker()
        cfg_mod.CONFIG_FILE.write_bytes(b'{')
        bw._poll_once()
        state = cfg_mod.load_json(self.bus / 'state.json')
        self.assertIs(state['enabled'], False)
        self.assertTrue(state['config_error'])
        self.assertEqual(state['config_error'], bw.cfg['_config_error'])
        cfg_mod.save_config({'enabled': True})
        bw._poll_once()
        state = cfg_mod.load_json(self.bus / 'state.json')
        self.assertIs(state['enabled'], True)
        self.assertNotIn('config_error', state)

    def test_locked_invalid_filename_retries_only_unlink_until_mtime_changes(self):
        bw = self._new_worker()
        bw._reload_channels()
        path = self.bus / 'in/bad name.json'
        path.write_bytes(b'{"duplicate":1,"duplicate":2}')
        real_consume = bw._consume
        now = time.monotonic()
        with (
            mock.patch.object(worker_mod, 'time', wraps=time) as clock,
            mock.patch.object(bw, '_consume', return_value=False) as consume,
            mock.patch.object(worker_mod, 'read_small_file', wraps=worker_mod.read_small_file) as read,
        ):
            clock.monotonic.return_value = now
            bw._poll_once()
            receipt, = (self.bus / 'out').glob('err-*.json')
            self.assertEqual(cfg_mod.load_json(receipt)['error'], 'invalid_json')
            self.assertEqual(len(bw._recent_errors), 1)
            for delta in (5, 10, 20, 30, 30):
                bw._poll_once()
                now += delta
                clock.monotonic.return_value = now
                bw._poll_once()
            self.assertEqual(consume.call_count, 6)
            read.assert_called_once_with(path, worker_mod.MAX_REQUEST_BYTES)
            self.assertEqual(list((self.bus / 'out').glob('err-*.json')), [receipt])
            self.assertEqual(len(bw._recent_errors), 1)
            path.write_bytes(b'{}')
            os.utime(path, (1_600_000_000, 1_600_000_000))
            bw._poll_once()
            self.assertEqual(read.call_count, 2)
            self.assertEqual(len(list((self.bus / 'out').glob('err-*.json'))), 2)
            clock.monotonic.return_value += 5
            consume.side_effect = real_consume
            bw._poll_once()
            self.assertFalse(path.exists())
            self.assertNotIn(str(path).casefold(), bw._unconsumable)
            self.assertEqual(read.call_count, 2)
            self.assertEqual(len(list((self.bus / 'out').glob('err-*.json'))), 2)

    def test_failed_rejection_write_is_retried_for_locked_input(self):
        bw = self._new_worker()
        bw._reload_channels()
        path = self.bus / 'in/bad name.json'
        path.write_bytes(b'[]')
        with (
            mock.patch.object(worker_mod, 'time', wraps=time) as clock,
            mock.patch.object(bw, '_consume', return_value=False),
        ):
            clock.monotonic.return_value = time.monotonic()
            with mock.patch.object(bw, '_write_channel_out', return_value=False):
                bw._poll_once()
            clock.monotonic.return_value += 5
            bw._poll_once()
            receipt, = (self.bus / 'out').glob('err-*.json')
            self.assertEqual(cfg_mod.load_json(receipt)['error'], 'invalid_parameters')

    def test_f31_readonly_request_and_unlink_backoff(self):
        bw = self._new_worker()
        bw._reload_channels()
        path = self.bus / 'in/readonly.json'
        path.touch()
        path.chmod(stat.S_IREAD)
        self.assertTrue(path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
        self.assertTrue(bw._consume(path))
        self.assertFalse(path.exists())

        locked = self.bus / 'in/locked.json'
        cfg_mod.atomic_write(locked, {'action': 'cancel', 'id': 'missing'})
        unlink = os.unlink

        def deny_locked(p, **kwargs):
            if Path(p) == locked:
                raise PermissionError('locked')
            return unlink(p, **kwargs)

        key = str(locked).casefold()
        with mock.patch.object(os, 'unlink', side_effect=deny_locked), mock.patch.object(
            bw, '_ingest_request', wraps=bw._ingest_request,
        ) as ingest:
            self.assertFalse(bw._consume(locked))
            bw._poll_once()
            self.assertIn(key, bw._unconsumable)
            bw._poll_once()
            ingest.assert_called_once_with(self.bus, locked)
        self.assertTrue(locked.exists())
        os.utime(locked, (1_600_000_000, 1_600_000_000))
        bw._poll_once()
        self.assertFalse(locked.exists())
        self.assertNotIn(key, bw._unconsumable)

    def test_f43_env_override_and_invalid_request_receipts(self):
        # Windows uppercases os.environ keys, so use a lowercase override.
        with mock.patch.dict(os.environ, {'MY_VAR': 'old'}):
            env = cfg_mod.build_host_env(extra={'my_var': 'new'}, registry_path=[])
        self.assertEqual([v for k, v in env.items() if k.casefold() == 'my_var'], ['new'])

        bw = self._new_worker()
        invalid = ({'': 'x'}, {'a=b': 'x'}, {'a\0b': 'x'}, {'a': 'x\0y'}, {'a': 42})
        for i, extra in enumerate(invalid):
            with self.subTest(env=extra):
                tid = f'bad-env-{i}'
                self.assertIsNone(self._ingest(bw, tid, cmd='echo ok', env=extra))
                receipt = cfg_mod.load_json(self.bus / 'out' / f'{tid}.json')
                self.assertEqual((receipt['status'], receipt['error']), ('rejected', 'invalid_parameters'))
                self.assertIn('env', receipt['message'])
                self.assertFalse((self.bus / 'in' / f'{tid}.json').exists())

    def test_f45_replay_with_stale_conflict(self):
        self._start_worker()
        request = {'shell': 'cmd', 'cmd': 'echo replay-ok'}
        first = self._run_request('stale-cf-1', **request)
        self.assertEqual(first['status'], 'completed')
        cfg_mod.atomic_write(self.bus / 'out/stale-cf-1-conflict.json', {
            'id': 'stale-cf-1-conflict', 'status': 'rejected', 'error': 'request_id_conflict',
        })
        (self.bus / 'out/stale-cf-1.json').unlink()
        replay = self._run_request('stale-cf-1', **request)
        self.assertEqual(replay, first)
        self.assertEqual(replay, cfg_mod.load_json(self.bus / 'out/stale-cf-1.json'))

    def test_f56_run_forever_lock_token_and_stop_cleanup(self):
        worker = self._new_worker()
        state = self.bus / 'state.json'
        real_lock = worker_mod.single_instance_lock

        def _short_retry_lock(*a, **kw):
            if 'retry_timeout' in kw:
                kw['retry_timeout'] = min(kw['retry_timeout'], 0.02)
            return real_lock(*a, **kw)

        with (
            mock.patch.object(worker, '_ensure_private_dirs_acl'),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            running = pool.submit(worker.run_forever)
            try:
                deadline = time.monotonic() + 8
                while not state.exists() and not running.done() and time.monotonic() < deadline:
                    time.sleep(0.008)
                if running.done():
                    running.result()
                self.assertIs(cfg_mod.load_json(state)['worker_alive'], True)
                self.assertTrue(cfg_mod.LOCK_FILE.is_file())
                meta = cfg_mod.load_json(cfg_mod.PID_FILE)
                self.assertEqual(meta['pid'], os.getpid())
                self.assertEqual(meta['token'], worker._instance_token)
                self.assertEqual(cfg_mod.worker_is_alive(), (True, meta))
                contender = worker_mod.BusWorker()
                contender._stop_event.set()
                self.addCleanup(contender.db.close)
                with (
                    mock.patch.object(worker_mod, 'single_instance_lock', side_effect=_short_retry_lock),
                    self.assertRaises(cfg_mod.BusBusy),
                ):
                    contender.run_forever()
                cfg_mod.atomic_write(cfg_mod.STOP_FILE, {'target_token': 'another-worker'})
                self.assertIs(worker._stop_file_targets_me(), False)
                self.assertFalse(running.done())
                self.assertTrue(cfg_mod.worker_is_alive()[0])
                cfg_mod.atomic_write(cfg_mod.STOP_FILE, {'target_token': meta['token']})
                running.result(timeout=8)
            finally:
                worker._stop_event.set()
        self.assertFalse(cfg_mod.worker_is_alive()[0])
        self.assertIs(cfg_mod.load_json(state)['worker_alive'], False)
        self.assertFalse(cfg_mod.PID_FILE.exists())
        self.assertFalse(cfg_mod.STOP_FILE.exists())

    def test_f56_pending_expiry_and_quarantine_publish_receipts(self):
        bw = self._new_worker()
        self.addCleanup(bw.stop)
        for tid, code in [('expired', 'queue_ttl_expired'), ('blocked', 'workspace_quarantined')]:
            with self.subTest(tid=tid):
                row = self._ingest(bw, tid, cmd='echo never')
                self.assertEqual(row['status'], 'pending')
                if tid == 'expired':
                    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=bw.cfg['queue_ttl'] + 1)
                    bw.db.update(tid, created_at=old.isoformat())
                else:
                    bw.db.quarantine(row['workspace_key'], row['cwd'], 'previous', 'unverified')
                self.assertFalse(bw._schedule_pending())
                task = bw.db.get(tid)
                self.assertEqual((task['status'], task['error_code']), ('cancelled', code))
                receipt = cfg_mod.load_json(self.bus / 'out' / f'{tid}.json')
                self.assertEqual((receipt['status'], receipt['error']), ('cancelled', code))

    def test_f56_ingest_disabled_duplicate_keys_and_oversized_request(self):
        bw = self._new_worker()
        valid = json.dumps({'cwd': str(self.proj_a), 'cmd': 'echo ok'}).encode()
        for tid, raw, error in [
            ('disabled', valid, 'bus_disabled'),
            ('dup', b'{"id":"dup-1","id":"dup-2",' + valid[1:], 'invalid_json'),
            ('oversize', valid.ljust(worker_mod.MAX_REQUEST_BYTES + 1), 'invalid_request_file'),
        ]:
            with self.subTest(tid=tid), mock.patch.dict(bw.cfg, enabled=tid != 'disabled'):
                path = self.bus / 'in' / f'{tid}.json'
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(raw)
                self.assertTrue(bw._ingest_request(self.bus, path))
                self.assertFalse(path.exists())
                receipt = cfg_mod.load_json(self.bus / 'out' / path.name)
                self.assertEqual((receipt['status'], receipt['error']), ('rejected', error))
                self.assertFalse(bw.db.by_status('pending'))

    def test_f59_disabled_or_invalid_config_never_launches_pending(self):
        bw = self._new_worker()
        self._ingest(bw, 'guarded', cmd='echo never')
        for guard in ({'enabled': False}, {'_config_error': 'invalid config'}):
            with (
                self.subTest(guard=guard),
                mock.patch.dict(bw.cfg, guard),
                mock.patch.object(threading, 'Thread') as spawn,
            ):
                self.assertIs(bw._schedule_pending(), False)
                spawn.assert_not_called()
                self.assertEqual(bw.db.get('guarded')['status'], 'pending')
                self.assertFalse(bw._active)

    def test_f59_recover_on_start_backfills_disk_log_and_receipt(self):
        bw = self._new_worker()
        row = self._ingest(bw, 'stale-log', cmd='echo never')
        bw.db.update(row['id'], status='running', started_at=cfg_mod.utc_now())
        raw = 'first\r\n中断前的输出'.encode('utf-8')
        cfg_mod.atomic_write(Path(row['log_path']), raw)
        self.assertEqual(bw.recover_on_start(), 1)
        for task in (bw.db.get(row['id']), cfg_mod.load_json(self.bus / 'out/stale-log.json')):
            self.assertEqual(task['status'], 'interrupted')
            self.assertEqual(task['log_bytes'], len(raw))
            self.assertEqual(task['output_lines'], 2)
            self.assertIn('中断前的输出', task['summary'])

    def test_worker_rejects_conflicting_commands_and_non_scalar_env(self):
        self._start_worker()
        invalid = [{'script': 'print(1)', 'engine': 'python'}, {'env': 'NO_EQUALS_HERE'},
                   {'env': ['A=1']}, {'env': {'BAD': {'nested': 1}}}, {'env': {'ARR': [1, 2]}}]
        for i, payload in enumerate(invalid):
            self._submit(f'bad-input-{i}', cmd='echo no', **payload)
        for i, payload in enumerate(invalid):
            with self.subTest(payload=payload):
                data = self._receipt(f'bad-input-{i}')
                self.assertEqual((data['status'], data['error']), ('rejected', 'invalid_parameters'))

    def test_file_requests_cmd_script_utf8_and_live_state(self):
        self._start_worker({'max_workers': 2})
        self._submit('cmd-utf8', cwd=self.proj_a, cmd='python -c "print(\'你好-cmd\', 6*7)"')
        self._submit(
            'write-utf8', cwd=self.proj_b, engine='python',
            script='from pathlib import Path; Path("result.txt").write_text("数据已落盘", encoding="utf-8"); print("DONE_SCRIPT")',
        )
        res2 = self._receipt('write-utf8')
        self.assertEqual(res2['status'], 'completed')
        self.assertIn('DONE_SCRIPT', res2['summary'])
        self.assertEqual((self.proj_b / 'result.txt').read_text(encoding='utf-8'), '数据已落盘')

        helper = self.proj_b / 'calc.py'
        helper.write_text('print("FROM_SCRIPT_FILE_OK")\n', encoding='utf-8')
        res3 = self._run_request('calc', cwd=self.proj_b, engine='python', script=helper.read_text(encoding='utf-8'))
        self.assertEqual(res3['status'], 'completed')
        self.assertIn('FROM_SCRIPT_FILE_OK', res3['summary'])

        res = self._receipt('cmd-utf8')
        self.assertEqual(res['status'], 'completed')
        self.assertEqual(res['exit_code'], 0)
        self.assertIn('你好-cmd 42', res['summary'])

        info = self._wait_json(
            self.bus / 'state.json',
            lambda s: len(s['recent_tasks']) == 3 and all(r['status'] == 'completed' for r in s['recent_tasks']),
        )
        self.assertEqual({r['id'] for r in info['recent_tasks']}, {'cmd-utf8', 'write-utf8', 'calc'})
        self.assertTrue(all(r['status'] == 'completed' for r in info['recent_tasks']))
        age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(info['heartbeat_at'])
        self.assertLess(age.total_seconds(), 15)
        self.assertTrue(info['worker_alive'])
        self.assertIn('python', info['tools'])

    def test_attach_project_hot_reloads_quarantines_and_git_excludes(self):
        self._start_worker()

        local_bus = self.proj_a / '.gemini-bus'
        (local_bus / 'in').mkdir(parents=True)
        self._submit('boot-1', channel=local_bus, cmd='echo never')
        self.assertNotIn(local_bus, self.bw._channels)
        self.assertEqual(self._cli('attach', str(self.proj_a))[0], 0)
        self._wait_json(local_bus / 'state.json', lambda s: s['worker_alive'])
        self._assert_quarantined(local_bus, 'boot-1')
        self.assertIsNone(self.bw.db.get('boot-1'))
        self.assertTrue((local_bus / 'INSTRUCTIONS.md').is_file())
        self.assertIn('.gemini-bus/', (self.proj_a / '.git' / 'info' / 'exclude').read_text(encoding='utf-8'))

        self._submit('missing-cwd', channel=local_bus, cwd='', cmd='echo never')
        self._submit('hot', channel=local_bus, engine='python', script='import os; print(os.getcwd())')
        missing = self._receipt('missing-cwd', channel=local_bus)
        self.assertEqual((missing['status'], missing['error']), ('rejected', 'cwd_not_allowed'))
        res = self._receipt('hot', channel=local_bus)
        self.assertEqual(res['status'], 'completed')
        self.assertEqual(Path(res['cwd']).resolve(), self.proj_a.resolve())
        self.assertIn(self.proj_a.name, res['summary'])

        self._wait_json(local_bus / 'state.json', lambda s: any(
            r['id'] == 'hot' and r['status'] == 'completed' for r in s['recent_tasks']
        ))
        self.assertEqual(self._cli('detach', str(self.proj_a), '--remove-files')[0], 0)
        self.assertFalse(local_bus.exists())

    def test_error_window_line_range_and_search(self):
        self._start_worker({'max_log_bytes': 64 * 1024})
        script = (
            'import sys\n'
            'for i in range(1, 80):\n'
            '    print(f"\\x1b[32mINFO step {i}\\x1b[0m")\n'
            'print("\\x1b[31mTraceback (most recent call last):\\x1b[0m")\n'
            'print("  File \\"model.py\\", line 99, in eval")\n'
            'print("AssertionError: expected 200 got 500")\n'
            'for i in range(83, 125):\n'
            '    print(f"aftermath {i}")\n'
            'sys.exit(1)\n'
        )
        res = self._run_request('err-case-1', engine='python', script=script)
        self.assertEqual(res['status'], 'failed')
        self.assertEqual(res['exit_code'], 1)
        self.assertTrue(res['truncated'])
        self.assertNotIn('\x1b[', res['summary'])
        self.assertIn('AssertionError: expected 200 got 500', res['summary'])
        self.assertIn('next_read', res)

        log = self.bus / res['log_file']
        window = res['next_read']
        auto_read = logs_mod.read_log_slice(log, start_line=window['start_line'], end_line=window['end_line'])
        self.assertIn('AssertionError: expected 200 got 500', auto_read['content'])

        slice_read = logs_mod.read_log_slice(log, start_line=1, end_line=5)
        self.assertEqual(slice_read['start_line'], 1)
        self.assertEqual(slice_read['end_line'], 5)
        self.assertIn('1: INFO step 1', slice_read['content'])

        search_read = logs_mod.read_log_slice(log, search='expected 200', context_lines=1)
        self.assertEqual(search_read['matches'], 1)
        self.assertIn('model.py', search_read['content'])

    def test_async_file_status_cancel_and_timeout_tree_kill(self):
        self._start_worker({'max_workers': 2})
        self._submit('timeout-job', cwd=self.proj_b, engine='python', script='import time; time.sleep(15)', timeout=1)
        self._submit('long-job', cwd=self.proj_a, engine='python', script='import time; print("BOOT", flush=True); time.sleep(30)')
        self._wait_json(self.bus / 'state.json', lambda s: 'long-job' in s['active_tasks'])
        self.assertEqual(self.bw.db.get('long-job')['status'], 'running')
        cancelled = self._cancel('long-job')
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertEqual(cancelled['exit_code'], -15)

        self.assertEqual(self.bw.db.get('long-job')['status'], 'cancelled')
        to_res = self._receipt('timeout-job')
        self.assertEqual(to_res['status'], 'timed_out')
        self.assertEqual(to_res['exit_code'], -9)

    def test_idempotency_conflict_and_parallel_vs_serial_workspaces(self):
        proj_c = self.tmp / 'proj_c'
        proj_d = self.tmp / 'proj_d'
        for d in (proj_c, proj_d):
            d.mkdir()
            init_git_dir(d)
        self._start_worker({'max_workers': 4})

        # Kick off all three independent workspace scenarios concurrently:
        # 1) Idempotency + conflict on proj_a
        script_inc = (
            'from pathlib import Path\n'
            'p = Path("cnt.txt")\n'
            'n = int(p.read_text()) + 1 if p.exists() else 1\n'
            'p.write_text(str(n))\n'
            'print(n)\n'
        )
        self._submit('idem-x', cwd=self.proj_a, engine='python', script=script_inc)

        # 2) Parallel execution across proj_b & proj_c: neither workspace can complete until its peer starts
        for name, peer, cwd in [('a', 'b', self.proj_b), ('b', 'a', proj_c)]:
            self._submit(f'par-{name}', cwd=cwd, engine='python', script=f"""\
import time
from pathlib import Path
root = Path({str(self.tmp)!r})
(root / '{name}.ready').touch()
deadline = time.monotonic() + 8
while not (root / '{peer}.ready').exists():
    if time.monotonic() >= deadline:
        raise TimeoutError('peer did not start')
    time.sleep(0.005)
""")

        # 3) Serial execution within proj_d: exclusive creation fails immediately if two tasks overlap
        for tid in ('ser-1', 'ser-2'):
            self._submit(tid, cwd=proj_d, engine='python', script=f"""\
import time
from pathlib import Path
flag = Path('active.flag')
flag.touch(exist_ok=False)
with open('events.log', 'a', encoding='ascii') as log:
    print('START:{tid}', file=log, flush=True)
    time.sleep(0.005)
    print('END:{tid}', file=log)
flag.unlink()
""")

        r1 = self._receipt('idem-x')
        self.assertEqual(r1['status'], 'completed')
        self.assertEqual((self.proj_a / 'cnt.txt').read_text(), '1')

        # Same id + same payload must NOT re-run
        (self.bus / 'out' / 'idem-x.json').unlink()
        r2 = self._run_request('idem-x', engine='python', script=script_inc)
        self.assertEqual(r2['status'], 'completed')
        self.assertEqual((self.proj_a / 'cnt.txt').read_text(), '1')

        # Same id + DIFFERENT payload returns request_id_conflict
        self._submit('idem-x', engine='python', script='print("other")')
        conflict = self._receipt('idem-x-conflict')
        self.assertEqual(self._receipt('idem-x'), r1)
        self.assertEqual(conflict['status'], 'rejected')
        self.assertEqual(conflict['error'], 'request_id_conflict')

        def check_completed(tid):
            result = self._receipt(tid)
            self.assertEqual(result['status'], 'completed', result)

        check_completed('par-a')
        check_completed('par-b')
        check_completed('ser-1')
        check_completed('ser-2')
        self.assertFalse((proj_d / 'active.flag').exists())
        events = (proj_d / 'events.log').read_text(encoding='ascii').splitlines()
        self.assertIn(events, [
            [f'START:{x}', f'END:{x}', f'START:{y}', f'END:{y}']
            for x, y in [('ser-1', 'ser-2'), ('ser-2', 'ser-1')]
        ])

    def test_crash_recovery_guardrails_startup_and_doctor(self):
        # 1. Crash recovery marks stale running task as interrupted, and real startup ACL tightening
        #    secures an explicitly widened state dir (also ensuring Session 0 / shared %TEMP% safety).
        self.enterContext(mock.patch.object(cfg_mod, '_check_ancestor_dirs_write_acl', return_value=[]))
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.app)['ok'])
        icacls = Path(CMD).with_name('icacls.exe')
        grant = subprocess.run(
            [str(icacls), str(self.state), '/grant', '*S-1-1-0:(OI)(CI)M'],
            capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(grant.returncode, 0, grant.stderr)
        self.assertFalse(cfg_mod.check_dir_acl(self.state)['ok'])

        shims_mod.sync_channel(self.bus)
        db = self.enterContext(db_mod.BusDB(self.state / 'bus.db'))
        now = cfg_mod.utc_now()
        db.insert(make_task_row(self.bus, self.proj_a, 'stale-run', status='running',
                                cmd='echo never-rerun', started_at=now))
        self._start_worker({'allowed_roots': [str(self.proj_a)]}, verify_real_acl=True)
        recovered = self._receipt('stale-run')
        self.assertEqual(recovered['status'], 'interrupted')
        self.assertEqual(recovered['exit_code'], -15)

        # 2. Allowed roots + denied system/internal dirs fail closed
        denied_b = self._run_request('deny-b', cwd=self.proj_b, cmd='echo hi')
        self.assertEqual(denied_b['status'], 'rejected')
        self.assertEqual(denied_b['error'], 'cwd_not_allowed')

        denied_sys = self._run_request('deny-sys', cwd=r'C:\Windows', cmd='echo hi')
        self.assertEqual(denied_sys['status'], 'rejected')
        self.assertEqual(denied_sys['error'], 'cwd_not_allowed')

        # 3. Login auto-start install / check / uninstall in isolated HKCU Run registry
        self.assertFalse(startup_mod.is_installed())
        run_py = self.app / 'gemini_bus' / 'run.py'
        run_py.parent.mkdir(parents=True, exist_ok=True)
        run_py.touch()
        entry = startup_mod.install_startup()
        self.assertEqual(entry, startup_mod.startup_entry())
        self.assertTrue(startup_mod.is_installed())
        cmd_val, reg_type = startup_mod._read_startup_reg()
        self.assertEqual(reg_type, startup_mod.REG_SZ)
        self.assertIn('pythonw.exe', cmd_val.lower())
        self.assertIn(str(run_py), cmd_val)
        self.assertNotIn('wscript', cmd_val.lower())
        self.assertEqual(startup_mod.validate_startup_entry(), (True, ''))
        self.assertTrue(startup_mod.uninstall_startup())
        self.assertFalse(startup_mod.is_installed())

        # Background test helper omits the foreground daemon's worker.lock.
        with cfg_mod.single_instance_lock():
            rc, out, err = self._cli('doctor', '--json')
        self.assertEqual(rc, 0, err)
        report = json.loads(out)
        self.assertEqual(gemini_bus.__version__, '3.0.0-win')
        self.assertEqual(report['version'], gemini_bus.__version__)
        state = json.loads((self.bus / 'state.json').read_bytes())
        self.assertEqual(state['version'], gemini_bus.__version__)
        for key in ('worker_alive', 'db_ok', 'acl_ok', 'state_acl_ok', 'bus_acl_ok'):
            self.assertIs(report[key], True, report)
        self.assertIsInstance(report['tools'], dict)
        self.assertTrue(report['channels'])
        self.assertEqual(report['warnings'], [])
        self.assertEqual(report['quarantined_workspaces'], [])

    def _assert_state_acl(self, acl):
        self.assertIs(acl['ok'], True, acl)
        self.assertEqual(acl['warnings'], [])
        self.assertIn('icacls', acl['remediation'])
        self.assertIn(str(self.state), acl['remediation'])
        with mock.patch.object(cfg_mod, '_inspect_path_dacl', return_value=(['unsafe write'], {})):
            unsafe = cfg_mod.check_dir_acl(self.state)
        self.assertIs(unsafe['ok'], False)
        self.assertIn('unsafe write', unsafe['warnings'])

    def test_zero_codex_dependency_and_all_five_new_features(self):
        # 0. Verify ZERO Codex/MXC runtime dependencies remain in gemini_bus package
        for py_file in (REPO_ROOT / 'gemini_bus').glob('*.py'):
            src = py_file.read_text(encoding='utf-8').lower()
            self.assertNotIn('codexprimaryruntime', src, f'Codex reference left in {py_file.name}')
            self.assertNotIn('app-server', src, f'Codex app-server left in {py_file.name}')
            self.assertNotIn('sandboxpolicy', src, f'MXC sandboxPolicy left in {py_file.name}')

        # 1. Long-task desktop notification hook + XML escaping
        notified = threading.Event()
        with mock.patch.object(worker_mod, 'send_completion_notification', side_effect=lambda *a: notified.set()) as send:
            self._start_worker({'notify': True, 'notify_min_seconds': 0.0, 'max_workers': 2}, verify_real_acl=True)
            r_ok = self._run_request('notify-1', shell='cmd', cmd='echo 123')
            self.assertTrue(notified.wait(3))
            self.assertEqual(r_ok['status'], 'completed')
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], 'notify-1')
        self.assertIn('[System.Security.SecurityElement]::Escape($title)', notify_mod.STATIC_NOTIFICATION_SCRIPT)
        self.assertIn('[System.Security.SecurityElement]::Escape($body)', notify_mod.STATIC_NOTIFICATION_SCRIPT)

        # 2. Byte-offset cursor + partial live zero-newline reads
        log_file = self.bus / 'logs' / 'stream-1.log'
        log_file.write_bytes('第一行\n进度 50%'.encode('utf-8'))
        c1 = logs_mod.read_log_slice(log_file, cursor='b:0:1', max_chars=4)
        self.assertEqual(c1['content'], '第一行\n')
        self.assertFalse(c1['partial'])
        self.assertTrue(c1['has_more'])

        c2 = logs_mod.read_log_slice(log_file, cursor=c1['next_cursor'], max_chars=20)
        self.assertEqual(c2['content'], '进度 50%')
        self.assertTrue(c2['partial'])
        self.assertFalse(c2['has_more'])

        # Append live output and resume seamlessly from c2['next_cursor']
        with log_file.open('ab') as f:
            f.write(' -> 100%\n'.encode('utf-8'))
        c3 = logs_mod.read_log_slice(log_file, cursor=c2['next_cursor'], max_chars=50)
        self.assertEqual(c3['content'], ' -> 100%\n')
        self.assertFalse(c3['partial'])

        bad_cur = logs_mod.read_log_slice(log_file, cursor='bogus')
        self.assertEqual(bad_cur['error'], 'invalid_cursor')

        # Incomplete <=3-byte UTF-8 tail must hold cursor at 0 instead of emitting U+FFFD
        inc_log = self.bus / 'logs' / 'incomplete-utf8.log'
        inc_log.write_bytes(b'\xe4\xb8')  # 2 of 3 bytes of '中'
        inc_res = logs_mod.read_log_slice(inc_log, cursor='b:0:1', max_chars=10)
        self.assertEqual(inc_res['content'], '')
        self.assertEqual(inc_res['next_offset'], 0)

        # CRLF byte cursor must not drift backward
        crlf_log = self.bus / 'logs' / 'crlf-1.log'
        crlf_log.write_bytes(b'line1\r\nline2\r\n')
        cr1 = logs_mod.read_log_slice(crlf_log, start_line=1, end_line=1)
        cr2 = logs_mod.read_log_slice(crlf_log, cursor=cr1['next_cursor'])
        self.assertEqual(cr2['content'], 'line2\r\n')

        # Unverified termination quarantines the workspace until explicit unlock.
        fake_res = {
            'status': 'timed_out', 'exit_code': -9, 'elapsed': 1.2,
            'log_bytes': 0, 'log_capped': False, 'output_lines': 0, 'termination_verified': False,
        }
        with mock.patch.object(worker_mod, 'run_task_process', return_value=fake_res):
            q_res = self._run_request('stuck-1', cwd=self.proj_b, cmd='echo stuck')
            self.assertEqual(q_res['status'], 'timed_out')
            self.assertIn('已隔离该工作区', q_res['summary'])

        # Subsequent task in proj_b must be rejected with workspace_quarantined
        blocked = self._run_request('after-stuck', cwd=self.proj_b, cmd='echo hi')
        self.assertEqual(blocked['status'], 'rejected')
        self.assertEqual(blocked['error'], 'workspace_quarantined')

        state = self._wait_json(self.bus / 'state.json', lambda s: s.get('quarantined_workspaces'))
        self.assertEqual([Path(q['cwd']) for q in state['quarantined_workspaces']], [self.proj_b])
        rc, report = self._doctor('--strict')
        self.assertEqual(rc, 1)
        self.assertTrue(report['warnings'])
        self.assertEqual([q['task_id'] for q in report['quarantined_workspaces']], ['stuck-1'])

        # Unlock proj_b -> subsequent task succeeds, overlapped with CLI cancel on proj_a & real ACL check!
        self.assertEqual(self._cli('unlock', str(self.proj_b))[0], 0)
        self._submit('after-unlock', cwd=self.proj_b, engine='python', script='print("UNLOCKED_OK")')

        # 4. CLI cancel + refresh-env hot reload
        self._submit('cli-cancel-1', engine='python', script='import time; time.sleep(20)')
        acl = cfg_mod.check_dir_acl(self.state)
        self._wait_json(self.bus / 'state.json', lambda s: 'cli-cancel-1' in s['active_tasks'])
        with cfg_mod.single_instance_lock():
            self.assertEqual(self._cli('cancel', 'cli-cancel-1', '--wait', '8')[0], 0)
        self.assertEqual(self.bw.db.get('cli-cancel-1')['status'], 'cancelled')

        unblocked = self._receipt('after-unlock')
        self.assertEqual(unblocked['status'], 'completed')
        self.assertIn('UNLOCKED_OK', unblocked['summary'])

        # Cancellation commits to SQLite before the worker finishes replacing state.json.
        def published_refresh_time():
            with self.bw._state_publish_lock:
                return cfg_mod.load_json(self.bus / 'state.json')['env_refreshed_at']

        prev_ref = published_refresh_time()
        cfg_mod.atomic_write(self.state / 'refresh_env.request', {'requested_at': cfg_mod.utc_now()})
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and (self.state / 'refresh_env.request').exists():
            time.sleep(0.003)
        self.assertFalse((self.state / 'refresh_env.request').exists())
        self.assertNotEqual(prev_ref, published_refresh_time())

        # 5. NTFS ACL check + clean --dry-run & --service-logs
        self._assert_state_acl(acl)
        self._stop_worker(timeout=5.0)
        wlog = self.state / 'worker.log'
        wlog.write_bytes(b'0123456789abcdefghijklmnopqrstuvwxyz')
        self.assertEqual(self._cli('clean', '--dry-run', '--service-logs', '--service-log-max-bytes', '10')[0], 0)
        self.assertEqual(wlog.stat().st_size, 36)
        self.assertEqual(self._cli('clean', '--service-logs', '--service-log-max-bytes', '10')[0], 0)
        self.assertEqual(wlog.read_bytes(), b'qrstuvwxyz')

    def test_file_request_env_override_and_conflict(self):
        self._start_worker()
        script = 'import os; print(os.environ["GEMINI_DEMO"], os.environ["GEMINI_NUM"])'
        env = {'GEMINI_DEMO': 'from=json', 'GEMINI_NUM': '42'}
        result = self._run_request('env-demo', engine='python', script=script, env=env)
        self.assertEqual(result['status'], 'completed', result)
        self.assertIn('from=json 42', result['summary'])
        self._submit('env-demo', engine='python', script=script, env={**env, 'GEMINI_DEMO': 'changed'})
        self.assertEqual(self._receipt('env-demo-conflict')['error'], 'request_id_conflict')
        self.assertEqual(self._receipt('env-demo'), result)

    def test_utf8_cap_cursor_incomplete_and_invalid_bytes_no_infinite_loop(self):
        shims_mod.sync_channel(self.bus)

        # 1. Capped UTF-8 log must NEVER bisect a 3-byte or 4-byte UTF-8 character
        cap_cases = (
            (5, 'a中中', 'a中'),       # 1 + 3 + 3 = 7 bytes; cap 5 would bisect 2nd '中' -> trim to 4 bytes
            (6, 'a中中', 'a中'),       # cap 6 would leave 2 bytes of 2nd '中' -> trim to 4 bytes
            (4, 'a😀b', 'a'),          # 1 + 4 + 1 = 6 bytes; cap 4 leaves 3 bytes of '😀' -> trim to 1 byte
        )

        def _run_cap(case):
            cap, payload, expected = case
            log_p = self.bus / 'logs' / f'cap-{cap}.log'
            row = {
                'id': f'cap-{cap}',
                'kind': 'script',
                'engine': 'python',
                'cwd': str(self.proj_a),
                'script': f'import sys; sys.stdout.write({payload!r})',
                'env_json': '{}',
                'timeout_seconds': 15,
            }
            res = exec_mod.run_task_process(row, log_p, cap, lambda p, j: None, lambda: False)
            return res, log_p.read_bytes(), expected

        with ThreadPoolExecutor(max_workers=len(cap_cases)) as pool:
            for res, raw, expected in pool.map(_run_cap, cap_cases):
                self.assertEqual(res['status'], 'completed')
                self.assertTrue(res['log_capped'])
                self.assertEqual(raw.decode('utf-8'), expected)
                self.assertEqual(res['log_bytes'], len(raw))

        # 2. Incomplete 1-3 byte UTF-8 tail at EOF returns has_more=False
        inc_only = self.bus / 'logs' / 'inc-only.log'
        inc_only.write_bytes(b'\xe4\xb8')  # 2 of 3 bytes of '中'
        py_inc = logs_mod.read_log_slice(inc_only, cursor='b:0:1', max_chars=10)
        self.assertEqual(py_inc['content'], '')
        self.assertEqual(py_inc['next_offset'], 0)
        self.assertFalse(py_inc['has_more'])

        inc_tail = self.bus / 'logs' / 'inc-tail.log'
        inc_tail.write_bytes(b'ok\xf0\x9f\x98')  # ASCII + 3 of 4 bytes of '😀'
        py_t1 = logs_mod.read_log_slice(inc_tail, cursor='b:0:1', max_chars=20)
        self.assertEqual(py_t1['content'], 'ok')
        self.assertEqual(py_t1['next_offset'], 2)
        self.assertFalse(py_t1['has_more'])
        py_t2 = logs_mod.read_log_slice(inc_tail, cursor=py_t1['next_cursor'], max_chars=20)
        self.assertEqual(py_t2['content'], '')
        self.assertEqual(py_t2['next_offset'], 2)
        self.assertFalse(py_t2['has_more'])

        # Once the final byte arrives, polling the saved cursor yields the complete character
        with inc_tail.open('ab') as f:
            f.write(b'\x80')
        py_t3 = logs_mod.read_log_slice(inc_tail, cursor=py_t2['next_cursor'], max_chars=20)
        self.assertEqual(py_t3['content'], '😀')
        self.assertEqual(py_t3['next_offset'], 6)
        self.assertFalse(py_t3['has_more'])

        # 3. Mid-chunk and lone invalid UTF-8 bytes advance next_offset cleanly (no infinite loop)
        bad_log = self.bus / 'logs' / 'bad-utf8.log'
        bad_bytes = b'ab\xffcd\xfe\n'
        bad_log.write_bytes(bad_bytes)

        # Python cursor loop with tiny max_chars=2
        cur = 'b:0:1'
        prev_off = -1
        py_chunks: list[str] = []
        for _ in range(10):
            sl = logs_mod.read_log_slice(bad_log, cursor=cur, max_chars=2)
            self.assertGreater(sl['next_offset'], prev_off)
            prev_off = sl['next_offset']
            py_chunks.append(sl['content'])
            cur = sl['next_cursor']
            if not sl['has_more']:
                break
        else:
            self.fail('Python cursor read did not terminate on invalid UTF-8 bytes')
        self.assertEqual(prev_off, len(bad_bytes))
        self.assertEqual(''.join(py_chunks), 'ab\ufffdcd\ufffd\n')

        # Lone invalid byte at EOF also advances instead of stalling
        lone_bad = self.bus / 'logs' / 'lone-bad.log'
        lone_bad.write_bytes(b'\xff')
        py_lone = logs_mod.read_log_slice(lone_bad, cursor='b:0:1', max_chars=10)
        self.assertEqual(py_lone['content'], '\ufffd')
        self.assertEqual(py_lone['next_offset'], 1)
        self.assertFalse(py_lone['has_more'])

    def test_split_crlf_and_split_osc_across_4096_chunks(self):
        # 1. Unit check for split OSC and ANSI_RE not stripping lone \x1b]
        ready, carry = exec_mod._split_incomplete_ansi('foo\x1b]0;secret_title\x1b')
        self.assertEqual((ready, carry), ('foo', '\x1b]0;secret_title\x1b'))
        self.assertEqual(logs_mod.strip_ansi('foo\x1b]0;secret_title\x1b\\bar'), 'foobar')
        self.assertEqual(logs_mod.strip_ansi('foo\x1b]unclosed'), 'foo\x1b]unclosed')

        # 2 & 3. Split \r\n and split OSC across 4096-byte pipe read boundaries (run concurrently)
        crlf_log = self.bus / 'logs' / 'split-crlf.log'
        crlf_row = {
            'id': 'split-crlf',
            'kind': 'script',
            'engine': 'python',
            'cwd': str(self.proj_a),
            'script': (
                'import os, time\n'
                'os.write(1, b"A" * 4095 + b"\\r")\n'
                'time.sleep(0.02)\n'
                'os.write(1, b"\\nB\\r\\n")\n'
            ),
            'env_json': '{}',
            'timeout_seconds': 15,
        }
        osc_log = self.bus / 'logs' / 'split-osc.log'
        osc_row = {
            'id': 'split-osc',
            'kind': 'script',
            'engine': 'python',
            'cwd': str(self.proj_a),
            'script': (
                'import os, time\n'
                'os.write(1, b"X" * 4075 + b"\\x1b]0;LEAK_CHECK_TITLE\\x1b")\n'
                'time.sleep(0.02)\n'
                'os.write(1, b"\\\\AFTER\\n")\n'
            ),
            'env_json': '{}',
            'timeout_seconds': 15,
        }
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_crlf = pool.submit(exec_mod.run_task_process, crlf_row, crlf_log, 64 * 1024, lambda p, j: None, lambda: False)
            f_osc = pool.submit(exec_mod.run_task_process, osc_row, osc_log, 64 * 1024, lambda p, j: None, lambda: False)
            res_crlf = f_crlf.result()
            res_osc = f_osc.result()
        self.assertEqual(res_crlf['status'], 'completed')
        self.assertEqual(crlf_log.read_bytes(), b'A' * 4095 + b'\nB\n')
        self.assertEqual(res_crlf['output_lines'], 2)
        self.assertEqual(res_osc['status'], 'completed')
        osc_text = osc_log.read_text(encoding='utf-8')
        self.assertNotIn('LEAK_CHECK_TITLE', osc_text)
        self.assertEqual(osc_text, 'X' * 4075 + 'AFTER\n')

    def test_consume_junction_and_isolate_receipt_failures(self):
        worker = self._new_worker()
        channel = shims_mod.sync_channel(self.proj_a / '.gemini-bus')
        link = channel / 'in' / 'linked.json'
        sentinel = self.proj_b / 'keep'
        sentinel.touch()
        self._mk_junction(link, self.proj_b)
        self.assertTrue(worker._consume(link))
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(sentinel.is_file())

        for tid in ('failed', 'existing', 'folder', 'other'):
            cfg_mod.atomic_write(channel / 'in' / f'{tid}.json', {'id': tid})
        old = channel / 'out' / 'existing.json'
        old.write_bytes(b'original')
        (channel / 'out' / 'folder.json').mkdir()

        def write(path, *args, **kwargs):
            if path.name == 'failed.json':
                raise OSError('receipt failed')
            return cfg_mod.atomic_write_pinned(path, *args, **kwargs)

        with mock.patch.object(shims_mod, 'atomic_write_pinned', side_effect=write):
            self.assertEqual(shims_mod.quarantine_preexisting_requests(channel), 4)
        self.assertTrue((channel / 'out' / 'folder-quarantined.json').is_file())
        self.assertEqual(old.read_bytes(), b'original')
        self.assertEqual(list((channel / 'in').iterdir()), [])
        self.assertTrue((channel / 'out' / 'existing-quarantined.json').exists())
        self.assertTrue((channel / 'out' / 'other.json').exists())

    def test_p0_5_ntfs_junction_at_in_dir_rejected_and_victim_untouched(self):
        victim = self.tmp / 'victim_dir'
        victim.mkdir(parents=True, exist_ok=True)
        victim_file = victim / 'precious.json'
        victim_payload = json.dumps({'id': 'victim-1', 'cwd': str(self.proj_a), 'cmd': 'echo SHOULD_NOT_RUN'})
        victim_file.write_text(victim_payload, encoding='utf-8')

        # 1. Pre-existing junction at .gemini-bus/in -> excluded by _reload_channels and victim untouched
        bad_proj = self.tmp / 'junc_in_proj'
        bad_bus = bad_proj / '.gemini-bus'
        bad_bus.mkdir(parents=True, exist_ok=True)
        self._mk_junction(bad_bus / 'in', victim)

        cfg = cfg_mod.normalize_config({'attached_projects': [str(bad_proj)]})
        cfg_mod.save_config(cfg)
        bw = self._new_worker()
        bw._reload_channels(force=True)
        watched = {str(c).casefold() for c in bw._channels}
        self.assertNotIn(str(bad_bus).casefold(), watched)
        bw._poll_once()
        self.assertTrue(victim_file.is_file(), 'Victim .json was deleted through junction!')
        self.assertEqual(victim_file.read_text(encoding='utf-8'), victim_payload)
        self.assertIsNone(bw.db.get('victim-1'))
        self.assertFalse((bad_bus / 'out' / 'victim-1.json').exists())

        # 2. Post-sync swap of .gemini-bus/in to junction -> _poll_once skips without reading/deleting victim
        swap_proj = self.tmp / 'swap_in_proj'
        swap_bus = swap_proj / '.gemini-bus'
        shims_mod.sync_channel(swap_bus)
        cfg2 = cfg_mod.normalize_config({'attached_projects': [str(swap_proj)]})
        cfg_mod.save_config(cfg2)
        bw._reload_channels(force=True)
        self.assertIn(str(swap_bus).casefold(), {str(c).casefold() for c in bw._channels})

        (swap_bus / 'in').rmdir()
        self._mk_junction(swap_bus / 'in', victim)
        bw._poll_once()
        self.assertTrue(victim_file.is_file(), 'Victim .json was deleted after post-sync junction swap!')
        self.assertEqual(victim_file.read_text(encoding='utf-8'), victim_payload)
        self.assertIsNone(bw.db.get('victim-1'))

        # Force reload excludes the swapped channel
        bw._reload_channels(force=True)
        self.assertNotIn(str(swap_bus).casefold(), {str(c).casefold() for c in bw._channels})

    def test_p1_10_non_atomic_partial_json_and_delayed_malformed_rejection(self):
        bw = self._new_worker()
        self.addCleanup(bw.stop)
        bw._reload_channels(force=True)
        bw._pending_bad_grace = 0.45

        def poll(now):
            # Keep the task executor and unittest deadlines on the real clock.
            with mock.patch.object(worker_mod, 'time', wraps=time) as clock:
                clock.monotonic.return_value = now
                bw._poll_once()

        def assert_pending(path, receipt, start):
            for now in (start, start + 0.2):
                poll(now)
                self.assertTrue(path.is_file())
                self.assertFalse(receipt.exists())
                self.assertIn(str(path).casefold(), bw._pending_bad)

        partial = self.bus / 'in/partial-ok.json'
        out_ok = self.bus / 'out/partial-ok.json'
        partial.write_text('{"id":"partial-ok","cwd":', encoding='utf-8')
        assert_pending(partial, out_ok, 100.0)
        partial.write_text(json.dumps({
            'id': 'partial-ok', 'cwd': str(self.proj_a),
            'engine': 'python', 'script': 'print("PARTIAL_COMPLETE_OK")',
        }), encoding='utf-8')
        poll(100.25)
        self.assertFalse(partial.exists())
        self.assertNotIn(str(partial).casefold(), bw._pending_bad)
        deadline = time.monotonic() + 8
        while not out_ok.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        result = cfg_mod.load_json(out_ok)
        self.assertEqual(result['status'], 'completed', result)
        self.assertIn('PARTIAL_COMPLETE_OK', result['summary'])

        bad = self.bus / 'in/truly-bad.json'
        out_bad = self.bus / 'out/truly-bad.json'
        bad.write_text('{"broken":', encoding='utf-8')
        assert_pending(bad, out_bad, 200.0)
        poll(200.6)
        self.assertFalse(bad.exists())
        self.assertNotIn(str(bad).casefold(), bw._pending_bad)
        result = cfg_mod.load_json(out_bad)
        self.assertEqual((result['status'], result['error']), ('rejected', 'invalid_json'))

    def test_p1_11_long_id_conflict_filename_and_cross_channel_idempotent_replay(self):
        shims_mod.sync_channel(self.proj_a / '.gemini-bus')
        self._start_worker({'attached_projects': [str(self.proj_a)]})

        long_id = 'longid_' + ('a' * 53)
        self.assertEqual(len(long_id), 60)
        self.assertIsNotNone(cfg_mod.TASK_ID_RE.fullmatch(long_id))

        cnt_script = (
            'from pathlib import Path\n'
            'p = Path("replay_cnt.txt")\n'
            'n = int(p.read_text()) + 1 if p.exists() else 1\n'
            'p.write_text(str(n))\n'
            'print(f"RUN_{n}")\n'
        )
        orig_payload = {'id': long_id, 'cwd': str(self.proj_a), 'engine': 'python', 'script': cnt_script}
        cfg_mod.atomic_write(self.bus / 'in' / f'{long_id}.json', orig_payload)

        orig_out = self.bus / 'out' / f'{long_id}.json'
        r_orig = self._wait_json(orig_out, lambda r: r['status'] not in ('pending', 'running'))
        self.assertEqual(r_orig['status'], 'completed')
        self.assertEqual((self.proj_a / 'replay_cnt.txt').read_text(encoding='utf-8'), '1')

        # 1. Pure-file >55-char ID conflict writes out/<id[:55]>-conflict.json (matching TASK_ID_RE, never err-<hex>.json)
        # 2. Cross-channel idempotent replay mirrors result to requesting channel without re-running
        conflict_payload = {'id': long_id, 'cwd': str(self.proj_a), 'engine': 'python', 'script': 'print("DIFFERENT")'}
        expected_conflict_id = f'{long_id[:55]}-conflict'
        self.assertIsNotNone(cfg_mod.TASK_ID_RE.fullmatch(expected_conflict_id))
        proj_bus = self.proj_a / '.gemini-bus'
        cfg_mod.atomic_write(self.bus / 'in' / f'{long_id}.json', conflict_payload)
        cfg_mod.atomic_write(proj_bus / 'in' / f'{long_id}.json', orig_payload)

        conflict_out = self.bus / 'out' / f'{expected_conflict_id}.json'
        r_conf = self._wait_json(conflict_out)
        self.assertEqual(r_conf['status'], 'rejected')
        self.assertEqual(r_conf['error'], 'request_id_conflict')
        self.assertEqual(r_conf['existing_id'], long_id)
        self.assertEqual(list((self.bus / 'out').glob('err-*.json')), [])
        self.assertEqual(self._wait_json(orig_out)['status'], 'completed')

        mirrored_out = proj_bus / 'out' / f'{long_id}.json'
        r_mir = self._wait_json(mirrored_out)
        self.assertEqual(r_mir['status'], 'completed')
        self.assertIn('RUN_1', r_mir['summary'])
        self.assertEqual((self.proj_a / 'replay_cnt.txt').read_text(encoding='utf-8'), '1')

    def test_p1_12_powershell_engine_live_small_stream_and_job_tree_kill(self):
        proj_c = self.tmp / 'proj_c'
        proj_c.mkdir()
        init_git_dir(proj_c)
        self._start_worker({'max_workers': 3})

        # 1. Start real -Engine powershell, live-stream, and Job Object tree-kill concurrently across proj_a/proj_b/proj_c
        ps_script = "param([string]$Tag = '中文输出-测试')\nWrite-Output $Tag\nexit 3\n"
        self._submit('ps-zh-exit3', cwd=proj_c, engine='powershell', script=ps_script)

        # 2. Live streaming < 4 KiB stdout readable via cursor BEFORE process exits
        gate_file = self.proj_a / 'stream_release.gate'
        live_script = (
            'import time\n'
            'from pathlib import Path\n'
            'print("LIVE_SMALL_CHUNK", flush=True)\n'
            'gate = Path("stream_release.gate")\n'
            'deadline = time.monotonic() + 15.0\n'
            'while not gate.exists() and time.monotonic() < deadline:\n'
            '    time.sleep(0.005)\n'
            'print("LIVE_AFTER_GATE", flush=True)\n'
        )
        cfg_mod.atomic_write(
            self.bus / 'in' / 'live-small.json',
            {'id': 'live-small', 'cwd': str(self.proj_a), 'engine': 'python', 'script': live_script, 'timeout': 30},
        )

        # 3. Kick off parent + child Job Object process tree kill on proj_b concurrently
        child_pid_file = self.proj_b / 'child.pid'
        tree_script = (
            'import subprocess, sys, time\n'
            'from pathlib import Path\n'
            'p = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(30)"], '
            'creationflags=subprocess.CREATE_NO_WINDOW)\n'
            'Path("child.tmp").write_text(str(p.pid), encoding="ascii")\n'
            'Path("child.tmp").replace("child.pid")\n'
            'print("CHILD_SPAWNED", p.pid, flush=True)\n'
            'time.sleep(30)\n'
        )
        cfg_mod.atomic_write(
            self.bus / 'in' / 'tree-kill.json',
            {'id': 'tree-kill', 'cwd': str(self.proj_b), 'engine': 'python', 'script': tree_script, 'timeout': 30},
        )

        log_file = self.bus / 'logs' / 'live-small.log'
        seen_live = None
        deadline = time.monotonic() + 8.0
        try:
            while time.monotonic() < deadline:
                if log_file.is_file() and log_file.stat().st_size > 0:
                    sl = logs_mod.read_log_slice(log_file, cursor='b:0:1', max_chars=200)
                    if 'LIVE_SMALL_CHUNK' in sl.get('content', ''):
                        seen_live = sl
                        break
                time.sleep(0.003)
            self.assertIsNotNone(seen_live, '< 4 KiB stdout was not flushed live before process exit')
            row_mid = self.bw.db.get('live-small')
            self.assertEqual(row_mid['status'], 'running', 'Process exited before live read completed')
        finally:
            gate_file.write_text('release', encoding='utf-8')

        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        def child_alive(handle):
            code = wintypes.DWORD()
            self.assertTrue(k32.GetExitCodeProcess(handle, ctypes.byref(code)))
            return code.value == 259  # STILL_ACTIVE

        def cleanup_child(handle):
            try:
                if child_alive(handle):
                    k32.TerminateProcess(handle, 1)
            finally:
                k32.CloseHandle(handle)

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not child_pid_file.is_file():
            time.sleep(0.003)
        self.assertTrue(child_pid_file.is_file(), 'Parent script did not spawn child process')
        child_pid = int(child_pid_file.read_text(encoding='utf-8').strip())
        # Keep the same kernel object for verification and cleanup, even after exit.
        handle = k32.OpenProcess(0x1001, False, child_pid)
        self.assertTrue(handle, ctypes.get_last_error())
        self.addCleanup(cleanup_child, handle)
        self.assertTrue(child_alive(handle), f'Child PID {child_pid} was not alive before cancel')

        can_res = self._cancel('tree-kill')
        self.assertEqual(can_res['status'], 'cancelled')

        kill_deadline = time.monotonic() + 3.0
        while time.monotonic() < kill_deadline and child_alive(handle):
            time.sleep(0.003)
        self.assertFalse(child_alive(handle), f'Grandchild PID {child_pid} survived Job Object tree kill!')

        done_live = self._receipt('live-small')
        self.assertEqual(done_live['status'], 'completed')
        tail_sl = logs_mod.read_log_slice(log_file, cursor=seen_live['next_cursor'], max_chars=200)
        self.assertIn('LIVE_AFTER_GATE', tail_sl['content'])

        ps_res = self._receipt('ps-zh-exit3')
        self.assertEqual(ps_res['status'], 'failed')
        self.assertEqual(ps_res['exit_code'], 3)
        self.assertIn('中文输出-测试', ps_res['summary'])

    def test_p2_startup_hkcu_run_short_log_summary_worktree_exclude_and_db_cas(self):
        # 1. startup.py writes and removes HKCU Run pythonw.exe entry cleanly
        self.enterContext(mock.patch.object(cfg_mod, '_check_ancestor_dirs_write_acl', return_value=[]))
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.app)['ok'])
        run_py = self.app / 'gemini_bus' / 'run.py'
        run_py.parent.mkdir(parents=True, exist_ok=True)
        run_py.touch()
        entry = startup_mod.install_startup()
        self.assertEqual(entry, startup_mod.startup_entry())
        self.assertTrue(startup_mod.is_installed())
        cmd_val, _ = startup_mod._read_startup_reg()
        self.assertIn('pythonw.exe', cmd_val.lower())
        self.assertIn(f'-I -B -X utf8 "{run_py}" start', cmd_val)
        self.assertTrue(startup_mod.uninstall_startup())
        self.assertFalse(startup_mod.uninstall_startup())

        # 2. summarize_log() on <= 10 long lines produces valid start_line <= end_line with no duplication
        short_log = self.bus / 'logs' / 'short-long.log'
        short_log.parent.mkdir(parents=True, exist_ok=True)
        lines = [f'LINE_{i}_START:' + ('X' * 1000) + f':LINE_{i}_END' for i in range(1, 6)]
        short_log.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        summary, next_read, truncated, readable = logs_mod.summarize_log(
            short_log, 0, 'completed', short_log.stat().st_size, False,
        )
        self.assertTrue(truncated)
        self.assertEqual(readable, 5)
        self.assertIsNotNone(next_read)
        self.assertLessEqual(next_read['start_line'], next_read['end_line'])
        self.assertEqual(next_read['start_line'], 1)
        self.assertEqual(next_read['end_line'], 5)
        self.assertEqual(next_read['file'], 'logs/short-long.log')
        self.assertEqual(summary.count('LINE_1_START:'), 1)

        # 3. add_git_exclude() works on Git worktree .git file with commondir
        main_git = self.tmp / 'main_repo' / '.git'
        init_git_dir(main_git.parent)
        wt_meta = main_git / 'worktrees' / 'wt1'
        wt_proj = self.tmp / 'wt1_proj'
        for d in (wt_meta, wt_proj):
            d.mkdir(parents=True, exist_ok=True)
        (wt_meta / 'commondir').write_text('../..\n', encoding='utf-8')
        (wt_proj / '.git').write_text(f'gitdir: {wt_meta}\n', encoding='utf-8')
        (wt_meta / 'gitdir').write_text(f'{wt_proj / ".git"}\n', encoding='utf-8')
        self.assertTrue(shims_mod.add_git_exclude(wt_proj))
        exclude_content = (main_git / 'info' / 'exclude').read_text(encoding='utf-8')
        self.assertIn('.gemini-bus/', exclude_content)
        self.assertFalse(shims_mod.add_git_exclude(wt_proj))

        # 4. BusDB.update(expected_status=...) CAS contract
        db = self.enterContext(db_mod.BusDB(self.state / 'bus.db'))
        db.insert(make_task_row(self.bus, self.proj_a, 'cas-pending-1'))
        self.assertFalse(db.update('cas-pending-1', expected_status='running', status='cancelled'))
        self.assertTrue(db.update('cas-pending-1', expected_status='pending', status='cancelled'))
        self.assertFalse(db.update('cas-pending-1', expected_status='pending', status='running'))
        self.assertEqual(db.get('cas-pending-1')['status'], 'cancelled')

        # Worker _schedule_pending() honors external pending->cancelled CAS race without relaunching
        db.insert(make_task_row(self.bus, self.proj_a, 'cas-race-2', cmd='echo should_not_run'))
        bw_cas = self._new_worker()
        orig_by_status = bw_cas.db.by_status

        def _raced_by_status(st: str):
            rows = orig_by_status(st)
            if st == 'pending':
                db.update('cas-race-2', expected_status='pending', status='cancelled', finished_at=cfg_mod.utc_now(), exit_code=-15)
            return rows

        with mock.patch.object(bw_cas.db, 'by_status', side_effect=_raced_by_status):
            launched = bw_cas._schedule_pending()
        self.assertFalse(launched)
        self.assertEqual(db.get('cas-race-2')['status'], 'cancelled')
        self.assertEqual(bw_cas._active, {})
        self.assertEqual(bw_cas._threads, {})

    def test_ux_polish_config_error_cross_channel_inflight_replay_and_ps_ok_propagation(self):
        # 1. _config_error fails closed in worker._ingest_request() (error='config_error', not cwd_not_allowed)
        #    and skips _prune_old() so broken config.json never deletes task history!
        shims_mod.sync_channel(self.bus)
        old_ts = '2020-01-01T00:00:00.000+00:00'
        db = self.enterContext(db_mod.BusDB(self.state / 'bus.db'))
        for i in range(60):
            db.insert(make_task_row(
                self.bus, self.proj_a, f'old-hist-{i:02d}', payload_sha=f'sha{i}', status='completed',
                created_at=old_ts, started_at=old_ts, updated_at=old_ts, finished_at=old_ts,
                exit_code=0, summary='old', output_lines=1, readable_lines=1, log_bytes=4,
            ))
        (self.state / 'config.json').write_text('{corrupt config json', encoding='utf-8')
        bw_bad = self._new_worker()
        self.assertTrue(bw_bad.cfg.get('_config_error'))

        req_bad = self.bus / 'in' / 'cfg-err-1.json'
        cfg_mod.atomic_write(req_bad, {'id': 'cfg-err-1', 'cwd': str(self.proj_a), 'cmd': 'echo should_not_run'})
        self.assertTrue(bw_bad._ingest_request(self.bus, req_bad))
        out_bad = self.bus / 'out' / 'cfg-err-1.json'
        self.assertTrue(out_bad.is_file())
        rej = json.loads(out_bad.read_text(encoding='utf-8'))
        self.assertEqual(rej['status'], 'rejected')
        self.assertEqual(rej['error'], 'config_error')
        self.assertIn('config.json', rej['message'])
        self.assertIsNone(bw_bad.db.get('cfg-err-1'))

        bw_bad._prune_old()
        self.assertEqual(len(db.recent(100)), 60, '_prune_old() must skip pruning when _config_error is set')

        # Restore valid config.json before starting live worker for cross-channel replay & PS tests
        proj_c = self.tmp / 'proj_c'
        proj_d = self.tmp / 'proj_d'
        proj_e = self.tmp / 'proj_e'
        for d in (proj_c, proj_d, proj_e):
            d.mkdir()
            init_git_dir(d)
        shims_mod.sync_channel(self.proj_a / '.gemini-bus')
        self._start_worker({'attached_projects': [str(self.proj_a)], 'max_workers': 4})
        # Allow all 4 PowerShell exit-code cases + proj_a replay to run in one parallel wave inside this test.
        with self.bw._lock:
            self.bw.cfg['max_workers'] = 5

        # 2. Cross-channel idempotent replay while task is still running AND while queued pending
        #    delivers out/<id>.json to BOTH central and project channels upon completion (runs only once!).
        started_flag = self.proj_a / 'replay_started.flag'
        gate_flag = self.proj_a / 'replay_release.gate'
        run_cnt_file = self.proj_a / 'live_replay_cnt.txt'
        running_script = (
            'import time\n'
            'from pathlib import Path\n'
            'c = Path("live_replay_cnt.txt")\n'
            'n = int(c.read_text()) + 1 if c.exists() else 1\n'
            'c.write_text(str(n))\n'
            'Path("replay_started.flag").write_text("started")\n'
            'deadline = time.monotonic() + 15.0\n'
            'while not Path("replay_release.gate").exists() and time.monotonic() < deadline:\n'
            '    time.sleep(0.005)\n'
            'print(f"RUNNING_REPLAY_OK_{n}")\n'
        )
        pending_script = (
            'from pathlib import Path\n'
            'c = Path("pending_replay_cnt.txt")\n'
            'n = int(c.read_text()) + 1 if c.exists() else 1\n'
            'c.write_text(str(n))\n'
            'print(f"PENDING_REPLAY_OK_{n}")\n'
        )
        proj_bus = self.proj_a / '.gemini-bus'
        run_payload = {'id': 'replay-running-1', 'cwd': str(self.proj_a), 'engine': 'python', 'script': running_script, 'timeout': 30}
        pend_payload = {'id': 'replay-pending-1', 'cwd': str(self.proj_a), 'engine': 'python', 'script': pending_script, 'timeout': 30}

        # Submit replay-running-1 and all 4 PowerShell cases together across 5 disjoint workspaces.
        try:
            cfg_mod.atomic_write(self.bus / 'in' / 'replay-running-1.json', run_payload)
            self._submit('ps-write-err', cwd=self.proj_b, engine='powershell', script='Write-Error "non_terminating_boom"')
            self._submit('ps-normal-ok', cwd=proj_c, engine='powershell', script='Write-Output "PS_NORMAL_OK"')
            self._submit('ps-explicit-3', cwd=proj_d, engine='powershell', script='Write-Output "EX3_TAG"; exit 3')
            self._submit('ps-we-exit0', cwd=proj_e, engine='powershell', script='Write-Error "soft_warn"; exit 0')
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not started_flag.is_file():
                time.sleep(0.003)
            self.assertTrue(started_flag.is_file(), 'First task did not start running')
            self.assertEqual(self.bw.db.get('replay-running-1')['status'], 'running')

            # Submit second task on same workspace -> stays 'pending' behind replay-running-1
            cfg_mod.atomic_write(self.bus / 'in' / 'replay-pending-1.json', pend_payload)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and self.bw.db.get('replay-pending-1') is None:
                time.sleep(0.003)
            self.assertEqual(self.bw.db.get('replay-pending-1')['status'], 'pending')

            # Replay BOTH payloads onto the secondary channel while one is running and the other is pending
            dup_run_in = proj_bus / 'in' / 'replay-running-1.json'
            dup_pend_in = proj_bus / 'in' / 'replay-pending-1.json'
            cfg_mod.atomic_write(dup_run_in, run_payload)
            cfg_mod.atomic_write(dup_pend_in, pend_payload)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and (dup_run_in.exists() or dup_pend_in.exists()):
                time.sleep(0.003)
            self.assertFalse(dup_run_in.exists(), 'Running replay request was not consumed')
            self.assertFalse(dup_pend_in.exists(), 'Pending replay request was not consumed')
            self.assertFalse((proj_bus / 'out' / 'replay-running-1.json').exists())
            self.assertFalse((proj_bus / 'out' / 'replay-pending-1.json').exists())
        finally:
            gate_flag.write_text('go', encoding='utf-8')

        expected_outs = [
            self.bus / 'out' / 'replay-running-1.json',
            proj_bus / 'out' / 'replay-running-1.json',
            self.bus / 'out' / 'replay-pending-1.json',
            proj_bus / 'out' / 'replay-pending-1.json',
        ]
        out_data = {out_p: self._wait_json(out_p) for out_p in expected_outs}
        for out_p, data in out_data.items():
            self.assertEqual(data['status'], 'completed', f'Unexpected status in {out_p}: {data}')
        self.assertIn('RUNNING_REPLAY_OK_1', out_data[proj_bus / 'out' / 'replay-running-1.json']['summary'])
        self.assertIn('PENDING_REPLAY_OK_1', out_data[proj_bus / 'out' / 'replay-pending-1.json']['summary'])
        self.assertEqual(run_cnt_file.read_text(encoding='utf-8'), '1')
        self.assertEqual((self.proj_a / 'pending_replay_cnt.txt').read_text(encoding='utf-8'), '1')
        self.assertEqual(self.bw._extra_channels, {})

        r_we = self._receipt('ps-write-err')
        self.assertEqual(r_we['status'], 'failed')
        self.assertEqual(r_we['exit_code'], 1)
        self.assertIn('non_terminating_boom', r_we['summary'].replace('\n', ''))

        r_ok = self._receipt('ps-normal-ok')
        self.assertEqual(r_ok['status'], 'completed')
        self.assertEqual(r_ok['exit_code'], 0)
        self.assertIn('PS_NORMAL_OK', r_ok['summary'])

        r_ex3 = self._receipt('ps-explicit-3')
        self.assertEqual(r_ex3['status'], 'failed')
        self.assertEqual(r_ex3['exit_code'], 3)
        self.assertIn('EX3_TAG', r_ex3['summary'])

        r_ex0 = self._receipt('ps-we-exit0')
        self.assertEqual(r_ex0['status'], 'completed')
        self.assertEqual(r_ex0['exit_code'], 0)

    def test_a6_07_worker_loop_adaptive_backoff_and_periodic_heartbeat_prune(self):
        # 1. BusWorker._loop adaptive backoff: idle (0.05 -> 0.1 -> 0.25 -> 0.5 -> 0.5),
        #    did_work resets to 0.05, _pending_bad caps at 0.1, exception jumps to 0.5.
        bw = self._new_worker()
        waits: list[float] = []
        outcomes = [False, False, False, False, False, True, False, False, RuntimeError('boom')]
        idx = 0

        def fake_poll():
            nonlocal idx
            if idx == 6:
                bw._pending_bad['p'] = (1, 1, 0.0)
            elif idx == 8:
                bw._pending_bad.clear()
            res = outcomes[idx]
            idx += 1
            if isinstance(res, Exception):
                raise res
            return res

        class RecordingEvent:
            def __init__(self):
                self._set = False

            def is_set(self):
                return self._set

            def set(self):
                self._set = True

            def wait(self, timeout=None):
                waits.append(timeout)
                if idx >= len(outcomes):
                    self._set = True
                return self._set

        bw._stop_event = RecordingEvent()
        with (
            mock.patch.object(bw, '_poll_once', side_effect=fake_poll),
            mock.patch.object(worker_mod, 'log_worker_error') as log_err,
        ):
            bw._loop()
        self.assertEqual(waits, [0.1, 0.25, 0.5, 0.5, 0.5, 0.05, 0.1, 0.1, 0.5])
        log_err.assert_called_once()

        # 2. _poll_once triggers periodic heartbeat (_publish_state) and 300s _prune_old
        cfg_mod.save_config({})
        bw2 = self._new_worker()
        bw2._reload_channels(force=True)
        now = 1000.0
        bw2._last_scan = now
        bw2._last_heartbeat = now
        bw2._last_prune = now
        bw2._has_pending_hint = False
        bw2._last_pending_check = now
        with (
            mock.patch.object(worker_mod, 'time', wraps=time) as clock,
            mock.patch.object(bw2, '_publish_state') as pub,
            mock.patch.object(bw2, '_prune_old') as prune,
        ):
            clock.monotonic.side_effect = lambda: now
            bw2._poll_once()
            pub.assert_not_called()
            prune.assert_not_called()

            now += bw2.cfg['heartbeat_interval'] + 1.0
            bw2._poll_once()
            pub.assert_called_once_with(alive=True)
            prune.assert_not_called()

            now += 305.0
            bw2._poll_once()
            prune.assert_called_once()

    def test_f22_worker_init_defers_registry_and_tool_probing_until_reload(self):
        with (
            mock.patch.object(worker_mod, 'read_registry_path', return_value=['C:\\Tools']) as reg_mock,
            mock.patch.object(worker_mod, 'detect_tools', return_value={'python': '3.14'}) as tools_mock,
        ):
            bw = self._new_worker()
            reg_mock.assert_not_called()
            tools_mock.assert_not_called()
            self.assertEqual(bw._registry_path, [])
            self.assertEqual(bw._tools, {})
            self.assertEqual(bw._env_refreshed_at, '')
            bw._reload_channels(force=True)
            reg_mock.assert_called_once()
            tools_mock.assert_called_once_with(registry_path=['C:\\Tools'])
            self.assertEqual(bw._registry_path, ['C:\\Tools'])
            self.assertEqual(bw._tools, {'python': '3.14'})
            self.assertTrue(bw._env_refreshed_at)

    def test_f23_log_worker_error_pins_dir_rejects_junction_and_follows_config_mod(self):
        # 1. Dynamic _config_mod.WORKER_LOG override is honored and pins parent dir.
        alt_dir = self.tmp / 'alt_state'
        alt_log = alt_dir / 'custom_worker.log'
        with (
            mock.patch.object(cfg_mod, 'WORKER_LOG', alt_log),
            mock.patch.object(worker_mod, 'pin_dir_handles', wraps=worker_mod.pin_dir_handles) as pin_spy,
        ):
            worker_mod.log_worker_error('custom_stage', RuntimeError('custom_boom'))
        pin_spy.assert_called_once()
        self.assertIn('custom_stage: RuntimeError: custom_boom', alt_log.read_text(encoding='utf-8'))

        # 2. Junctioned parent dir is rejected before opening WORKER_LOG.
        real_victim = self.tmp / 'victim_dir'
        real_victim.mkdir()
        j_parent = self.tmp / 'j_state'
        self._mk_junction(j_parent, real_victim)
        with mock.patch.object(cfg_mod, 'WORKER_LOG', j_parent / 'worker.log'):
            worker_mod.log_worker_error('junction_stage', RuntimeError('should_not_write'))
        self.assertFalse((real_victim / 'worker.log').exists())

        # 3. Rotation target that is a junction is rejected instead of replaced.
        rot_dir = self.tmp / 'rot_state'
        rot_dir.mkdir()
        rot_log = rot_dir / 'worker.log'
        rot_log.write_bytes(b'x' * (1024 * 1024))
        self._mk_junction(rot_dir / 'worker.log.1', real_victim)
        with mock.patch.object(cfg_mod, 'WORKER_LOG', rot_log):
            worker_mod.log_worker_error('rot_stage', RuntimeError('blocked_rotate'))
        self.assertEqual(rot_log.stat().st_size, 1024 * 1024)

if __name__ == '__main__':
    unittest.main()
