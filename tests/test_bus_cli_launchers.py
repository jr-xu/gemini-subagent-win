"""Isolated Windows CLI subcommand and .cmd launcher regression tests."""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import textwrap
import threading
import time
import tomllib
import unittest
from unittest import mock

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gemini_bus.cli as cli
import gemini_bus.config as cfg_mod
import gemini_bus.db as db_mod
import gemini_bus.dock_uia as uia_mod
import gemini_bus.executor as exec_mod
import gemini_bus.startup as startup_mod
import gemini_bus.worker as worker_mod

from scripts import verify as verify_mod
from tests._helpers import (
    CMD, PS5, REPO_ROOT, IsolatedBusTestCase, init_git_dir, make_shared_temp_dir, make_task_row, make_temp_dir,
    start_worker_background, stop_worker_background,
)

_REAL_SLEEP = time.sleep


class _FastStopEvent(threading.Event):
    """Keep real BusWorker poll loops responsive in tests without altering production backoff."""

    def wait(self, timeout=None):
        if timeout is not None and timeout > 0.003:
            timeout = 0.003
        return super().wait(timeout)


class TestBusCliAndLaunchers(IsolatedBusTestCase):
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

    def tearDown(self):
        if self.bw is not None:
            stop_worker_background(self.bw, timeout=5.0)
            self.bw = None
        super().tearDown()

    def _new_worker(self):
        worker = worker_mod.BusWorker()
        worker._stop_event = _FastStopEvent()
        self.addCleanup(worker.db.close)
        return worker

    def _start_worker(self, overrides: dict | None = None) -> worker_mod.BusWorker:
        if overrides:
            cfg = cfg_mod.normalize_config(overrides)
            cfg_mod.save_config(cfg)
        self.bw = worker_mod.BusWorker()
        self.bw._stop_event = _FastStopEvent()
        with mock.patch.object(self.bw, '_ensure_private_dirs_acl'):
            start_worker_background(self.bw)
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

    def _junction_python(self, directory: Path) -> str:
        """Expose sys.executable on PATH via an NTFS junction (avoids copying ~20 MB of DLLs)."""
        directory.parent.mkdir(parents=True, exist_ok=True)
        self._mk_junction(directory, Path(sys.executable).parent)
        return os.pathsep.join((str(directory), str(Path(CMD).parent)))

    def _submit(self, tid, *, channel=None, cwd=None, **payload):
        channel = channel or self.bus
        cfg_mod.atomic_write(channel / 'in' / f'{tid}.json', {
            'id': tid, 'cwd': str(self.proj_a if cwd is None else cwd), **payload,
        })

    def _launcher_fixture(self, name: str = 'tmp_launcher'):
        root = self.tmp / name
        (root / 'gemini_bus').mkdir(parents=True)
        (root / 'gemini_bus/run.py').write_text(
            "import json, sys\nprint(json.dumps({'executable': sys.executable, 'argv': sys.argv[1:]}))\n",
            encoding='ascii',
        )
        for launcher in ('gemini-bus.cmd', 'gemini-subagent-mcp.cmd'):
            shutil.copyfile(REPO_ROOT / launcher, root / launcher)
        (root / 'appdata').mkdir()
        return root

    def _check_launchers(self, root, search, expected):
        env = dict(os.environ, APPDATA=str(root / 'appdata'), PATH=os.pathsep.join(map(str, search)))
        specs = [
            ('gemini-bus.cmd', ['probe', 'two words']),
            ('gemini-subagent-mcp.cmd', ['mcp']),
        ]

        def _invoke(spec):
            name, expected_argv = spec
            proc = subprocess.run(
                [CMD, '/d', '/c', name, 'probe', 'two words'], cwd=root, env=env,
                capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return name, expected_argv, proc

        with ThreadPoolExecutor(max_workers=len(specs)) as pool:
            results = list(pool.map(_invoke, specs))
        for name, expected_argv, proc in results:
            with self.subTest(launcher=name, expected=expected):
                if expected is None:
                    self.assertEqual(proc.returncode, 1)
                    self.assertEqual(proc.stdout, b'')
                    self.assertIn(b'Python 3.11+', proc.stderr)
                    continue
                self.assertEqual(proc.returncode, 0, proc.stderr)
                data = json.loads(proc.stdout)
                raw = json.dumps(data).encode('ascii')
                self.assertIn(proc.stdout, (raw + b'\n', raw + b'\r\n'))
                # Resolving the junctions here would make every candidate identical.
                self.assertEqual(Path(data['executable']), expected / 'python.exe')
                self.assertEqual(data['argv'], expected_argv)

    def _ingest(self, bw, name, **payload):
        path = self.bus / 'in' / f'{name}.json'
        cfg_mod.atomic_write(path, {'cwd': str(self.proj_a), **payload})
        self.assertTrue(bw._ingest_request(self.bus, path))
        return bw.db.get(name)

    def _cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = cli.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_f01_attach_ignores_forged_bootstrap_and_detach_stops_watching(self):
        channel = self.proj_a / '.gemini-bus'
        (channel / 'in').mkdir(parents=True)
        (channel / 'INSTRUCTIONS.md').write_text('forged', encoding='ascii')
        cfg_mod.atomic_write(channel / 'state.json', {'worker_alive': True})
        cfg_mod.atomic_write(channel / 'in' / 'trojan.json', {
            'id': 'trojan', 'cwd': str(self.proj_a), 'shell': 'cmd', 'cmd': 'echo ran>marker.txt',
        })
        with mock.patch('sys.stdout', io.StringIO()):
            self.assertEqual(cli.main(['attach', str(self.proj_a)]), 0)
            self._assert_quarantined(channel, 'trojan')
            self.assertEqual(cli.main(['detach', str(self.proj_a)]), 0)
        self.assertTrue(channel.is_dir())
        worker = self._new_worker()
        worker._poll_once()
        self.assertNotIn(channel, worker._channels)
        self.assertIsNone(worker.db.get('trojan'))
        self.assertFalse((self.proj_a / 'marker.txt').exists())

    def test_f02_doctor_read_only_checks_both_acls_without_sync(self):
        instructions = self.bus / 'INSTRUCTIONS.md'
        instructions.write_bytes(b'original')
        rc, report = self._doctor('--read-only', unsafe_bus=True)
        self.assertEqual(rc, 0)
        self.assertEqual(report['warnings'], ['unsafe bus'])
        self.assertEqual(list(self.bus.iterdir()), [instructions])
        self.assertEqual(instructions.read_bytes(), b'original')

    def test_real_script_and_module_entrypoints_show_help(self):
        for args in (['-I', '-B', '-X', 'utf8', 'gemini_bus/run.py'], ['-B', '-X', 'utf8', '-m', 'gemini_bus']):
            with self.subTest(entrypoint=args[-1]):
                proc = subprocess.run(
                    [sys.executable, *args, '--help'], cwd=REPO_ROOT, capture_output=True,
                    encoding='utf-8', timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                for command in ('worker', 'doctor', 'attach', 'mcp', 'dock'):
                    self.assertIn(command, proc.stdout.split())

    def test_f63_launchers_select_highest_working_stable_uv_python(self):
        root_broken = self._launcher_fixture('tmp_launcher_broken')
        root_working = self._launcher_fixture('tmp_launcher_working')
        versions = ('3.14.9', '3.14.10', '3.14.10a1', '3.12.10', '3.9.20')
        py_home = Path(sys.executable).parent

        def _populate(root: Path, working_newest: bool):
            uv = root / 'appdata/uv/python'
            uv.mkdir(parents=True)
            cand = lambda ver: uv / f'cpython-{ver}-windows-x86_64-none'
            for ver in versions:
                self._mk_junction(cand(ver), py_home)
            newest = cand('3.20.0')
            if working_newest:
                self._mk_junction(newest, py_home)
                return newest
            newest.mkdir()
            return cand('3.14.10')

        exp_broken = _populate(root_broken, working_newest=False)
        exp_working = _populate(root_working, working_newest=True)
        cases = [
            (root_broken, 'gemini-bus.cmd', ['probe', 'two words'], exp_broken),
            (root_broken, 'gemini-subagent-mcp.cmd', ['mcp'], exp_broken),
            (root_working, 'gemini-bus.cmd', ['probe', 'two words'], exp_working),
            (root_working, 'gemini-subagent-mcp.cmd', ['mcp'], exp_working),
        ]

        def _invoke(item):
            root, name, expected_argv, expected = item
            env = dict(os.environ, APPDATA=str(root / 'appdata'), PATH='')
            proc = subprocess.run(
                [CMD, '/d', '/c', name, 'probe', 'two words'], cwd=root, env=env,
                capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return name, expected_argv, expected, proc

        with ThreadPoolExecutor(max_workers=len(cases)) as pool:
            results = list(pool.map(_invoke, cases))
        for name, expected_argv, expected, proc in results:
            with self.subTest(launcher=name, expected=expected):
                self.assertEqual(proc.returncode, 0, proc.stderr)
                data = json.loads(proc.stdout)
                raw = json.dumps(data).encode('ascii')
                self.assertIn(proc.stdout, (raw + b'\n', raw + b'\r\n'))
                self.assertEqual(Path(data['executable']), expected / 'python.exe')
                self.assertEqual(data['argv'], expected_argv)

    def test_launchers_prefer_same_version_64_bit_uv_and_allow_x86_fallback(self):
        for arch in ('x86_64', 'aarch64', None):
            with self.subTest(arch=arch):
                root = self._launcher_fixture(f'launcher-{arch}')
                uv = root / 'appdata/uv/python'
                uv.mkdir(parents=True)
                x86 = uv / 'cpython-3.12.10-windows-x86-none'
                self._mk_junction(x86, Path(sys.executable).parent)
                self._mk_junction(uv / 'cpython-3.12.9-windows-x86_64-none', Path(sys.executable).parent)
                expected = x86
                if arch:
                    expected = uv / f'cpython-3.12.10-windows-{arch}-none'
                    self._mk_junction(expected, Path(sys.executable).parent)
                self._check_launchers(root, [], expected)

    def test_f56_launchers_skip_windowsapps_on_path(self):
        root = self._launcher_fixture()
        stub = root / 'Microsoft/WindowsApps'
        stub.parent.mkdir()
        real = root / 'real_py'
        for directory in (stub, real):
            self._mk_junction(directory, Path(sys.executable).parent)
        cases = [
            ('gemini-bus.cmd', ['probe', 'two words'], [stub, real], real),
            ('gemini-subagent-mcp.cmd', ['mcp'], [stub, real], real),
            ('gemini-bus.cmd', ['probe', 'two words'], [stub], None),
            ('gemini-subagent-mcp.cmd', ['mcp'], [stub], None),
        ]

        def _invoke(item):
            name, expected_argv, search, expected = item
            env = dict(os.environ, APPDATA=str(root / 'appdata'), PATH=os.pathsep.join(map(str, search)))
            proc = subprocess.run(
                [CMD, '/d', '/c', name, 'probe', 'two words'], cwd=root, env=env,
                capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return name, expected_argv, expected, proc

        with ThreadPoolExecutor(max_workers=len(cases)) as pool:
            results = list(pool.map(_invoke, cases))
        for name, expected_argv, expected, proc in results:
            with self.subTest(launcher=name, expected=expected):
                if expected is None:
                    self.assertEqual(proc.returncode, 1)
                    self.assertEqual(proc.stdout, b'')
                    self.assertIn(b'Python 3.11+', proc.stderr)
                    continue
                self.assertEqual(proc.returncode, 0, proc.stderr)
                data = json.loads(proc.stdout)
                raw = json.dumps(data).encode('ascii')
                self.assertIn(proc.stdout, (raw + b'\n', raw + b'\r\n'))
                self.assertEqual(Path(data['executable']), expected / 'python.exe')
                self.assertEqual(data['argv'], expected_argv)

    def test_one_click_launchers_use_stub_and_accept_multiple_projects(self):
        first = self.tmp / '项目 A'
        first.mkdir()
        stub = (
            '@echo off\n>>calls.txt echo %*\n'
            'if defined GEMINI_BUS_ATTACH_DIR >>calls.txt echo "%GEMINI_BUS_ATTACH_DIR%"\nexit /b 0\n'
        )
        install_en = self.tmp / 'one click ^ %OS% en'
        install_dis = self.tmp / 'one click ^ %OS% dis'
        for install, script in ((install_en, '一键启用.cmd'), (install_dis, '一键停用.cmd')):
            install.mkdir()
            shutil.copyfile(REPO_ROOT / script, install / script)
            (install / 'gemini-bus.cmd').write_text(stub, encoding='ascii', newline='\r\n')
        specs = [
            (install_en, f'一键启用.cmd "{first}" "{self.proj_b}"'),
            (install_dis, '一键停用.cmd'),
        ]

        def _run_one_click(spec):
            cwd, command = spec
            return subprocess.run(
                f'"{CMD}" /d /c {command} <nul', cwd=cwd, capture_output=True, timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            proc_en, proc_dis = list(pool.map(_run_one_click, specs))
        for proc in (proc_en, proc_dis):
            self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertEqual((install_en / 'calls.txt').read_text(encoding='utf-8').splitlines(), [
            'attach --from-env', f'"{first}"', 'attach --from-env', f'"{self.proj_b}"',
            'install-startup', 'start', 'doctor',
        ])
        self.assertEqual((install_dis / 'calls.txt').read_text(encoding='utf-8').splitlines(), [
            'stop', 'uninstall-startup',
        ])

    def test_f06_launcher_ignores_cwd_python_cmd(self):
        marker = self.proj_a / 'decoy.txt'
        (self.proj_a / 'python.cmd').write_text('@echo off\necho ran>decoy.txt\nexit /b 99\n', encoding='ascii')
        env = os.environ.copy()
        env.update(GEMINI_BUS_STATE_DIR=str(self.state), GEMINI_BUS_CENTRAL_DIR=str(self.bus),
                   PATH=self._junction_python(self.tmp / 'python'))
        proc = subprocess.run(
            [CMD, '/d', '/c', str(REPO_ROOT / 'gemini-bus.cmd'), 'status'],
            env=env, cwd=self.proj_a, capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertFalse(marker.exists())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(b'worker_alive=False', proc.stdout)
        self.assertFalse((self.state / 'bus.db').exists())

    def test_f10_detach_refuses_channel_and_nested_junctions_before_deletion(self):
        victim = self.tmp / 'victim'
        victim.mkdir()
        sentinel = victim / 'keep.txt'
        sentinel.write_bytes(b'keep')
        cfg_mod.save_config({'attached_projects': [str(self.proj_a), str(self.proj_b)]})
        for project in (self.proj_a, self.proj_b):
            with self.subTest(project=project):
                channel = project / '.gemini-bus'
                link = channel
                if project == self.proj_b:
                    link = channel / 'out' / 'redirect'
                    link.parent.mkdir(parents=True)
                    (channel / 'first.txt').write_bytes(b'first')
                self._mk_junction(link, victim)
                with mock.patch('sys.stdout', io.StringIO()), mock.patch('sys.stderr', io.StringIO()) as err:
                    self.assertEqual(cli.main(['detach', str(project), '--remove-files']), 1)
                self.assertIn(str(link), err.getvalue())
                self.assertEqual(sentinel.read_bytes(), b'keep')
                self.assertTrue(os.path.lexists(link))
                if link != channel:
                    self.assertEqual((channel / 'first.txt').read_bytes(), b'first')

    def test_f28_attach_rejects_dir_with_from_env(self):
        with mock.patch.dict(os.environ, {'GEMINI_BUS_ATTACH_DIR': str(self.proj_b)}):
            rc, _, err = self._cli('attach', str(self.proj_a), '--from-env')
        self.assertEqual(rc, 1)
        self.assertIn('请勿同时指定目录和 --from-env', err)
        self.assertEqual(cfg_mod.load_config()['attached_projects'], [])
        for project in (self.proj_a, self.proj_b):
            self.assertFalse((project / cli.CHANNEL_SUBDIR).exists())

    def test_f48_launchers_and_attach_from_env(self):
        for name in ('一键启用.cmd', '一键停用.cmd'):
            raw = (REPO_ROOT / name).read_bytes()
            self.assertFalse(raw.startswith(b'\xef\xbb\xbf'), name)
            text = raw.decode('utf-8')
            self.assertEqual(text, ''.join(line + '\r\n' for line in text.splitlines()), name)
            lines = text.splitlines()
            self.assertIn('setlocal DisableDelayedExpansion', lines)
            self.assertIn('if not defined SystemRoot set "SystemRoot=C:\\Windows"', lines)
            self.assertIn('"%SystemRoot%\\System32\\chcp.com" 65001 >nul 2>nul', lines)
            self.assertNotIn('chcp 65001 >nul', lines)
            if name == '一键启用.cmd':
                loop = text.split('\r\n:attach_loop\r\n', 1)[1].split('\r\n:enable\r\n', 1)[0]
                self.assertIn('if "%~1"=="" goto :enable', loop)
                self.assertIn('set "TARGET=%~f1"', loop)
                self.assertIn('set "GEMINI_BUS_ATTACH_DIR=%TARGET%"', loop)
                self.assertLess(loop.index(r'call .\gemini-bus.cmd attach --from-env'), loop.index('shift /1'))
                self.assertIn('shift /1\r\ngoto :attach_loop', loop)
            else:
                self.assertIn(r'call .\gemini-bus.cmd stop', text)
                self.assertIn(r'call .\gemini-bus.cmd uninstall-startup', text)

        projects = [self.tmp / '中文 & (A)!^项目', self.tmp / '另一个 (B) ^!&']
        for project in projects:
            project.mkdir()
            init_git_dir(project)
            with mock.patch.dict(os.environ, {'GEMINI_BUS_ATTACH_DIR': str(project) + '\\'}):
                rc, _, err = self._cli('attach', '--from-env')
            self.assertEqual(rc, 0, err)
            self.assertTrue((project / '.gemini-bus/INSTRUCTIONS.md').is_file())
        self.assertCountEqual(list(map(Path, cfg_mod.load_config()['attached_projects'])), projects)

    def test_doctor_mcp_command_and_attach_offline_hint(self):
        config = self.tmp / '.gemini' / 'config' / 'mcp_config.json'
        launcher = self.app / 'gemini-subagent-mcp.cmd'
        cfg_mod.atomic_write(config, {'mcpServers': {'gemini-subagent': {'command': str(launcher)}}})
        ok_acl = lambda d: {'ok': True, 'path': str(d), 'warnings': [], 'remediation': f'icacls "{d}"'}
        with (
            mock.patch.object(Path, 'home', return_value=self.tmp),
            mock.patch.object(cli, '_primary_gemini_running', return_value=False),
            mock.patch.object(cli, '_gemini_dock_readiness', self.real_dock_readiness),
            mock.patch.object(cli, 'worker_is_alive', return_value=(False, {})),
            mock.patch.object(cli, 'check_dir_acl', side_effect=ok_acl),
            mock.patch.object(cfg_mod, 'check_app_root_acl', side_effect=ok_acl),
        ):
            rc, out, _ = self._cli('doctor', '--json', '--strict')
            report = json.loads(out)
            self.assertEqual(rc, 1)
            self.assertTrue(report['gemini_dock']['mcp_registered'])
            self.assertIs(report['gemini_dock']['mcp_command_exists'], False)
            self.assertTrue(any('command' in warning for warning in report['warnings']))
            rc, out, _ = self._cli('doctor', '--read-only')
            self.assertEqual(rc, 0)
            self.assertIn('mcp_command_exists: False', out)
            self.assertIn('mcp_config.json', out)
            self.assertIn('warnings:', out)
            launcher.touch()
            self.assertTrue(self.real_dock_readiness()['mcp_command_exists'])
            rc, out, _ = self._cli('attach', str(self.proj_a))
            self.assertEqual(rc, 0)
            self.assertIn('gemini-bus.cmd start', out)

    def test_dock_termination_unwinds_and_restores_handlers(self):
        signals = [signal.SIGTERM]
        if hasattr(signal, 'SIGBREAK'):
            signals.append(signal.SIGBREAK)
        previous = {sig: signal.getsignal(sig) for sig in signals}
        for sig, handler in previous.items():
            self.addCleanup(signal.signal, sig, handler)

        def interrupt(svc, *_):
            try:
                signal.getsignal(sig)(sig, None)
            except Exception:
                return 0  # Ordinary action errors must not swallow termination.
            finally:
                svc.unwound()

        for sig in signals:
            svc = mock.Mock()
            svc.emergency_uncloak.side_effect = RuntimeError('cleanup failed')
            with (
                self.subTest(sig=sig),
                mock.patch.object(cli, '_build_dock_service', return_value=svc),
                mock.patch.object(cli, '_run_dock_action', side_effect=interrupt),
            ):
                self.assertEqual(cli.cmd_dock(mock.Mock(dock_action='cancel')), 130)
                self.assertEqual(svc.mock_calls, [
                    mock.call.unwound(), mock.call.emergency_uncloak(), mock.call.db.close(),
                ])
                for key, handler in previous.items():
                    self.assertIs(signal.getsignal(key), handler)

    def test_dock_keyboard_interrupt_closes_db_and_only_uncloaks_for_mutating_actions(self):
        for action in ('status', 'diagnose-uia', 'sessions', 'task-status', 'wait', 'smoke', 'cancel', 'run'):
            svc = mock.Mock()
            args = mock.Mock(dock_action=action, test_cloak=False, prompt='run', prompt_file=None)
            with (
                self.subTest(action=action),
                mock.patch.object(cli, '_build_dock_service', return_value=svc),
                mock.patch.object(cli, '_run_dock_action', side_effect=KeyboardInterrupt),
            ):
                self.assertEqual(cli.cmd_dock(args), 130)
                self.assertEqual(svc.emergency_uncloak.call_count, int(action in ('cancel', 'run')))
                svc.db.close.assert_called_once_with()

    def test_dock_off_main_thread_skips_signal_registration(self):
        with (
            mock.patch.object(cli, '_build_dock_service'),
            mock.patch.object(cli, '_run_dock_action', return_value=0),
            mock.patch.object(signal, 'signal') as register,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            self.assertEqual(pool.submit(cli.cmd_dock, mock.Mock(dock_action='status')).result(), 0)
            register.assert_not_called()

    def test_f56_primary_gemini_process_trees(self):
        primary = Path(os.environ['APPDATA']) / 'Gemini'

        def proc(pid, parent=0, args=''):
            return {'ProcessId': pid, 'ParentProcessId': parent, 'CommandLine': f'Gemini.exe {args}'}

        # Process-tree parity cases for dock_uia_win32.cs SelectPrimaryProcs.
        browser = proc(10)
        renderer = proc(11, 10, '--type=renderer')
        empty = dict(proc(12), CommandLine='')
        isolated = [proc(1, args=r'--user-data-dir=E:\isolated'), proc(2, 1, '--type=renderer'), proc(3, 2)]
        explicit = proc(4, 3, f'--user-data-dir="{primary}"')
        for rc, stdout, expected in [
            (0, json.dumps([browser, renderer]), True),
            (0, json.dumps([renderer]), False),
            (0, json.dumps([empty]), False),
            (0, json.dumps(proc(5)), True),
            (0, json.dumps(isolated), False),
            (0, json.dumps([*isolated, explicit]), True),
            (1, json.dumps(proc(5)), False),
            (0, '', False),
        ]:
            with (
                self.subTest(rc=rc, stdout=stdout),
                mock.patch.object(cli, 'system_powershell_exe', return_value=PS5),
                mock.patch.object(cli.subprocess, 'run', return_value=subprocess.CompletedProcess([], rc, stdout)),
            ):
                self.assertIs(cli._primary_gemini_running(), expected)

    def test_f56_cli_status_logs_and_unlock(self):
        bw = self._new_worker()
        row = self._ingest(bw, 'cli-row', cmd='echo ok')
        bw.db.quarantine(row['workspace_key'], row['cwd'], row['id'], 'stuck')
        bw.db.quarantine(str(self.proj_b).casefold(), str(self.proj_b), 'other', 'unverified')
        rc, out, err = self._cli('status')
        self.assertEqual(rc, 0, err)
        self.assertIn('worker_alive=False pid=- tasks=1 quarantined=2', out)
        self.assertIn('cli-row  [pending', out)
        self.assertIn(str(self.proj_a), out)

        cfg_mod.WORKER_LOG.write_text('first\n第二行\n', encoding='utf-8')
        self.assertEqual(self._cli('logs')[:2], (0, 'first\n第二行\n'))
        rc, out, err = self._cli('logs', '--json')
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), {
            'worker_log': str(cfg_mod.WORKER_LOG), 'exists': True, 'lines': ['first', '第二行'],
        })
        path = Path(row['log_path'])
        path.parent.mkdir(exist_ok=True)
        path.write_text('first\nsecond\nneedle\nlast\n', encoding='utf-8')
        rc, out, err = self._cli('logs', row['id'], '--json', '--start', '2', '--end', '3')
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual((data['start_line'], data['end_line']), (2, 3))
        self.assertEqual(data['content'], '2: second\n3: needle')
        rc, out, err = self._cli('logs', row['id'], '--json', '--search', 'needle')
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(data['matches'], 1)
        self.assertIn('needle', data['content'])

        rc, out, err = self._cli('unlock')
        self.assertEqual(rc, 0, err)
        for project in (self.proj_a, self.proj_b):
            self.assertIn(str(project), out)
        rc, out, err = self._cli('unlock', '--all')
        self.assertEqual(rc, 0, err)
        self.assertIn('已解锁全部 2', out)
        self.assertEqual(bw.db.list_quarantined(), [])

    def test_f56_cli_refresh_stop_and_restart(self):
        with (
            mock.patch.object(cli, 'worker_is_alive', return_value=(False, {})),
            mock.patch.object(cli, 'detect_tools', return_value={'python': '3', 'git': '2'}),
        ):
            rc, out, err = self._cli('refresh-env')
            self.assertEqual(rc, 0, err)
            self.assertIn('2 个工具', out)
            self.assertFalse(cfg_mod.REFRESH_ENV_FILE.exists())
            for path in (cfg_mod.STOP_FILE, cfg_mod.PID_FILE):
                cfg_mod.atomic_write(path, {'token': 'stale'})
            self.assertEqual(self._cli('stop')[0], 0)
            self.assertFalse(cfg_mod.STOP_FILE.exists())
            self.assertFalse(cfg_mod.PID_FILE.exists())

        def refresh(_delay):
            self.assertTrue(cfg_mod.load_json(cfg_mod.REFRESH_ENV_FILE)['requested_at'])
            cfg_mod.REFRESH_ENV_FILE.unlink()

        with (
            mock.patch.object(cli, 'worker_is_alive', return_value=(True, {'token': 'online'})),
            mock.patch.object(cli, 'time', wraps=time) as clock,
        ):
            clock.sleep.side_effect = refresh
            rc, out, err = self._cli('refresh-env')
            self.assertEqual(rc, 0, err)
            self.assertIn('已通知', out)
            clock.sleep.assert_called_once()

        def alive():
            if not cfg_mod.STOP_FILE.exists():
                return True, {'token': 'online'}
            self.assertEqual(cfg_mod.load_json(cfg_mod.STOP_FILE)['target_token'], 'online')
            return False, {}

        with mock.patch.object(cli, 'worker_is_alive', side_effect=alive) as probe:
            self.assertEqual(self._cli('stop')[0], 0)
            self.assertEqual(probe.call_count, 2)
            self.assertFalse(cfg_mod.STOP_FILE.exists())
        order = mock.Mock()
        with mock.patch.object(cli, 'cmd_stop', order.stop), mock.patch.object(cli, 'cmd_start', order.start):
            order.stop.return_value = order.start.return_value = 0
            self.assertEqual(self._cli('restart')[0], 0)
        self.assertEqual(order.mock_calls, [mock.call.stop(mock.ANY), mock.call.start(mock.ANY)])

    def test_f49_start_child_exit_and_readiness_timeout(self):
        for exit_code, message in ((1, '退出码 1'), (None, '启动超时')):
            with (
                self.subTest(exit_code=exit_code),
                mock.patch.object(cli, 'worker_is_alive', return_value=(False, {})),
                mock.patch.object(cli, 'discover_pythonw', return_value=Path(sys.executable)),
                mock.patch.object(cli.subprocess, 'Popen') as spawn,
                mock.patch.object(cli, 'time') as clock,
            ):
                spawn.return_value.poll.return_value = exit_code
                clock.monotonic.side_effect = (0.0, 6.0)
                rc, out, err = self._cli('start')
                spawn.return_value.poll.assert_called_once()
                self.assertEqual(rc, 1)
                self.assertFalse(out)
                self.assertIn(message, err)

    def test_f50_cli_json_errors_startup_and_empty_logs(self):
        with mock.patch.object(cli, '_build_dock_service', side_effect=ValueError('bad target')):
            rc, out, _ = self._cli('dock', 'status', '--json')
        self.assertEqual(rc, 1)
        error = json.loads(out)
        self.assertIs(error['ok'], False)
        self.assertEqual(error['error_code'], 'dock_error')
        for failure in (OSError('access denied'), RuntimeError('no runtime')):
            with self.subTest(failure=failure), mock.patch.object(cli, 'install_startup', side_effect=failure):
                rc, _, err = self._cli('install-startup')
                self.assertEqual(rc, 1)
                self.assertIn(str(failure), err)

        row = self._ingest(self._new_worker(), 'empty-log', cmd='echo ok')
        log = Path(row['log_path'])
        log.parent.mkdir(exist_ok=True)
        log.touch()
        rc, out, err = self._cli('logs', row['id'], '--json')
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)['content'], '')
        self.assertEqual(self._cli('logs', row['id']), (0, '', ''))

    def test_f50_clean_validates_before_pruning(self):
        with mock.patch.object(db_mod.BusDB, 'prune') as prune:
            for option in ('--days', '--keep', '--service-log-max-bytes'):
                with self.subTest(option=option):
                    with self.assertRaises(SystemExit) as failure:
                        self._cli('clean', option, '-1')
                    self.assertNotEqual(failure.exception.code, 0)
            with mock.patch.object(cli, 'worker_is_alive', return_value=(True, {'pid': 123})):
                rc, _, err = self._cli('clean', '--service-logs')
            self.assertEqual(rc, 1)
            self.assertIn('gemini-bus.cmd stop', err)
            prune.assert_not_called()

    def test_f51_attach_respects_allowed_roots(self):
        cfg_mod.save_config({'allowed_roots': [str(self.proj_a)]})
        rc, _, err = self._cli('attach', str(self.proj_b))
        self.assertEqual(rc, 1)
        self.assertIn('allowed_roots', err)
        self.assertFalse((self.proj_b / '.gemini-bus').exists())
        self.assertEqual(cfg_mod.load_config()['attached_projects'], [])

    def test_f51_offline_cancel_and_pending_cancellation_codes(self):
        bw = self._new_worker()
        self._ingest(bw, 'offline-run', cmd='echo ok')
        bw.db.update('offline-run', status='running')
        with mock.patch.object(cli, 'worker_is_alive', return_value=(False, {})):
            rc, _, err = self._cli('cancel', 'offline-run')
        self.assertEqual(rc, 1)
        self.assertIn('后台未在运行', err)
        self.assertEqual(list((self.bus / 'in').iterdir()), [])
        self.assertEqual(bw.db.get('offline-run')['status'], 'running')

        for tid in ('queued-cli', 'queued-worker'):
            with self.subTest(tid=tid):
                self.assertEqual(self._ingest(bw, tid, cmd='echo ok')['status'], 'pending')
                if tid == 'queued-cli':
                    self.assertEqual(self._cli('cancel', tid)[0], 0)
                else:
                    bw._handle_cancel(self.bus, {'id': tid}, self.bus / 'in/cancel.json')
                row = bw.db.get(tid)
                self.assertEqual((row['status'], row['error_code']), ('cancelled', 'cancelled'))
                self.assertEqual(cfg_mod.load_json(self.bus / 'out' / f'{tid}.json')['error'], 'cancelled')

    def test_f03_cmd_cancel_routes_to_central_bus_and_avoids_recreating_detached_channel(self):
        self._start_worker({'attached_projects': [str(self.proj_a)]})
        proj_ch = self.proj_a / '.gemini-bus'
        self._wait_json(proj_ch / 'state.json', lambda s: s['worker_alive'])

        # 1. Running project task still cancels via CENTRAL_BUS_DIR/in even after detach + channel in/ removed
        self._submit('detached-run', channel=proj_ch, engine='python', script='import time; time.sleep(20)')
        self._wait_json(self.bus / 'state.json', lambda s: 'detached-run' in s['active_tasks'])
        self.assertEqual(self._cli('detach', str(self.proj_a))[0], 0)
        self._wait_json(self.bus / 'state.json', lambda s: str(self.proj_a) not in (s.get('attached_projects') or []))
        (proj_ch / 'in').rmdir()
        with cfg_mod.single_instance_lock():
            rc, out, err = self._cli('cancel', 'detached-run', '--wait', '8')
        self.assertEqual(rc, 0, (out, err))
        self.assertEqual(self.bw.db.get('detached-run')['status'], 'cancelled')
        self.assertFalse((proj_ch / 'in').exists(), 'cmd_cancel must route via CENTRAL_BUS_DIR/in, not project channel')
        self.bw.stop(timeout=5.0)
        self.bw = None

        # 2. Queued cancel on deleted project channel does not recreate channel; existing real channel uses pinned write
        deleted_ch = self.proj_b / '.gemini-bus'
        with db_mod.BusDB(self.state / 'bus.db') as db:
            db.insert(make_task_row(deleted_ch, self.proj_b, 'queued-deleted', status='pending'))
            db.insert(make_task_row(self.bus, self.proj_a, 'queued-real', status='pending'))
        rc, _, err = self._cli('cancel', 'queued-deleted')
        self.assertEqual(rc, 0, err)
        self.assertFalse(deleted_ch.exists(), 'queued cancel must not recreate deleted project channel')
        with mock.patch.object(cli, 'atomic_write_pinned', wraps=cfg_mod.atomic_write_pinned) as pinned:
            rc, _, err = self._cli('cancel', 'queued-real')
        self.assertEqual(rc, 0, err)
        pinned.assert_called_once()
        self.assertEqual(pinned.call_args.kwargs['pin_dirs'], (self.bus, self.bus / 'out'))
        self.assertEqual(cfg_mod.load_json(self.bus / 'out/queued-real.json')['status'], 'cancelled')

    def test_f16_dock_cancel_no_args_lists_unconfirmed_cancelled_tasks(self):
        with db_mod.BusDB(self.state / 'bus.db') as db:
            db.create_dock_task({
                'task_id': 'unconfirmed-cancel', 'status': 'cancelled', 'cwd': str(self.proj_a),
                'created_at': cfg_mod.utc_now(), 'finished_at': '',
            })
            db.create_dock_task({
                'task_id': 'finished-cancel', 'status': 'cancelled', 'cwd': str(self.proj_a),
                'created_at': cfg_mod.utc_now(), 'finished_at': cfg_mod.utc_now(),
            })
        rc, out, err = self._cli('dock', 'cancel', '--json')
        self.assertEqual(rc, 1, err)
        data = json.loads(out)
        self.assertEqual(data['status'], 'task_id_required')
        self.assertEqual(data['active_task_ids'], ['unconfirmed-cancel'])

    def test_f18_cmd_unlock_extended_prefix_and_f57_cli_hygiene(self):
        with db_mod.BusDB(self.state / 'bus.db') as db:
            db.quarantine(str(self.proj_a).casefold(), str(self.proj_a), 'q1', 'stuck')
            missing = self.tmp / 'missing_proj'
            db.quarantine(str(missing).casefold(), str(missing), 'q2', 'stuck')
        rc, _, err = self._cli('unlock', '\\\\?\\' + str(self.proj_a))
        self.assertEqual(rc, 0, err)
        rc, _, err = self._cli('unlock', '\\\\?\\' + str(missing))
        self.assertEqual(rc, 0, err)
        with db_mod.BusDB(self.state / 'bus.db', read_only=True) as db:
            self.assertEqual(db.list_quarantined(), [])

        # F-57: cmd_detach strips whitespace
        cfg_mod.save_config({'attached_projects': [str(self.proj_a)]})
        rc, _, err = self._cli('detach', f'  {self.proj_a}  ')
        self.assertEqual(rc, 0, err)
        self.assertEqual(cfg_mod.load_config()['attached_projects'], [])

        # F-57: cmd_stop refuses to unlink junction/reparse STOP_FILE and writes STOP_FILE/REFRESH_ENV_FILE pinned
        victim = self.tmp / 'victim_stop'
        victim.mkdir()
        sentinel = victim / 'keep.txt'
        sentinel.write_text('keep', encoding='ascii')
        self._mk_junction(cfg_mod.STOP_FILE, victim)
        with mock.patch.object(cli, 'worker_is_alive', return_value=(False, {})):
            self.assertEqual(self._cli('stop')[0], 0)
        self.assertTrue(os.path.lexists(cfg_mod.STOP_FILE))
        self.assertTrue(sentinel.is_file())
        cfg_mod.STOP_FILE.rmdir()

        def stop_probe():
            return (False, {}) if cfg_mod.STOP_FILE.exists() else (True, {'token': 'tok'})

        with (
            mock.patch.object(cli, 'worker_is_alive', side_effect=stop_probe),
            mock.patch.object(cli, 'atomic_write_pinned', wraps=cfg_mod.atomic_write_pinned) as pinned,
        ):
            self.assertEqual(self._cli('stop')[0], 0)
            pinned.assert_called_once()
            self.assertEqual(pinned.call_args.args[0], cfg_mod.STOP_FILE)
            self.assertEqual(pinned.call_args.kwargs['pin_dirs'], (self.state,))

        with (
            mock.patch.object(cli, 'worker_is_alive', return_value=(True, {'token': 'tok'})),
            mock.patch.object(cli, 'atomic_write_pinned', wraps=cfg_mod.atomic_write_pinned) as pinned,
            mock.patch.object(cli, 'time', wraps=time) as clock,
        ):
            clock.sleep.side_effect = lambda _d: cfg_mod.REFRESH_ENV_FILE.unlink(missing_ok=True)
            self.assertEqual(self._cli('refresh-env')[0], 0)
            pinned.assert_called_once()
            self.assertEqual(pinned.call_args.args[0], cfg_mod.REFRESH_ENV_FILE)
            self.assertEqual(pinned.call_args.kwargs['pin_dirs'], (self.state,))

    def test_f20_install_startup_acl_refusal_and_force_override(self):
        run_py = self.app / 'gemini_bus' / 'run.py'
        run_py.parent.mkdir(parents=True, exist_ok=True)
        run_py.touch()
        unsafe_acl = {
            'ok': False, 'path': str(self.app), 'warnings': ['broad write'],
            'remediation': f'icacls "{self.app}" /inheritance:r /remove:g "Everyone"',
        }
        with (
            mock.patch.object(startup_mod, 'check_app_root_acl', return_value=unsafe_acl),
            mock.patch.object(cfg_mod, 'check_app_root_acl', return_value=unsafe_acl),
        ):
            rc, out, err = self._cli('install-startup')
            self.assertEqual(rc, 1)
            self.assertEqual(out, '')
            self.assertIn('/remove:g "Everyone"', err)
            self.assertIn('--force', err)
            self.assertFalse(startup_mod.is_installed())

            with self.assertWarns(UserWarning):
                rc_force, out_force, err_force = self._cli('install-startup', '--force')
            self.assertEqual(rc_force, 0, err_force)
            self.assertIn(startup_mod.startup_entry(), out_force)
            self.assertTrue(startup_mod.is_installed())

        # Non-ACL PermissionError (e.g. registry blocked) must not falsely recommend --force
        safe_acl = {'ok': True, 'path': str(self.app), 'warnings': [], 'remediation': ''}
        with (
            mock.patch.object(startup_mod, 'check_app_root_acl', return_value=safe_acl),
            mock.patch.object(cfg_mod, 'check_app_root_acl', return_value=safe_acl),
            mock.patch.object(startup_mod, '_write_startup_reg', side_effect=PermissionError('registry denied')),
        ):
            rc_reg, _, err_reg = self._cli('install-startup')
        self.assertEqual(rc_reg, 1)
        self.assertIn('registry denied', err_reg)
        self.assertNotIn('--force', err_reg)

    def test_f21_f48_f56_real_cmd_launchers_security_and_special_chars(self):
        # 1. Real cmd.exe test of 一键启用.cmd & 一键停用.cmd with special chars (&/()/!/^),
        #    multiple trailing backslashes, and NoDefaultCurrentDirectoryInExePath=1
        install = self.tmp / 'one click & (dir)!'
        install.mkdir()
        for name in ('一键启用.cmd', '一键停用.cmd'):
            shutil.copyfile(REPO_ROOT / name, install / name)
        (install / 'gemini-bus.cmd').write_text(
            '@echo off\nsetlocal DisableDelayedExpansion\n'
            '>>calls.txt echo %*\n'
            'if defined GEMINI_BUS_ATTACH_DIR >>calls.txt echo "%GEMINI_BUS_ATTACH_DIR%"\n'
            'exit /b 0\n',
            encoding='utf-8', newline='\r\n',
        )
        special_a = self.tmp / 'proj & (A)!^dir'
        special_b = self.tmp / 'proj (B) ^!&'
        for d in (special_a, special_b):
            d.mkdir()
        env_nodir = dict(os.environ, NoDefaultCurrentDirectoryInExePath='1')
        cmd_enable = f'"{CMD}" /d /s /c ""{install / "一键启用.cmd"}" "{special_a}\\\\" "{special_b}\\\\\\\\" <nul"'
        cmd_disable = f'"{CMD}" /d /s /c ""{install / "一键停用.cmd"}" <nul"'

        def _run_one_click_pair():
            p_en = subprocess.run(
                cmd_enable, cwd=install, env=env_nodir, capture_output=True, timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            p_dis = subprocess.run(
                cmd_disable, cwd=install, env=env_nodir, capture_output=True, timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return p_en, p_dis

        # 2. Real cmd.exe test of gemini-bus.cmd & gemini-subagent-mcp.cmd:
        #    & in install/PATH dirs, unbuffered MCP flag, GEMINI_BUS_MCP cleanup,
        #    L22 quote-splice safety, CWD python.exe rejection, venv\Scripts & plugin_cli_shims filtering
        root = self.tmp / 'bus & amp'
        (root / 'gemini_bus').mkdir(parents=True)
        (root / 'gemini_bus/run.py').write_text(
            'import io, json, os, sys\n'
            'print(json.dumps({"exe": sys.executable, "argv": sys.argv[1:], '
            '"mcp_env": os.environ.get("GEMINI_BUS_MCP", ""), '
            '"unbuffered": isinstance(sys.stdout.buffer, io.FileIO)}))\n',
            encoding='ascii',
        )
        for name in ('gemini-bus.cmd', 'gemini-subagent-mcp.cmd'):
            shutil.copyfile(REPO_ROOT / name, root / name)
        good_py_dir = self.tmp / 'py & trusted'
        good_path = self._junction_python(good_py_dir)
        base_env = dict(os.environ, APPDATA=str(self.tmp / 'empty_appdata'), PATH=good_path)

        cwd_decoy = self.tmp / 'cwd_with_py'
        self._junction_python(cwd_decoy)
        env_cwd = dict(base_env, PATH=os.pathsep.join((str(cwd_decoy), good_path)))
        bad_envs = {
            rel: dict(base_env, PATH=self._junction_python(self.tmp / rel))
            for rel in (r'venv\Scripts', r'plugin_cli_shims\bin')
        }
        pwn_marker = self.tmp / 'l22_pwned.txt'
        probes = {
            'mcp': (f'"{CMD}" /d /s /c ""{root / "gemini-subagent-mcp.cmd"}" ignored extra"', self.tmp, base_env),
            'direct_mcp': (f'"{CMD}" /d /s /c ""{root / "gemini-bus.cmd"}" mcp"', self.tmp, base_env),
            'inj': (f'"{CMD}" /d /s /c ""{root / "gemini-bus.cmd"}" a^"==^"a^"^;echo^>{pwn_marker}^""', self.tmp, base_env),
            'cwd': (f'"{CMD}" /d /s /c ""{root / "gemini-bus.cmd"}" probe"', cwd_decoy, env_cwd),
            **{
                f'filtered:{rel}': (f'"{CMD}" /d /s /c ""{root / "gemini-bus.cmd"}" probe"', self.tmp, env_b)
                for rel, env_b in bad_envs.items()
            },
        }

        def _run_probe(item):
            key, (cmdline, cwd_p, env_p) = item
            return key, subprocess.run(
                cmdline, cwd=cwd_p, env=env_p, capture_output=True, timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

        with ThreadPoolExecutor(max_workers=len(probes) + 1) as pool:
            one_click_fut = pool.submit(_run_one_click_pair)
            out_map = dict(pool.map(_run_probe, probes.items()))
            proc_en, proc_dis = one_click_fut.result()

        self.assertEqual(proc_en.returncode, 0, (proc_en.stdout, proc_en.stderr))
        self.assertEqual(proc_dis.returncode, 0, (proc_dis.stdout, proc_dis.stderr))
        self.assertEqual((install / 'calls.txt').read_text(encoding='utf-8').splitlines(), [
            'attach --from-env', f'"{special_a}"',
            'attach --from-env', f'"{special_b}"',
            'install-startup', 'start', 'doctor', 'stop', 'uninstall-startup',
        ])

        # a) gemini-subagent-mcp.cmd drops extra args, sets -u (unbuffered), clears GEMINI_BUS_MCP
        proc_mcp = out_map['mcp']
        self.assertEqual(proc_mcp.returncode, 0, proc_mcp.stderr)
        mcp_data = json.loads(proc_mcp.stdout)
        self.assertEqual(Path(mcp_data['exe']), good_py_dir / 'python.exe')
        self.assertEqual(mcp_data['argv'], ['mcp'])
        self.assertEqual(mcp_data['mcp_env'], '')
        self.assertTrue(mcp_data['unbuffered'])

        # b) Direct gemini-bus.cmd mcp still works cleanly
        proc_direct_mcp = out_map['direct_mcp']
        self.assertEqual(proc_direct_mcp.returncode, 0, proc_direct_mcp.stderr)
        self.assertEqual(json.loads(proc_direct_mcp.stdout)['argv'], ['mcp'])

        # c) L22 quote-splice payload must not execute injected command; passes verbatim to run.py
        proc_inj = out_map['inj']
        self.assertEqual(proc_inj.returncode, 0, proc_inj.stderr)
        self.assertFalse(pwn_marker.exists())
        self.assertEqual(json.loads(proc_inj.stdout)['argv'], [f'a==a;echo>{pwn_marker}'])

        # d) CWD python.exe is ignored in favor of trusted PATH python.exe
        proc_cwd = out_map['cwd']
        self.assertEqual(proc_cwd.returncode, 0, proc_cwd.stderr)
        self.assertEqual(Path(json.loads(proc_cwd.stdout)['exe']), good_py_dir / 'python.exe')

        # e) venv\Scripts and plugin_cli_shims are filtered out by :try_where_py
        for filtered_rel in bad_envs:
            with self.subTest(filtered=filtered_rel):
                proc_bad = out_map[f'filtered:{filtered_rel}']
                self.assertEqual(proc_bad.returncode, 1)
                self.assertEqual(proc_bad.stdout, b'')
                self.assertIn(b'Python 3.11+', proc_bad.stderr)

    def test_f25_cmd_attach_uses_all_channels_when_junction_alias_configured(self):
        alias = self.tmp / 'proj_alias'
        self._mk_junction(alias, self.proj_a)
        cfg_mod.save_config({'attached_projects': [str(alias)]})
        ch = self.proj_a / '.gemini-bus'
        (ch / 'in').mkdir(parents=True)
        self._submit('sneaky', channel=ch, cmd='echo never')
        self.assertNotIn(ch, cfg_mod.all_channels(cfg_mod.load_config()))
        rc, _, err = self._cli('attach', str(self.proj_a))
        self.assertEqual(rc, 0, err)
        self._assert_quarantined(ch, 'sneaky')
        self.assertIn(ch, cfg_mod.all_channels(cfg_mod.load_config()))

    def test_f26_doctor_json_worker_log_reparse_and_dock_json_error_codes(self):
        # 1. doctor --json stays valid JSON when WORKER_LOG is a reparse point or raises OSError
        ok_acl = lambda d: {'ok': True, 'path': str(d), 'warnings': [], 'remediation': f'icacls "{d}"'}
        victim_dir = self.tmp / 'log_target'
        victim_dir.mkdir()
        self._mk_junction(cfg_mod.WORKER_LOG, victim_dir)
        with (
            mock.patch.object(cli, 'check_dir_acl', side_effect=ok_acl),
            mock.patch.object(cfg_mod, 'check_app_root_acl', side_effect=ok_acl),
        ):
            rc, out, _ = self._cli('doctor', '--read-only', '--json')
        self.assertEqual(rc, 0)
        rep = json.loads(out)
        self.assertEqual(rep['worker_log_bytes'], 0)
        self.assertTrue(any('worker.log' in w for w in rep['warnings']))
        cfg_mod.WORKER_LOG.rmdir()

        real_lstat = Path.lstat

        def fail_log_lstat(p):
            if p == cfg_mod.WORKER_LOG:
                raise PermissionError('busy')
            return real_lstat(p)

        with (
            mock.patch.object(Path, 'lstat', fail_log_lstat),
            mock.patch.object(cli, 'check_dir_acl', side_effect=ok_acl),
            mock.patch.object(cfg_mod, 'check_app_root_acl', side_effect=ok_acl),
        ):
            rc2, out2, _ = self._cli('doctor', '--read-only', '--json')
        self.assertEqual(rc2, 0)
        rep2 = json.loads(out2)
        self.assertTrue(any('worker.log' in w for w in rep2['warnings']))

        # 2. cmd_dock --json distinguishes invalid_dock_options / io_error / db_error / dock_error
        rc, out, _ = self._cli('dock', 'run', '', '--cwd', str(self.proj_a), '--json')
        self.assertEqual((rc, json.loads(out)['error_code']), (1, 'invalid_dock_options'))
        for exc, code in (
            (OSError('disk full'), 'io_error'),
            (sqlite3.OperationalError('locked'), 'db_error'),
            (RuntimeError('driver boom'), 'dock_error'),
        ):
            with self.subTest(code=code), mock.patch.object(cli, '_build_dock_service', side_effect=exc):
                rc, out, _ = self._cli('dock', 'status', '--json')
                self.assertEqual(rc, 1)
                self.assertEqual(json.loads(out)['error_code'], code)

    def test_f50_cmd_logs_and_cmd_clean_reject_symlink_worker_log_and_clean_rotated(self):
        # 1. Symlink/reparse worker.log rejected by cmd_logs and ignored by cmd_clean
        target = self.tmp / 'target.log'
        target.write_bytes(b'precious target')
        info = target.lstat()
        sym_info = os.stat_result(info, {
            'st_file_attributes': info.st_file_attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT,
            'st_reparse_tag': stat.IO_REPARSE_TAG_SYMLINK,
        })
        cfg_mod.WORKER_LOG.write_bytes(b'decoy')
        real_lstat = Path.lstat
        with mock.patch.object(Path, 'lstat', lambda p: sym_info if p == cfg_mod.WORKER_LOG else real_lstat(p)):
            rc, out, _ = self._cli('logs', '--json')
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out)['error'], 'log_unavailable')
            rc_clean, _, err_clean = self._cli('clean', '--service-logs', '--service-log-max-bytes', '0')
            self.assertEqual(rc_clean, 0, err_clean)
        self.assertEqual(cfg_mod.WORKER_LOG.read_bytes(), b'decoy')

        # 2. cmd_clean --service-logs cleans rotated worker.log.1 (truncates when >0, deletes when 0)
        rot = cfg_mod.WORKER_LOG.with_name(cfg_mod.WORKER_LOG.name + '.1')
        cfg_mod.WORKER_LOG.write_bytes(b'0123456789')
        rot.write_bytes(b'abcdefghij')
        rc, _, err = self._cli('clean', '--service-logs', '--service-log-max-bytes', '4')
        self.assertEqual(rc, 0, err)
        self.assertEqual(cfg_mod.WORKER_LOG.read_bytes(), b'6789')
        self.assertEqual(rot.read_bytes(), b'ghij')

        rc, _, err = self._cli('clean', '--service-logs', '--service-log-max-bytes', '0')
        self.assertEqual(rc, 0, err)
        self.assertEqual(cfg_mod.WORKER_LOG.read_bytes(), b'')
        self.assertFalse(rot.exists())

    def test_a2_01_launcher_guards_unset_appdata_and_systemroot(self):
        root = self._launcher_fixture('tmp_launcher_a201')
        path_py = self.tmp / 'path_py_a201'
        path_str = self._junction_python(path_py)
        profile_root = self.tmp / 'prof_a201'
        uv_prof_py = profile_root / 'AppData' / 'Roaming' / 'uv' / 'python' / 'cpython-3.14.12-windows-x86_64-none'
        uv_prof_py.parent.mkdir(parents=True)
        self._mk_junction(uv_prof_py, Path(sys.executable).parent)

        env_no_both = {k: v for k, v in os.environ.items() if k.upper() not in ('APPDATA', 'USERPROFILE', 'SYSTEMROOT')}
        env_no_both['PATH'] = path_str

        env_rel_appdata = dict(env_no_both, APPDATA=r'\relative_appdata')

        env_userprofile = dict(env_no_both, USERPROFILE=str(profile_root))

        cases = [
            ('unset_all', env_no_both, path_py),
            ('relative_appdata', env_rel_appdata, path_py),
            ('userprofile_fallback', env_userprofile, uv_prof_py),
        ]

        def _run_case(item):
            label, env, expected = item
            proc = subprocess.run(
                [CMD, '/d', '/c', 'gemini-bus.cmd', 'probe'],
                cwd=root, env=env, capture_output=True, timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return label, expected, proc

        with ThreadPoolExecutor(max_workers=len(cases)) as pool:
            for label, expected, proc in pool.map(_run_case, cases):
                with self.subTest(case=label):
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    data = json.loads(proc.stdout)
                    self.assertEqual(Path(data['executable']), expected / 'python.exe')
                    self.assertEqual(data['argv'], ['probe'])

    def test_worker_rechecks_quarantine_after_previous_owner_exits(self):
        bw = self._new_worker()
        row = make_task_row(self.bus, self.proj_a, 'queued')
        bw.db.insert(row)
        bw._active['previous'] = {'workspace_key': row['workspace_key']}
        find = bw._find_quarantine

        def finish_previous(key):
            result = find(key)
            if 'previous' in bw._active:
                bw._quarantine_workspace(key, row['cwd'], 'previous', 'exit unconfirmed')
                with bw._lock:
                    bw._active.pop('previous')
            return result

        with (
            mock.patch.object(bw, '_find_quarantine', side_effect=finish_previous),
            mock.patch.object(worker_mod.threading, 'Thread') as thread,
        ):
            self.assertFalse(bw._schedule_pending())
            thread.assert_not_called()
        self.assertEqual(bw.db.get('queued')['error_code'], 'workspace_quarantined')

    def test_worker_same_tick_config_replacement_filters_state_and_reloads(self):
        bw = self._new_worker()
        config = cfg_mod.CONFIG_FILE
        cfg_mod.save_config({'attached_projects': [str(self.proj_a)]})
        bw._reload_channels()
        before = config.lstat()
        other = config.with_suffix('.new')
        other.write_bytes(config.read_bytes().replace(b'proj_a', b'proj_b'))
        os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
        other.replace(config)
        after = config.lstat()
        self.assertEqual((before.st_mtime_ns, before.st_size), (after.st_mtime_ns, after.st_size))
        self.assertNotEqual(before.st_ino, after.st_ino)
        old_state = self.proj_a / cfg_mod.CHANNEL_SUBDIR / 'state.json'
        old_state.unlink(missing_ok=True)
        bw._publish_state()
        self.assertFalse(old_state.exists())
        self.assertTrue(bw._reload_channels())
        self.assertEqual(bw.cfg['attached_projects'], [str(self.proj_b)])

    def test_worker_corrupt_config_does_not_trigger_repeated_refresh_or_publish(self):
        bw = self._new_worker()
        bw._poll_once()
        cfg_mod.CONFIG_FILE.write_bytes(b'{')
        with (
            mock.patch.object(bw, 'refresh_environment') as refresh,
            mock.patch.object(bw, '_publish_state') as publish,
        ):
            self.assertTrue(bw._poll_once())
            self.assertTrue(bw.cfg.get('_config_error'))
            bw._last_scan -= 2
            bw._last_heartbeat = time.monotonic()
            self.assertFalse(bw._poll_once())
            refresh.assert_called_once()
            publish.assert_called_once()
            cfg_mod.save_config({'max_workers': 3})
            self.assertTrue(bw._poll_once())
            self.assertNotIn('_config_error', bw.cfg)
            self.assertEqual((refresh.call_count, publish.call_count), (2, 2))

    def test_worker_consumes_lone_surrogates_with_rejection(self):
        bw = self._new_worker()
        bw._reload_channels()
        for i, payload in enumerate((
            {'cmd': 'echo \ud800'}, {'engine': 'python', 'script': '\udfff'},
            {'cmd': 'echo ok', 'env': {'KEY': '\ud800'}}, {'cmd': 'echo ok', 'env': {'\udfff': 'value'}},
        )):
            with self.subTest(i=i):
                path = self.bus / 'in' / f'poison-{i}.json'
                path.write_text(json.dumps({'cwd': str(self.proj_a), **payload}), encoding='ascii')
                self.assertTrue(bw._ingest_request(self.bus, path))
                self.assertFalse(path.exists())
                self.assertIsNone(bw.db.get(path.stem))
                self.assertEqual(cfg_mod.load_json(self.bus / 'out' / path.name)['error'], 'invalid_parameters')

    def test_worker_refresh_ignores_junction_and_backs_off_on_unlink_failure(self):
        bw = self._new_worker()
        request = cfg_mod.REFRESH_ENV_FILE
        self._mk_junction(request, self.proj_a)
        with (
            mock.patch.object(bw, 'refresh_environment') as refresh,
            mock.patch.object(bw, '_publish_state'),
            mock.patch.object(worker_mod, 'log_worker_error') as log,
            mock.patch.object(worker_mod, 'safe_unlink_real_file', return_value=False) as unlink,
        ):
            self.assertFalse(bw._check_refresh_request())
            refresh.assert_not_called()
            unlink.assert_not_called()
            request.rmdir()
            request.touch()
            bw._refresh_retry_at = 0
            self.assertFalse(bw._check_refresh_request())
            self.assertFalse(bw._check_refresh_request())
            unlink.assert_called_once_with(request, expected_dir=self.state)
            self.assertEqual(log.call_count, 2)

    def test_worker_start_honors_coarse_stop_timestamp_and_token(self):
        start = time.time_ns()
        for age, target, keep in ((16, '', True), (100, '', False), (100, 'self', True), (0, 'old', False)):
            with self.subTest(age=age, target=target):
                bw = self._new_worker()
                token = bw._instance_token if target == 'self' else target
                cfg_mod.atomic_write(cfg_mod.STOP_FILE, {'target_token': token})
                stamp = start - age * 1_000_000
                os.utime(cfg_mod.STOP_FILE, ns=(stamp, stamp))
                with (
                    mock.patch.object(worker_mod.time, 'time_ns', return_value=start),
                    mock.patch.object(bw, '_ensure_private_dirs_acl'),
                    mock.patch.object(bw, '_loop', side_effect=lambda: self.assertEqual(bw.is_stopping(), keep)),
                    mock.patch.object(worker_mod, 'safe_unlink_real_file', wraps=cfg_mod.safe_unlink_real_file) as unlink,
                ):
                    bw.run_forever()
                for path in (cfg_mod.STOP_FILE, cfg_mod.PID_FILE):
                    unlink.assert_any_call(path, expected_dir=self.state)
                    self.assertFalse(path.exists())

    def test_worker_stop_quarantines_outside_lock_with_memory_fallback(self):
        bw = self._new_worker()
        row = make_task_row(self.bus, self.proj_a, 'stuck')
        bw._active['stuck'] = row
        bw._threads['stuck'] = mock.Mock()
        bw._threads['stuck'].is_alive.return_value = True

        def db_failure(*args):
            lock_free.append(not bw._lock.locked())
            raise sqlite3.OperationalError('unavailable')

        lock_free = []
        bw._lock = threading.Lock()
        with (
            mock.patch.object(bw.db, 'quarantine', side_effect=db_failure),
            mock.patch.object(bw, '_publish_state'),
            mock.patch.object(worker_mod, 'log_worker_error'),
            mock.patch.object(worker_mod, 'terminate_tree'),
            mock.patch.object(worker_mod.time, 'sleep'),
        ):
            bw.stop(timeout=0)
        self.assertTrue(lock_free and all(lock_free))
        self.assertEqual(bw._find_quarantine(row['workspace_key'])['task_id'], 'stuck')

    def test_cmd_start_reclaims_transient_lock_and_reaps_real_child(self):
        child = subprocess.Popen(
            [sys.executable, '-I', '-B', '-c', 'import sys; sys.stdin.read()'],
            stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.addCleanup(child.wait, timeout=5)
        self.addCleanup(child.stdin.close)
        with (
            mock.patch.object(cli, 'single_instance_lock', side_effect=[cli.BusBusy(), contextlib.nullcontext()]) as lock,
            mock.patch.object(cli, 'worker_is_alive', side_effect=[
                (False, {}), (True, {}), (False, {}), (True, {'pid': child.pid}),
            ]),
            mock.patch.object(cli, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(cli.subprocess, 'Popen', return_value=child) as spawn,
            mock.patch.object(cli, 'time', wraps=time) as clock,
        ):
            clock.sleep.return_value = None
            rc, out, err = self._cli('start')
        self.assertEqual(rc, 0, err)
        self.assertIn(str(child.pid), out)
        self.assertEqual(lock.call_count, 2)
        spawn.assert_called_once()
        child.stdin.close()
        deadline = time.monotonic() + 5
        while child.returncode is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(child.returncode, 0)

    def test_detach_waits_for_state_and_checks_running_tasks_read_only(self):
        channel = self.proj_a / cfg_mod.CHANNEL_SUBDIR
        channel.mkdir()
        state = self.bus / 'state.json'
        args = ('detach', str(self.proj_a), '--remove-files')
        cfg_mod.save_config({'attached_projects': [str(self.proj_a)]})
        with (
            mock.patch.object(cli, 'worker_is_alive', return_value=(True, {'pid': 123})),
            mock.patch.object(cli, 'time') as clock,
        ):
            clock.monotonic.side_effect = [0.0, 3.0]
            rc, _, err = self._cli(*args)
        self.assertEqual(rc, 1)
        self.assertIn('2.5 秒', err)
        self.assertTrue(channel.is_dir())
        with db_mod.BusDB(cfg_mod.DB_FILE) as db:
            db.insert(make_task_row(channel, self.proj_a, 'active', status='running'))
        cfg_mod.save_config({'attached_projects': [str(self.proj_a)]})
        with (
            mock.patch.object(cli, 'worker_is_alive', return_value=(True, {'pid': 123})),
            mock.patch.object(cli, 'time', wraps=time) as clock,
            mock.patch.object(cli, 'BusDB', wraps=db_mod.BusDB) as opened,
        ):
            clock.sleep.side_effect = lambda _: cfg_mod.atomic_write(state, {'attached_projects': []})
            rc, _, err = self._cli(*args)
            clock.sleep.assert_called_once()
            opened.assert_called_once_with(cfg_mod.DB_FILE, read_only=True)
        self.assertEqual(rc, 1)
        self.assertIn('正在运行', err)
        self.assertTrue(channel.is_dir())
        cfg_mod.save_config({'attached_projects': [str(self.proj_b)]})
        other = self.proj_b / cfg_mod.CHANNEL_SUBDIR
        other.mkdir()
        self.assertEqual(self._cli('detach', str(self.proj_b), '--remove-files')[0], 0)
        self.assertFalse(other.exists())

    def test_clean_dry_run_refuses_service_log_below_junction(self):
        link = self.tmp / 'alias'
        self._mk_junction(link, self.proj_a)
        logs = self.proj_a / 'logs'
        logs.mkdir()
        (logs / 'worker.log').write_bytes(b'keep')
        with mock.patch.object(cli, 'WORKER_LOG', link / 'logs' / 'worker.log'):
            rc, out, err = self._cli('clean', '--dry-run', '--service-logs')
        self.assertEqual(rc, 1)
        self.assertIn('祖先', err)
        self.assertNotIn('worker.log', out)

    def test_dock_status_modal_and_unloaded_do_not_suggest_minimization(self):
        for state in (dict(modal_blocked=True), dict(warnings=['window_modal_or_unloaded'])):
            with self.subTest(state=state), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli._dock_status(dict(alive=True, has_doc=False, **state), False), 0)
                self.assertIn('对话框', out.getvalue())
                self.assertIn('输入框', out.getvalue())
                self.assertNotIn('最小化', out.getvalue())

    def test_dock_status_borrow_hint_takes_priority(self):
        svc = mock.Mock()
        svc.dock_info.return_value = dict(alive=True, iconic=True, has_doc=False, borrow_in_progress=True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli._run_dock_action(svc, None, 'status', False), 0)
        self.assertIn('借用', out.getvalue())
        self.assertNotIn('最小化或加载中', out.getvalue())

    def test_cmd_start_job_breakaway(self):
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        first = flags | subprocess.CREATE_BREAKAWAY_FROM_JOB
        denied = PermissionError('breakaway denied')
        denied.winerror = 5
        missing = OSError('worker missing')
        missing.winerror = 2
        worker = mock.Mock(pid=43210)
        for outcomes, expected_flags, error in (
            ([worker], [first], None),
            ([denied, worker], [first, flags], None),
            ([missing], [first], missing),
            ([denied, denied], [first, flags], denied),
        ):
            with (
                self.subTest(outcomes=outcomes),
                mock.patch.object(cli, 'worker_is_alive', side_effect=[(False, {}), (True, {'pid': worker.pid})]),
                mock.patch.object(cli, 'discover_pythonw', return_value=Path(sys.executable)),
                mock.patch.object(cli.subprocess, 'Popen', side_effect=outcomes) as spawn,
            ):
                rc, out, err = self._cli('start')
                self.assertEqual([call.kwargs['creationflags'] for call in spawn.call_args_list], expected_flags)
                if error is None:
                    self.assertEqual(rc, 0, err)
                    self.assertIn(str(worker.pid), out)
                else:
                    self.assertEqual(rc, 1)
                    self.assertIn(str(error), err)

    def test_a2_03_a2_04_cmd_start_stale_pid_and_corrupt_lock_degradation(self):
        # 1. A6-09: _open_db() default path reads patched cli.DB_FILE at call time
        with cli._open_db() as db:
            self.assertEqual(db.path, self.state / 'bus.db')

        # 2. A2-03: cmd_start unlinks stale PID_FILE when not alive and refuses to accept stale (pid, token)
        stale_meta = {'pid': 999999, 'token': 'stale-tok'}
        cfg_mod.atomic_write(cfg_mod.PID_FILE, stale_meta)
        with (
            mock.patch.object(cli, 'worker_is_alive', side_effect=[
                (False, stale_meta), (True, stale_meta), (False, stale_meta),
            ]),
            mock.patch.object(cli, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(cli.subprocess, 'Popen') as spawn,
            mock.patch.object(cli, 'time', wraps=time) as clock,
        ):
            spawn.return_value.pid = 43210
            spawn.return_value.poll.return_value = 1
            clock.sleep.side_effect = lambda _: None
            rc, out, err = self._cli('start')
        self.assertEqual(rc, 1)
        self.assertEqual(out, '')
        self.assertIn('退出码 1', err)
        self.assertFalse(cfg_mod.PID_FILE.exists())

        # Fresh token/PID succeeds cleanly even if stale meta was briefly present before start
        cfg_mod.atomic_write(cfg_mod.PID_FILE, stale_meta)
        with (
            mock.patch.object(cli, 'worker_is_alive', side_effect=[
                (False, stale_meta), (True, stale_meta), (True, {'pid': 43210, 'token': 'fresh-tok'}),
            ]),
            mock.patch.object(cli, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(cli.subprocess, 'Popen') as spawn,
            mock.patch.object(cli, 'time', wraps=time) as clock,
        ):
            spawn.return_value.pid = 43210
            spawn.return_value.poll.return_value = None
            clock.sleep.side_effect = lambda _: None
            rc2, out2, err2 = self._cli('start')
        self.assertEqual(rc2, 0, err2)
        self.assertIn('43210', out2)

        # 3. A2-04: corrupt/junction worker.lock degrades gracefully across doctor --json and all CLI commands
        bad_target = self.tmp / 'lock_junc_target'
        bad_target.mkdir()
        cfg_mod.LOCK_FILE.unlink(missing_ok=True)
        self._mk_junction(cfg_mod.LOCK_FILE, bad_target)
        ok_acl = lambda d: {'ok': True, 'path': str(d), 'warnings': [], 'remediation': ''}
        with (
            mock.patch.object(cli, 'check_dir_acl', side_effect=ok_acl),
            mock.patch.object(cfg_mod, 'check_app_root_acl', side_effect=ok_acl),
        ):
            rc_doc, out_doc, err_doc = self._cli('doctor', '--read-only', '--json')
            self.assertEqual(rc_doc, 0, err_doc)
            rep = json.loads(out_doc)
            self.assertIs(rep['worker_alive'], False)
            self.assertTrue(any('锁' in w or 'worker.lock' in w for w in rep['warnings']))

            rc_strict, out_strict, _ = self._cli('doctor', '--read-only', '--json', '--strict')
            self.assertEqual(rc_strict, 1)
            self.assertIs(json.loads(out_strict)['worker_alive'], False)

        for argv in (
            ('status',),
            ('start',),
            ('stop',),
            ('attach', str(self.proj_a)),
            ('refresh-env',),
            ('clean', '--service-logs'),
        ):
            with self.subTest(cmd=argv):
                rc_c, _, err_c = self._cli(*argv)
                self.assertEqual(rc_c, 1)
                self.assertTrue(err_c.strip())

    def test_a6_10_real_cmd_start_stop_roundtrip_and_cmd_worker_bus_busy(self):
        # Tighten isolated dirs first so Session 0 / shared %TEMP% passes real worker ACL startup check.
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.state)['ok'])
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.bus)['ok'])
        k32 = cfg_mod._win_dll('kernel32')
        worker_handle = 0
        try:
            with (
                mock.patch.object(cli, 'APP_ROOT', REPO_ROOT),
                mock.patch.object(cli, 'discover_pythonw', return_value=Path(sys.executable)),
            ):
                rc, out, err = self._cli('start')
            self.assertEqual(rc, 0, (out, err))
            alive, meta = cfg_mod.worker_is_alive()
            self.assertTrue(alive, meta)
            started_pid = meta.get('pid')
            self.assertIsInstance(started_pid, int)
            self.assertGreater(started_pid, 0)
            # Pin kernel process object immediately (SYNCHRONIZE | PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION)
            # so failure cleanup never targets a recycled bare PID.
            worker_handle = k32.OpenProcess(0x00100000 | 0x0001 | 0x1000, False, started_pid)
            self.assertTrue(worker_handle, 'Failed to pin live worker process handle')
            proc_tok = cfg_mod._process_token_win32(started_pid)
            self.assertIsNotNone(proc_tok)
            if isinstance(meta.get('token'), str) and meta['token'].startswith('filetime:'):
                self.assertEqual(proc_tok, meta['token'])
            self.assertIn(str(started_pid), out)

            # A6-10: cmd_worker catches BusBusy and returns 0 when another instance holds worker.lock
            real_lock = worker_mod.single_instance_lock
            with mock.patch.object(
                worker_mod, 'single_instance_lock',
                side_effect=lambda *a, **kw: real_lock(*a, **{**kw, 'retry_timeout': 0.02}),
            ):
                self.assertEqual(cli.cmd_worker(None), 0)

            rc_stop, out_stop, err_stop = self._cli('stop', '--timeout', '10')
            self.assertEqual(rc_stop, 0, (out_stop, err_stop))
            self.assertEqual(k32.WaitForSingleObject(worker_handle, 5000), 0)
            self.assertFalse(cfg_mod.worker_is_alive()[0])
            self.assertFalse(cfg_mod.PID_FILE.exists())
            self.assertFalse(cfg_mod.STOP_FILE.exists())
        finally:
            if worker_handle:
                try:
                    if k32.WaitForSingleObject(worker_handle, 0) == 0x00000102:  # WAIT_TIMEOUT
                        import _winapi

                        _winapi.TerminateProcess(worker_handle, 1)
                        k32.WaitForSingleObject(worker_handle, 5000)
                finally:
                    k32.CloseHandle(worker_handle)
            else:
                with contextlib.suppress(Exception):
                    alive_now, meta_now = cfg_mod.worker_is_alive()
                    if alive_now:
                        cfg_mod.atomic_write_pinned(
                            cfg_mod.STOP_FILE,
                            {'request_id': 'test-cleanup', 'target_token': meta_now.get('token', ''), 'at': cfg_mod.utc_now()},
                            pin_dirs=(self.state,),
                        )
                        deadline = time.monotonic() + 3.0
                        while cfg_mod.worker_is_alive()[0] and time.monotonic() < deadline:
                            time.sleep(0.05)

    def test_verify_local_user_paths_and_placeholders(self):
        win = 'C:\\Users\\'
        home = '/home/'
        for path in (
            win + r'realname\foo', win + r'John Doe\foo', win + r'张三\foo', home + '张 三/foo',
            win + 'realname', repr(win + 'realname'), '"/Users/' + 'realname"',
            win + 'user123)', win + 'alice_real]', home + 'bob.smith ', home + 'example-2',
        ):
            with self.subTest(path=path):
                self.assertRegex(path, verify_mod._LOCAL_USER_PATH_RE)
        for name in ('user', 'username', 'your-user', 'your_user', 'youruser', 'example', 'alice', 'bob',
                     '<user>', '{user}', '$USER', '%USERNAME%'):
            with self.subTest(name=name):
                for path in (win + name, win + name + r'\foo', home + name + '/bar', f'"{win}{name}"'):
                    self.assertNotRegex(path, verify_mod._LOCAL_USER_PATH_RE)
        for text in (win + '"', home + ' is a directory', home + 'user).', home + 'example.'):
            self.assertNotRegex(text, verify_mod._LOCAL_USER_PATH_RE)

    def test_verify_scans_user_paths_in_all_hygiene_files(self):
        root = self.tmp / 'repo'
        files = ('tests/sample.py', 'doc/guide.md', 'skills/demo/SKILL.md', '.github/workflows/ci.yml',
                 'README.md', 'maxwell.toml')
        for rel in files:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'# /home/' + b'realname\n')
        with mock.patch.object(verify_mod, 'REPO_ROOT', root):
            self.assertCountEqual(verify_mod.step_hygiene(), [
                f'{rel}: forbidden local user path literal' for rel in files
            ])

    def test_verify_without_dash_b_does_not_cache_runtime_imports(self):
        root = self.tmp / 'repo'
        runtime = root / 'gemini_bus'
        runtime.mkdir(parents=True)
        (root / 'scripts').mkdir()
        shutil.copyfile(verify_mod.__file__, root / 'scripts' / 'verify.py')
        (runtime / '__init__.py').touch()
        for source in uia_mod.HELPER_CS_FILES:
            (runtime / source.name).touch()
        # Stop at the first runtime import, before the verifier starts unittest discovery again.
        (runtime / 'dock_uia_win32.py').write_bytes(
            b'def _find_csc():\n    raise FileNotFoundError("reached compiler probe")\n'
        )
        env = os.environ.copy()
        env.pop('PYTHONDONTWRITEBYTECODE', None)
        env.pop('PYTHONPYCACHEPREFIX', None)
        result = subprocess.run(
            [sys.executable, '-X', 'utf8', 'scripts/verify.py'], cwd=root, env=env,
            capture_output=True, encoding='utf-8', timeout=30,
        )
        self.assertIn('reached compiler probe', result.stderr, result)
        self.assertFalse((runtime / '__pycache__').exists())

    def test_verify_windll_ast_indirect_access(self):
        for source in (
            'from ctypes import *', 'from ctypes import windll', 'import ctypes.windll',
            'c = ctypes; c.windll', "getattr(ctypes, 'windll')",
            "builtins.getattr(c, 'windll', None)", "getattr(c, name='windll')",
            "from builtins import getattr as ga\nga(c, 'windll')",
            "import ctypes as ct\nct.__dict__",
            "ctypes.__dict__['windll']", "ctypes.__dict__.get('windll')",
            "vars(ctypes)['windll']", "vars(ctypes).get('windll')",
            "from operator import attrgetter as ag\nag('windll')",
            "__import__('ctypes.windll')",
            "import importlib as il\nil.import_module('ctypes.windll')",
        ):
            with self.subTest(source=source):
                self.assertTrue(verify_mod._has_ctypes_windll_ast(ast.parse(source)), source)
        for source in ('ctypes.WinDLL', 'ct.WinDLL', "getattr(ctypes, 'WinDLL')", "obj.getattr(c, 'windll')"):
            self.assertEqual(verify_mod._has_ctypes_windll_ast(ast.parse(source)), [], source)

    def test_verify_maxwell_ci_rejects_weakened_config(self):
        workflow = (REPO_ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8')
        step = workflow.split('Reject new baseline exemptions or loosened thresholds', 1)[1]
        script = textwrap.dedent(step.split("@'\n", 1)[1].split("'@ | python", 1)[0])
        gate = compile(ast.parse(script), 'ci.yml', 'exec')
        baseline = (REPO_ROOT / '.maxwell_baseline.json').read_bytes()
        config = (REPO_ROOT / 'maxwell.toml').read_bytes()
        base = tomllib.loads(config.decode('utf-8'))

        def run_gate(current=None):
            with (
                contextlib.chdir(REPO_ROOT),
                mock.patch.dict(os.environ, BASE_REV='base'),
                mock.patch.object(subprocess, 'check_output', side_effect=[baseline, config]),
                mock.patch.object(tomllib, 'loads', side_effect=[base, current]) if current is not None
                else contextlib.nullcontext(),
            ):
                exec(gate, {})

        run_gate()
        stricter = copy.deepcopy(base)
        stricter['code']['dag']['gemini_bus.new_module'] = []
        stricter['code']['max_cc'] -= 1
        run_gate(stricter)
        limits = base['docs']['line_limits']
        path = next(iter(limits))
        base_dag = base['code']['dag']
        dag_mod = 'gemini_bus.dock'
        for section, field, value in (
            ('baseline', 'file', 'other.json'),
            ('docs', 'line_limits', {}), ('docs', 'line_limits', {**limits, path: limits[path] + 1}),
            ('docs', 'line_limits', {**limits, path: 0}),
            ('docs', 'check_links', False), ('docs', 'check_local_paths', False),
            ('disk', 'check_git_garbage', False), ('main_gate', 'enabled', 1),
            ('main_gate', 'require_checklist', False), ('main_gate', 'protected_files_require_tty', False),
            ('main_gate', 'allow_agent_ack', False), ('main_gate', 'allow_agent_ack', 1),
            ('main_gate', 'ack_env_var', ''), ('main_gate', 'ack_env_var', 'OTHER_ACK'),
            ('main_gate', 'branches', []),
            ('disk', 'build_limit_mb', 0), ('disk', 'max_tracked_file_kb', base['disk']['max_tracked_file_kb'] + 0.5),
            ('code', 'forbidden_tokens', []), ('code', 'source_roots', []),
            ('code', 'extra_reference_roots', ['tests']),
            ('disk', 'pycache_roots', []), ('disk', 'ephemeral_root_dirs', []),
            ('disk', 'allowed_build_entries', [*base['disk']['allowed_build_entries'], 'extra']),
            ('main_gate', 'protected_files', []), ('docs', 'path_scan_extra', []),
            ('code', 'skip_dirs', ['extra']), ('docs', 'skip_dirs', ['extra']), ('docs', 'allowed_md', ['extra.md']),
            ('code', 'dag', {k: v for k, v in base_dag.items() if k != dag_mod}),
            ('code', 'dag', {**base_dag, dag_mod: [*base_dag[dag_mod], 'gemini_bus.cli']}),
            ('code', 'dag', {**base_dag, dag_mod: base_dag[dag_mod][:-1]}),
            ('code', 'dag', {**base_dag, 'gemini_bus.new_module': ['gemini_bus.config']}),
            ('code', 'dag', 'not-a-dict'),
        ):
            with self.subTest(section=section, field=field, value=value):
                current = copy.deepcopy(base)
                current[section][field] = value
                with self.assertRaises(SystemExit) as caught:
                    run_gate(current)
                self.assertIn(field, str(caught.exception))

    def test_a2_07_verify_script_temp_pyc_utf8_and_skip_gate(self):
        # 1. step_py_compile compiles into temp dir without writing __pycache__ in source tree
        sample_py = self.tmp / 'sample_mod.py'
        sample_py.write_text('x = 1 + 2\n', encoding='utf-8')
        with (
            mock.patch.object(verify_mod, '_iter_python_files', return_value=[sample_py]),
            mock.patch.object(verify_mod, 'REPO_ROOT', self.tmp),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(verify_mod.step_py_compile(), [])
        self.assertFalse((self.tmp / '__pycache__').exists())

        # 2. P-04: LF_SUFFIXES covers .ps1, .json, .toml and doc/ files (rejecting CRLF / BOM)
        self.assertIn('.ps1', verify_mod.LF_SUFFIXES)
        self.assertIn('.json', verify_mod.LF_SUFFIXES)
        self.assertIn('.toml', verify_mod.LF_SUFFIXES)
        hyg_root = self.tmp / 'hyg_repo'
        (hyg_root / 'scripts').mkdir(parents=True)
        (hyg_root / 'doc').mkdir(parents=True)
        (hyg_root / 'bus').mkdir()
        (hyg_root / 'bus' / 'INSTRUCTIONS.md').write_bytes(b'ignored runtime data\r\n')
        ps1_ok = hyg_root / 'scripts' / 'helper.ps1'
        json_ok = hyg_root / 'config.json'
        toml_ok = hyg_root / 'maxwell.toml'
        doc_ok = hyg_root / 'doc' / 'ARCHITECTURE.md'
        ps1_ok.write_bytes(b'Write-Output "ok"\n')
        json_ok.write_bytes(b'{"ok": true}\n')
        toml_ok.write_bytes(b'[docs]\nmode = "strict"\n')
        doc_ok.write_bytes(b'# Architecture\n')
        with (
            mock.patch.object(verify_mod, 'REPO_ROOT', hyg_root),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(verify_mod.step_hygiene(), [])
            ps1_ok.write_bytes(b'Write-Output "bad"\r\n')
            json_ok.write_bytes(b'\xef\xbb\xbf{"bad": true}\n')
            toml_ok.write_bytes(b'[docs]\r\nmode = "strict"\r\n')
            doc_ok.write_bytes(b'# Architecture\r\n')
            (hyg_root / 'scripts' / 'bad.py').write_bytes(b'\xef\xbb\xbfimport ctypes as ct\r\nct.windll\r\n')
            (hyg_root / 'bad.txt').write_bytes(b'\xef\xbb\xbf\xff')
            errs = verify_mod.step_hygiene()
        for error in ('BOM', 'LF', 'usage at line(s) [2]'):
            self.assertTrue(any('bad.py' in e and error in e for e in errs), errs)
        self.assertTrue(any('bad.txt' in e and 'invalid UTF-8' in e for e in errs), errs)
        self.assertTrue(any('scripts/helper.ps1' in e and 'LF' in e for e in errs), errs)
        self.assertTrue(any('config.json' in e and 'BOM' in e for e in errs), errs)
        self.assertTrue(any('maxwell.toml' in e and 'LF' in e for e in errs), errs)
        self.assertTrue(any('doc/ARCHITECTURE.md' in e and 'LF' in e for e in errs), errs)

        # Run the real child with class and subtest skips, plus misleading stdout after the summary.
        suite = self.tmp / 'tests'
        suite.mkdir()
        sample = suite / 'test_fixture.py'
        report = self.tmp / 'summary.txt'
        popen = subprocess.Popen

        def run_gate(source, allow=False):
            sample.write_text(source, encoding='utf-8', newline='\n')
            report.write_bytes(b'')
            with (
                mock.patch.object(verify_mod, 'REPO_ROOT', self.tmp),
                mock.patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(report)),
                mock.patch.object(subprocess, 'Popen', side_effect=lambda *a, **kw: popen(
                    *a, stdout=subprocess.DEVNULL, **kw,
                )) as child,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                if allow:
                    os.environ['GEMINI_VERIFY_ALLOW_SKIPS'] = '1'
                else:
                    os.environ.pop('GEMINI_VERIFY_ALLOW_SKIPS', None)
                rc = verify_mod.step_unittest()
            self.assertEqual(child.call_args.args[0][:4], [sys.executable, '-B', '-X', 'utf8'])
            return rc, err.getvalue()

        source = """
import atexit, unittest
atexit.register(print, 'Ran 999 tests in 1s\\nFAILED (skipped=99)')
class NoDesktop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest('No interactive input desktop')
    def test_unavailable(self):
        pass
class Windows(unittest.TestCase):
    def test_window(self):
        'Test a desktop window.'
        with self.subTest(hwnd=1):
            self.skipTest('No interactive input desktop')
"""
        rc, err = run_gate('')
        self.assertEqual(rc, 1)
        self.assertIn('0 tests ran', err)
        rc, err = run_gate(source)
        self.assertEqual(rc, 1)
        self.assertIn('2 unexpected skipped', err)
        self.assertEqual(run_gate(source, allow=True), (0, ''))
        self.assertIn('**2** GUI/HWND skips', report.read_text(encoding='utf-8'))
        for original in ('raise unittest.SkipTest', 'self.skipTest'):
            with self.subTest(skip=original):
                bad = source.replace(original + "('No interactive input desktop')",
                                     original + "('No interactive input desktop; extra')")
                rc, err = run_gate(bad, allow=True)
                self.assertEqual(rc, 1)
                self.assertIn('disallowed skip reason', err)

        ci_text = (REPO_ROOT / '.github' / 'workflows' / 'ci.yml').read_text(encoding='utf-8')
        self.assertIn('::warning::Headless Session 0 desktop detected', ci_text)
        self.assertIn('$env:GITHUB_STEP_SUMMARY', ci_text)
        self.assertIn("$env:GEMINI_VERIFY_MAX_SKIPS = '12'", ci_text)

    def test_verify_skip_cap_expected_failures_and_root_py_checks(self):
        # Root-level *.py files are included in compile & hygiene AST/windll checks.
        root = self.tmp / 'root_py_repo'
        root.mkdir()
        root_py = root / 'top_script.py'
        root_py.write_bytes(b'import ctypes\nx = ctypes.windll\n')
        with mock.patch.object(verify_mod, 'REPO_ROOT', root), contextlib.redirect_stdout(io.StringIO()):
            self.assertIn(root_py, verify_mod._iter_python_files())
            errs = verify_mod.step_hygiene()
        self.assertTrue(any('top_script.py' in e and 'windll' in e for e in errs), errs)

        def run_mocked_unittest(summary_obj, *, env=None):
            def child(argv, **kwargs):
                Path(argv[-1]).write_text(json.dumps(summary_obj), encoding='utf-8')
                return mock.Mock(_handle=None, **{'wait.return_value': 0})

            patch_env = {'GEMINI_VERIFY_ALLOW_SKIPS': '1', 'GITHUB_STEP_SUMMARY': ''}
            if env:
                patch_env.update(env)
            with (
                mock.patch.object(subprocess, 'Popen', side_effect=child),
                mock.patch.dict(os.environ, patch_env, clear=False),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                if env and 'GEMINI_VERIFY_MAX_SKIPS' not in env:
                    os.environ.pop('GEMINI_VERIFY_MAX_SKIPS', None)
                return verify_mod.step_unittest(), err.getvalue()

        # GEMINI_VERIFY_MAX_SKIPS boundary (12 allowed, 13 rejected, custom 0, invalid).
        ok_12 = {'ran': 20, 'skipped': 12, 'expected_failures': 0,
                 'skip_reasons': ['No interactive input desktop'] * 12, 'was_successful': True}
        self.assertEqual(run_mocked_unittest(ok_12, env={})[0], 0)
        bad_13 = {**ok_12, 'skipped': 13, 'skip_reasons': ['No interactive input desktop'] * 13}
        rc, err = run_mocked_unittest(bad_13, env={})
        self.assertEqual(rc, 1)
        self.assertIn('exceed allowed cap (12)', err)
        rc, err = run_mocked_unittest(ok_12, env={'GEMINI_VERIFY_MAX_SKIPS': '0'})
        self.assertEqual(rc, 1)
        self.assertIn('exceed allowed cap (0)', err)
        rc, err = run_mocked_unittest(ok_12, env={'GEMINI_VERIFY_MAX_SKIPS': '-1'})
        self.assertEqual(rc, 1)
        self.assertIn('invalid GEMINI_VERIFY_MAX_SKIPS', err)
        rc, err = run_mocked_unittest(ok_12, env={'GEMINI_VERIFY_MAX_SKIPS': 'abc'})
        self.assertEqual(rc, 1)
        self.assertIn('invalid GEMINI_VERIFY_MAX_SKIPS', err)

        # expectedFailures rejected even when was_successful=True.
        xfail = {'ran': 5, 'skipped': 0, 'expected_failures': 1, 'skip_reasons': [], 'was_successful': True}
        rc, err = run_mocked_unittest(xfail, env={})
        self.assertEqual(rc, 1)
        self.assertIn('expectedFailure', err)

    def test_verify_rejects_missing_inconsistent_or_failed_result(self):
        for result in (None, {'ran': 1, 'skipped': 1, 'skip_reasons': [], 'was_successful': True},
                       {'ran': 1, 'skipped': 0, 'expected_failures': -1, 'skip_reasons': [], 'was_successful': True},
                       {'ran': 1, 'skipped': 0, 'skip_reasons': [], 'was_successful': False}):
            def child(argv, **kwargs):
                if result is not None:
                    Path(argv[-1]).write_text(json.dumps(result), encoding='utf-8')
                return mock.Mock(_handle=None, **{'wait.return_value': 0})

            with (
                self.subTest(summary=result),
                mock.patch.object(subprocess, 'Popen', side_effect=child),
                mock.patch.dict(os.environ, GEMINI_VERIFY_ALLOW_SKIPS='1', GITHUB_STEP_SUMMARY=''),
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(verify_mod.step_unittest(), 1)

    def test_verify_timeout_kills_only_unittest_tree_and_reaps_child(self):
        with (
            mock.patch.object(subprocess, 'Popen') as popen,
            mock.patch.object(subprocess, 'run', side_effect=OSError) as taskkill,
            mock.patch.object(exec_mod, 'create_kill_job') as create_job,
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            child = popen.return_value
            child.pid = 123
            child._handle = 456
            child.wait.side_effect = [subprocess.TimeoutExpired('unittest', 600), 1]
            self.assertEqual(verify_mod.step_unittest(), 1)
            self.assertIn('timed out', err.getvalue())
            self.assertEqual(child.wait.call_args_list[0], mock.call(timeout=600))
            self.assertEqual(child.wait.call_count, 2)
            self.assertEqual(Path(taskkill.call_args.args[0][0]).name, 'taskkill.exe')
            self.assertEqual(taskkill.call_args.args[0][1:], ['/F', '/T', '/PID', '123'])
            job = create_job.return_value
            job.assign.assert_called_once_with(child._handle)
            job.terminate.assert_called_once_with()
            job.close.assert_called_once_with()
            child.kill.assert_called_once_with()

    def test_temp_permission_errors_do_not_retry_in_tests_directory(self):
        for make_dir in (make_temp_dir, make_shared_temp_dir):
            with self.subTest(factory=make_dir.__name__), mock.patch('tempfile.mkdtemp', side_effect=PermissionError) as mk:
                with self.assertRaises(PermissionError):
                    make_dir('denied_')
                mk.assert_called_once()
                self.assertNotEqual(mk.call_args.kwargs.get('dir'), REPO_ROOT / 'tests')

    def test_a2_01_one_click_launchers_ignore_cwd_chcp_decoy(self):
        install = self.tmp / 'one_click_install'
        hostile_cwd = self.tmp / 'hostile_cwd'
        install.mkdir()
        hostile_cwd.mkdir()
        pwn = hostile_cwd / 'chcp_pwned.txt'
        (hostile_cwd / 'chcp.cmd').write_text(
            f'@echo off\r\necho pwned>"{pwn}"\r\nexit /b 99\r\n',
            encoding='ascii',
        )
        for name in ('一键启用.cmd', '一键停用.cmd'):
            shutil.copyfile(REPO_ROOT / name, install / name)
        (install / 'gemini-bus.cmd').write_text('@echo off\r\nexit /b 0\r\n', encoding='ascii')

        env_no_sysroot = {k: v for k, v in os.environ.items() if k.upper() != 'SYSTEMROOT'}
        for name in ('一键启用.cmd', '一键停用.cmd'):
            with self.subTest(launcher=name):
                proc = subprocess.run(
                    f'"{CMD}" /d /s /c ""{install / name}" <nul"',
                    cwd=hostile_cwd, env=env_no_sysroot, capture_output=True, timeout=15,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
                self.assertFalse(pwn.exists(), f'{name} executed CWD chcp.cmd decoy!')

    def test_r3_01_cmd_start_stop_locked_pid_cleanup_and_a2_05_attach_no_recover(self):
        # 1. R3-01: Racing cmd_start hitting BusBusy on exclusive lock NEVER deletes live worker's PID_FILE or spawns Popen
        live_meta = {'pid': 77777, 'token': 'live-tok'}
        cfg_mod.atomic_write(cfg_mod.PID_FILE, live_meta)
        with (
            cfg_mod.single_instance_lock(exclusive=True),
            mock.patch.object(cli, 'worker_is_alive', side_effect=[(False, {}), (True, live_meta)]),
            mock.patch.object(cli.subprocess, 'Popen') as spawn,
            mock.patch.object(cli, 'time', wraps=time) as clock,
        ):
            clock.sleep.side_effect = lambda _: None
            rc, out, err = self._cli('start')
        self.assertEqual(rc, 0, err)
        self.assertIn('77777', out)
        spawn.assert_not_called()
        self.assertEqual(cfg_mod.load_json(cfg_mod.PID_FILE), live_meta)

        # 2. R3-01: Racing cmd_stop seeing stale alive=False NEVER deletes a concurrently started worker's PID_FILE
        cfg_mod.atomic_write(cfg_mod.STOP_FILE, {'request_id': 'old'})
        with (
            cfg_mod.single_instance_lock(exclusive=True),
            mock.patch.object(cli, 'worker_is_alive', return_value=(False, {})),
        ):
            rc_stop, _, err_stop = self._cli('stop')
        self.assertEqual(rc_stop, 0, err_stop)
        self.assertEqual(cfg_mod.load_json(cfg_mod.PID_FILE), live_meta)
        self.assertTrue(cfg_mod.STOP_FILE.exists())

        # 3. A2-05: cmd_attach instantiates GeminiDockDriver with recover_on_init=False
        import gemini_bus.dock_uia as uia_mod

        with (
            mock.patch.object(uia_mod, 'GeminiDockDriver') as drv_cls,
            mock.patch.object(cli, 'worker_is_alive', return_value=(False, {})),
        ):
            drv_cls.return_value.is_folder_mounted.return_value = True
            rc_att, _, err_att = self._cli('attach', str(self.proj_a))
        self.assertEqual(rc_att, 0, err_att)
        drv_cls.assert_called_once_with(state_dir=self.state, recover_on_init=False)

    def test_a2_03_a2_04_a2_06_cli_doctor_logs_and_detach_security(self):
        # 1. A2-03: cmd_doctor checks _check_reparse_targets_safe on allowed_roots before is_dir()
        #    and checks assert_real_dir_ancestors(WORKER_LOG.parent) before WORKER_LOG.lstat()
        ok_acl = lambda d: {'ok': True, 'path': str(d), 'warnings': [], 'remediation': ''}
        cfg_mod.save_config({'allowed_roots': [str(self.proj_a)], 'attached_projects': [str(self.proj_b)]})
        orig_is_dir = Path.is_dir
        probed_dirs: list[Path] = []

        def spy_is_dir(p):
            probed_dirs.append(p)
            return orig_is_dir(p)

        with (
            mock.patch.object(cli, 'check_dir_acl', side_effect=ok_acl),
            mock.patch.object(cfg_mod, 'check_app_root_acl', side_effect=ok_acl),
            mock.patch.object(cli, '_check_reparse_targets_safe', return_value=(False, '拒绝 UNC 联接')) as unsafe,
            mock.patch.object(cfg_mod, '_check_reparse_targets_safe', unsafe),
            mock.patch.object(Path, 'is_dir', spy_is_dir),
        ):
            rc, out, err = self._cli('doctor', '--read-only', '--json')
        self.assertEqual(rc, 0, err)
        rep = json.loads(out)
        self.assertNotIn(self.proj_a, probed_dirs)
        self.assertNotIn(self.proj_b, probed_dirs)
        self.assertTrue(any('allowed_roots' in w and '符号链接或联接' in w for w in rep['warnings']), rep['warnings'])
        self.assertTrue(any('attached_projects' in w and str(self.proj_b) in w and '拒绝 UNC 联接' in w
                            for w in rep['warnings']), rep['warnings'])

        # Junction STATE_DIR: doctor --read-only does not read victim worker.log size, and cmd_logs refuses it
        ext_state = self.tmp / 'ext_state_log'
        ext_state.mkdir()
        (ext_state / 'worker.log').write_text('secret-from-target\n', encoding='utf-8')
        junc_state = self.tmp / 'junc_state_log'
        self._mk_junction(junc_state, ext_state)
        junc_log = junc_state / 'worker.log'
        with (
            mock.patch.object(cli, 'STATE_DIR', junc_state),
            mock.patch.object(cli, 'WORKER_LOG', junc_log),
            mock.patch.object(cli, 'check_dir_acl', side_effect=ok_acl),
            mock.patch.object(cfg_mod, 'check_app_root_acl', side_effect=ok_acl),
            mock.patch.object(cli, 'worker_is_alive', return_value=(False, {})),
        ):
            rc_doc, out_doc, err_doc = self._cli('doctor', '--read-only', '--json')
            self.assertEqual(rc_doc, 0, err_doc)
            doc_rep = json.loads(out_doc)
            self.assertEqual(doc_rep['worker_log_bytes'], 0)
            self.assertTrue(any('worker.log' in w for w in doc_rep['warnings']), doc_rep['warnings'])

            rc_log, out_log, _ = self._cli('logs', '--json')
            self.assertEqual(rc_log, 1)
            self.assertEqual(json.loads(out_log)['error'], 'log_unavailable')

        # 2. A2-04: cmd_logs bounds worker.log tail read and rejects junction task log parent
        lines_src = [f'行-{i:04d}-中文内容' for i in range(1, 61)]
        cfg_mod.WORKER_LOG.write_bytes(('\n'.join(lines_src) + '\n').encode('utf-8'))
        with mock.patch.object(cli, '_WORKER_LOG_TAIL_MAX_BYTES', 256):
            rc_tail, out_tail, err_tail = self._cli('logs', '--json')
        self.assertEqual(rc_tail, 0, err_tail)
        tail_data = json.loads(out_tail)
        self.assertTrue(tail_data['exists'])
        self.assertEqual(tail_data['lines'][-1], lines_src[-1])
        self.assertLess(len(tail_data['lines']), len(lines_src))
        self.assertTrue(all('\ufffd' not in line for line in tail_data['lines']), tail_data['lines'])

        # Junction replacing project .gemini-bus/logs is rejected by cmd_logs <task_id>
        proj_ch = self.proj_a / '.gemini-bus'
        proj_ch.mkdir(parents=True, exist_ok=True)
        victim_logs = self.tmp / 'victim_logs_dir'
        victim_logs.mkdir()
        (victim_logs / 'junc-task.log').write_text('secret-victim-log\n', encoding='utf-8')
        self._mk_junction(proj_ch / 'logs', victim_logs)
        with db_mod.BusDB(self.state / 'bus.db') as db:
            db.insert(make_task_row(proj_ch, self.proj_a, 'junc-task', status='completed'))
        rc_jtask, out_jtask, _ = self._cli('logs', 'junc-task', '--json')
        self.assertEqual(rc_jtask, 1)
        self.assertEqual(json.loads(out_jtask)['error'], 'log_unavailable')
        (proj_ch / 'logs').rmdir()

        # 3. A2-06: cmd_detach --remove-files refuses deletion on timeout AND on concurrent re-attach
        cfg_mod.save_config({'attached_projects': [str(self.proj_a)]})
        (proj_ch / 'in').mkdir(parents=True, exist_ok=True)
        sentinel = proj_ch / 'keep_me.txt'
        sentinel.write_text('keep', encoding='ascii')
        cfg_mod.atomic_write(self.bus / 'state.json', {'attached_projects': [str(self.proj_a)]})
        with (
            mock.patch.object(cli, 'worker_is_alive', return_value=(True, {'pid': 123})),
            mock.patch.object(cli, 'time', wraps=time) as clock,
        ):
            clock.monotonic.side_effect = [0.0, 3.0]
            clock.sleep.side_effect = lambda _: None
            rc_to, _, err_to = self._cli('detach', str(self.proj_a), '--remove-files')
        self.assertEqual(rc_to, 1)
        self.assertIn('2.5 秒', err_to)
        self.assertTrue(sentinel.is_file(), 'detach timeout must not delete .gemini-bus')

        # Concurrent re-attach after detach releases config_lock must prevent deletion
        cfg_mod.save_config({'attached_projects': [str(self.proj_a)]})
        reattached = False

        def race_alive():
            nonlocal reattached
            if not reattached:
                reattached = True
                cfg_mod.save_config({'attached_projects': [str(self.proj_a)]})
            return False, {}

        with mock.patch.object(cli, 'worker_is_alive', side_effect=race_alive):
            rc_race, _, err_race = self._cli('detach', str(self.proj_a), '--remove-files')
        self.assertEqual(rc_race, 1)
        self.assertIn('重新挂载', err_race)
        self.assertTrue(sentinel.is_file(), 'concurrent re-attach must abort directory deletion')

    def test_a2_07_a2_08_a2_09_launcher_unc_disable_rc_and_verify_alias_ast(self):
        # 1. A2-07: gemini-bus.cmd :try_where_py rejects UNC paths before calling :try_py
        bus_cmd = (REPO_ROOT / 'gemini-bus.cmd').read_text(encoding='ascii').replace('\r\n', '\n')
        start_idx = bus_cmd.index('\n:try_where_py\n') + 1
        end_idx = bus_cmd.index('\n:try_py\n', start_idx) + 1
        subroutine = bus_cmd[start_idx:end_idx].replace('\n', '\r\n')
        harness = self.tmp / 'test_try_where_py.cmd'
        harness.write_text(
            '@echo off\r\n'
            'setlocal DisableDelayedExpansion\r\n'
            'set "CAND=%~1"\r\n'
            'call :try_where_py\r\n'
            'exit /b %errorlevel%\r\n'
            + subroutine
            + ':try_py\r\n'
            'echo REACHED_TRY_PY\r\n'
            'exit /b 0\r\n',
            encoding='ascii',
        )
        unc_proc = subprocess.run(
            [CMD, '/d', '/c', str(harness), r'\\server\share\python.exe'],
            capture_output=True, text=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(unc_proc.returncode, 1, (unc_proc.stdout, unc_proc.stderr))
        self.assertNotIn('REACHED_TRY_PY', unc_proc.stdout)

        local_proc = subprocess.run(
            [CMD, '/d', '/c', str(harness), str(Path(sys.executable))],
            capture_output=True, text=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(local_proc.returncode, 0, (local_proc.stdout, local_proc.stderr))
        self.assertIn('REACHED_TRY_PY', local_proc.stdout)

        # 2. A2-08: 一键停用.cmd propagates non-zero stop exit code even when uninstall-startup exits 0
        dis_dir = self.tmp / 'disable_rc_dir'
        dis_dir.mkdir()
        shutil.copyfile(REPO_ROOT / '一键停用.cmd', dis_dir / '一键停用.cmd')
        (dis_dir / 'gemini-bus.cmd').write_text(
            '@echo off\r\n'
            '>>calls.txt echo %*\r\n'
            'if "%~1"=="stop" exit /b 1\r\n'
            'if "%~1"=="uninstall-startup" exit /b 0\r\n'
            'exit /b 0\r\n',
            encoding='ascii',
        )
        dis_proc = subprocess.run(
            f'"{CMD}" /d /s /c ""{dis_dir / "一键停用.cmd"}" <nul"',
            cwd=dis_dir, capture_output=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(dis_proc.returncode, 1, (dis_proc.stdout, dis_proc.stderr))
        self.assertEqual((dis_dir / 'calls.txt').read_text(encoding='ascii').splitlines(), ['stop', 'uninstall-startup'])

        # 3. A2-09: scripts/verify.py _has_ctypes_windll_ast catches aliased ctypes.windll imports
        self.assertEqual(verify_mod._has_ctypes_windll_ast(ast.parse('import ctypes as ct\nx = ct.windll.kernel32\n')), [2])
        self.assertEqual(verify_mod._has_ctypes_windll_ast(ast.parse('from ctypes import windll\n')), [1])
        self.assertEqual(verify_mod._has_ctypes_windll_ast(ast.parse('import ctypes.windll\n')), [1])
        self.assertEqual(
            verify_mod._has_ctypes_windll_ast(ast.parse('import ctypes as ct\nx = ct.WinDLL("kernel32", use_last_error=True)\n')),
            [],
        )

    def test_dock_wait_repolls_reconcilable_siblings_only_while_pending(self):
        cases = [
            dict(status='needs_approval'), dict(status='timed_out'),
            dict(status='interrupted', stop_confirmed=False),
            dict(status='interrupted', error_code='owner_exited', stop_confirmed=True),
            dict(status='interrupted', error_code='stale_lease_expired', stop_confirmed=True),
        ]
        for state in cases:
            early = dict(found=True, ok=False, task_id='early', **state)
            late = dict(found=True, ok=True, task_id='late', status='running')
            ready = dict(early, status='completed', ok=True)
            done_late = dict(late, status='completed', reply_text='ok\nDONE')
            svc = mock.Mock()
            with self.subTest(state=state), mock.patch.object(cli, '_build_dock_service', return_value=svc):
                svc.get_task_status.side_effect = [early, late, ready, done_late]
                rc, out, _ = self._cli('dock', 'wait', 'early', 'late', '--interval', '0.01', '--json')
                self.assertEqual(rc, 0)
                data = json.loads(out)
                self.assertEqual(data['completed_count'], 2)
                self.assertEqual(data['tasks'][1]['reply_chars'], len('ok\nDONE'))
                self.assertNotIn('reply_text', data['tasks'][1])
                svc.get_task_status.side_effect = [early]
                rc, out, _ = self._cli('dock', 'wait', 'early', '--json')
                self.assertEqual(rc, 1)
                self.assertEqual(json.loads(out)['ready_task_ids'], ['early'])
                svc.emergency_uncloak.assert_not_called()

    def test_dock_wait_all_any_reconcile_and_errors(self):
        class FakeDockSvc:
            def __init__(self, sequences):
                self.sequences = {k: list(v) for k, v in sequences.items()}
                self.db = mock.MagicMock()

            def get_task_status(self, task_id):
                seq = self.sequences.get(task_id)
                if not seq:
                    return {'ok': False, 'found': False, 'task_id': task_id, 'error_code': 'task_not_found'}
                return seq.pop(0) if len(seq) > 1 else seq[0]

            def emergency_uncloak(self):
                return {'ok': True}

        # 1. All-mode waits across polls, waits through unconfirmed cancel to reconciled completion, omits reply_text.
        svc_all = FakeDockSvc({
            't1': [
                {'ok': True, 'found': True, 'task_id': 't1', 'status': 'running', 'stop_confirmed': False, 'reply_text': ''},
                {'ok': True, 'found': True, 'task_id': 't1', 'status': 'completed', 'stop_confirmed': True,
                 'reply_text': 'X' * 500, 'summary': 'done 1', 'result_path': 'r1.md'},
            ],
            't2': [
                {'ok': False, 'found': True, 'task_id': 't2', 'status': 'cancelled', 'stop_confirmed': False, 'reply_text': ''},
                {'ok': True, 'found': True, 'task_id': 't2', 'status': 'completed', 'stop_confirmed': True,
                 'reply_text': 'Y' * 250, 'summary': 'done 2', 'result_path': 'r2.md'},
            ],
        })
        with mock.patch.object(cli, '_build_dock_service', return_value=svc_all):
            rc, out, _ = self._cli('dock', 'wait', 't1', 't2', 't1', '--interval', '0.01', '--timeout', '5', '--json')
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data['ok'])
        self.assertEqual(data['mode'], 'all')
        self.assertFalse(data['timed_out'])
        self.assertEqual(data['ready_task_ids'], ['t1', 't2'])
        self.assertEqual(data['pending_task_ids'], [])
        self.assertEqual(len(data['tasks']), 2)
        for item, expected_len in zip(data['tasks'], (500, 250)):
            self.assertNotIn('reply_text', item)
            self.assertTrue(item['reply_omitted'])
            self.assertEqual(item['reply_chars'], expected_len)

        # 2. --any wakes as soon as first task finishes while sibling stays running.
        svc_any = FakeDockSvc({
            'fast': [{'ok': True, 'found': True, 'task_id': 'fast', 'status': 'completed', 'stop_confirmed': True,
                      'reply_text': 'ok', 'result_path': 'fast.md'}],
            'slow': [{'ok': True, 'found': True, 'task_id': 'slow', 'status': 'running', 'stop_confirmed': False, 'reply_text': ''}],
        })
        with mock.patch.object(cli, '_build_dock_service', return_value=svc_any):
            rc, out, _ = self._cli('dock', 'wait', 'fast', 'slow', '--any', '--interval', '0.01', '--timeout', '5', '--json')
        self.assertEqual(rc, 0)
        any_data = json.loads(out)
        self.assertEqual(any_data['mode'], 'any')
        self.assertEqual(any_data['ready_task_ids'], ['fast'])
        self.assertEqual(any_data['pending_task_ids'], ['slow'])

        # 3. Blocked / missing tasks return immediately with rc=1 and full metadata.
        svc_err = FakeDockSvc({
            'blocked': [{'ok': False, 'found': True, 'task_id': 'blocked', 'status': 'needs_approval',
                         'stop_confirmed': True, 'needs_approval': True, 'conversation_url': 'https://gemini.google.com/app/x',
                         'reply_text': ''}],
        })
        with mock.patch.object(cli, '_build_dock_service', return_value=svc_err):
            rc, out, _ = self._cli('dock', 'wait', 'blocked', 'missing', '--interval', '0.01', '--timeout', '5', '--json')
        self.assertEqual(rc, 1)
        err_data = json.loads(out)
        self.assertFalse(err_data['ok'])
        self.assertEqual(err_data['ready_task_ids'], ['blocked', 'missing'])
        self.assertEqual(err_data['tasks'][0]['conversation_url'], 'https://gemini.google.com/app/x')
        self.assertEqual(err_data['tasks'][1]['error_code'], 'task_not_found')

        # 4. Timeout expires cleanly when tasks remain running.
        svc_to = FakeDockSvc({
            'hang': [{'ok': True, 'found': True, 'task_id': 'hang', 'status': 'running', 'stop_confirmed': False, 'reply_text': ''}],
        })
        with mock.patch.object(cli, '_build_dock_service', return_value=svc_to):
            rc, out, _ = self._cli('dock', 'wait', 'hang', '--interval', '0.01', '--timeout', '0.03', '--json')
        self.assertEqual(rc, 1)
        to_data = json.loads(out)
        self.assertTrue(to_data['timed_out'])
        self.assertFalse(to_data['ok'])
        self.assertEqual(to_data['pending_task_ids'], ['hang'])

        # 5. Blank task_id fails fast with invalid_task_id.
        with mock.patch.object(cli, '_build_dock_service', return_value=svc_to):
            rc, out, _ = self._cli('dock', 'wait', '   ', '--json')
        self.assertEqual(rc, 1)
        self.assertEqual(json.loads(out)['error_code'], 'invalid_task_id')

    def test_cli_dock_detach_and_omit_reply_workflow(self):
        import gemini_bus.dock as dock_mod
        from tests._helpers import FakeFastSubmitDriver

        drv = FakeFastSubmitDriver()
        drv.on_fast_submit = lambda rec: rec['result_path'].write_text('DETACH_OK\nDONE\n', encoding='utf-8')
        cfg = cfg_mod.normalize_config({})
        db_path = self.state / 'bus.db'
        uncloak_calls: list[int] = []

        def make_svc(_args=None):
            s = dock_mod.GeminiDockService(db=db_mod.BusDB(db_path), driver=drv, cfg=cfg)
            orig_uncloak = s.emergency_uncloak
            s.emergency_uncloak = lambda: (uncloak_calls.append(1), orig_uncloak())[1]
            return s

        # 1. --omit-reply compacts JSON output on synchronous dock run and dock followup.
        with mock.patch.object(cli, '_build_dock_service', side_effect=make_svc):
            rc, out, _ = self._cli(
                'dock', 'run', 'Sync compact', '--cwd', str(self.proj_a), '--new-chat', '--omit-reply', '--json',
            )
            self.assertEqual(rc, 0, out)
            run_data = json.loads(out)
            self.assertIs(run_data['reply_omitted'], True)
            self.assertNotIn('reply_text', run_data)
            self.assertEqual(run_data['reply_chars'], len('DETACH_OK\nDONE'))
            rc2, out2, _ = self._cli(
                'dock', 'followup', run_data['session_id'], 'Follow compact', '--omit-reply', '--json',
            )
            self.assertEqual(rc2, 0, out2)
            fol_data = json.loads(out2)
            self.assertIs(fol_data['reply_omitted'], True)
            self.assertNotIn('reply_text', fol_data)

        # 2. --detach runs preflight before spawning (invalid cwd / unknown session never spawn child).
        with (
            mock.patch.object(cli, '_build_dock_service', side_effect=make_svc),
            mock.patch.object(cli, '_spawn_detached_dock_child', side_effect=AssertionError('must not spawn')),
        ):
            rc_bad, out_bad, _ = self._cli(
                'dock', 'run', 'Bad cwd', '--cwd', str(self.tmp / 'missing_dir'), '--detach', '--json',
            )
            self.assertEqual(rc_bad, 1)
            self.assertEqual(json.loads(out_bad)['error_code'], 'invalid_cwd')
            rc_sess, out_sess, _ = self._cli(
                'dock', 'followup', 'sess_missing', 'Hi', '--detach', '--json',
            )
            self.assertEqual(rc_sess, 1)
            self.assertEqual(json.loads(out_sess)['error_code'], 'session_not_found')

        # 3. --detach writes private prompt file, spawns child, skips parent emergency_uncloak, and returns once sent.
        brief_path = self.tmp / 'brief.md'
        brief_path.write_text('Task: Detach Audit\nLine 2 & | < >\n', encoding='utf-8')
        spawned_argvs: list[list[str]] = []

        class FakeProc:
            def __init__(self, pid: int, on_poll):
                self.pid = pid
                self.returncode = None
                self._on_poll = on_poll

            def poll(self):
                return self._on_poll(self)

        def fake_spawn(argv):
            spawned_argvs.append(list(argv))
            req_idx = argv.index('--request-id') + 1
            rid = argv[req_idx]
            pfile = Path(argv[argv.index('--prompt-file') + 1])
            self.assertEqual(pfile.parent.resolve(), (self.state / 'dock_detached').resolve())
            prompt_raw = pfile.read_bytes().decode('utf-8-sig')
            self.assertEqual(prompt_raw, brief_path.read_bytes().decode('utf-8-sig'))
            self.assertIn('--delete-prompt-file', argv)
            self.assertIn('--omit-reply', argv)
            is_fol = 'followup' in argv
            with db_mod.BusDB(db_path) as child_db:
                if is_fol:
                    sess_id = run_data['session_id']
                else:
                    sess = child_db.create_dock_session({
                        'session_id': 'sess_det1', 'conversation_id': 'conv_det1',
                        'conversation_url': 'https://gemini.google.com/app/conv_det1', 'cwd': str(self.proj_a),
                    })
                    sess_id = sess['session_id']
                sha = dock_mod._compute_request_sha(
                    is_followup=is_fol,
                    session_id=sess_id if is_fol else '',
                    new_chat='--new-chat' in argv,
                    cwd=self.proj_a.resolve(),
                    model='neon',
                    host_commands='--no-host-commands' not in argv,
                    prompt=prompt_raw,
                )
                child_db.create_dock_task({
                    'task_id': f'dock_det_{len(spawned_argvs)}', 'session_id': sess_id,
                    'status': 'running', 'cwd': str(self.proj_a), 'request_id': rid, 'request_sha': sha,
                    'result_path': str(self.proj_a / '.gemini-bus' / 'dock' / f'dock_det_{len(spawned_argvs)}' / 'result.md'),
                    'send_invoked_at': cfg_mod.utc_now(), 'owner_pid': os.getpid(), 'heartbeat_at': cfg_mod.utc_now(),
                })
            return FakeProc(43210, lambda _p: None)

        uncloak_calls.clear()
        with (
            mock.patch.object(cli, '_build_dock_service', side_effect=make_svc),
            mock.patch.object(cli, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(cli, '_spawn_detached_dock_child', side_effect=fake_spawn),
        ):
            rc_det, out_det, _ = self._cli(
                'dock', 'run', '--prompt-file', str(brief_path), '--cwd', str(self.proj_a),
                '--new-chat', '--no-host-commands', '--request-id', 'det-req-1', '--detach', '--json',
            )
            self.assertEqual(rc_det, 0, out_det)
            det_data = json.loads(out_det)
            self.assertIs(det_data['detached'], True)
            self.assertEqual(det_data['watcher_pid'], 43210)
            self.assertEqual(det_data['status'], 'running')
            self.assertEqual(det_data['task_id'], 'dock_det_1')
            self.assertIn('--no-host-commands', spawned_argvs[0])
            self.assertEqual(uncloak_calls, [])

            # Replaying identical request_id returns idempotent_replay without spawning a second child.
            rc_rep, out_rep, _ = self._cli(
                'dock', 'run', '--prompt-file', str(brief_path), '--cwd', str(self.proj_a),
                '--new-chat', '--no-host-commands', '--request-id', 'det-req-1', '--detach', '--json',
            )
            self.assertEqual(rc_rep, 0, out_rep)
            rep_data = json.loads(out_rep)
            self.assertIs(rep_data['idempotent_replay'], True)
            self.assertEqual(rep_data['task_id'], 'dock_det_1')
            self.assertEqual(len(spawned_argvs), 1)

            # Conflicting prompt with same request_id fails before spawning.
            rc_conf, out_conf, _ = self._cli(
                'dock', 'run', 'Different prompt', '--cwd', str(self.proj_a),
                '--new-chat', '--no-host-commands', '--request-id', 'det-req-1', '--detach', '--json',
            )
            self.assertEqual(rc_conf, 1)
            self.assertEqual(json.loads(out_conf)['error_code'], 'request_id_conflict')
            self.assertEqual(len(spawned_argvs), 1)

            # followup --detach forwards session_id and waits for send_invoked_at.
            rc_fd, out_fd, _ = self._cli(
                'dock', 'followup', run_data['session_id'], '--prompt-file', str(brief_path),
                '--request-id', 'det-fol-1', '--detach', '--json',
            )
            self.assertEqual(rc_fd, 0, out_fd)
            fd_data = json.loads(out_fd)
            self.assertIs(fd_data['detached'], True)
            self.assertEqual(fd_data['task_id'], 'dock_det_2')
            self.assertIn('followup', spawned_argvs[1])
            self.assertIn(run_data['session_id'], spawned_argvs[1])

        # 4. Early child exit before DB row creation cleans up temp prompt file and returns detach_child_exited.
        created_pfiles: list[Path] = []

        def dying_spawn(argv):
            created_pfiles.append(Path(argv[argv.index('--prompt-file') + 1]))
            return FakeProc(55555, lambda p: setattr(p, 'returncode', 2) or 2)

        with (
            mock.patch.object(cli, '_build_dock_service', side_effect=make_svc),
            mock.patch.object(cli, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(cli, '_spawn_detached_dock_child', side_effect=dying_spawn),
        ):
            rc_dead, out_dead, _ = self._cli(
                'dock', 'run', 'Crash child', '--cwd', str(self.proj_a), '--new-chat', '--detach', '--json',
            )
        self.assertEqual(rc_dead, 1)
        self.assertEqual(json.loads(out_dead)['error_code'], 'detach_child_exited')
        self.assertFalse(created_pfiles[0].exists())

        # 5. --delete-prompt-file unlinks files inside STATE_DIR/dock_detached but refuses external files.
        detach_dir = self.state / 'dock_detached'
        detach_dir.mkdir(parents=True, exist_ok=True)
        priv_prompt = detach_dir / 'priv_once.md'
        priv_prompt.write_text('Inside detached dir', encoding='utf-8')
        ext_prompt = self.tmp / 'keep_me.md'
        ext_prompt.write_text('Outside detached dir', encoding='utf-8')
        with mock.patch.object(cli, '_build_dock_service', side_effect=make_svc):
            rc_p, _, _ = self._cli(
                'dock', 'run', '--prompt-file', str(priv_prompt), '--delete-prompt-file',
                '--cwd', str(self.proj_a), '--new-chat', '--omit-reply', '--json',
            )
            self.assertEqual(rc_p, 0)
            self.assertFalse(priv_prompt.exists())
            rc_e, _, _ = self._cli(
                'dock', 'run', '--prompt-file', str(ext_prompt), '--delete-prompt-file',
                '--cwd', str(self.proj_a), '--new-chat', '--omit-reply', '--json',
            )
            self.assertEqual(rc_e, 0)
            self.assertTrue(ext_prompt.exists())

    def test_setup_agent_merges_mcp_distributes_skill_and_guards_recursion(self):
        # Populate isolated app root with launcher and SKILL.md.
        src_skill = self.app / 'skills' / 'gemini-subagent' / 'SKILL.md'
        src_skill.parent.mkdir(parents=True, exist_ok=True)
        src_bytes = (REPO_ROOT / 'skills' / 'gemini-subagent' / 'SKILL.md').read_bytes()
        src_skill.write_bytes(src_bytes)
        (self.app / 'gemini-subagent-mcp.cmd').write_text('@echo off\n', encoding='ascii')

        home = Path.home()
        mcp_file = home / '.gemini' / 'config' / 'mcp_config.json'
        mcp_file.parent.mkdir(parents=True, exist_ok=True)
        mcp_file.write_text(
            json.dumps({'theme': 'dark', 'mcpServers': {'other': {'command': 'other.exe', 'args': ['--ok']}}}),
            encoding='utf-8',
        )

        # 1. --dry-run plans updates without mutating disk.
        rc_dry, out_dry, _ = self._cli('setup-agent', '--dry-run', '--json')
        self.assertEqual(rc_dry, 0, out_dry)
        dry_data = json.loads(out_dry)
        self.assertTrue(dry_data['ok'])
        self.assertTrue(dry_data['dry_run'])
        self.assertTrue(dry_data['mcp_updated'])
        self.assertTrue(dry_data['skill_updated'])
        self.assertTrue(dry_data['mcp_command_exists'])
        self.assertEqual(dry_data['recursive_skill_files'], [])
        self.assertNotIn('gemini-subagent', json.loads(mcp_file.read_text(encoding='utf-8'))['mcpServers'])
        self.assertFalse(Path(dry_data['skill_file']).exists())

        # 2. Real run merges gemini-subagent while preserving sibling servers and top-level keys, and writes SKILL.md.
        rc_run, out_run, _ = self._cli('setup-agent', '--json')
        self.assertEqual(rc_run, 0, out_run)
        run_data = json.loads(out_run)
        self.assertTrue(run_data['ok'])
        self.assertTrue(run_data['mcp_updated'])
        self.assertTrue(run_data['skill_updated'])
        merged = json.loads(mcp_file.read_text(encoding='utf-8'))
        self.assertEqual(merged['theme'], 'dark')
        self.assertEqual(merged['mcpServers']['other'], {'command': 'other.exe', 'args': ['--ok']})
        self.assertEqual(
            merged['mcpServers']['gemini-subagent'],
            {'command': str(self.app / 'gemini-subagent-mcp.cmd'), 'args': []},
        )
        skill_dst = Path(run_data['skill_file'])
        self.assertEqual(skill_dst, home / '.gemini' / 'config' / 'skills' / 'gemini-subagent' / 'SKILL.md')
        self.assertEqual(skill_dst.read_bytes(), src_bytes)

        # 3. Re-running is idempotent (mcp_updated=False, skill_updated=False).
        rc_idem, out_idem, _ = self._cli('setup-agent', '--json')
        self.assertEqual(rc_idem, 0, out_idem)
        idem = json.loads(out_idem)
        self.assertFalse(idem['mcp_updated'])
        self.assertFalse(idem['skill_updated'])

        # 4. Antigravity's ~/.gemini/config/skills is NOT flagged as recursive.
        self.assertEqual(cfg_mod.detect_recursive_skill_files(), [])

        # 5. Preset --client cursor and custom --mcp-config/--skill-dir work cleanly.
        rc_cur, out_cur, _ = self._cli('setup-agent', '--client', 'cursor', '--json')
        self.assertEqual(rc_cur, 0, out_cur)
        cur_data = json.loads(out_cur)
        self.assertEqual(Path(cur_data['mcp_config_file']), home / '.cursor' / 'mcp.json')
        self.assertEqual(Path(cur_data['skill_file']), home / '.cursor' / 'skills' / 'gemini-subagent' / 'SKILL.md')
        self.assertTrue(Path(cur_data['skill_file']).is_file())

        # 6. Refuses writing SKILL.md into Gemini Desktop local skill directories (anti-recursion).
        for forbidden_dir in (
            home / '.gemini' / 'skills',
            cfg_mod.default_user_gemini_dir() / 'skills',
            cfg_mod.default_user_local_gemini_dir() / 'skills',
        ):
            rc_forb, out_forb, _ = self._cli('setup-agent', '--skip-mcp', '--skill-dir', str(forbidden_dir), '--json')
            self.assertEqual(rc_forb, 1, out_forb)
            self.assertEqual(json.loads(out_forb)['error_code'], 'setup_agent_failed')
            self.assertFalse((forbidden_dir / 'gemini-subagent' / 'SKILL.md').exists())

        # 7. Rejects invalid JSON, non-dict mcpServers, and junction/reparse targets without corruption.
        bad_json = self.tmp / 'bad_mcp.json'
        bad_json.write_text('{not json', encoding='utf-8')
        rc_bad, out_bad, _ = self._cli('setup-agent', '--mcp-config', str(bad_json), '--skip-skill', '--json')
        self.assertEqual(rc_bad, 1)
        self.assertEqual(json.loads(out_bad)['error_code'], 'setup_agent_failed')
        self.assertEqual(bad_json.read_text(encoding='utf-8'), '{not json')

        bad_servers = self.tmp / 'bad_servers.json'
        bad_servers.write_text('{"mcpServers": []}', encoding='utf-8')
        rc_bs, _, _ = self._cli('setup-agent', '--mcp-config', str(bad_servers), '--skip-skill', '--json')
        self.assertEqual(rc_bs, 1)

        junc_parent = self.tmp / 'junc_target'
        junc_parent.mkdir()
        junc_dir = self.tmp / 'junc_dir'
        self._mk_junction(junc_dir, junc_parent)
        rc_junc, _, _ = self._cli('setup-agent', '--mcp-config', str(junc_dir / 'mcp.json'), '--skip-skill', '--json')
        self.assertEqual(rc_junc, 1)
        self.assertFalse((junc_parent / 'mcp.json').exists())

    def test_doctor_detects_recursive_skills_and_handles_junction_cycles(self):
        home = Path.home()
        # Antigravity global skill is allowed and must not trigger recursive warning.
        antigravity_skill = home / '.gemini' / 'config' / 'skills' / 'gemini-subagent' / 'SKILL.md'
        antigravity_skill.parent.mkdir(parents=True, exist_ok=True)
        antigravity_skill.write_text('Use gemini_run_task for delegation.\n', encoding='utf-8')
        self.assertEqual(cfg_mod.detect_recursive_skill_files(), [])

        # Plant recursive skills in ~/.gemini/skills (by content) and %APPDATA%\Gemini\skills (by filename),
        # plus a self-referential NTFS junction cycle to verify cycle safety.
        user_skills = home / '.gemini' / 'skills'
        bad_doc = user_skills / 'nested' / 'helper.md'
        bad_doc.parent.mkdir(parents=True, exist_ok=True)
        bad_doc.write_text('Call gemini_run_task to delegate work.\n', encoding='utf-8')
        self._mk_junction(bad_doc.parent / 'loop', user_skills)

        roaming_bad = cfg_mod.default_user_gemini_dir() / 'skills' / 'gemini-subagent'
        roaming_bad.mkdir(parents=True, exist_ok=True)
        (roaming_bad / 'SKILL.md').write_text('harmless body\n', encoding='utf-8')

        detected = cfg_mod.detect_recursive_skill_files()
        self.assertIn(str(bad_doc), detected)
        self.assertIn(str(roaming_bad), detected)

        # Real _gemini_dock_readiness populates recursive_skill_files end-to-end.
        with (
            mock.patch.object(cli, '_primary_gemini_running', return_value=False),
            mock.patch('gemini_bus.dock_uia.GeminiDockDriver') as drv_cls,
        ):
            drv_cls.return_value.discover_gemini_exe.return_value = ''
            drv_cls.return_value.list_mounted_folders.return_value = []
            readiness = self.real_dock_readiness()
        self.assertEqual(readiness['recursive_skill_files'], detected)

        # doctor --strict surfaces recursive_skill_files in JSON and human output, and exits non-zero.
        with mock.patch.object(cli, '_gemini_dock_readiness', return_value={
            'gemini_exe': '', 'primary_running': False, 'mounted_folders': [],
            'mcp_registered': False, 'mcp_command_exists': False,
            'mcp_config_file': str(self.tmp / 'mcp_config.json'),
            'recursive_skill_files': detected,
        }):
            rc_strict, report = self._doctor('--read-only', '--strict')
            rc_human, human_out, _ = self._cli('doctor', '--read-only', '--strict')
        self.assertEqual(rc_strict, 1)
        self.assertEqual(rc_human, 1)
        self.assertIn('recursive_skills: WARN', human_out)
        self.assertEqual(report['gemini_dock']['recursive_skill_files'], detected)
        self.assertTrue(any('递归' in w for w in report['warnings']), report['warnings'])

if __name__ == '__main__':
    unittest.main()
