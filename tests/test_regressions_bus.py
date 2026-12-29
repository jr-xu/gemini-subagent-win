"""Regression coverage for the Windows queue, persistence and process boundaries."""
import _winapi
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import inspect
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import tracemalloc
import types
import unittest
from unittest import mock
import warnings

from gemini_bus import cli, config as cfg, db, dock, dock_uia, executor, logs, notify, shims, startup, worker
from tests._helpers import (
    IsolatedBusTestCase, PS5, REAL_CENTRAL_BUS_DIR, REAL_STATE_DIR, REPO_ROOT, init_git_dir, make_task_row,
)


def _patch_module_time(mod, *, sleep=None, monotonic=None):
    fake_time = mock.Mock(wraps=time)
    if sleep is not None:
        fake_time.sleep = mock.Mock(side_effect=sleep)
    if monotonic is not None:
        fake_time.monotonic = mock.Mock(side_effect=monotonic)
    return mock.patch.object(mod, 'time', fake_time)


class TestIsolationAndPolicy(IsolatedBusTestCase):
    def test_paths_and_guard_including_direct_imports(self):
        for module in (cfg, cli, dock, dock_uia, startup, worker):
            for name, value in vars(module).items():
                if isinstance(value, Path) and name.endswith(('_FILE', '_DIR', '_ROOT', '_LOG')):
                    self.assertTrue(value.is_relative_to(self.app), (module, name, value))
        self.assertEqual(dock_uia.GeminiDockDriver().state_dir, self.state)
        self.assertIs(cfg.CONFIG_LOCK_FILE, cfg._DEFAULT_CONFIG_LOCK_FILE)
        for root in (REAL_STATE_DIR, REAL_CENTRAL_BUS_DIR):
            path = root / 'guard'
            for fn, args in ((cfg.atomic_write, (path, '')), (shims.atomic_write_pinned, (path, '')),
                             (cfg.ensure_real_dir, (path,)), (worker.single_instance_lock, (path,)),
                             (db.BusDB, (path,))):
                with self.subTest(fn=fn, path=path), self.assertRaisesRegex(
                    AssertionError, 'Test attempted to touch real repo state/bus:'
                ):
                    fn(*args)

    def test_invalid_config_fails_closed(self):
        for raw in ({'enabled': 'false'}, {'allowed_roots': r'E:\safe'}, {'allowed_roots': ['relative']},
                    {'allowed_roots': [r'\\server\share']}, {'attached_projects': ['E:\\']}):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    cfg.normalize_config(raw)
                cfg.atomic_write(cfg.CONFIG_FILE, raw)
                self.assertTrue(cfg.load_config()['_config_error'])

    def test_conversation_url_origin_and_reserved_segments(self):
        base = 'https://gemini.google.com'
        for value in ('abc123', base + '/app/abc123', base + '/u/1/app/abc123'):
            self.assertEqual(cfg._extract_conversation_id(value), 'abc123')
        for value in ('http://gemini.google.com/app/abc123', 'https://attacker.example/app/abc123',
                      'https://user@gemini.google.com/app/abc123', base + ':444/app/abc123',
                      'https://accounts.google.com/login?continue=' + base + '/app/abc123'):
            self.assertEqual(cfg._extract_conversation_id(value), '')
        for segment in ('settings', 'download', 'downloads', 'mini', 'signin', 'advanced', 'subscriptions'):
            self.assertEqual(cfg._extract_conversation_id(base + '/app/' + segment), '')
            self.assertEqual(cfg._extract_conversation_id(segment), '')

    def test_private_acl_before_loading_config_or_connecting(self):
        for mode in ('start_background', 'run_forever'):
            with (
                self.subTest(mode=mode),
                mock.patch.object(worker, 'load_config', side_effect=AssertionError('premature read')),
                mock.patch.object(db.BusDB, '_connect', side_effect=AssertionError('premature connect')),
                mock.patch.object(worker.BusWorker, '_ensure_private_dirs_acl', side_effect=PermissionError) as check,
                self.assertRaises(PermissionError),
            ):
                getattr(worker.BusWorker(), mode)()
            check.assert_called_once()

    def test_acl_inspection_does_not_need_icacls(self):
        pkg = self.app / 'gemini_bus'
        pkg.mkdir()
        (pkg / 'run.py').touch()
        self.assertTrue(cfg.ensure_private_dir_acl(self.app)['ok'])
        with (
            mock.patch.object(cfg, '_system32_exe', return_value=None),
            mock.patch.object(cfg, '_check_ancestor_dirs_write_acl', return_value=[]),
            mock.patch.object(subprocess, 'run') as run,
        ):
            self.assertTrue(cfg.check_app_root_acl()['ok'])
            self.assertTrue(startup.check_startup_app_root_acl()['ok'])
            run.assert_not_called()

    def test_subdir_acl_tightening_localized_names_and_sid_fallback(self):
        for parent, child in ((self.state, 'tmp'), (self.bus, 'in')):
            subdir = parent / child
            subdir.mkdir()
            fixed = False

            def inspect(path, *, check_read):
                if path == subdir and not fixed:
                    return ['unsafe'], {'S-1-5-32-545': r'BUILTIN\Benutzer'}
                return [], {}

            def icacls(argv, *, stdin, **kwargs):
                nonlocal fixed
                self.assertEqual(stdin, subprocess.DEVNULL)
                self.assertEqual(Path(argv[1]), subdir)
                self.assertIn(r'BUILTIN\Benutzer', argv)
                fixed = '*S-1-5-32-544:(OI)(CI)F' in argv
                return subprocess.CompletedProcess(argv, 0 if fixed else 1, b'error')

            with (
                mock.patch.object(cfg, '_inspect_path_dacl', side_effect=inspect),
                mock.patch.object(cfg, '_win32_user_identity', return_value=('DOMAIN\\Me', 'S-1-5-21-1')),
                mock.patch.object(cfg, '_file_owner_sid_win32', return_value=('S-1-5-21-1', '')),
                mock.patch.object(subprocess, 'run', side_effect=icacls),
            ):
                report = cfg.ensure_private_dir_acl(parent)
            self.assertTrue(fixed)
            self.assertTrue(report['tightened'], report)

    def test_startup_ancestors_and_runtime_libraries(self):
        entry = self.app / 'gemini_bus/run.py'
        entry.parent.mkdir()
        entry.touch()
        pyw = self.tmp / 'runtime/pythonw.exe'
        pyw.parent.mkdir()
        pyw.touch()
        libraries = [pyw.with_name(name) for name in ('python.DLL', 'native.pYd')]
        for path in libraries:
            path.touch()

        def inspect(path, *, check_read):
            self.assertFalse(check_read)
            return ([f'{path}: unsafe'], {}) if path == unsafe else ([], {})

        with (
            mock.patch.object(cfg, '_check_owner_sid'),
            mock.patch.object(cfg, '_inspect_path_dacl', side_effect=inspect),
        ):
            unsafe = self.tmp
            for report in (cfg.check_app_root_acl(self.app), self.real_check_startup_pythonw_acl(pyw)):
                self.assertFalse(report['ok'])
                self.assertIn(f'{unsafe}: unsafe', report['warnings'])
            for unsafe in libraries:
                report = self.real_check_startup_pythonw_acl(pyw)
                self.assertFalse(report['ok'])
                self.assertIn(str(unsafe), report['remediation'])
            unsafe = None
            self.assertTrue(self.real_check_startup_pythonw_acl(pyw)['ok'])
            with mock.patch.object(os, 'scandir', side_effect=PermissionError('denied')):
                self.assertFalse(self.real_check_startup_pythonw_acl(pyw)['ok'])
            link = self.tmp / 'redirect'
            self._mk_junction(link, pyw.parent)
            self.assertFalse(self.real_check_startup_pythonw_acl(link / pyw.name)['ok'])
            linked_app = self.tmp / 'linked-app'
            self._mk_junction(linked_app, self.app)
            report = cfg.check_app_root_acl(linked_app / 'state')
            self.assertIn(f'{linked_app}: 祖先目录', '\n'.join(report['warnings']))
            pyw.with_name('bad.dll').mkdir()
            self.assertFalse(self.real_check_startup_pythonw_acl(pyw)['ok'])

    def test_denied_roots_and_junction_chains(self):
        with mock.patch.dict(os.environ, SystemRoot=''):
            self.assertIn(self.bus, cfg._denied_roots())
            self.assertIn(Path(r'C:\Windows'), cfg._denied_roots())
        for name, target in [('loop', None), ('chain', self.state)]:
            a, b = self.tmp / (name + 'a'), self.tmp / (name + 'b')
            self._mk_junction(a, b)
            self._mk_junction(b, target or a)
            self.assertIsNone(cfg.validate_cwd(str(a), cfg.normalize_config())[0])
            with self.assertRaises(ValueError):
                cfg.ensure_real_dir(a / 'new')
        self.assertFalse((self.state / 'new').exists())

    def test_git_pointer_ownership_roots_and_reparse_points(self):
        project, other = self.tmp / 'proj', self.tmp / 'other'
        project.mkdir()
        init_git_dir(other)
        git, external = project / '.git', other / '.git'
        git.write_text(f'gitdir: {external}\n', encoding='utf-8')
        self.assertFalse(shims.add_git_exclude(project))
        (external / 'gitdir').write_text(str(git), encoding='utf-8')
        cfg.save_config({'allowed_roots': [str(project)]})
        self.assertFalse(shims.add_git_exclude(project))
        cfg.save_config({})
        internal = project / '.internal'
        internal.mkdir()
        git.write_text('gitdir: .internal\n', encoding='utf-8')
        (internal / 'commondir').write_text(str(external), encoding='utf-8')
        self.assertFalse(shims.add_git_exclude(project))
        self.assertFalse((external / 'info/exclude').exists())

        git.unlink()
        self._mk_junction(git, external)
        self.assertFalse(shims.add_git_exclude(project))
        git.rmdir()
        init_git_dir(project)
        common = git / 'commondir'
        common.write_text(str(external), encoding='utf-8')
        self.assertFalse(shims.add_git_exclude(project))
        self.assertFalse((external / 'info/exclude').exists())
        common.unlink()
        self._mk_junction(git / 'info/exclude', other)
        self.assertFalse(shims.add_git_exclude(project))
        (git / 'info/exclude').rmdir()
        (git / 'info').rmdir()
        self._mk_junction(git / 'info', external / 'info')
        self.assertFalse(shims.add_git_exclude(project))
        self.assertFalse((external / 'info/exclude').exists())

    def test_startup_hkcu_run_install_overwrite_and_uninstall(self):
        # Missing run.py fails.
        with self.assertRaises(RuntimeError):
            startup.install_startup()

        # Junctioned gemini_bus dir or run.py fails.
        entry = self.app / 'gemini_bus/run.py'
        self._mk_junction(entry.parent, self.bus)
        with self.assertRaises(RuntimeError):
            startup.install_startup()
        entry.parent.rmdir()

        entry.parent.mkdir()
        self._mk_junction(entry, self.bus)
        with self.assertRaises(RuntimeError):
            startup.install_startup()
        entry.rmdir()
        entry.touch()

        self.enterContext(mock.patch.object(startup, 'check_startup_app_root_acl', return_value={'ok': True}))

        # Reject non-pythonw.exe (no console flash), store stub, shim, reparse, or < 3.11.
        pyw = cfg.discover_pythonw()
        self.assertIsNotNone(pyw)
        self.assertEqual(pyw.name.casefold(), 'pythonw.exe')
        link_pydir = self.tmp / 'linked-py'
        self._mk_junction(link_pydir, pyw.parent)
        bad_pyws = [
            pyw.with_name('python.exe'),
            Path(r'C:\Users\user\AppData\Local\Microsoft\WindowsApps\pythonw.exe'),
            self.tmp / 'plugin_cli_shims/pythonw.exe',
            link_pydir / 'pythonw.exe',
        ]
        for bad in bad_pyws:
            with self.subTest(bad_pyw=bad), mock.patch.object(startup, 'discover_pythonw', return_value=bad):
                with self.assertRaises(RuntimeError):
                    startup.install_startup()
        with mock.patch.object(startup, '_is_python_311_plus', return_value=False):
            with self.assertRaises(RuntimeError):
                startup.install_startup()

        self.assertFalse(startup.is_installed())
        self.assertFalse(startup.validate_startup_entry()[0])

        installed = startup.install_startup()
        self.assertEqual(installed, startup.startup_entry())
        self.assertTrue(startup.is_installed())
        self.assertEqual(startup.validate_startup_entry(), (True, ''))

        val, reg_type = startup._read_startup_reg()
        self.assertEqual(reg_type, startup.REG_SZ)
        argv = startup._split_windows_cmdline(val)
        self.assertEqual(argv[1:5], ['-I', '-B', '-X', 'utf8'])
        self.assertEqual(argv[6], 'start')
        self.assertEqual(Path(argv[0]).resolve(), pyw.resolve())
        self.assertEqual(Path(argv[5]).resolve(), entry.resolve())

        # Idempotent overwrite succeeds and stays valid.
        self.assertEqual(startup.install_startup(), startup.startup_entry())
        self.assertEqual(startup.validate_startup_entry(), (True, ''))

        # Uninstall removes HKCU Run value and returns True; second uninstall returns False.
        self.assertTrue(startup.uninstall_startup())
        self.assertFalse(startup.is_installed())
        self.assertFalse(startup.validate_startup_entry()[0])
        self.assertFalse(startup.uninstall_startup())

    def test_startup_checks_run_file_and_pythonw_acls_before_probe(self):
        self.enterContext(mock.patch.object(cfg, '_check_owner_sid'))
        entry = self.app / 'gemini_bus/run.py'
        entry.parent.mkdir()
        entry.touch()
        pyw = cfg.discover_pythonw()

        def inspect(target, *, check_read):
            self.assertFalse(check_read)
            if target == entry:
                return [f'{target}: Everyone:(M)'], {'everyone': 'Everyone'}
            return [], {}

        with (
            mock.patch.object(cfg, '_inspect_path_dacl', side_effect=inspect),
            mock.patch.object(startup, '_is_python_311_plus', return_value=True) as probe,
        ):
            report = cfg.check_app_root_acl(self.app)
            self.assertFalse(report['ok'])
            self.assertIn(str(entry), report['remediation'])
            self.assertIn('/remove:g "Everyone"', report['remediation'])
            self.assertNotIn('(OI)(CI)', report['remediation'])
            with self.assertRaises(PermissionError):
                startup.install_startup()
            probe.assert_not_called()
            self.assertFalse(startup.is_installed())
            with self.assertWarns(UserWarning):
                startup.install_startup(force=True)
            probe.assert_called_once_with(pyw)
            valid, warning = startup.validate_startup_entry(self.app)
            self.assertFalse(valid)
            self.assertIn('run.py', warning)
            self.assertIn('写权限', warning)

        with (
            mock.patch.object(startup, 'check_startup_app_root_acl', return_value={'ok': True}),
            mock.patch.object(startup, 'check_startup_pythonw_acl', return_value={'ok': False}),
            mock.patch.object(startup, '_is_python_311_plus') as probe,
        ):
            with self.assertRaises(PermissionError):
                startup.install_startup()
            probe.assert_not_called()

    def test_app_root_acl_checks_all_modules_and_cached_bytecode(self):
        self.enterContext(mock.patch.object(cfg, '_check_owner_sid'))
        pkg = self.app / 'gemini_bus'
        cache = pkg / '__pycache__'
        cache.mkdir(parents=True)
        run = pkg / 'run.py'
        targets = (pkg, run, pkg / '__init__.py', pkg / 'worker.PY', pkg / 'helper.Cs',
                   pkg / 'plugin.PYD', pkg / 'native.dll', cache,
                   cache / 'worker.cpython-311.pyc', cache / 'other.PYC')
        for path in targets:
            if path not in (pkg, cache):
                path.touch()

        def inspect(target, *, check_read):
            self.assertFalse(check_read)
            return ([f'{target}: Everyone:(M)'], {'everyone': 'Everyone'}) if target == unsafe else ([], {})

        with mock.patch.object(cfg, '_inspect_path_dacl', side_effect=inspect):
            for unsafe in targets:
                with self.subTest(unsafe=unsafe):
                    report = cfg.check_app_root_acl(self.app)
                    self.assertFalse(report['ok'], report)
                    self.assertIn(str(unsafe), report['remediation'])
            unsafe = None
            self.assertTrue(cfg.check_app_root_acl(self.app)['ok'])
            run.unlink()
            self.assertFalse(cfg.check_app_root_acl(self.app)['ok'])

    def test_app_root_acl_rejects_unreadable_scans_and_non_regular_entries(self):
        pkg = self.app / 'gemini_bus'
        cache = pkg / '__pycache__'
        cache.mkdir(parents=True)
        (pkg / 'run.py').touch()
        self.enterContext(mock.patch.object(cfg, '_inspect_path_dacl', return_value=([], {})))
        scandir = os.scandir

        def scan(path):
            if path == denied:
                raise PermissionError('access denied')
            return scandir(path)

        for denied in (pkg, cache):
            with self.subTest(denied=denied), mock.patch.object(os, 'scandir', side_effect=scan):
                report = cfg.check_app_root_acl(self.app)
                self.assertFalse(report['ok'], report)
                self.assertIn('access denied', '\n'.join(report['warnings']))
        for path in (pkg / 'module.py', pkg / 'subdir', cache / 'module.pyc', cache / 'subdir'):
            path.mkdir()
            self.assertFalse(cfg.check_app_root_acl(self.app)['ok'])
            path.rmdir()
        cache.rmdir()
        self._mk_junction(cache, self.bus)
        self.assertFalse(cfg.check_app_root_acl(self.app)['ok'])

    def test_app_root_checks_uppercase_run_once_and_rejects_unrelated_link(self):
        self.enterContext(mock.patch.object(cfg, '_check_owner_sid'))
        pkg = self.app / 'gemini_bus'
        pkg.mkdir()
        run = pkg / 'RUN.PY'
        run.touch()
        with mock.patch.object(cfg, '_inspect_path_dacl', return_value=([], {})) as inspect:
            self.assertTrue(cfg.check_app_root_acl(self.app)['ok'])
            self.assertEqual(inspect.call_args_list.count(mock.call(run, check_read=False)), 1)
            link = pkg / 'extra.txt'
            try:
                link.symlink_to(run)
            except OSError as exc:
                if exc.winerror != 1314:
                    raise
                self._mk_junction(link, self.bus)
            report = cfg.check_app_root_acl(self.app)
            self.assertFalse(report['ok'], report)
            self.assertIn(str(link), '\n'.join(report['warnings']))

    def test_startup_acl_refuses_by_default_allows_force_and_validates_tampering(self):
        entry = self.app / 'gemini_bus/run.py'
        entry.parent.mkdir()
        entry.touch()
        bad_acl = {'ok': False, 'warnings': ['wide acl'], 'remediation': 'icacls "app" /inheritance:r'}
        with mock.patch.object(startup, 'check_startup_app_root_acl', return_value=bad_acl):
            with self.assertRaises(PermissionError) as ctx:
                startup.install_startup()
            self.assertIn('icacls "app" /inheritance:r', str(ctx.exception))
            self.assertFalse(startup.is_installed())
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter('always')
                res = startup.install_startup(force=True)
            self.assertEqual(res, startup.startup_entry())
            self.assertEqual(len(caught), 1)
            self.assertTrue(startup.is_installed())

        self.enterContext(mock.patch.object(cfg, '_inspect_path_dacl', return_value=([], {})))
        self.enterContext(mock.patch.object(cfg, '_check_owner_sid'))
        # Valid entry (including \\?\ extended prefix on run_py or app_root).
        pyw = cfg.discover_pythonw()
        self.assertEqual(startup.validate_startup_entry(), (True, ''))
        self.assertEqual(startup.validate_startup_entry(Path('\\\\?\\' + str(self.app))), (True, ''))
        startup._write_startup_reg(f'"{pyw}" -I -B -X utf8 "\\\\?\\{entry}" start')
        self.assertEqual(startup.validate_startup_entry(), (True, ''))

        # Wrong registry value type (REG_EXPAND_SZ) rejected.
        with mock.patch.object(startup, '_read_startup_reg', return_value=(f'"{pyw}" -I -B -X utf8 "{entry}" start', 2)):
            self.assertFalse(startup.validate_startup_entry()[0])

        # Tampered commands, wrong flags, wrong action, non-pythonw, moved target, unclosed quotes rejected.
        other_entry = self.tmp / 'other/gemini_bus/run.py'
        other_entry.parent.mkdir(parents=True)
        other_entry.touch()
        tampered = [
            f'"{pyw}" -I -B -X utf8 "{entry}" start --extra',
            f'"{pyw}" -B -X utf8 "{entry}" start',
            f'"{pyw}" -I -B -X utf8 "{entry}" worker',
            f'"{pyw}" -I -B -X utf8 "{other_entry}" start',
            f'"{pyw.with_name("python.exe")}" -I -B -X utf8 "{entry}" start',
            f'"{pyw}" -I -B -X utf8 "{entry} start',
            f'"{pyw}" -I -B -X utf8 "{entry}" start\ncalc.exe',
        ]
        for cmd in tampered:
            with self.subTest(cmd=cmd):
                startup._write_startup_reg(cmd)
                self.assertFalse(startup.validate_startup_entry()[0])

        # Moved app_root fails validation.
        startup._write_startup_reg(f'"{pyw}" -I -B -X utf8 "{entry}" start')
        self.assertFalse(startup.validate_startup_entry(self.tmp / 'moved')[0])

        # Python < 3.11 fails passive PE validation without invoking subprocess on argv[0].
        with (
            mock.patch.object(startup, '_is_python_311_plus', side_effect=AssertionError('must not probe via subprocess')),
            mock.patch.object(startup, '_is_pythonw_pe_311_plus', return_value=False),
        ):
            self.assertFalse(startup.validate_startup_entry()[0])

        # Reparse point run.py fails validation.
        link_app = self.tmp / 'link-app'
        link_entry = link_app / 'gemini_bus/run.py'
        link_entry.parent.mkdir(parents=True)
        self._mk_junction(link_entry, self.bus)
        startup._write_startup_reg(f'"{pyw}" -I -B -X utf8 "{link_entry}" start')
        self.assertFalse(startup.validate_startup_entry(link_app)[0])

        # Zero VBScript/WSH dependency in startup.py.
        src = Path(startup.__file__).read_text(encoding='utf-8').lower()
        self.assertNotIn('wscript', src)
        self.assertNotIn('vbscript', src)

    def test_startup_rejects_unc_device_dotdot_ads_short_path_and_malformed_argv0(self):
        entry = self.app / 'gemini_bus/run.py'
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.touch()
        pyw = cfg.discover_pythonw()
        self.assertIsNotNone(pyw)

        # A1-02: UNC, extended UNC, NT/device, volume, ADS, and .. traversal must fail before lstat / subprocess.
        venv_scripts = self.tmp / 'proj/.venv/Scripts'
        venv_scripts.mkdir(parents=True)
        venv_pyw = venv_scripts / 'pythonw.exe'
        venv_pyw.write_bytes(b'MZ')
        dotdot_pyw = Path(f'{venv_scripts}\\..\\Scripts\\pythonw.exe')
        unsafe_paths = [
            Path(r'\\evil.invalid\share\pythonw.exe'),
            Path('//evil.invalid/share/pythonw.exe'),
            Path(r'\\?\UNC\evil.invalid\share\pythonw.exe'),
            Path(r'\??\C:\Python\pythonw.exe'),
            Path(r'\\.\C:\Python\pythonw.exe'),
            Path(r'\\?\Volume{11111111-1111-1111-1111-111111111111}\pythonw.exe'),
            Path(f'{pyw}:evilstream'),
            dotdot_pyw,
        ]
        with (
            mock.patch.object(Path, 'lstat', side_effect=AssertionError('must not stat unsafe path')),
            mock.patch.object(startup, '_is_python_311_plus', side_effect=AssertionError('must not execute')),
        ):
            for bad in unsafe_paths:
                with self.subTest(bad=bad):
                    self.assertFalse(startup._is_valid_regular_file(bad))
                    self.assertFalse(startup._is_valid_pythonw(bad))

        # A1-02: 8.3 short paths are expanded before store-stub / shim / project-bin / filename checks.
        real_dummy = self.tmp / 'SHORT~1/pythonw.exe'
        real_dummy.parent.mkdir(parents=True)
        real_dummy.write_bytes(b'MZ')
        for expanded in (
            Path(r'C:\Users\user\AppData\Local\Microsoft\WindowsApps\pythonw.exe'),
            self.tmp / 'plugin_cli_shims/pythonw.exe',
            venv_pyw,
            real_dummy.with_name('python.exe'),
        ):
            with (
                self.subTest(expanded=expanded),
                mock.patch.object(startup, '_expand_short_path_safe', return_value=expanded),
                mock.patch.object(startup, '_is_python_311_plus', side_effect=AssertionError('must reject before probe')),
            ):
                self.assertFalse(startup._is_valid_pythonw(real_dummy))

        # A1-05: native argv[0] quoting rules match CommandLineToArgvW and reject malformed quotes.
        self.assertIsNone(startup._split_windows_cmdline(f'""{pyw}"" -I -B -X utf8 "{entry}" start'))
        self.assertIsNone(startup._split_windows_cmdline(f'"{pyw}"foo -I -B -X utf8 "{entry}" start'))
        self.assertIsNone(startup._split_windows_cmdline(f'"{pyw}"-I -B -X utf8 "{entry}" start'))
        self.assertEqual(startup._split_windows_cmdline(r'"C:\dir\" -I'), ['C:\\dir\\', '-I'])
        unquoted_embedded = f'{pyw.parent}\\py"thonw".exe -I -B -X utf8 "{entry}" start'
        self.assertEqual(startup._split_windows_cmdline(unquoted_embedded)[0], f'{pyw.parent}\\py"thonw".exe')
        for bad_cmd in (
            f'""{pyw}"" -I -B -X utf8 "{entry}" start',
            unquoted_embedded,
            f'{pyw}"" -I -B -X utf8 "{entry}" start',
            f'"{pyw}"foo -I -B -X utf8 "{entry}" start',
            # A1-02: trailing \r\n / control / non-ASCII whitespace & even-backslash "" (Windows UCRT).
            f'"{pyw}" -I -B -X utf8 "{entry}" start\r\n',
            f'"{pyw}" -I -B -X utf8 "{entry}" start\x0b',
            f'"{pyw}" -I -B -X utf8 "{entry}" start\u00a0',
            f'"{pyw}" -I -B -X utf8 "{self.app}\\\\""gemini_bus\\run.py" start',
        ):
            with self.subTest(bad_cmd=bad_cmd):
                startup._write_startup_reg(bad_cmd)
                self.assertFalse(startup.validate_startup_entry()[0])

        # A1-02: _split_windows_cmdline matches Windows UCRT even-backslash "" handling.
        ucrt_parsed = startup._split_windows_cmdline(r'"C:\py\pythonw.exe" "E:\app\\""gemini_bus\run.py" start')
        self.assertEqual(ucrt_parsed, ['C:\\py\\pythonw.exe', 'E:\\app\\"gemini_bus\\run.py', 'start'])

        # A2-04 / A1-01: versioned pythonw3.14.exe accepted via _PYTHONW_EXE_RE; bad names rejected.
        ver_dir = self.tmp / 'verpy'
        ver_dir.mkdir()
        ver_pyw = ver_dir / 'pythonw3.14.exe'
        bad_ver = ver_dir / 'pythonwx.exe'
        ver_pyw.write_bytes(b'MZ')
        bad_ver.write_bytes(b'MZ')
        with (
            mock.patch.object(startup, '_is_python_311_plus', return_value=True),
            mock.patch.object(startup, '_is_pythonw_pe_311_plus', return_value=True),
            mock.patch.object(startup, 'check_startup_app_root_acl', return_value={'ok': True}),
            mock.patch.object(startup, 'check_startup_pythonw_acl', return_value={'ok': True}),
            mock.patch.object(startup, 'discover_pythonw', return_value=ver_pyw),
        ):
            self.assertTrue(startup._is_valid_pythonw(ver_pyw))
            self.assertFalse(startup._is_valid_pythonw(bad_ver))
            startup.install_startup()
            self.assertEqual(startup.validate_startup_entry(), (True, ''))

    def test_a1_03_a1_04_startup_pythonw_acl_and_passive_pe_validation(self):
        entry = self.app / 'gemini_bus/run.py'
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.touch()
        pyw = cfg.discover_pythonw()
        self.assertIsNotNone(pyw)

        # A1-03: install_startup enforces pythonw ACL alongside APP_ROOT ACL (and supports force=True).
        bad_pyw_acl = {'ok': False, 'warnings': ['pyw writable'], 'remediation': 'icacls "pyw" /inheritance:r'}
        with (
            mock.patch.object(startup, 'check_startup_app_root_acl', return_value={'ok': True}),
            mock.patch.object(startup, 'check_startup_pythonw_acl', return_value=bad_pyw_acl),
        ):
            with self.assertRaises(PermissionError) as ctx:
                startup.install_startup()
            self.assertIn('icacls "pyw" /inheritance:r', str(ctx.exception))
            self.assertFalse(startup.is_installed())
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter('always')
                startup.install_startup(force=True)
            self.assertEqual(len(caught), 1)
            self.assertTrue(startup.is_installed())
            valid, warn_msg = startup.validate_startup_entry()
            self.assertFalse(valid)
            self.assertIn('写权限过宽', warn_msg)

        def inspect(target, *, check_read):
            self.assertFalse(check_read)
            return (['unsafe'], {}) if target == unsafe else ([], {})

        with (
            mock.patch.object(cfg, '_file_owner_sid_win32', return_value=('S-1-5-18', '')),
            mock.patch.object(cfg, '_inspect_path_dacl', side_effect=inspect),
        ):
            unsafe = None
            self.assertTrue(self.real_check_startup_pythonw_acl(pyw)['ok'])
            for unsafe in (pyw, pyw.parent):
                report = self.real_check_startup_pythonw_acl(pyw)
                self.assertFalse(report['ok'])
                self.assertIn('/grant:r', report['remediation'])

        # A1-04: validate_startup_entry checks run_py BEFORE inspecting argv[0], and never executes argv[0].
        other_entry = self.tmp / 'other-app/gemini_bus/run.py'
        other_entry.parent.mkdir(parents=True)
        other_entry.touch()
        startup._write_startup_reg(f'"{pyw}" -I -B -X utf8 "{other_entry}" start')
        with mock.patch.object(startup, '_validate_pythonw_path', side_effect=AssertionError('must check run_py first')):
            self.assertFalse(startup.validate_startup_entry()[0])

        startup._write_startup_reg(f'"{pyw}" -I -B -X utf8 "{entry}" start')
        real_sub_run = cfg.subprocess.run

        def forbid_pyw_exec(argv, *args, **kwargs):
            if argv and str(argv[0]).casefold() == str(pyw).casefold():
                raise AssertionError(f'validate_startup_entry executed argv[0]: {argv}')
            return real_sub_run(argv, *args, **kwargs)

        with (
            mock.patch.object(startup, 'check_startup_app_root_acl', return_value={'ok': True}),
            mock.patch.object(startup, '_is_python_311_plus', side_effect=AssertionError('must use passive PE check')),
            mock.patch.object(cfg.subprocess, 'run', side_effect=forbid_pyw_exec),
        ):
            self.assertEqual(startup.validate_startup_entry(), (True, ''))

        # A1-04: passive PE check accepts real pythonw.exe, rejects dummy MZ and renamed python.exe.
        self.assertTrue(startup._is_pythonw_pe_311_plus(pyw))
        fake_mz = self.tmp / 'fake-pe/pythonw.exe'
        fake_mz.parent.mkdir(parents=True)
        fake_mz.write_bytes(b'MZ' + b'\x00' * 128)
        self.assertFalse(startup._is_pythonw_pe_311_plus(fake_mz))
        spoofed_py = self.tmp / 'spoof-pe/pythonw.exe'
        spoofed_py.parent.mkdir(parents=True)
        shutil.copy2(Path(sys.executable), spoofed_py)
        self.assertFalse(startup._is_pythonw_pe_311_plus(spoofed_py))

    def test_shims_owns_linked_git_dir_core_worktree_branch(self):
        project, other = self.tmp / 'wt-proj', self.tmp / 'wt-other'
        project.mkdir()
        other.mkdir()
        linked = self.tmp / 'git-meta'
        (linked / 'objects').mkdir(parents=True)
        (linked / 'info').mkdir(parents=True)
        (linked / 'HEAD').write_text('ref: refs/heads/main\n', encoding='ascii')
        (project / '.git').write_text(f'gitdir: {linked}\n', encoding='utf-8')

        # Non-matching [core] worktree must be rejected.
        (linked / 'config').write_text(f'[core]\n\tworktree = "{other}"\n', encoding='utf-8')
        self.assertFalse(shims.add_git_exclude(project))
        self.assertFalse((linked / 'info/exclude').exists())

        # Matching quoted [core] worktree must be accepted.
        (linked / 'config').write_text(f'[other]\n\tworktree = {other}\n[core]\n\tworktree = "{project}"\n', encoding='utf-8')
        self.assertTrue(shims.add_git_exclude(project))
        self.assertIn('.gemini-bus/', (linked / 'info/exclude').read_text(encoding='utf-8'))

        # Unsafe reparse target in allowed_roots is skipped without calling resolve() on it.
        (linked / 'info/exclude').unlink()
        unsafe_root = self.tmp / 'unsafe-root'
        unsafe_root.mkdir()
        cfg.save_config({'allowed_roots': [str(unsafe_root)]})
        real_check = shims._check_reparse_targets_safe

        def reject_unsafe_root(p, *args, **kwargs):
            if str(p).casefold() == str(unsafe_root).casefold():
                return False, 'unsafe'
            return real_check(p, *args, **kwargs)

        with mock.patch.object(shims, '_check_reparse_targets_safe', side_effect=reject_unsafe_root):
            self.assertFalse(shims.add_git_exclude(project))

    def test_quarantine_handles_vanished_file_and_third_duplicate_receipt(self):
        proj = self.tmp / 'qproj'
        proj.mkdir()
        ch = shims.sync_channel(proj / '.gemini-bus')
        in_dir, out_dir = ch / 'in', ch / 'out'
        vanish = in_dir / 'vanish.json'
        keep = in_dir / 'dup.json'
        cfg.atomic_write(vanish, {'id': 'vanish'})
        cfg.atomic_write(keep, {'id': 'dup'})
        cfg.atomic_write(out_dir / 'dup.json', {'id': 'dup', 'status': 'completed'})
        cfg.atomic_write(out_dir / 'dup-quarantined.json', {'id': 'dup-quarantined', 'status': 'rejected'})

        real_lstat = Path.lstat

        def lstat_vanish(path_self):
            if path_self == vanish:
                raise FileNotFoundError(str(path_self))
            return real_lstat(path_self)

        with mock.patch.object(Path, 'lstat', lstat_vanish):
            count = shims.quarantine_preexisting_requests(ch)
        self.assertEqual(count, 1)
        extra_receipts = [p for p in out_dir.glob('dup-quarantined-*.json')]
        self.assertEqual(len(extra_receipts), 1)
        receipt = cfg.load_json(extra_receipts[0])
        self.assertEqual(receipt['id'], extra_receipts[0].stem)
        self.assertEqual(receipt['error'], 'preexisting_request_quarantined')


class TestQueue(IsolatedBusTestCase):
    def setUp(self):
        super().setUp()
        self.proj = self.tmp / 'proj'
        init_git_dir(self.proj)
        self.ch = self.proj / '.gemini-bus'
        self.bw = worker.BusWorker()
        self.db = self.bw.db
        self.addCleanup(self.db.close)

    def test_preexisting_json_including_temp_prefix_and_uppercase(self):
        cfg.save_config({'attached_projects': [str(self.proj)]})
        inbox = self.ch / 'in'
        names = ['.TMP-evil.json', 'TASK.JSON', '.tmp-abcdef0123456789']
        for i, name in enumerate(names):
            cfg.atomic_write(inbox / name, dict(id=f'bad{i}', cwd=str(self.proj), cmd='echo never'))
        self.assertEqual([cfg.is_inbound_request_filename(n) for n in names], [False, True, False])
        self.assertEqual(shims.quarantine_preexisting_requests(self.ch), 1)
        moved, = (self.ch / 'quarantined-in').iterdir()
        self.assertEqual(cfg.load_json(moved)['id'], 'bad1')
        ignored = [inbox / names[0], inbox / names[2]]
        self.assertCountEqual(inbox.iterdir(), ignored)

        with mock.patch.object(self.bw, '_execute_task') as execute:
            self.bw._poll_once()
            execute.assert_not_called()
        self.assertEqual(self.db.recent(), [])
        self.assertCountEqual(inbox.iterdir(), ignored)

        cfg.atomic_write(inbox / 'LIVE.JSON', dict(id='live', cwd=str(self.proj), cmd='echo live'))
        with mock.patch.object(self.bw, '_schedule_pending', return_value=False):
            self.bw._poll_once()
        self.assertEqual([(row['id'], row['status']) for row in self.db.recent()], [('live', 'pending')])
        self.assertCountEqual(inbox.iterdir(), ignored)

    def test_junction_swap_guards_all_publishers_and_quarantine(self):
        cfg.save_config({'attached_projects': [str(self.proj)]})
        self.bw._reload_channels(force=True)
        self.db.insert(make_task_row(self.ch, self.proj, 'job'))
        self.ch.rename(self.proj / 'old')
        victim = self.tmp / 'victim'
        sentinel = victim / 'in/keep.json'
        cfg.atomic_write(sentinel, {'id': 'keep'})
        self._mk_junction(self.ch, victim)
        for fn, args in ((cfg.atomic_write_pinned, (self.ch / 'file', 'x')),
                         (shims.sync_channel, (self.ch,)), (shims.quarantine_preexisting_requests, (self.ch,))):
            with self.subTest(fn=fn), self.assertRaises(ValueError):
                fn(*args)
        self._mk_junction(self.tmp / 'target', victim)
        with self.assertRaises(ValueError):
            cfg.atomic_write_pinned(self.tmp / 'target', 'x')
        self.bw._publish_task('job')
        self.bw._publish_state()
        self.bw._write_rejection(self.ch, 'reject', 'bad', 'bad')
        self.bw._handle_cancel(self.ch, {'id': 'job'}, self.ch / 'in/cancel-job.json')
        self.assertEqual(cfg.load_json(sentinel), {'id': 'keep'})
        self.assertCountEqual(victim.rglob('*'), [victim / 'in', sentinel])

    def test_detached_or_removed_channel_stays_removed(self):
        cfg.save_config({'attached_projects': [str(self.proj)]})
        self.bw._reload_channels(force=True)
        self.ch.rename(self.proj / 'removed')
        self.bw._publish_state()
        self.assertFalse(self.ch.exists())
        self.ch.mkdir()
        cfg.save_config({})
        os.utime(cfg.CONFIG_FILE, (1000, 1000))
        self.bw._publish_state()
        self.assertFalse(list(self.ch.iterdir()))

    def test_cross_project_replay_never_leaks_owner_receipt(self):
        # Both projects contain the same cwd so the replay reaches the owner check.
        other = self.proj / 'sub'
        other.mkdir()
        other_channel = other / '.gemini-bus'
        for channel in (self.ch, other_channel):
            req = channel / 'in/replay.json'
            cfg.atomic_write(req, dict(id='replay', cwd=str(other), cmd='echo test'))
            self.assertTrue(self.bw._ingest_request(channel, req))
            if channel == self.ch:
                self.db.update('replay', status='completed', summary='private')
        self.assertFalse((other_channel / 'out/replay.json').exists())
        reply = cfg.load_json(other_channel / 'out/replay-error.json')
        self.assertEqual(reply['error'], 'channel_not_allowed')
        self.assertNotIn('private', str(reply))
        self.assertFalse(self.bw._extra_channels)

    def test_cmd_rejects_embedded_line_breaks(self):
        for tid, sep in [('cr', '\r'), ('lf', '\n')]:
            command = 'echo a' + sep + 'echo b'
            with self.assertRaises(ValueError):
                executor.validate_cmd_line(command)
            with self.assertRaises(ValueError):
                executor.build_argv(make_task_row(self.bus, self.proj, tid, shell='cmd', cmd=command), None)
            path = self.bus / 'in' / f'{tid}.json'
            cfg.atomic_write(path, dict(cwd=str(self.proj), shell='cmd', cmd=command))
            self.bw._ingest_request(self.bus, path)
            self.assertIsNone(self.db.get(tid))
            self.assertEqual(cfg.load_json(self.bus / 'out' / path.name)['error'], 'invalid_parameters')

    def test_mixed_case_project_channel(self):
        self.assertTrue(self.bw._is_project_channel(self.proj / '.Gemini-Bus'))
        self.assertFalse(self.bw._is_project_channel(self.bus))

    def test_fifo_for_non_git_parent(self):
        work = self.tmp / 'work'
        for child in ('a', 'b'):
            (work / child).mkdir(parents=True)
        # Use the cwd itself as the non-Git key even when TEMP is inside a checkout.
        self._check_parent_fifo(work, lambda path: str(path).casefold())

    def test_fifo_for_nested_git_parent(self):
        init_git_dir(self.proj / 'a')
        submodule = self.proj / 'b'
        submodule.mkdir()
        (submodule / '.git').write_text('gitdir: ../.git/modules/b\n', encoding='ascii')
        self._check_parent_fifo(self.proj, cfg.detect_workspace_key)

    def _check_parent_fifo(self, work, workspace_key):
        self.bw.cfg = cfg.normalize_config({'max_workers': 2})
        self.bw._active['active'] = {'workspace_key': workspace_key(work / 'a')}
        other = self.tmp / 'other'
        other.mkdir()
        rows = [
            make_task_row(self.bus, work, 'parent', workspace_key=workspace_key(work)),
            make_task_row(self.bus, work / 'b', 'sibling', workspace_key=workspace_key(work / 'b')),
            make_task_row(self.bus, work / 'missing', 'invalid'),
            make_task_row(self.bus, work, 'expired', created_at='2020-01-01T00:00:00Z'),
            make_task_row(self.bus, other, 'other'),
        ]
        for row in rows:
            self.db.insert(row)
        with (
            mock.patch.object(self.db, 'by_status', side_effect=[rows, rows[:2]]),
            mock.patch.object(threading.Thread, 'start'),
        ):
            self.assertTrue(self.bw._schedule_pending())
            self.assertEqual(set(self.bw._active), {'active', 'other'})
            for tid in ('parent', 'sibling'):
                self.assertEqual(self.db.get(tid)['status'], 'pending')
            for tid, code in (('invalid', 'cwd_not_allowed'), ('expired', 'queue_ttl_expired')):
                row = self.db.get(tid)
                self.assertEqual((row['status'], row['error_code']), ('cancelled', code))
            del self.bw._active['active']
            self.assertTrue(self.bw._schedule_pending())
            self.assertEqual(set(self.bw._active), {'parent', 'other'})

    def test_schedule_checks_external_stop_unlocked_and_rechecks_event(self):
        self.db.insert(make_task_row(self.bus, self.proj, 'pending'))

        def external_stop():
            self.assertFalse(self.bw._lock._is_owned())
            self.bw._stop_event.set()
            return False

        self.bw.external_stop = mock.Mock(side_effect=external_stop)
        with mock.patch.object(self.bw, '_launch_reserved_pending') as start:
            self.assertFalse(self.bw._schedule_pending())
            self.bw.external_stop.assert_called_once()
            start.assert_not_called()

    def test_nested_workspace_serialization_and_stop_timeout(self):
        sub = self.proj / 'sub'
        init_git_dir(sub)
        self.bw.cfg = cfg.normalize_config({'max_workers': 2})
        gate = threading.Event()
        with mock.patch.object(self.bw, '_execute_task', side_effect=lambda row: gate.wait(10)):
            self.db.insert(make_task_row(self.bus, self.proj, 'parent'))
            self.assertTrue(self.bw._schedule_pending())
            thread = self.bw._threads['parent']
            try:
                self.db.insert(make_task_row(self.bus, sub, 'child'))
                self.assertFalse(self.bw._schedule_pending())
                self.assertEqual(self.db.get('child')['status'], 'pending')
                self.assertEqual(inspect.signature(self.bw.stop).parameters['timeout'].default, 15.0)
                self.bw.stop(timeout=0)
                self.assertTrue(thread.is_alive())
                self.assertIsNotNone(self.db._conn)
                self.assertEqual(self.db.find_quarantine(str(sub).casefold())['task_id'], 'parent')
                self.bw._schedule_pending()
                self.assertEqual(self.db.get('child')['error_code'], 'workspace_quarantined')
                self.db.unlock()
                self.db.quarantine(str(sub).casefold(), str(sub), 'child', 'blocked')
                self.assertIsNotNone(self.db.find_quarantine(str(self.proj).casefold()))
            finally:
                gate.set()
                thread.join(3)

    def test_pid_precedes_reload_and_fresh_stop_survives_startup(self):
        for mode in ('fresh', 'stale', 'error'):
            bw = worker.BusWorker()
            cfg.atomic_write(cfg.STOP_FILE, {})
            os.utime(cfg.STOP_FILE, (1000, 1000))

            def startup_acl():
                if mode == 'fresh':
                    cfg.atomic_write(cfg.STOP_FILE, {'target_token': bw._instance_token})
                    future = time.time() + 1
                    os.utime(cfg.STOP_FILE, (future, future))

            def check(**kwargs):
                self.assertEqual(cfg.load_json(cfg.PID_FILE)['pid'], os.getpid())
                self.assertEqual(bw.is_stopping(), mode != 'stale')

            unlink = Path.unlink

            def remove(path, **kwargs):
                if mode == 'error' and path == cfg.STOP_FILE:
                    raise OSError('locked')
                unlink(path, **kwargs)

            with (
                self.subTest(mode=mode),
                mock.patch.object(Path, 'unlink', remove),
                mock.patch.object(bw, '_ensure_private_dirs_acl', startup_acl),
                mock.patch.object(bw, '_reload_channels', check),
                mock.patch.object(bw, '_loop'),
            ):
                bw.run_forever()
            self.assertFalse(cfg.PID_FILE.exists())

    def test_cancel_orphan_running_publishes_terminal_state_and_log(self):
        row = make_task_row(self.bus, self.proj, 'orphan', status='running')
        self.db.insert(row)
        self.bw._orphan_running_ids.add('orphan')
        log = Path(row['log_path'])
        cfg.atomic_write(log, 'partial output\n')
        self.bw._handle_cancel(self.bus, {'target_id': 'ORPHAN'}, self.bus / 'in/receipt.json')
        saved = self.db.get('orphan')
        self.assertEqual((saved['status'], saved['error_code'], saved['exit_code']), ('cancelled', 'cancelled', -15))
        self.assertEqual(saved['log_bytes'], log.stat().st_size)
        self.assertIn('partial output', saved['summary'])
        self.assertNotIn('orphan', self.bw._orphan_running_ids)
        for name in ('receipt', 'orphan'):
            self.assertEqual(cfg.load_json(self.bus / 'out' / f'{name}.json')['status'], 'cancelled')

    def test_cancel_running_respects_live_thread_and_lost_terminal_race(self):
        self.db.insert(make_task_row(self.bus, self.proj, 'job', status='running'))
        self.bw._threads['job'] = threading.current_thread()
        self.bw._handle_cancel(self.bus, {'id': 'job'}, self.bus / 'in/live.json')
        self.assertEqual(cfg.load_json(self.bus / 'out/live.json')['status'], 'cancelling')
        self.assertEqual(self.db.get('job')['status'], 'running')
        self.bw._threads.pop('job')
        update = self.db.update

        def finish_first(tid, **fields):
            update(tid, expected_status='running', status='completed')
            return update(tid, **fields)

        with mock.patch.object(self.db, 'update', side_effect=finish_first):
            self.bw._handle_cancel(self.bus, {'id': 'job'}, self.bus / 'in/race.json')
        self.assertEqual(cfg.load_json(self.bus / 'out/race.json')['status'], 'completed')
        self.assertEqual(self.db.get('job')['status'], 'completed')

    def test_cancel_during_publish_and_notification_reads_terminal_status(self):
        row = make_task_row(self.bus, self.proj, 'finished', status='running')
        self.db.insert(row)
        self.bw.cfg = cfg.normalize_config({'notify': True, 'notify_min_seconds': 0.0})
        self.bw._active['finished'] = dict(row)
        self.bw._threads['finished'] = threading.current_thread()
        result = dict(status='completed', exit_code=0, elapsed=1, log_bytes=0, log_capped=False, output_lines=0)
        commit = self.bw._update_task_terminal
        active_at_commit = []
        active_at_phase = {}

        def update(tid, **fields):
            active_at_commit.append(tid in self.bw._active)
            return commit(tid, **fields)

        def cancel(phase):
            active_at_phase[phase] = 'finished' in self.bw._active
            self.bw._handle_cancel(self.bus, {'target_id': 'finished'}, self.bus / 'in' / f'{phase}.json')

        with (
            mock.patch.object(worker, 'run_task_process', return_value=result),
            mock.patch.object(self.bw, '_update_task_terminal', side_effect=update),
            mock.patch.object(self.bw, '_publish_task', side_effect=lambda tid: cancel('publish')),
            mock.patch.object(worker, 'send_completion_notification', side_effect=lambda *args: cancel('notify')),
        ):
            self.bw._execute_task(row)
        self.assertEqual(active_at_commit, [True])
        self.assertEqual(active_at_phase, {'publish': False, 'notify': False})
        for phase in ('publish', 'notify'):
            self.assertEqual(cfg.load_json(self.bus / 'out' / f'{phase}.json')['status'], 'completed')

        # If _update_task_terminal raises, finally still clears _active and records orphan.
        err_row = make_task_row(self.bus, self.proj, 'commit-err', status='running')
        self.db.insert(err_row)
        self.bw._active['commit-err'] = dict(err_row)
        with (
            mock.patch.object(worker, 'run_task_process', return_value=result),
            mock.patch.object(self.bw, '_update_task_terminal', side_effect=sqlite3.OperationalError('locked')),
        ):
            self.bw._execute_task(err_row)
        self.assertNotIn('commit-err', self.bw._active)
        self.assertIn('commit-err', self.bw._orphan_running_ids)

    def test_locked_cancel_emits_only_once_across_polls(self):
        self.bw._reload_channels(force=True)
        self.db.insert(make_task_row(self.bus, self.proj, 'done', status='completed'))
        path = self.bus / 'in/receipt.json'
        cfg.atomic_write(path, {'action': 'cancel', 'target_id': 'done'})
        consume = self.bw._consume
        with (
            mock.patch.object(worker, 'time', wraps=time) as clock,
            mock.patch.object(self.bw, '_consume', return_value=False) as remove,
            mock.patch.object(self.bw, '_handle_cancel', wraps=self.bw._handle_cancel) as cancel,
            mock.patch.object(self.bw, '_write_channel_out', wraps=self.bw._write_channel_out) as write,
        ):
            clock.monotonic.return_value = time.monotonic()
            self.bw._poll_once()
            clock.monotonic.return_value += 5
            self.bw._poll_once()
            clock.monotonic.return_value += 10
            remove.side_effect = consume
            self.bw._poll_once()
        self.assertEqual(remove.call_count, 3)
        cancel.assert_called_once()
        write.assert_called_once()
        self.assertFalse(path.exists())
        self.assertEqual(cfg.load_json(self.bus / 'out/receipt.json')['status'], 'completed')

    def test_poll_preserves_backoff_for_unreadable_inbox_and_files(self):
        self.bw._reload_channels(force=True)
        path = self.bus / 'in/locked.json'
        path.touch()
        key = str(path).casefold()
        mtime = path.stat().st_mtime_ns
        self.bw._pending_bad[key] = pending = (0, mtime, time.monotonic())
        self.bw._mark_unconsumable(key, mtime, rejected_emitted=True)
        blocked = self.bw._unconsumable[key]
        lstat = Path.lstat
        iterdir = Path.iterdir

        def fail_scan(directory):
            if directory == path.parent:
                raise PermissionError('busy')
            return iterdir(directory)

        def fail_stat(file):
            if file == path:
                raise error('busy')
            return lstat(file)

        error = PermissionError
        for patch in (mock.patch.object(Path, 'iterdir', fail_scan),
                      mock.patch.object(worker, '_is_real_dir', side_effect=lambda p: p != path.parent),
                      mock.patch.object(Path, 'lstat', fail_stat)):
            with patch:
                self.bw._poll_once()
            self.assertEqual(self.bw._pending_bad[key], pending)
            self.assertEqual(self.bw._unconsumable[key], blocked)
        error = FileNotFoundError
        with mock.patch.object(Path, 'lstat', fail_stat):
            self.bw._poll_once()
        self.assertNotIn(key, self.bw._pending_bad)
        self.assertNotIn(key, self.bw._unconsumable)

    def test_prune_only_expired_orphans_and_inactive_scripts(self):
        self.bw._channels = [self.bus]
        self.bw._active['live'] = {}
        self.db.insert(make_task_row(self.bus, self.proj, 'live'))
        tmp = self.state / 'tmp'
        self.bw._active['ActiveOnly'] = {}
        self.db.insert(make_task_row(self.bus, self.proj, 'tracked'))
        old = [tmp / 'gemini-bus-old-1.py', self.bus / 'quarantined-in/old.json', self.bus / 'logs/old.log']
        old.extend(self.bus / 'out' / name for name in ('a-error.json', 'a-conflict.json', 'cancel-x.json'))
        keep = [tmp / 'gemini-bus-live-1.ps1', self.bus / 'out/live.json',
                self.bus / 'logs/activeonly.LOG', self.bus / 'logs/tracked.log']
        for path in old + keep:
            cfg.atomic_write(path, 'x')
            os.utime(path, (1000, 1000))
        fresh = [tmp / 'gemini-bus-new-1.py', self.bus / 'out/new-error.json', self.bus / 'quarantined-in/new',
                 self.bus / 'logs/fresh.log']
        for path in fresh:
            cfg.atomic_write(path, 'x')
        self.bw._prune_old()
        for path in old:
            self.assertFalse(path.exists(), path)
        for path in keep + fresh:
            self.assertTrue(path.is_file(), path)

        # A1-06: _last_prune initializes to monotonic() (not 0.0) and retention_days=0 keeps a 300s grace window.
        fresh_worker = worker.BusWorker()
        self.addCleanup(fresh_worker.db.close)
        self.assertGreater(fresh_worker._last_prune, 0.0)
        self.bw.cfg = cfg.normalize_config({'retention_days': 0})
        recent_non_db = [tmp / 'gemini-bus-grace-1.py', self.bus / 'out/grace-error.json', self.bus / 'quarantined-in/grace.json']
        expired_non_db = [tmp / 'gemini-bus-exp-1.py', self.bus / 'out/exp-error.json', self.bus / 'quarantined-in/exp.json']
        for path in recent_non_db:
            cfg.atomic_write(path, 'x')
        old_ts = time.time() - 400.0
        for path in expired_non_db:
            cfg.atomic_write(path, 'x')
            os.utime(path, (old_ts, old_ts))
        self.bw._prune_old()
        for path in recent_non_db:
            self.assertTrue(path.is_file(), f'grace-window file wrongly pruned: {path}')
        for path in expired_non_db:
            self.assertFalse(path.exists(), f'expired file not pruned: {path}')

    def test_readonly_unlink_retries_real_file(self):
        path = self.tmp / 'readonly'
        path.touch()
        path.chmod(stat.S_IREAD)
        unlink = path.unlink
        error = PermissionError('sharing')
        error.winerror = 32
        with mock.patch.object(Path, 'unlink') as remove:
            def attempt():
                if remove.call_count == 1:
                    raise error
                unlink()
            remove.side_effect = attempt
            self.assertTrue(cfg.safe_unlink_real_file(path))
            self.assertEqual(remove.call_count, 2)
        self.assertFalse(path.exists())

    def test_ingest_normalizes_null_dual_fields_rejects_bad_types_recursion_and_oversized_cmd(self):
        # Explicit JSON nulls on unused dual fields normalize to '' and share canonical hash.
        req1 = self.bus / 'in/null-cmd.json'
        cfg.atomic_write(req1, {'id': 'null-cmd', 'cwd': str(self.proj), 'cmd': 'echo 1', 'script': None, 'engine': None})
        self.assertTrue(self.bw._ingest_request(self.bus, req1))
        row = self.db.get('null-cmd')
        self.assertIsNotNone(row)
        self.assertEqual((row['kind'], row['script'], row['engine'], row['shell']), ('cmd', '', '', 'pwsh'))
        self.assertFalse(req1.exists())

        # Replaying without explicit null keys must match canonical hash (no request_id_conflict).
        req1_replay = self.bus / 'in/null-cmd-replay.json'
        cfg.atomic_write(req1_replay, {'id': 'null-cmd', 'cwd': str(self.proj), 'cmd': 'echo 1'})
        self.assertTrue(self.bw._ingest_request(self.bus, req1_replay))
        self.assertFalse((self.bus / 'out/null-cmd-conflict.json').exists())

        # Explicit null cmd/shell on script task normalizes cleanly.
        req2 = self.bus / 'in/null-script.json'
        cfg.atomic_write(req2, {'id': 'null-script', 'cwd': str(self.proj), 'cmd': None, 'script': 'print(1)', 'engine': 'python', 'shell': None})
        self.assertTrue(self.bw._ingest_request(self.bus, req2))
        row2 = self.db.get('null-script')
        self.assertEqual((row2['kind'], row2['cmd'], row2['shell']), ('script', '', ''))

        # Non-string empty containers / conflicting engine / oversized cmd rejected and consumed.
        bad_payloads = [
            ('bad-container', {'id': 'bad-container', 'cwd': str(self.proj), 'cmd': 'echo 1', 'script': [], 'engine': {}}),
            ('bad-engine', {'id': 'bad-engine', 'cwd': str(self.proj), 'cmd': 'echo 1', 'engine': 'python'}),
            ('long-cmd-shell', {'id': 'long-cmd-shell', 'cwd': str(self.proj), 'shell': 'cmd', 'cmd': 'a' * (executor.MAX_CMD_SHELL_CHARS + 1)}),
            ('long-pwsh-cmd', {'id': 'long-pwsh-cmd', 'cwd': str(self.proj), 'shell': 'pwsh', 'cmd': 'a' * (worker.MAX_CMD_CHARS + 1)}),
        ]
        for tid, payload in bad_payloads:
            with self.subTest(tid=tid):
                p = self.bus / 'in' / f'{tid}.json'
                cfg.atomic_write(p, payload)
                self.assertTrue(self.bw._ingest_request(self.bus, p))
                self.assertFalse(p.exists())
                self.assertIsNone(self.db.get(tid))
                self.assertEqual(cfg.load_json(self.bus / 'out' / f'{tid}.json')['error'], 'invalid_parameters')

        # Deeply nested JSON (60 KiB < MAX_REQUEST_BYTES) triggers RecursionError -> invalid_json and consumed.
        deep = self.bus / 'in/deep-json.json'
        deep.parent.mkdir(parents=True, exist_ok=True)
        deep.write_bytes(b'[' * 30000 + b']' * 30000)
        self.assertTrue(self.bw._ingest_request(self.bus, deep))
        self.assertFalse(deep.exists())
        self.assertEqual(cfg.load_json(self.bus / 'out/deep-json.json')['error'], 'invalid_json')

    def test_poll_once_isolates_per_file_ingest_exception(self):
        self.bw._reload_channels(force=True)
        poison = self.bus / 'in/01-poison.json'
        healthy = self.bus / 'in/02-healthy.json'
        cfg.atomic_write(poison, {'id': 'poison', 'cwd': str(self.proj), 'cmd': 'echo poison'})
        cfg.atomic_write(healthy, {'id': 'healthy', 'cwd': str(self.proj), 'cmd': 'echo ok'})
        os.utime(poison, (1000, 1000))
        os.utime(healthy, (2000, 2000))

        real_ingest = self.bw._ingest_request

        def flaky_ingest(ch, p):
            if p == poison:
                raise RuntimeError('unexpected ingest crash')
            return real_ingest(ch, p)

        with (
            mock.patch.object(self.bw, '_ingest_request', side_effect=flaky_ingest),
            mock.patch.object(self.bw, '_schedule_pending', return_value=False) as sched,
        ):
            self.assertTrue(self.bw._poll_once())
        self.assertIsNotNone(self.db.get('healthy'))
        self.assertIn(str(poison).casefold(), self.bw._unconsumable)
        sched.assert_called_once()
        self.assertTrue((self.bus / 'state.json').is_file())

    def test_execute_task_post_errors_exception_retry_and_orphan_recovery(self):
        # 1. Post-update _publish_task & notification failures must not overwrite terminal status.
        row = make_task_row(self.bus, self.proj, 'post-err', status='running')
        self.db.insert(row)
        self.bw.cfg = cfg.normalize_config({'notify': True, 'notify_min_seconds': 0.0})
        self.bw._active['post-err'] = {'channel_dir': str(self.bus), 'workspace_key': row['workspace_key'], 'cwd': row['cwd']}
        fake_res = {
            'status': 'completed', 'exit_code': 0, 'elapsed': 1.0,
            'log_bytes': 0, 'log_capped': False, 'output_lines': 0, 'termination_verified': True,
        }
        with (
            mock.patch.object(worker, 'run_task_process', return_value=fake_res),
            mock.patch.object(self.bw, '_publish_task', side_effect=sqlite3.OperationalError('read err')),
            mock.patch.object(worker, 'send_completion_notification', side_effect=RuntimeError('thread limit')),
        ):
            self.bw._execute_task(row)
        self.assertEqual(self.db.get('post-err')['status'], 'completed')
        self.assertEqual(self.db.get('post-err')['exit_code'], 0)

        # 2. Core execution exception writes execution_error with expected_status='running'.
        err_row = make_task_row(self.bus, self.proj, 'exec-err', status='running')
        self.db.insert(err_row)
        self.bw._active['exec-err'] = {'channel_dir': str(self.bus), 'workspace_key': err_row['workspace_key'], 'cwd': err_row['cwd']}
        with mock.patch.object(worker, 'run_task_process', side_effect=RuntimeError('boom')):
            self.bw._execute_task(err_row)
        done = self.db.get('exec-err')
        self.assertEqual((done['status'], done['exit_code'], done['error_code']), ('failed', -1, 'execution_error'))
        self.assertEqual(cfg.load_json(self.bus / 'out/exec-err.json')['error'], 'execution_error')

        # 3. Transient sqlite3.Error retries and succeeds.
        retry_row = make_task_row(self.bus, self.proj, 'retry-ok', status='running')
        self.db.insert(retry_row)
        self.bw._active['retry-ok'] = {'channel_dir': str(self.bus), 'workspace_key': retry_row['workspace_key'], 'cwd': retry_row['cwd']}
        real_update = self.db.update
        attempts = [0]

        def flaky_update(*args, **kwargs):
            attempts[0] += 1
            if attempts[0] == 1:
                raise sqlite3.OperationalError('database is locked')
            return real_update(*args, **kwargs)

        with (
            mock.patch.object(worker, 'run_task_process', return_value=fake_res),
            mock.patch.object(self.db, 'update', side_effect=flaky_update),
            _patch_module_time(worker, sleep=lambda _s: None),
        ):
            self.bw._execute_task(retry_row)
        self.assertEqual(attempts[0], 2)
        self.assertEqual(self.db.get('retry-ok')['status'], 'completed')

        # 4. Double DB failure tracks orphan running task; _poll_once recovers it to interrupted.
        orphan_row = make_task_row(self.bus, self.proj, 'orphan-run', status='running')
        self.db.insert(orphan_row)
        self.bw._active['orphan-run'] = {'channel_dir': str(self.bus), 'workspace_key': orphan_row['workspace_key'], 'cwd': orphan_row['cwd']}
        with (
            mock.patch.object(worker, 'run_task_process', return_value=fake_res),
            mock.patch.object(self.db, 'update', side_effect=sqlite3.OperationalError('locked')),
            _patch_module_time(worker, sleep=lambda _s: None),
        ):
            self.bw._execute_task(orphan_row)
        self.assertEqual(self.db.get('orphan-run')['status'], 'running')
        self.assertIn('orphan-run', self.bw._orphan_running_ids)
        self.bw._poll_once()
        recovered = self.db.get('orphan-run')
        self.assertEqual((recovered['status'], recovered['error_code']), ('interrupted', 'interrupted'))
        self.assertNotIn('orphan-run', self.bw._orphan_running_ids)
        self.assertEqual(cfg.load_json(self.bus / 'out/orphan-run.json')['status'], 'interrupted')

    def test_execute_task_isolates_quarantine_and_terminal_db_failures(self):
        self.bw._reload_channels(force=True)
        # 1. Transient quarantine DB error retries and keeps true completed result.
        q_retry = make_task_row(self.bus, self.proj, 'q-retry', status='running')
        self.db.insert(q_retry)
        self.bw._active['q-retry'] = {'channel_dir': str(self.bus), 'workspace_key': q_retry['workspace_key'], 'cwd': q_retry['cwd']}
        unverified_res = {
            'status': 'completed', 'exit_code': 0, 'elapsed': 0.5,
            'log_bytes': 0, 'log_capped': False, 'output_lines': 0, 'termination_verified': False,
        }
        real_quarantine = self.db.quarantine
        q_attempts = [0]

        def flaky_quarantine(*args, **kwargs):
            q_attempts[0] += 1
            if q_attempts[0] == 1:
                raise sqlite3.OperationalError('locked')
            return real_quarantine(*args, **kwargs)

        with (
            mock.patch.object(worker, 'run_task_process', return_value=unverified_res),
            mock.patch.object(self.db, 'quarantine', side_effect=flaky_quarantine),
            _patch_module_time(worker, sleep=lambda _s: None),
        ):
            self.bw._execute_task(q_retry)
        self.assertEqual(q_attempts[0], 2)
        self.assertEqual((self.db.get('q-retry')['status'], self.db.get('q-retry')['exit_code']), ('completed', 0))
        self.assertEqual(self.db.find_quarantine(q_retry['workspace_key'])['task_id'], 'q-retry')
        self.db.unlock()

        # 2. Persistent quarantine DB error keeps completed status, blocks workspace in-memory, and flushes later.
        q_mem = make_task_row(self.bus, self.proj, 'q-mem', status='running')
        self.db.insert(q_mem)
        self.bw._active['q-mem'] = {'channel_dir': str(self.bus), 'workspace_key': q_mem['workspace_key'], 'cwd': q_mem['cwd']}
        with (
            mock.patch.object(worker, 'run_task_process', return_value=unverified_res),
            mock.patch.object(self.db, 'quarantine', side_effect=sqlite3.OperationalError('locked')),
            _patch_module_time(worker, sleep=lambda _s: None),
        ):
            self.bw._execute_task(q_mem)
        done = self.db.get('q-mem')
        self.assertEqual((done['status'], done['exit_code'], done['error_code']), ('completed', 0, ''))
        self.assertIsNone(self.db.find_quarantine(q_mem['workspace_key']))
        self.assertIsNotNone(self.bw._find_quarantine(q_mem['workspace_key']))
        # In-memory quarantine immediately rejects new requests and cancels queued tasks on the same workspace.
        req = self.bus / 'in/blocked-by-mem-q.json'
        cfg.atomic_write(req, {'id': 'blocked-by-mem-q', 'cwd': str(self.proj), 'cmd': 'echo blocked'})
        self.assertTrue(self.bw._ingest_request(self.bus, req))
        self.assertEqual(cfg.load_json(self.bus / 'out/blocked-by-mem-q.json')['error'], 'workspace_quarantined')
        self.db.insert(make_task_row(self.bus, self.proj, 'queued-blocked'))
        self.bw._schedule_pending()
        self.assertEqual(self.db.get('queued-blocked')['error_code'], 'workspace_quarantined')
        state_json = cfg.load_json(self.bus / 'state.json')
        self.assertEqual([q['task_id'] for q in state_json['quarantined_workspaces']], ['q-mem'])
        # Next poll flushes in-memory quarantine to SQLite once DB recovers.
        self.bw._poll_once()
        self.assertEqual(self.db.find_quarantine(q_mem['workspace_key'])['task_id'], 'q-mem')
        self.assertEqual(self.bw._mem_quarantined, {})
        self.db.unlock()

        # 3. Terminal DB write failure after 3 retries never overwrites res with execution_error;
        #    _recover_orphan_running preserves existing log summary and next_read.
        log_row = make_task_row(self.bus, self.proj, 'orphan-log', status='running')
        self.db.insert(log_row)
        log_path = Path(log_row['log_path'])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('\n'.join(f'line-{i}' for i in range(1, 80)) + '\n', encoding='utf-8')
        self.bw._active['orphan-log'] = {'channel_dir': str(self.bus), 'workspace_key': log_row['workspace_key'], 'cwd': log_row['cwd']}
        real_update = self.db.update
        update_calls = [0]

        def fail_three_times(*args, **kwargs):
            update_calls[0] += 1
            if update_calls[0] <= 3:
                raise sqlite3.OperationalError('busy')
            return real_update(*args, **kwargs)

        ok_res = {
            'status': 'completed', 'exit_code': 0, 'elapsed': 0.2,
            'log_bytes': log_path.stat().st_size, 'log_capped': False, 'output_lines': 79, 'termination_verified': True,
        }
        with (
            mock.patch.object(worker, 'run_task_process', return_value=ok_res),
            mock.patch.object(self.db, 'update', side_effect=fail_three_times),
            _patch_module_time(worker, sleep=lambda _s: None),
        ):
            self.bw._execute_task(log_row)
        self.assertEqual(update_calls[0], 3)
        self.assertEqual(self.db.get('orphan-log')['status'], 'running')
        self.assertNotEqual(self.db.get('orphan-log')['error_code'], 'execution_error')
        self.assertEqual(self.bw._recover_orphan_running(), 1)
        rec = self.db.get('orphan-log')
        self.assertEqual((rec['status'], rec['error_code']), ('interrupted', 'interrupted'))
        self.assertEqual(rec['log_bytes'], log_path.stat().st_size)
        self.assertEqual(rec['readable_lines'], 79)
        self.assertIn('line-79', rec['summary'])
        self.assertTrue(rec['next_read_json'])

    def test_ingest_rejects_unknown_or_non_string_action(self):
        for idx, bad_action in enumerate(('CANCEL', 'status', 'dry_run', 123, None)):
            tid = f'bad-act-{idx}'
            req = self.bus / 'in' / f'{tid}.json'
            cfg.atomic_write(req, {'id': tid, 'action': bad_action, 'cwd': str(self.proj), 'cmd': 'echo nope'})
            with self.subTest(action=bad_action):
                self.assertTrue(self.bw._ingest_request(self.bus, req))
                self.assertFalse(req.exists())
                self.assertIsNone(self.db.get(tid))
                receipt = cfg.load_json(self.bus / 'out' / f'{tid}.json')
                self.assertEqual((receipt['status'], receipt['error']), ('rejected', 'invalid_parameters'))
        # Explicit action='run' remains valid.
        ok_req = self.bus / 'in/explicit-run.json'
        cfg.atomic_write(ok_req, {'id': 'explicit-run', 'action': 'run', 'cwd': str(self.proj), 'cmd': 'echo ok'})
        self.assertTrue(self.bw._ingest_request(self.bus, ok_req))
        self.assertEqual(self.db.get('explicit-run')['status'], 'pending')

    def test_detach_removed_project_channel_not_recreated_by_publish_or_schedule(self):
        shims.sync_channel(self.ch)
        self.assertTrue(self.ch.is_dir())
        # 1. Central task with replayed project channel in _extra_channels does not recreate deleted .gemini-bus.
        central_row = make_task_row(self.bus, self.proj, 'replay-detached', status='completed', exit_code=0)
        self.db.insert(central_row)
        self.bw._extra_channels['replay-detached'] = {self.ch}
        shutil.rmtree(self.ch)
        self.assertFalse(self.ch.exists())
        self.bw._publish_task('replay-detached')
        self.assertFalse(self.ch.exists())
        self.assertEqual(cfg.load_json(self.bus / 'out/replay-detached.json')['status'], 'completed')

        # 2. Pending project task is cancelled cleanly without recreating .gemini-bus/logs or .gemini-bus/out.
        pending_row = make_task_row(self.ch, self.proj, 'pend-detached', status='pending')
        self.db.insert(pending_row)
        with mock.patch.object(worker, 'run_task_process') as run_proc:
            self.bw._schedule_pending()
        run_proc.assert_not_called()
        self.assertFalse(self.ch.exists())
        cancelled = self.db.get('pend-detached')
        self.assertEqual((cancelled['status'], cancelled['error_code']), ('cancelled', 'channel_removed'))

        # 3. Race between _schedule_pending and _execute_task also avoids recreating .gemini-bus.
        race_row = make_task_row(self.ch, self.proj, 'race-detached', status='running')
        self.db.insert(race_row)
        self.bw._active['race-detached'] = {'channel_dir': str(self.ch), 'workspace_key': race_row['workspace_key'], 'cwd': race_row['cwd']}
        with mock.patch.object(worker, 'run_task_process') as run_proc:
            self.bw._execute_task(race_row)
        run_proc.assert_not_called()
        self.assertFalse(self.ch.exists())
        self.assertEqual(self.db.get('race-detached')['error_code'], 'channel_removed')

    def test_run_forever_handles_and_restores_shutdown_signals(self):
        signals = [signal.SIGTERM]
        if hasattr(signal, 'SIGBREAK'):
            signals.append(signal.SIGBREAK)
        previous = {sig: signal.getsignal(sig) for sig in [*signals, signal.SIGINT]}
        for sig in signals:
            bw = worker.BusWorker()
            loop = bw._loop

            def signal_during_loop():
                self.assertIs(signal.getsignal(signal.SIGINT), previous[signal.SIGINT])
                handler = signal.getsignal(sig)
                self.assertTrue(callable(handler))
                handler(sig, None)
                self.assertTrue(bw._stop_event.is_set())
                loop()

            with (
                self.subTest(sig=sig),
                mock.patch.object(bw, '_ensure_private_dirs_acl'),
                mock.patch.object(bw, '_loop', side_effect=signal_during_loop),
                mock.patch.object(bw, '_poll_once') as poll,
            ):
                bw.run_forever()
                poll.assert_not_called()
                self.assertFalse(cfg.PID_FILE.exists())
                for signum, old in previous.items():
                    self.assertIs(signal.getsignal(signum), old)

    def test_run_forever_skips_signal_handlers_off_main_thread(self):
        bw = worker.BusWorker(stop_fn=lambda: True)
        with (
            mock.patch.object(bw, '_ensure_private_dirs_acl'),
            mock.patch.object(signal, 'signal') as register,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            pool.submit(bw.run_forever).result(timeout=5)
            register.assert_not_called()

    def test_run_forever_writes_pid_file_pinned(self):
        bw = worker.BusWorker(stop_fn=lambda: True)
        self.addCleanup(bw.db.close)
        with (
            mock.patch.object(worker.BusWorker, '_ensure_private_dirs_acl'),
            mock.patch.object(worker, 'atomic_write_pinned', wraps=worker.atomic_write_pinned) as pinned,
        ):
            bw.run_forever()
        pid_calls = [c for c in pinned.call_args_list if c.args and c.args[0] == cfg.PID_FILE]
        self.assertEqual(len(pid_calls), 1)
        self.assertEqual(pid_calls[0].kwargs.get('pin_dirs'), (cfg.STATE_DIR,))

    def test_r3_01_pid_file_self_heals_while_holding_worker_lock(self):
        bw = worker.BusWorker()
        self.addCleanup(bw.db.close)
        healed_meta = {}

        def fake_loop():
            initial = cfg.load_json(cfg.PID_FILE)
            cfg.PID_FILE.unlink()
            self.assertFalse(cfg.PID_FILE.exists())
            bw._poll_once()
            self.assertTrue(cfg.PID_FILE.is_file())
            healed_meta['poll'] = cfg.load_json(cfg.PID_FILE)
            cfg.PID_FILE.unlink()
            bw._publish_state(alive=True)
            healed_meta['state'] = cfg.load_json(cfg.PID_FILE)
            healed_meta['initial'] = initial

        with (
            mock.patch.object(bw, '_ensure_private_dirs_acl'),
            mock.patch.object(bw, '_loop', side_effect=fake_loop),
        ):
            bw.run_forever()
        self.assertEqual(healed_meta['poll'], healed_meta['initial'])
        self.assertEqual(healed_meta['state'], healed_meta['initial'])
        self.assertFalse(bw._holding_worker_lock)

    def test_publish_task_logs_failure_preserves_extra_and_retries_in_poll_once(self):
        shims.sync_channel(self.ch)
        row = make_task_row(self.bus, self.proj, 'pub-retry', status='completed', exit_code=0)
        self.db.insert(row)
        self.bw._extra_channels['pub-retry'] = {self.ch}
        real_pinned = worker.atomic_write_pinned
        fail_proj = [True]

        def flaky_pinned(path, data, **kwargs):
            if fail_proj[0] and Path(path).is_relative_to(self.ch):
                raise PermissionError('read-only or locked target')
            return real_pinned(path, data, **kwargs)

        with mock.patch.object(worker, 'atomic_write_pinned', side_effect=flaky_pinned):
            ok = self.bw._publish_task('pub-retry')
        self.assertFalse(ok)
        self.assertTrue((self.bus / 'out/pub-retry.json').is_file())
        self.assertFalse((self.ch / 'out/pub-retry.json').exists())
        self.assertIn('pub-retry', self.bw._pending_publish)
        self.assertIn('pub-retry', self.bw._extra_channels)
        self.assertIn('write_out:pub-retry.json', cfg.WORKER_LOG.read_text(encoding='utf-8'))
        self.assertTrue(any(e['file'] == 'pub-retry.json' for e in self.bw._recent_errors))

        # Once transient error clears and retry window matures, _poll_once delivers the receipt.
        fail_proj[0] = False
        dests, attempts, _ = self.bw._pending_publish['pub-retry']
        self.bw._pending_publish['pub-retry'] = (dests, attempts, time.monotonic() - 1.0)
        self.assertTrue(self.bw._poll_once())
        self.assertEqual(cfg.load_json(self.ch / 'out/pub-retry.json')['status'], 'completed')
        self.assertNotIn('pub-retry', self.bw._pending_publish)
        self.assertNotIn('pub-retry', self.bw._extra_channels)

    def test_schedule_pending_and_execute_revalidate_cwd_and_project_attachment(self):
        shims.sync_channel(self.ch)
        other_root = self.tmp / 'other-allowed'
        other_root.mkdir()
        # 1. Narrowing allowed_roots cancels pending task before launch.
        self.bw.cfg = cfg.normalize_config({'allowed_roots': [str(other_root)]})
        self.db.insert(make_task_row(self.bus, self.proj, 'narrowed-cwd'))
        with mock.patch.object(worker, 'run_task_process') as run_proc:
            self.assertFalse(self.bw._schedule_pending())
        run_proc.assert_not_called()
        narrowed = self.db.get('narrowed-cwd')
        self.assertEqual((narrowed['status'], narrowed['error_code']), ('cancelled', 'cwd_not_allowed'))

        # 2. Detaching project without removing .gemini-bus cancels pending project task.
        self.bw.cfg = cfg.normalize_config({'allowed_roots': [str(self.proj)], 'attached_projects': []})
        self.db.insert(make_task_row(self.ch, self.proj, 'detached-keep-dir'))
        with mock.patch.object(worker, 'run_task_process') as run_proc:
            self.assertFalse(self.bw._schedule_pending())
        run_proc.assert_not_called()
        detached = self.db.get('detached-keep-dir')
        self.assertEqual((detached['status'], detached['error_code']), ('cancelled', 'channel_detached'))

        # 3. _execute_task also blocks if cwd was swapped to a disallowed junction after scheduling.
        swapped = self.proj / 'swapped-sub'
        self._mk_junction(swapped, other_root)
        self.bw.cfg = cfg.normalize_config({'allowed_roots': [str(self.proj)]})
        race_row = make_task_row(self.bus, swapped, 'swapped-cwd', status='running')
        self.db.insert(race_row)
        self.bw._active['swapped-cwd'] = {'channel_dir': str(self.bus), 'workspace_key': race_row['workspace_key'], 'cwd': str(swapped)}
        with mock.patch.object(worker, 'run_task_process') as run_proc:
            self.bw._execute_task(race_row)
        run_proc.assert_not_called()
        self.assertEqual(self.db.get('swapped-cwd')['error_code'], 'cwd_not_allowed')

    def test_log_worker_error_preserves_traceback_outside_except_block(self):
        captured: BaseException | None = None
        try:
            raise sqlite3.OperationalError('db busy outside except')
        except sqlite3.OperationalError as exc:
            captured = exc
        assert captured is not None
        worker.log_worker_error('quarantine:t1', captured)
        log_text = cfg.WORKER_LOG.read_text(encoding='utf-8')
        self.assertIn('quarantine:t1: OperationalError: db busy outside except', log_text)
        self.assertIn('Traceback (most recent call last):', log_text)
        self.assertIn('test_log_worker_error_preserves_traceback_outside_except_block', log_text)
        self.assertNotIn('NoneType: None', log_text)

    def test_full_workers_still_cancel_invalid_quarantined_and_expired_behind_head(self):
        self.bw.cfg = cfg.normalize_config({'max_workers': 1})
        self.bw._active['busy'] = {'workspace_key': str(self.tmp / 'busy')}
        isolated = self.tmp / 'isolated'
        isolated.mkdir()
        self.db.quarantine(str(isolated).casefold(), str(isolated), 'previous', 'blocked')
        rows = [
            make_task_row(self.bus, self.proj, 'head'),
            make_task_row(self.bus, self.tmp / 'missing', 'invalid'),
            make_task_row(self.bus, isolated, 'quarantined'),
            make_task_row(self.bus, self.proj, 'expired', created_at='2020-01-01T00:00:00Z'),
        ]
        for row in rows:
            self.db.insert(row)
        with (
            mock.patch.object(self.db, 'by_status', return_value=rows),
            mock.patch.object(self.bw, '_launch_reserved_pending') as start,
        ):
            self.assertFalse(self.bw._schedule_pending())
            start.assert_not_called()
        self.assertEqual(self.db.get('head')['status'], 'pending')
        for tid, code in (('invalid', 'cwd_not_allowed'), ('quarantined', 'workspace_quarantined'),
                          ('expired', 'queue_ttl_expired')):
            row = self.db.get(tid)
            self.assertEqual((row['status'], row['error_code']), ('cancelled', code))

    def test_schedule_pending_thread_start_rollback_and_naive_queue_ttl(self):
        # Thread start failure rolls back pending status and clears _active/_threads.
        row = make_task_row(self.bus, self.proj, 'rollback-job')
        self.db.insert(row)
        with (
            mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError('cannot start')),
            self.assertRaises(RuntimeError),
        ):
            self.bw._schedule_pending()
        self.assertEqual((self.db.get('rollback-job')['status'], self.db.get('rollback-job')['started_at']), ('pending', ''))
        self.assertNotIn('rollback-job', self.bw._active)
        self.assertNotIn('rollback-job', self.bw._threads)

        # Naive expired created_at cancels with error_message; invalid timestamp does not crash.
        self.db.update('rollback-job', status='cancelled')
        self.db.insert(make_task_row(self.bus, self.proj, 'naive-old', created_at='2020-01-01T00:00:00'))
        self.db.insert(make_task_row(self.bus, self.proj, 'bad-ts', created_at='not-a-timestamp'))
        with mock.patch.object(self.bw, '_execute_task'):
            self.bw._schedule_pending()
        expired = self.db.get('naive-old')
        self.assertEqual((expired['status'], expired['error_code']), ('cancelled', 'queue_ttl_expired'))
        self.assertTrue(expired['error_message'])
        self.assertEqual(db.format_task_result(expired)['message'], expired['error_message'])

    def test_f15_schedule_pending_db_io_is_unlocked_and_rolls_back_reservation(self):
        # 1. by_status, _find_quarantine, and db.update run without holding self._lock,
        # while the workspace slot is reserved in _active during launch DB writes.
        row = make_task_row(self.bus, self.proj, 'unlocked-io')
        self.db.insert(row)
        lock_states: dict[str, list[bool]] = {'by_status': [], 'quarantine': [], 'update': []}
        reserved_during_update: list[bool] = []
        orig_by_status = self.db.by_status
        orig_find_q = self.bw._find_quarantine
        orig_update = self.db.update

        def spy_by_status(status):
            lock_states['by_status'].append(self.bw._lock._is_owned())
            return orig_by_status(status)

        def spy_find_q(key):
            lock_states['quarantine'].append(self.bw._lock._is_owned())
            return orig_find_q(key)

        def spy_update(tid, **fields):
            lock_states['update'].append(self.bw._lock._is_owned())
            reserved_during_update.append(tid in self.bw._active)
            return orig_update(tid, **fields)

        with (
            mock.patch.object(self.db, 'by_status', side_effect=spy_by_status),
            mock.patch.object(self.bw, '_find_quarantine', side_effect=spy_find_q),
            mock.patch.object(self.db, 'update', side_effect=spy_update),
            mock.patch.object(threading.Thread, 'start'),
        ):
            self.assertTrue(self.bw._schedule_pending())
        self.assertEqual(lock_states['by_status'], [False])
        self.assertTrue(lock_states['quarantine'] and all(not owned for owned in lock_states['quarantine']))
        self.assertEqual(lock_states['update'], [False])
        self.assertEqual(reserved_during_update, [True])
        self.bw._active.clear()
        self.bw._threads.clear()

        # 2. Late quarantine detected after slot reservation rolls back _active and cancels task.
        row_q = make_task_row(self.bus, self.proj, 'late-q')
        self.db.insert(row_q)
        q_info = {'workspace_key': row_q['workspace_key'], 'cwd': row_q['cwd'], 'task_id': 'prev', 'reason': 'stuck'}
        q_calls = iter([None, q_info])
        with mock.patch.object(self.bw, '_find_quarantine', side_effect=lambda _k: next(q_calls)):
            self.assertFalse(self.bw._schedule_pending())
        self.assertNotIn('late-q', self.bw._active)
        self.assertEqual(self.db.get('late-q')['error_code'], 'workspace_quarantined')

        # 3. DB update failure or concurrent stop_event rolls back _active (and running->pending on stop).
        row_err = make_task_row(self.bus, self.proj, 'db-err')
        self.db.insert(row_err)
        with (
            mock.patch.object(self.db, 'update', side_effect=sqlite3.OperationalError('db locked')),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.bw._schedule_pending()
        self.assertNotIn('db-err', self.bw._active)
        self.assertEqual(self.db.get('db-err')['status'], 'pending')

        def set_stop_on_update(tid, **fields):
            ok = orig_update(tid, **fields)
            if fields.get('status') == 'running':
                self.bw._stop_event.set()
            return ok

        with (
            mock.patch.object(self.db, 'update', side_effect=set_stop_on_update),
            mock.patch.object(threading.Thread, 'start') as start_t,
        ):
            self.assertFalse(self.bw._schedule_pending())
        start_t.assert_not_called()
        self.assertNotIn('db-err', self.bw._active)
        self.assertEqual(self.db.get('db-err')['status'], 'pending')

    def test_log_worker_error_1mib_rotation_and_thread_safety(self):
        cfg.WORKER_LOG.write_bytes(b'x' * (1024 * 1024))
        barrier = threading.Barrier(4)

        def writer(idx: int):
            barrier.wait(3)
            worker.log_worker_error(f'stage-{idx}', RuntimeError(f'err-{idx}'))

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        rotated = cfg.WORKER_LOG.with_name(cfg.WORKER_LOG.name + '.1')
        self.assertTrue(rotated.is_file())
        self.assertGreaterEqual(rotated.stat().st_size, 1024 * 1024)
        content = cfg.WORKER_LOG.read_text(encoding='utf-8')
        for i in range(4):
            self.assertIn(f'stage-{i}: RuntimeError: err-{i}', content)

    def test_publish_state_project_channel_full_field_filtering(self):
        proj_b = self.tmp / 'proj_b'
        init_git_dir(proj_b)
        ch_b = proj_b / '.gemini-bus'
        cfg.save_config({
            'allowed_roots': [str(self.proj), str(proj_b)],
            'attached_projects': [str(self.proj), str(proj_b)],
        })
        self.bw._reload_channels(force=True)
        self.db.insert(make_task_row(self.ch, self.proj, 'ta'))
        self.db.insert(make_task_row(ch_b, proj_b, 'tb'))
        self.bw._active['ta'] = {'channel_dir': str(self.ch), 'workspace_key': str(self.proj).casefold(), 'cwd': str(self.proj)}
        self.bw._active['tb'] = {'channel_dir': str(ch_b), 'workspace_key': str(proj_b).casefold(), 'cwd': str(proj_b)}
        self.db.quarantine(str(self.proj).casefold(), str(self.proj), 'ta', 'qa')
        self.db.quarantine(str(proj_b).casefold(), str(proj_b), 'tb', 'qb')
        self.bw._record_error('a.json', 'err_a', 'msg a', channel=self.ch)
        self.bw._record_error('b.json', 'err_b', 'msg b', channel=ch_b)
        self.bw._record_error('c.json', 'err_c', 'msg c', channel=self.bus)

        self.bw._publish_state(alive=True)
        state_a = cfg.load_json(self.ch / 'state.json')
        state_central = cfg.load_json(self.bus / 'state.json')

        self.assertEqual(state_a['allowed_roots'], [str(self.proj)])
        self.assertNotIn('attached_projects', state_a)
        self.assertEqual([t['id'] for t in state_a['recent_tasks']], ['ta'])
        self.assertEqual(state_a['active_tasks'], ['ta'])
        self.assertEqual([q['task_id'] for q in state_a['quarantined_workspaces']], ['ta'])
        self.assertEqual([e['error'] for e in state_a['recent_errors']], ['err_a'])
        self.assertNotIn('channel_key', state_a['recent_errors'][0])

        self.assertCountEqual([t['id'] for t in state_central['recent_tasks']], ['ta', 'tb'])
        self.assertCountEqual([q['task_id'] for q in state_central['quarantined_workspaces']], ['ta', 'tb'])
        self.assertCountEqual([e['error'] for e in state_central['recent_errors']], ['err_a', 'err_b', 'err_c'])

    def test_cross_project_replay_strips_extended_prefix_after_resolve(self):
        sub = self.proj / 'sub'
        sub.mkdir()
        sub_ch = shims.sync_channel(sub / '.gemini-bus')
        # Central task targeting sub; replay from sub project channel with \\?\ stored cwd.
        req = self.bus / 'in/ext-replay.json'
        cfg.atomic_write(req, {'id': 'ext-replay', 'cwd': str(sub), 'cmd': 'echo ok'})
        self.assertTrue(self.bw._ingest_request(self.bus, req))
        self.db.update('ext-replay', status='completed', cwd='\\\\?\\' + str(sub))
        replay = sub_ch / 'in/ext-replay.json'
        cfg.atomic_write(replay, {'id': 'ext-replay', 'cwd': str(sub), 'cmd': 'echo ok'})
        self.assertTrue(self.bw._ingest_request(sub_ch, replay))
        mirrored = cfg.load_json(sub_ch / 'out/ext-replay.json')
        self.assertEqual(mirrored['status'], 'completed')
        self.assertEqual(mirrored['log_file'], str(self.bus / 'logs/ext-replay.log'))

    def test_mirrored_receipt_rewrites_log_file_and_next_read_file_to_real_log_path(self):
        shims.sync_channel(self.ch)
        real_log = str(self.bus / 'logs/mirrored-log.log')
        nr = {'file': 'logs/mirrored-log.log', 'start_line': 11, 'end_line': 50}
        row = make_task_row(
            self.bus, self.proj, 'mirrored-log',
            status='completed', exit_code=0, log_path=real_log,
            next_read_json=json.dumps(nr),
        )
        self.db.insert(row)
        self.bw._publish_task('mirrored-log', extra_channel=self.ch)

        owner_receipt = cfg.load_json(self.bus / 'out/mirrored-log.json')
        mirrored_receipt = cfg.load_json(self.ch / 'out/mirrored-log.json')
        # Owner channel keeps relative logs/<id>.log; mirrored channel gets real log_path.
        self.assertEqual(owner_receipt['log_file'], 'logs/mirrored-log.log')
        self.assertEqual(owner_receipt['next_read']['file'], 'logs/mirrored-log.log')
        self.assertIn('logs/mirrored-log.log', owner_receipt['hint'])

        self.assertEqual(mirrored_receipt['log_file'], real_log)
        self.assertEqual(mirrored_receipt['log_path'], real_log)
        self.assertEqual(mirrored_receipt['next_read']['file'], real_log)
        self.assertEqual((mirrored_receipt['next_read']['start_line'], mirrored_receipt['next_read']['end_line']), (11, 50))
        self.assertIn(real_log, mirrored_receipt['hint'])
        self.assertFalse((self.ch / 'logs/mirrored-log.log').exists())

    def test_a1_01_execute_task_publish_state_failure_and_leaked_active_recovery(self):
        # 1. _publish_state(alive=True) throwing at _execute_task entry must NOT leak _active or deadlock workspace.
        row1 = make_task_row(self.bus, self.proj, 'pub-start-err', status='running')
        self.db.insert(row1)
        self.bw._active[row1['id']] = {
            'channel_dir': str(self.bus), 'workspace_key': row1['workspace_key'], 'cwd': str(self.proj),
        }
        pub_calls = [0]
        real_pub = self.bw._publish_state

        def fail_first_publish(*args, **kwargs):
            pub_calls[0] += 1
            if pub_calls[0] == 1:
                raise sqlite3.OperationalError('transient exclusive lock')
            return real_pub(*args, **kwargs)

        fake_res = {
            'status': 'completed', 'exit_code': 0, 'elapsed': 0.05,
            'output_lines': 0, 'log_bytes': 0, 'log_capped': False, 'termination_verified': True, 'drain_error': '',
        }
        with (
            mock.patch.object(self.bw, '_publish_state', side_effect=fail_first_publish),
            mock.patch.object(worker, 'run_task_process', return_value=fake_res),
        ):
            self.bw._execute_task(row1)
        self.assertEqual(self.db.get('pub-start-err')['status'], 'completed')
        self.assertNotIn('pub-start-err', self.bw._active)
        self.assertIn('publish_state_start:pub-start-err', cfg.WORKER_LOG.read_text(encoding='utf-8'))

        # Workspace is NOT deadlocked: a follow-up task schedules cleanly.
        row2 = make_task_row(self.bus, self.proj, 'pub-followup', status='pending')
        self.db.insert(row2)
        gate = threading.Event()
        with mock.patch.object(self.bw, '_execute_task', side_effect=lambda r: gate.wait(5)):
            self.assertTrue(self.bw._schedule_pending())
            th = self.bw._threads.pop('pub-followup', None)
            gate.set()
            if th is not None:
                th.join(3)
        self.bw._active.pop('pub-followup', None)
        self.db.update('pub-followup', status='completed')

        # 2. _recover_orphan_running cleans leaked _active entries when thread is missing/dead.
        ghost = make_task_row(self.bus, self.proj, 'ghost-orphan', status='running')
        self.db.insert(ghost)
        self.bw._active['ghost-orphan'] = {
            'channel_dir': str(self.bus), 'workspace_key': ghost['workspace_key'], 'cwd': str(self.proj),
        }
        self.bw._orphan_running_ids.add('ghost-orphan')
        self.bw._recover_orphan_running()
        self.assertNotIn('ghost-orphan', self.bw._active)
        self.assertEqual(self.db.get('ghost-orphan')['status'], 'interrupted')

        # 3. _poll_once reaps dead thread + leaked _active and marks DB row interrupted.
        dead_row = make_task_row(self.bus, self.proj, 'dead-thread-leak', status='running')
        self.db.insert(dead_row)
        dead_t = threading.Thread(target=lambda: None)
        dead_t.start()
        dead_t.join(3)
        self.bw._threads['dead-thread-leak'] = dead_t
        self.bw._active['dead-thread-leak'] = {
            'channel_dir': str(self.bus), 'workspace_key': dead_row['workspace_key'], 'cwd': str(self.proj),
        }
        self.bw._poll_once()
        self.assertNotIn('dead-thread-leak', self.bw._threads)
        self.assertNotIn('dead-thread-leak', self.bw._active)
        self.assertEqual(self.db.get('dead-thread-leak')['status'], 'interrupted')

    def test_a1_02_publish_task_preserves_other_pending_channels_and_cleans_abandoned(self):
        shims.sync_channel(self.ch)
        row = make_task_row(self.bus, self.proj, 'pub-pend', status='completed', exit_code=0)
        self.db.insert(row)
        ch_key = self.bw._norm_path_key(self.ch)
        real_write = self.bw._write_channel_out

        # First publish to self.ch fails transiently -> queued in _pending_publish.
        def fail_proj(dest, tid, payload):
            if self.bw._norm_path_key(dest) == ch_key:
                return False
            return real_write(dest, tid, payload)

        with mock.patch.object(self.bw, '_write_channel_out', side_effect=fail_proj):
            self.bw._publish_task('pub-pend', extra_channel=self.ch)
        self.assertIn('pub-pend', self.bw._pending_publish)
        self.assertIn(ch_key, {self.bw._norm_path_key(p) for p in self.bw._pending_publish['pub-pend'][0]})

        # Subsequent publish to central bus only succeeds, yet MUST preserve pending self.ch retry!
        self.bw._publish_task('pub-pend')
        self.assertIn('pub-pend', self.bw._pending_publish)
        self.assertIn(ch_key, {self.bw._norm_path_key(p) for p in self.bw._pending_publish['pub-pend'][0]})
        self.assertFalse((self.ch / 'out/pub-pend.json').exists())

        # Retry succeeds once self.ch becomes writable.
        self.bw._pending_publish['pub-pend'] = (self.bw._pending_publish['pub-pend'][0], 1, 0.0)
        self.bw._retry_pending_publishes()
        self.assertNotIn('pub-pend', self.bw._pending_publish)
        self.assertEqual(cfg.load_json(self.ch / 'out/pub-pend.json')['status'], 'completed')

        # Abandoning after >5 failed retries also removes abandoned channels from _extra_channels.
        row2 = make_task_row(self.bus, self.proj, 'pub-abandon', status='completed', exit_code=0)
        self.db.insert(row2)
        self.bw._extra_channels['pub-abandon'] = {self.ch}
        self.bw._pending_publish['pub-abandon'] = ({self.ch}, 5, 0.0)
        with mock.patch.object(self.bw, '_write_channel_out', return_value=False):
            self.bw._retry_pending_publishes()
        self.assertNotIn('pub-abandon', self.bw._pending_publish)
        self.assertNotIn('pub-abandon', self.bw._extra_channels)

    def test_a1_06_stop_file_targets_me_handles_missing_and_transient_lock_errors(self):
        self.assertFalse(self.bw._stop_file_targets_me())
        cfg.atomic_write(cfg.STOP_FILE, {'target_token': 'other-instance'})
        self.assertFalse(self.bw._stop_file_targets_me())
        cfg.atomic_write(cfg.STOP_FILE, {'target_token': self.bw._instance_token})
        self.assertTrue(self.bw._stop_file_targets_me())
        cfg.atomic_write(cfg.STOP_FILE, {})
        self.assertTrue(self.bw._stop_file_targets_me())
        cfg.STOP_FILE.write_text('{corrupt', encoding='utf-8')
        self.assertTrue(self.bw._stop_file_targets_me())

        win32_sharing = OSError('sharing violation')
        win32_sharing.winerror = 32
        for exc in (FileNotFoundError('gone'), PermissionError('locked'), win32_sharing):
            with self.subTest(exc=exc), mock.patch.object(worker, 'retry_fs', side_effect=exc):
                self.assertFalse(self.bw._stop_file_targets_me())

    def test_a1_08_central_state_recent_tasks_uses_real_log_path_for_project_channel(self):
        cfg.save_config({'attached_projects': [str(self.proj)]})
        self.bw._reload_channels(force=True)
        proj_log = str(self.ch / 'logs/t-proj.log')
        bus_log = str(self.bus / 'logs/t-bus.log')
        self.db.insert(make_task_row(self.ch, self.proj, 't-proj', status='completed', log_path=proj_log))
        self.db.insert(make_task_row(self.bus, self.proj, 't-bus', status='completed', log_path=bus_log))

        self.bw._publish_state(alive=True)
        central_tasks = {t['id']: t for t in cfg.load_json(self.bus / 'state.json')['recent_tasks']}
        proj_tasks = {t['id']: t for t in cfg.load_json(self.ch / 'state.json')['recent_tasks']}
        self.assertEqual(central_tasks['t-proj']['log_file'], proj_log)
        self.assertEqual(central_tasks['t-bus']['log_file'], 'logs/t-bus.log')
        self.assertEqual(proj_tasks['t-proj']['log_file'], 'logs/t-proj.log')

    def test_a1_09_removed_project_channel_not_recreated_and_cancels_task(self):
        shims.sync_channel(self.ch)
        shutil.rmtree(self.ch)
        self.assertFalse(self.ch.exists())
        with self.assertRaises(executor.ChannelRemovedError):
            executor._open_safe_log_file(self.ch / 'logs/removed.log', require_existing_channel=True)
        self.assertFalse(self.ch.exists())

        # End-to-end _execute_task: project channel disappears right after launch validation.
        shims.sync_channel(self.ch)
        cfg.save_config({'attached_projects': [str(self.proj)]})
        self.bw._reload_channels(force=True)
        row = make_task_row(self.ch, self.proj, 'detach-race', status='running', kind='script', engine='python', script='print(1)')
        self.db.insert(row)
        self.bw._active['detach-race'] = {
            'channel_dir': str(self.ch), 'workspace_key': row['workspace_key'], 'cwd': str(self.proj),
        }
        real_validate = self.bw._validate_task_launch

        def validate_then_detach(task_row, cfg_snap):
            res = real_validate(task_row, cfg_snap)
            shutil.rmtree(self.ch)
            return res

        with mock.patch.object(self.bw, '_validate_task_launch', side_effect=validate_then_detach):
            self.bw._execute_task(row)
        self.assertFalse(self.ch.exists())
        done = self.db.get('detach-race')
        self.assertEqual((done['status'], done['exit_code'], done['error_code']), ('cancelled', -15, 'channel_removed'))


class TestPersistenceAndExecution(IsolatedBusTestCase):
    def test_db_rejects_reparse_sidecars_before_connect(self):
        for suffix in ('-wal', '-shm', '-journal'):
            path = self.state / f'task{suffix}.db'
            path.touch()
            self._mk_junction(Path(str(path) + suffix), self.bus)
            for read_only in (False, True):
                with self.subTest(suffix=suffix, read_only=read_only), mock.patch.object(sqlite3, 'connect') as connect:
                    with self.assertRaisesRegex(ValueError, suffix):
                        db.BusDB(path, read_only=read_only)
                    connect.assert_not_called()

    def test_db_pins_parent_through_connect_and_reads_extended_path(self):
        connect = sqlite3.connect

        def pinned(*args, **kwargs):
            with self.assertRaises(PermissionError):
                self.state.rename(self.app / 'moved')
            return connect(*args, **kwargs)

        with mock.patch.object(sqlite3, 'connect', side_effect=pinned):
            with db.BusDB(cfg.DB_FILE) as writer:
                writer.insert(make_task_row(self.bus, self.tmp, 'stored'))
            with db.BusDB(Path('\\\\?\\' + str(cfg.DB_FILE)), read_only=True) as reader:
                self.assertEqual(reader.path, cfg.DB_FILE)
                self.assertEqual(reader.get('stored')['status'], 'pending')
        self.state.rename(self.app / 'moved')

    def test_read_only_defaults_and_no_schema_churn(self):
        self.assertEqual(cfg.load_config(read_only=True), cfg.normalize_config())
        with self.assertRaises(FileNotFoundError):
            db.BusDB(cfg.DB_FILE, read_only=True)
        self.assertEqual(list(self.state.iterdir()), [])
        with db.BusDB(cfg.DB_FILE):
            pass
        with db.BusDB(cfg.DB_FILE, read_only=True) as reader:
            self.assertEqual(reader._conn.execute('PRAGMA query_only').fetchone()[0], 1)
        statements = []
        connect = sqlite3.connect

        def trace(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        with mock.patch.object(sqlite3, 'connect', trace), db.BusDB(cfg.DB_FILE):
            pass
        self.assertTrue(statements)
        self.assertNotRegex('\n'.join(statements), r'(?i)BEGIN IMMEDIATE|CREATE |ALTER |DROP |journal_mode\s*=')

    def test_prune_retains_recent_and_active_tasks_and_referenced_sessions(self):
        with db.BusDB(cfg.DB_FILE) as database:
            for i, (tid, status) in enumerate([('old', 'completed'), ('live', 'running'), ('last', 'completed')]):
                stamp = f'200{i}-01-01T00:00:00+00:00'
                database.insert(make_task_row(self.bus, self.tmp, tid, status=status, created_at=stamp))
                database.create_dock_session(dict(session_id=tid, updated_at=stamp))
                database.create_dock_task(dict(task_id=tid, status=status, session_id=tid, created_at=stamp))
            preview = database.prune(1, 1, dry_run=True)
            self.assertIsNotNone(database.get('old'))
            self.assertEqual(preview, database.prune(1, 1))
            self.assertEqual([row['id'] for row in preview['tasks']], ['old'])
            self.assertEqual([row['task_id'] for row in preview['dock_tasks']], ['old'])
            for get in (database.get, database.get_dock_session, database.get_dock_task):
                self.assertIsNone(get('old'))
                self.assertIsNotNone(get('live'))
                self.assertIsNotNone(get('last'))

    def test_reap_avoids_write_transactions_for_idle_live_and_read_only(self):
        with db.BusDB(cfg.DB_FILE) as database:
            statements = []
            database._conn.set_trace_callback(statements.append)
            self.assertEqual(database.reap_stale_dock_tasks(), [])
            database.create_dock_task({'task_id': 'active'}, owner_pid=123)
            self.assertEqual(database.reap_stale_dock_tasks(is_pid_alive=lambda pid: True), [])
            self.assertNotIn('BEGIN IMMEDIATE', statements)
            self.assertTrue(any(sql.startswith('SELECT') for sql in statements))
            with db.BusDB(cfg.DB_FILE, read_only=True) as reader, mock.patch.object(reader, '_tx') as tx:
                self.assertEqual(reader.reap_stale_dock_tasks(is_pid_alive=lambda pid: False), [])
                tx.assert_not_called()
            self.assertEqual(database.get_dock_task('active')['status'], 'running')

    def test_reap_rechecks_status_and_heartbeat_after_pid_probe(self):
        with db.BusDB(cfg.DB_FILE) as database, db.BusDB(cfg.DB_FILE) as writer:
            for pid, task in enumerate(('renewed', 'transition', 'expired'), start=1):
                database.create_dock_task({'task_id': task}, owner_pid=pid, heartbeat_at='2000-01-01T00:00:00Z')

            def probe(pid):
                self.assertFalse(database._conn.in_transaction)
                if pid == 1:
                    self.assertTrue(writer.touch_dock_task_heartbeat('renewed'))
                elif pid == 2:
                    self.assertTrue(writer.update_dock_task('transition', status='cancelled'))
                return True

            row, = database.reap_stale_dock_tasks(is_pid_alive=probe)
            self.assertEqual((row['task_id'], row['error_code']), ('expired', 'stale_lease_expired'))
            self.assertEqual(database.get_dock_task('renewed')['status'], 'running')
            self.assertEqual(database.get_dock_task('transition')['status'], 'cancelled')

    def test_reap_unfinished_cancelled_only_when_owner_exited(self):
        with db.BusDB(cfg.DB_FILE) as database:
            for tid, pid, finished in [('zombie', 1, ''), ('live', 2, ''), ('done', 1, cfg.utc_now())]:
                database.create_dock_task(dict(task_id=tid, status='cancelled', finished_at=finished), owner_pid=pid)
            row, = database.reap_stale_dock_tasks(is_pid_alive=lambda pid: pid == 2)
            self.assertEqual((row['task_id'], row['status'], row['error_code']), ('zombie', 'interrupted', 'owner_exited'))
            self.assertTrue(row['finished_at'])

    def test_suspended_child_failure_closes_handles(self):
        for assigned in (False, True):
            job = mock.Mock()
            job.assign.return_value = assigned
            with (
                self.subTest(assigned=assigned),
                mock.patch.object(_winapi, 'CreateProcess', return_value=(101, 102, 103, 104)),
                mock.patch.object(_winapi, 'CreatePipe', return_value=(201, 202)),
                mock.patch.object(executor, '_duplicate_handle', side_effect=[301, 302]),
                mock.patch.object(_winapi, 'CloseHandle') as close,
                mock.patch.object(_winapi, 'TerminateProcess') as terminate,
                mock.patch.object(executor._kernel32, 'ResumeThread', return_value=0xffffffff) as resume,
                self.assertRaises(OSError),
            ):
                executor._spawn_task_process('child', executable=sys.executable, cwd=self.tmp, env={}, job=job)
            job.assign.assert_called_once_with(101)
            self.assertEqual(resume.call_count, int(assigned))
            terminate.assert_called_once_with(101, 1)
            self.assertCountEqual([call.args[0] for call in close.call_args_list], [101, 102, 201, 202, 301, 302])

    def test_normal_exit_kills_job_descendant_with_no_inherited_pipes(self):
        script = (
            'import subprocess as sp, sys\n'
            'child = sp.Popen([sys.executable, "-I", "-B", "-c", "import time; time.sleep(15)"], '
            'stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL)\n'
            'print(child.pid)\n'
        )
        row = make_task_row(self.bus, self.tmp, 'tree', kind='script', engine='python', script=script)
        path = self.tmp / 'tree.log'
        counts = []
        active = executor.job_active_processes

        def observe(job):
            counts.append(active(job))
            return counts[-1]

        real_sleep = time.sleep
        with (
            mock.patch.object(executor, 'job_active_processes', observe),
            _patch_module_time(executor, sleep=lambda s: real_sleep(min(float(s), 0.005))),
        ):
            result = executor.run_task_process(row, path, 65536, lambda *_: None, lambda: False)
        self.assertEqual(result['exit_code'], 0, path.read_bytes())
        self.assertTrue(result['termination_verified'])
        self.assertGreater(counts[0], 0)
        self.assertEqual(counts[-1], 0)
        self.assertFalse(dock_uia._is_pid_alive_win32(int(path.read_bytes())))

    def test_unverified_normal_exit_quarantines_workspace(self):
        bw = worker.BusWorker()
        self.addCleanup(bw.db.close)
        row = make_task_row(self.bus, self.tmp, 'unverified', shell='cmd', status='running')
        bw.db.insert(row)
        bw._active[row['id']] = row.copy()
        in_verify = [False]
        offset = [0.0]
        real_monotonic = time.monotonic
        real_sleep = time.sleep

        def fake_active(_job):
            in_verify[0] = True
            return 1

        def fast_sleep(secs):
            if in_verify[0]:
                offset[0] += float(secs)
            else:
                real_sleep(min(float(secs), 0.005))

        with (
            mock.patch.object(executor, 'job_active_processes', side_effect=fake_active),
            _patch_module_time(
                executor,
                monotonic=lambda: real_monotonic() + offset[0],
                sleep=fast_sleep,
            ),
        ):
            bw._execute_task(row)
        self.assertEqual(bw.db.get(row['id'])['exit_code'], 0)
        self.assertEqual(bw.db.find_quarantine(row['workspace_key'])['task_id'], row['id'])

    def test_notification_missing_powershell_failure_and_text_limits(self):
        for exe in (None, 'powershell.exe'):
            with (
                mock.patch.object(notify, 'system_powershell_exe', return_value=exe),
                mock.patch.object(threading, 'Thread') as thread,
                mock.patch.object(subprocess, 'run', side_effect=OSError('unavailable')) as run,
            ):
                notify.send_completion_notification('\0' + 'a' * 300, 'custom', 'z' * 150, 1)
                thread.call_args.kwargs['target']()
                if not exe:
                    run.assert_not_called()
                    continue
                env = run.call_args.kwargs['env']
                self.assertEqual(len(env['GEMINI_NOTIFY_TITLE']), 120)
                self.assertEqual(len(env['GEMINI_NOTIFY_BODY']), 240)
                self.assertNotIn('\0', env['GEMINI_NOTIFY_BODY'])

    def test_notify_bounded_concurrency_and_winforms_finally_dispose(self):
        self.assertRegex(
            notify.STATIC_NOTIFICATION_SCRIPT,
            r'try\s*\{[\s\S]*ShowBalloonTip[\s\S]*\}\s*finally\s*\{[\s\S]*\$n\.Visible\s*=\s*\$false[\s\S]*\$n\.Dispose\(\)[\s\S]*\}',
        )
        entered = threading.Event()
        second = threading.Event()
        release = threading.Event()
        count = 0
        lock = threading.Lock()

        def slow_run(*args, **kwargs):
            nonlocal count
            with lock:
                count += 1
                if count == 1:
                    entered.set()
                elif count == 2:
                    second.set()
            release.wait(5)

        with (
            mock.patch.object(notify, 'system_powershell_exe', return_value=Path('powershell.exe')),
            mock.patch.object(notify.subprocess, 'run', side_effect=slow_run) as run,
        ):
            notify.send_completion_notification('n1', 'completed', str(self.tmp), 30.0)
            notify.send_completion_notification('n2', 'completed', str(self.tmp), 30.0)
            self.assertTrue(entered.wait(3) and second.wait(3))
            # Semaphore capacity 2 is saturated; 3rd notification is skipped without spawning.
            notify.send_completion_notification('n3', 'completed', str(self.tmp), 30.0)
            self.assertEqual(run.call_count, 2)
            release.set()
            self._wait_until(lambda: notify._NOTIFY_SEMAPHORE._value == 2, 'semaphore did not release')
            notify.send_completion_notification('n4', 'completed', str(self.tmp), 30.0)
            self._wait_until(lambda: run.call_count == 3, '4th notification did not run')
            self._wait_until(lambda: notify._NOTIFY_SEMAPHORE._value == 2, 'semaphore did not release after 4th')

    def test_notify_pre_spawn_error_does_not_leak_semaphore(self):
        before = notify._NOTIFY_SEMAPHORE._value
        for bad_cwd, bad_elapsed in ((None, 1.0), (str(self.tmp), 'bad'), (None, 'bad')):
            with self.assertRaises((TypeError, ValueError)):
                notify.send_completion_notification('bad-n', 'completed', bad_cwd, bad_elapsed)
        self.assertEqual(notify._NOTIFY_SEMAPHORE._value, before)
        with (
            mock.patch.object(notify, 'system_powershell_exe', return_value=None),
            mock.patch.object(threading, 'Thread') as thread,
        ):
            notify.send_completion_notification('ok-after-err', 'completed', str(self.tmp), 2.5)
            thread.assert_called_once()
            thread.call_args.kwargs['target']()
        self.assertEqual(notify._NOTIFY_SEMAPHORE._value, before)

    def test_prune_excludes_unconfirmed_cancelled_and_list_active_includes_them(self):
        with db.BusDB(cfg.DB_FILE) as database:
            old = '2000-01-01T00:00:00+00:00'
            for tid, status, finished in [
                ('unconf', 'cancelled', ''),
                ('conf', 'cancelled', '2000-01-01T00:01:00+00:00'),
                ('done', 'completed', '2000-01-01T00:01:00+00:00'),
                ('run', 'running', ''),
            ]:
                database.create_dock_session(dict(session_id=tid, updated_at=old))
                handoff = self.tmp / '.gemini-bus/dock' / tid / 'prompt.md'
                database.create_dock_task(dict(
                    task_id=tid, session_id=tid, status=status, created_at=old,
                    finished_at=finished, prompt_path=str(handoff),
                ))
            # Safe default includes unconfirmed cancelled blockers; explicit False excludes them.
            self.assertCountEqual([r['task_id'] for r in database.list_active_dock_tasks()], ['run', 'unconf'])
            self.assertEqual(
                [r['task_id'] for r in database.list_active_dock_tasks(include_unconfirmed_cancelled=False)],
                ['run'],
            )
            self.assertCountEqual(
                [r['task_id'] for r in database.list_active_dock_tasks(include_unconfirmed_cancelled=True)],
                ['run', 'unconf'],
            )
            self.assertEqual(
                [r['task_id'] for r in database.list_active_dock_tasks(statuses=(), include_unconfirmed_cancelled=True)],
                ['unconf'],
            )
            pruned = database.prune(0, 0)
            self.assertCountEqual([r['task_id'] for r in pruned['dock_tasks']], ['conf', 'done'])
            self.assertIsNotNone(database.get_dock_task('unconf'))
            self.assertIsNotNone(database.get_dock_session('unconf'))
            self.assertIsNone(database.get_dock_task('conf'))
            self.assertIsNone(database.get_dock_task('done'))

    def test_db_extended_prefix_nested_unlock_reparse_stale_conn_and_insert_whitelist(self):
        ws = self.tmp / 'ws'
        sub = ws / 'sub'
        other = self.tmp / 'other'
        sub.mkdir(parents=True)
        other.mkdir()
        with db.BusDB(cfg.DB_FILE) as database:
            database.insert(make_task_row(self.bus, ws, 't1'))
            database.create_dock_session(dict(session_id='s1', cwd=str(ws)))
            ext_ws = '\\\\?\\' + str(ws)
            self.assertEqual([r['id'] for r in database.recent(cwd=ext_ws)], ['t1'])
            self.assertEqual([r['session_id'] for r in database.list_dock_sessions(cwd=ext_ws)], ['s1'])

            # Exact match must also clear nested child quarantine rows.
            database.quarantine(str(ws).casefold(), str(ws), 't1', 'parent')
            database.quarantine(str(sub).casefold(), str(sub), 't2', 'child')
            database.quarantine(str(other).casefold(), str(other), 't3', 'unrelated')
            self.assertEqual(database.unlock(ext_ws), 2)
            self.assertEqual([q['task_id'] for q in database.list_quarantined()], ['t3'])

            # A1-06: quarantine() / find_quarantine() / unlock() normalize \\?\ & / and handle legacy raw rows.
            database.unlock()
            database.quarantine('\\\\?\\' + str(ws), str(ws), 'ext1', 'r1')
            database.quarantine(str(ws).replace('\\', '/'), str(ws), 'ext2', 'r2')
            rows = database.list_quarantined()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['task_id'], 'ext2')
            self.assertEqual(database.find_quarantine(str(ws))['task_id'], 'ext2')
            self.assertEqual(database.find_quarantine('\\\\?\\' + str(sub))['task_id'], 'ext2')
            self.assertEqual(database.unlock(str(ws)), 1)
            database._conn.execute(
                'INSERT INTO quarantined_workspaces (workspace_key, cwd, task_id, reason, created_at) '
                'VALUES (?, ?, ?, ?, ?)',
                (('\\\\?\\' + str(other)).casefold(), str(other), 'legacy1', 'old', cfg.utc_now()),
            )
            self.assertEqual(database.find_quarantine(str(other))['task_id'], 'legacy1')
            self.assertEqual(database.unlock(str(other)), 1)
            self.assertEqual(database.list_quarantined(), [])

            # A3-02: update_dock_task expected_finished_at CAS prevents overwriting confirmed finished_at.
            database.create_dock_task(dict(task_id='cas-1', status='cancelled', finished_at=''))
            ts1 = cfg.utc_now()
            self.assertTrue(database.update_dock_task(
                'cas-1', expected_status='cancelled', expected_finished_at='', finished_at=ts1, error_code='stop_ok',
            ))
            self.assertFalse(database.update_dock_task(
                'cas-1', expected_status='cancelled', expected_finished_at='', finished_at='2099-01-01', error_code='overwrite',
            ))
            saved = database.get_dock_task('cas-1')
            self.assertEqual((saved['finished_at'], saved['error_code']), (ts1, 'stop_ok'))
            # Default expected_finished_at=None preserves existing update semantics.
            self.assertTrue(database.update_dock_task('cas-1', expected_status='cancelled', summary='updated'))
            self.assertEqual(database.get_dock_task('cas-1')['summary'], 'updated')

            # Column whitelist on insert().
            with self.assertRaises(ValueError):
                database.insert(make_task_row(self.bus, ws, 'bad', **{'bad_col': 1}))

            # Stale/closed underlying connection rebuilds transparently.
            database._conn.close()
            self.assertEqual(database.get('t1')['id'], 't1')

        # Reparse point DB path or ancestor directory rejected in both read_only and writable modes.
        link_db = self.tmp / 'link.db'
        self._mk_junction(link_db, self.tmp / 'other')
        link_state = self.tmp / 'link-state'
        real_state_dir = self.tmp / 'real-state-dir'
        real_state_dir.mkdir()
        with db.BusDB(real_state_dir / 'bus.db'):
            pass
        self._mk_junction(link_state, real_state_dir)
        for bad_path in (link_db, link_state / 'bus.db'):
            for ro in (True, False):
                with self.subTest(bad_path=bad_path, read_only=ro), self.assertRaises(ValueError):
                    db.BusDB(bad_path, read_only=ro)

    def test_reap_stale_dock_tasks_naive_and_invalid_timestamps(self):
        with db.BusDB(cfg.DB_FILE) as database:
            fresh_naive = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None).isoformat(timespec='seconds')
            database.create_dock_task(dict(task_id='old-naive', status='running', heartbeat_at='2020-01-01T00:00:00'))
            database.create_dock_task(dict(task_id='fresh-naive', status='running', heartbeat_at=fresh_naive))
            database.create_dock_task(dict(task_id='bad-ts', status='running', heartbeat_at='not-a-timestamp'))
            reaped = database.reap_stale_dock_tasks(stale_seconds=60.0)
            self.assertEqual([(r['task_id'], r['error_code']) for r in reaped], [('old-naive', 'stale_lease_expired')])
            self.assertEqual(database.get_dock_task('fresh-naive')['status'], 'running')
            self.assertEqual(database.get_dock_task('bad-ts')['status'], 'running')

    def test_sqlite_begin_immediate_lock_contention_and_busy_rollback(self):
        with db.BusDB(cfg.DB_FILE) as database:
            # Start cross-process lock holder right away so child Python startup overlaps with in-process contention.
            start_child = self.tmp / 'start_child.flag'
            locked_flag = self.tmp / 'locked.flag'
            release_flag = self.tmp / 'release.flag'
            holder_code = (
                'import pathlib, sqlite3, sys, time\n'
                'deadline = time.monotonic() + 10\n'
                'while not pathlib.Path(sys.argv[4]).exists() and time.monotonic() < deadline:\n'
                '    time.sleep(0.005)\n'
                'conn = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=5.0)\n'
                'conn.execute("BEGIN IMMEDIATE")\n'
                'pathlib.Path(sys.argv[2]).write_text("locked", encoding="ascii")\n'
                'while not pathlib.Path(sys.argv[3]).exists() and time.monotonic() < deadline:\n'
                '    time.sleep(0.005)\n'
                'conn.execute("COMMIT")\n'
                'conn.close()\n'
            )
            proc = subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', holder_code, str(cfg.DB_FILE), str(locked_flag), str(release_flag), str(start_child)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            timer: threading.Timer | None = None
            try:
                blocker = sqlite3.connect(str(cfg.DB_FILE), isolation_level=None, timeout=5.0, check_same_thread=False)
                self.addCleanup(blocker.close)
                blocker.execute('BEGIN IMMEDIATE')
                blocker.execute(
                    "INSERT INTO quarantined_workspaces (workspace_key, cwd, task_id, reason, created_at) "
                    "VALUES ('k0', 'c0', 't0', 'r0', '2025-01-01T00:00:00+00:00')"
                )
                # Short busy_timeout triggers SQLITE_BUSY; _tx rolls back cleanly and connection stays usable.
                database._conn.execute('PRAGMA busy_timeout=15')
                with self.assertRaises(sqlite3.OperationalError):
                    database.insert(make_task_row(self.bus, self.tmp, 'busy1'))
                self.assertFalse(database._conn.in_transaction)

                # Release blocker only after contending thread enters BEGIN IMMEDIATE (deterministic, no blind sleep).
                database._conn.execute('PRAGMA busy_timeout=5000')
                entered_inproc = threading.Event()
                done_inproc = threading.Event()
                err_inproc: list[BaseException] = []

                def trace_inproc(sql: str):
                    if sql.strip().upper() == 'BEGIN IMMEDIATE':
                        entered_inproc.set()

                def do_insert_inproc():
                    try:
                        database.insert(make_task_row(self.bus, self.tmp, 'busy2'))
                    except BaseException as exc:
                        err_inproc.append(exc)
                    finally:
                        done_inproc.set()

                database._conn.set_trace_callback(trace_inproc)
                t = threading.Thread(target=do_insert_inproc, daemon=True)
                t.start()
                try:
                    self.assertTrue(entered_inproc.wait(3.0), 'insert thread did not reach BEGIN IMMEDIATE')
                    self.assertFalse(done_inproc.wait(0.03), 'insert bypassed active BEGIN IMMEDIATE lock')
                    blocker.execute('COMMIT')
                    self.assertTrue(done_inproc.wait(5.0), 'insert did not finish after lock release')
                finally:
                    database._conn.set_trace_callback(None)
                    if blocker.in_transaction:
                        blocker.execute('ROLLBACK')
                    t.join(3)
                self.assertEqual(err_inproc, [])
                self.assertIsNotNone(database.get('busy2'))

                # Cross-process BEGIN IMMEDIATE lock contention verified via separate Python process.
                start_child.write_text('go', encoding='ascii')
                self._wait_until(locked_flag.is_file, 'child process did not acquire BEGIN IMMEDIATE lock')
                database._conn.execute('PRAGMA busy_timeout=15')
                with self.assertRaises(sqlite3.OperationalError):
                    database.insert(make_task_row(self.bus, self.tmp, 'mp-busy'))
                self.assertFalse(database._conn.in_transaction)
                database._conn.execute('PRAGMA busy_timeout=5000')
                entered_mp = threading.Event()
                done_mp = threading.Event()
                err_mp: list[BaseException] = []

                def trace_mp(sql: str):
                    if sql.strip().upper() == 'BEGIN IMMEDIATE':
                        entered_mp.set()

                def do_insert_mp():
                    try:
                        database.insert(make_task_row(self.bus, self.tmp, 'mp-ok'))
                    except BaseException as exc:
                        err_mp.append(exc)
                    finally:
                        done_mp.set()

                database._conn.set_trace_callback(trace_mp)
                t_mp = threading.Thread(target=do_insert_mp, daemon=True)
                t_mp.start()
                try:
                    self.assertTrue(entered_mp.wait(3.0), 'mp insert thread did not reach BEGIN IMMEDIATE')
                    self.assertFalse(done_mp.wait(0.03), 'mp insert bypassed child BEGIN IMMEDIATE lock')
                    release_flag.write_text('go', encoding='ascii')
                    self.assertTrue(done_mp.wait(5.0), 'mp insert did not finish after child release')
                finally:
                    database._conn.set_trace_callback(None)
                    release_flag.write_text('go', encoding='ascii')
                    t_mp.join(3)
                self.assertEqual(err_mp, [])
                self.assertIsNotNone(database.get('mp-ok'))
                out, err = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, (out, err))
            finally:
                start_child.write_text('go', encoding='ascii')
                release_flag.write_text('go', encoding='ascii')
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)

    def test_sqlite_concurrent_schema_migration_multiprocess(self):
        # Build legacy schema lacking migrated dock_sessions & dock_tasks columns.
        conn = sqlite3.connect(str(cfg.DB_FILE), isolation_level=None)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute(
            'CREATE TABLE dock_sessions (session_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL DEFAULT "", '
            'conversation_url TEXT NOT NULL DEFAULT "", title TEXT NOT NULL DEFAULT "", cwd TEXT NOT NULL DEFAULT "", '
            'turns INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT "active", '
            'created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_task_id TEXT NOT NULL DEFAULT "")'
        )
        conn.execute(
            'CREATE TABLE dock_tasks (task_id TEXT PRIMARY KEY, session_id TEXT NOT NULL DEFAULT "", '
            'status TEXT NOT NULL, cwd TEXT NOT NULL DEFAULT "", prompt_path TEXT NOT NULL DEFAULT "", '
            'result_path TEXT NOT NULL DEFAULT "", summary TEXT NOT NULL DEFAULT "", reply_text TEXT NOT NULL DEFAULT "", '
            'error_code TEXT NOT NULL DEFAULT "", error_message TEXT NOT NULL DEFAULT "", '
            'created_at TEXT NOT NULL, finished_at TEXT NOT NULL DEFAULT "")'
        )
        conn.close()

        gate = self.tmp / 'go.flag'
        ready_flags = [self.tmp / f'ready-{i}.flag' for i in range(4)]
        repo_root = str(Path(__file__).resolve().parents[1])
        code = (
            'import pathlib, sys, time\n'
            'sys.path.insert(0, sys.argv[4])\n'
            'from gemini_bus.db import BusDB\n'
            'pathlib.Path(sys.argv[3]).write_text("1", encoding="ascii")\n'
            'gate = pathlib.Path(sys.argv[2])\n'
            'while not gate.exists(): time.sleep(0.005)\n'
            'with BusDB(pathlib.Path(sys.argv[1])) as d:\n'
            '    ok, msg = d.integrity_check()\n'
            '    assert ok, msg\n'
        )
        procs = [
            subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', code, str(cfg.DB_FILE), str(gate), str(ready), repo_root],
                cwd=repo_root,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            for ready in ready_flags
        ]
        try:
            self._wait_until(lambda: all(f.is_file() for f in ready_flags), 'migration children did not reach barrier')
            gate.write_text('go', encoding='ascii')
            for proc in procs:
                out, err = proc.communicate(timeout=15)
                self.assertEqual(proc.returncode, 0, (out, err))
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
        with db.BusDB(cfg.DB_FILE, read_only=True) as verified:
            self.assertTrue(verified._is_schema_ready_locked(verified._conn))

    def test_corrupted_db_triggers_integrity_check_and_doctor_strict(self):
        with db.BusDB(cfg.DB_FILE) as database:
            for i in range(40):
                database.insert(make_task_row(self.bus, self.tmp, f'row-{i}', summary='x' * 500))
            self.assertEqual(database.integrity_check(), (True, 'ok'))
        # Corrupt interior pages of bus.db so SQLite opens it but PRAGMA quick_check fails.
        raw = bytearray(cfg.DB_FILE.read_bytes())
        self.assertGreater(len(raw), 8192)
        for offset in range(4096, len(raw), 64):
            raw[offset:offset + 16] = b'\xff' * 16
        cfg.DB_FILE.write_bytes(bytes(raw))
        with db.BusDB(cfg.DB_FILE, read_only=True) as broken:
            try:
                ok, msg = broken.integrity_check()
            except sqlite3.DatabaseError:
                ok, msg = False, 'DatabaseError'
            self.assertFalse(ok, msg)

        buf = io.StringIO()
        with (
            mock.patch.object(cli, 'check_dir_acl', return_value={'ok': True, 'warnings': [], 'remediation': ''}),
            mock.patch.object(cli, '_check_app_root_acl', return_value={'ok': True, 'warnings': [], 'remediation': ''}),
            mock.patch.object(sys, 'stdout', buf),
        ):
            rc = cli.cmd_doctor(mock.Mock(strict=True, json=True, read_only=True))
        self.assertEqual(rc, 1)
        report = json.loads(buf.getvalue())
        self.assertFalse(report['db_ok'])

    def test_cancel_before_entry_before_resume_and_fast_exit_cancelled(self):
        # 1. Already cancelled at entry skips log/script/spawn completely.
        row = make_task_row(self.bus, self.tmp, 'pre-cancel', kind='script', engine='python', script='print(1)')
        log = self.bus / 'logs/pre-cancel.log'
        with mock.patch.object(executor, '_spawn_task_process') as spawn:
            res = executor.run_task_process(row, log, 4096, mock.Mock(), lambda: True)
        spawn.assert_not_called()
        self.assertFalse(log.exists())
        self.assertEqual((res['status'], res['exit_code'], res['termination_verified']), ('cancelled', -15, True))

        # 2. Cancelled inside before_resume hook aborts suspended process without ResumeThread.
        marker = self.tmp / 'should_not_exist.txt'
        script = f'from pathlib import Path; Path({str(marker)!r}).write_text("ran")'
        row2 = make_task_row(self.bus, self.tmp, 'hook-cancel', kind='script', engine='python', script=script)
        with mock.patch.object(executor._kernel32, 'ResumeThread', wraps=executor._kernel32.ResumeThread) as resume:
            res2 = executor.run_task_process(row2, self.bus / 'logs/hook-cancel.log', 4096, lambda p, j: False, lambda: False)
        resume.assert_not_called()
        self.assertFalse(marker.exists())
        self.assertEqual((res2['status'], res2['exit_code'], res2['termination_verified']), ('cancelled', -15, True))

        # 3. Fast-exiting task (rc=0) already marked cancelled reports cancelled instead of completed.
        calls = [0]

        def cancel_after_resume():
            calls[0] += 1
            return calls[0] >= 4

        row3 = make_task_row(self.bus, self.tmp, 'fast-cancel', kind='script', engine='python', script='pass')
        real_sleep = time.sleep
        with _patch_module_time(executor, sleep=lambda s: real_sleep(min(float(s), 0.005))):
            res3 = executor.run_task_process(row3, self.bus / 'logs/fast-cancel.log', 4096, mock.Mock(), cancel_after_resume)
        self.assertEqual((res3['status'], res3['exit_code']), ('cancelled', -15))

    def test_a1_07_create_kill_job_fail_closed_and_unverified_without_job(self):
        # 1. Windows create_kill_job raises OSError on CreateJobObjectW / SetInformationJobObject failure.
        with mock.patch.object(executor._kernel32, 'CreateJobObjectW', return_value=0):
            with self.assertRaises(OSError):
                executor.create_kill_job()
        with (
            mock.patch.object(executor._kernel32, 'CreateJobObjectW', return_value=777),
            mock.patch.object(executor._kernel32, 'SetInformationJobObject', return_value=0),
            mock.patch.object(executor._kernel32, 'CloseHandle') as close_h,
        ):
            with self.assertRaises(OSError):
                executor.create_kill_job()
            close_h.assert_called_once_with(777)

        # 2. Even if job creation is injected as None, normal exit MUST report termination_verified=False.
        row = make_task_row(self.bus, self.tmp, 'no-job-ok', kind='script', engine='python', script='print("OK")')
        real_sleep = time.sleep
        with (
            mock.patch.object(executor, 'create_kill_job', return_value=None),
            _patch_module_time(executor, sleep=lambda s: real_sleep(min(float(s), 0.005))),
        ):
            res = executor.run_task_process(row, self.bus / 'logs/no-job-ok.log', 4096, mock.Mock(), lambda: False)
        self.assertEqual((res['status'], res['exit_code']), ('completed', 0))
        self.assertIs(res['termination_verified'], False)

    def test_unresolved_cwd_fails_closed_before_building_env(self):
        self.assertTrue(executor._is_inside_cwd(self.tmp / 'tool.exe', None))
        cwd = Path(r'\\unsafe.invalid\share')
        for shell in ('cmd', 'pwsh'):
            row = make_task_row(self.bus, cwd, 'unsafe', shell=shell)
            with self.subTest(shell=shell), mock.patch.object(executor, 'build_host_env') as build_env:
                with self.assertRaises(ValueError) as error:
                    executor.build_argv(row, None)
                self.assertEqual(str(error.exception), f'无法安全解析工作目录: {cwd}')
                build_env.assert_not_called()

    def test_a1_05_executor_trusted_interpreter_guards_unc_reparse_project_bin_and_ext_cwd(self):
        cwd = self.tmp / 'workspace'
        cwd.mkdir()
        other_proj = self.tmp / 'other-proj'
        venv_dir = other_proj / '.venv/Scripts'
        nm_dir = other_proj / 'node_modules/.bin'
        safe_dir = self.tmp / 'safe-bin'
        for d in (venv_dir, nm_dir, safe_dir):
            d.mkdir(parents=True)
        (venv_dir / 'python.exe').write_bytes(b'MZ')
        (nm_dir / 'node.exe').write_bytes(b'MZ')
        safe_exe = safe_dir / 'node.exe'
        safe_exe.write_bytes(b'MZ')
        cwd_exe = cwd / 'node.exe'
        cwd_exe.write_bytes(b'MZ')

        # 1. UNC / extended UNC / device / volume paths rejected BEFORE is_file() or resolve().
        unsafe_exes = [
            Path(r'\\evil.invalid\share\node.exe'),
            Path(r'\\?\UNC\evil.invalid\share\node.exe'),
            Path(r'\??\C:\tools\node.exe'),
            Path(r'\\.\pipe\node.exe'),
            Path(r'\\?\Volume{11111111-1111-1111-1111-111111111111}\node.exe'),
        ]
        with (
            mock.patch.object(Path, 'is_file', side_effect=AssertionError('must not stat unsafe path')),
            mock.patch.object(Path, 'resolve', side_effect=AssertionError('must not resolve unsafe path')),
        ):
            for bad in unsafe_exes:
                with self.subTest(bad=bad):
                    self.assertFalse(executor._is_trusted_exe(bad, cwd))

        # 2. Project venv / node_modules and \\?\-prefixed CWD escape rejected; clean local bin accepted.
        self.assertFalse(executor._is_trusted_exe(venv_dir / 'python.exe', cwd))
        self.assertFalse(executor._is_trusted_exe(nm_dir / 'node.exe', cwd))
        self.assertFalse(executor._is_trusted_exe(Path('\\\\?\\' + str(cwd_exe)), cwd))
        self.assertFalse(executor._is_trusted_exe(cwd_exe, Path('\\\\?\\' + str(cwd))))
        self.assertTrue(executor._is_trusted_exe(safe_exe, cwd))

        # 3. Unsafe reparse target rejected before is_file/resolve.
        with mock.patch.object(executor, '_check_reparse_targets_safe', return_value=(False, 'unsafe')):
            self.assertFalse(executor._is_trusted_exe(safe_exe, cwd))

        # 4. _trusted_search_dirs filters UNC, CWD (including \\?\), and project bin directories.
        raw_path = os.pathsep.join([
            r'\\evil.invalid\share\bin',
            '\\\\?\\' + str(cwd),
            str(venv_dir),
            str(nm_dir),
            str(safe_dir),
        ])
        with mock.patch.dict(os.environ, {'PATH': raw_path}):
            dirs = executor._trusted_search_dirs(cwd, registry_path=[r'\\evil.invalid\reg', str(venv_dir)])
        self.assertEqual([str(d).casefold() for d in dirs], [str(safe_dir).casefold()])

        # 5. _resolve_trusted_node rejects UNC NVM_SYMLINK without touching network path.
        empty_pf = self.tmp / 'empty-pf'
        empty_pf.mkdir()
        def _no_unc_is_file(path_self):
            if str(path_self).startswith('\\\\'):
                raise AssertionError(f'must not stat UNC: {path_self}')
            return False

        with (
            mock.patch.dict(os.environ, {
                'NVM_SYMLINK': r'\\evil.invalid\nvm',
                'ProgramFiles': str(empty_pf),
                'LOCALAPPDATA': str(empty_pf),
            }),
            mock.patch.object(Path, 'is_file', new=_no_unc_is_file),
            self.assertRaises(FileNotFoundError),
        ):
            executor._resolve_trusted_node([], cwd)

    def test_db_cwd_normalization_non_ascii_casefold_and_early_env_redaction(self):
        # 1. Non-ASCII casefold + slash / \\?\ normalization on dock_sessions, dock_tasks & tasks.
        uni_dir = self.tmp / 'Übung'
        uni_dir.mkdir()
        alt_case = str(self.tmp / 'übung')
        raw_slash = str(uni_dir).replace('\\', '/') + '/'
        raw_ext = '\\\\?\\' + str(uni_dir)
        with db.BusDB(cfg.DB_FILE) as database:
            sess = database.create_dock_session(dict(session_id='s-uni', cwd=raw_slash))
            self.assertEqual(sess['cwd'], str(uni_dir))
            task = database.create_dock_task(dict(task_id='t-uni', session_id='s-uni', cwd=raw_ext))
            self.assertEqual(task['cwd'], str(uni_dir))
            database.update_dock_session('s-uni', cwd=raw_ext)
            self.assertEqual(database.get_dock_session('s-uni')['cwd'], str(uni_dir))
            database.update_dock_task('t-uni', cwd=raw_slash)
            self.assertEqual(database.get_dock_task('t-uni')['cwd'], str(uni_dir))
            empty_sess = database.create_dock_session(dict(session_id='s-empty', cwd=''))
            self.assertEqual(empty_sess['cwd'], '')
            database.insert(make_task_row(self.bus, uni_dir, 'bus-uni'))
            self.assertEqual([r['id'] for r in database.recent(cwd=alt_case)], ['bus-uni'])
            self.assertEqual([r['session_id'] for r in database.list_dock_sessions(cwd=alt_case)], ['s-uni'])

        # 2. worker._execute_task redacts tasks.env_json in DB immediately via on_started while still running.
        cfg.save_config({'allowed_roots': [str(self.tmp)]})
        bw = worker.BusWorker()
        self.addCleanup(bw.db.close)
        secret_row = make_task_row(
            self.bus, uni_dir, 'env-early', status='running',
            env_json=json.dumps({'API_KEY': 'super-secret-value'}),
        )
        bw.db.insert(secret_row)
        bw._active['env-early'] = {
            'channel_dir': str(self.bus), 'workspace_key': secret_row['workspace_key'], 'cwd': str(uni_dir),
        }
        observed_while_running: list[dict] = []

        def fake_run(task_row, log_path, max_log_bytes, on_started, is_cancelled, **kwargs):
            on_started(mock.Mock(), None)
            observed_while_running.append(bw.db.get('env-early'))
            return {
                'status': 'completed', 'exit_code': 0, 'elapsed': 0.01,
                'output_lines': 0, 'log_bytes': 0, 'log_capped': False, 'termination_verified': True, 'drain_error': '',
            }

        with mock.patch.object(worker, 'run_task_process', side_effect=fake_run):
            bw._execute_task(secret_row)
        self.assertEqual(len(observed_while_running), 1)
        self.assertEqual(observed_while_running[0]['status'], 'running')
        self.assertEqual(json.loads(observed_while_running[0]['env_json']), {'API_KEY': '<redacted>'})

    def test_cmd_shell_metacharacters_and_env_override(self):
        out_file = self.tmp / 'redir.txt'
        in_file = self.tmp / 'in.txt'
        in_file.write_text('FROM_INPUT\n', encoding='ascii')
        # A1-01: decoy chcp.cmd in CWD must never run and trimmed PATH must not pollute stderr.
        hijack_marker = self.tmp / 'chcp_hijacked.txt'
        (self.tmp / 'chcp.cmd').write_text(
            f'@echo HIJACKED > "{hijack_marker}"\r\n@echo HIJACKED\r\n', encoding='ascii',
        )
        empty_path = self.tmp / 'empty_path'
        empty_path.mkdir()
        cases = [
            ('amp', 'echo A & echo B', {}, ['A', 'B']),
            ('and_or', 'cmd /c exit 0 && echo YES || echo NO', {}, ['YES']),
            ('caret_bang_paren', 'echo hello^&world! & (echo PAREN_OK)', {}, ['hello&world!', 'PAREN_OK']),
            ('pipe_bang', '(echo pipe_bang! | findstr /c:"pipe_bang!")', {}, ['pipe_bang!']),
            ('env_var_and_override', 'echo %MY_VAR% %GEMINI_BUS_CMD%', {'MY_VAR': 'VAL_OK', 'gemini_bus_cmd': 'echo EVIL'}, ['VAL_OK']),
            ('redir_in_out', f'findstr /c:"FROM_INPUT" < "{in_file}" > "{out_file}" && type "{out_file}"', {}, ['FROM_INPUT']),
            ('blank_rem', '   ', {}, []),
            ('trimmed_path_no_chcp_hijack', 'echo CLEAN_OK', {'PATH': str(empty_path)}, ['CLEAN_OK']),
        ]
        def _run_case(case):
            name, command, extra_env, expected = case
            row = make_task_row(
                self.bus, self.tmp, f'cmd-{name}', kind='cmd', shell='cmd',
                cmd=command, env_json=json.dumps(extra_env), timeout_seconds=10,
            )
            log = self.bus / 'logs' / f'cmd-{name}.log'
            res = executor.run_task_process(row, log, 8192, mock.Mock(), lambda: False)
            return name, expected, res, log.read_text(encoding='utf-8')

        real_sleep = time.sleep
        # Run all independent real cmd.exe sub-cases concurrently with module-scoped poll sleep.
        with (
            _patch_module_time(executor, sleep=lambda s: real_sleep(min(float(s), 0.005))),
            ThreadPoolExecutor(max_workers=len(cases)) as pool,
        ):
            results = list(pool.map(_run_case, cases))
        self.assertFalse(hijack_marker.exists(), 'CWD chcp.cmd decoy was executed!')
        for name, expected, res, text in results:
            with self.subTest(case=name):
                self.assertEqual(res['status'], 'completed', (name, res, text))
                self.assertNotIn('EVIL', text)
                self.assertNotIn('HIJACKED', text)
                self.assertNotIn('is not recognized', text.lower())
                for needle in expected:
                    self.assertIn(needle, text)

        # A1-01: when System32\chcp.com is unavailable, skip chcp and still run inner cmd cleanly.
        no_chcp_row = make_task_row(
            self.bus, self.tmp, 'cmd-no-chcp', kind='cmd', shell='cmd',
            cmd='echo NO_CHCP_1 & echo NO_CHCP_2', timeout_seconds=10,
        )
        no_chcp_log = self.bus / 'logs/cmd-no-chcp.log'
        with (
            mock.patch.object(cfg, '_system32_exe', return_value=None),
            _patch_module_time(executor, sleep=lambda s: real_sleep(min(float(s), 0.005))),
        ):
            no_chcp_res = executor.run_task_process(no_chcp_row, no_chcp_log, 8192, mock.Mock(), lambda: False)
        no_chcp_text = no_chcp_log.read_text(encoding='utf-8')
        self.assertEqual((no_chcp_res['status'], no_chcp_res['exit_code']), ('completed', 0))
        self.assertIn('NO_CHCP_1', no_chcp_text)
        self.assertIn('NO_CHCP_2', no_chcp_text)
        self.assertFalse(hijack_marker.exists())

    def test_ps_wrapper_skips_append_on_parse_error_and_trailing_backtick(self):
        # Launch all 3 independent real PowerShell 5.1 processes concurrently.
        bad_ps = self.tmp / 'syntax_err.ps1'
        bad_src = 'if ('
        bad_ps.write_text(bad_src, encoding='utf-8')

        bt_ps = self.tmp / 'backtick.ps1'
        bt_src = b'Write-Output "hi" `\r\n'
        bt_ps.write_bytes(bt_src)

        fail_ps = self.tmp / 'cmdlet_fail.ps1'
        fail_ps.write_text('Get-Item "C:\\nonexistent_gemini_bus_test_xyz" -ErrorAction SilentlyContinue\r\n', encoding='utf-8')

        specs = [
            executor.build_argv({'kind': 'script', 'engine': 'powershell', 'cwd': str(self.tmp)}, path, registry_path=[])
            for path in (bad_ps, bt_ps, fail_ps)
        ]
        procs = [
            subprocess.Popen(
                [PS5, *argv[1:]], env=env, cwd=self.tmp,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            for argv, env in specs
        ]
        try:
            for proc in procs:
                proc.communicate(timeout=10)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)

        self.assertNotEqual(procs[0].returncode, 0)
        self.assertEqual(bad_ps.read_text(encoding='utf-8'), bad_src)
        self.assertEqual(bt_ps.read_bytes(), bt_src)
        self.assertEqual(procs[2].returncode, 1)
        self.assertIn('if (-not $? -and -not $LASTEXITCODE)', fail_ps.read_text(encoding='utf-8'))

    def test_stuck_reader_cancelled_via_cancel_synchronous_io_and_releases_log(self):
        # Hold write end of an extra pipe open in a grandchild with no job object so reader blocks on ReadFile.
        # Pin the grandchild Win32 process handle BEFORE parent exits so PID reuse can never terminate an unrelated process.
        pid_file = self.tmp / 'grandchild.pid'
        pid_tmp = self.tmp / 'grandchild.pid.tmp'
        pinned_flag = self.tmp / 'pinned.flag'
        script = (
            'import os, pathlib, subprocess as sp, sys, time\n'
            f'child = sp.Popen([sys.executable, "-I", "-B", "-c", "import time; time.sleep(30)"], '
            f'cwd={str(REPO_ROOT)!r}, stdin=sp.DEVNULL, stdout=sys.stdout, stderr=sys.stderr, '
            'creationflags=sp.CREATE_NO_WINDOW)\n'
            f'pathlib.Path({str(pid_tmp)!r}).write_text(str(child.pid), encoding="ascii")\n'
            f'os.replace({str(pid_tmp)!r}, {str(pid_file)!r})\n'
            'print(child.pid, flush=True)\n'
            'deadline = time.monotonic() + 5.0\n'
            f'while not pathlib.Path({str(pinned_flag)!r}).is_file() and time.monotonic() < deadline:\n'
            '    time.sleep(0.005)\n'
        )
        row = make_task_row(self.bus, self.tmp, 'stuck-io', kind='script', engine='python', script=script, timeout_seconds=10)
        log = self.bus / 'logs/stuck-io.log'
        real_join = threading.Thread.join
        real_sleep = time.sleep
        grandchild_handle: int | None = None

        def pin_grandchild_on_poll() -> bool:
            nonlocal grandchild_handle
            if grandchild_handle is None and pid_file.is_file():
                try:
                    pid_text = pid_file.read_text(encoding='ascii').strip()
                except PermissionError:
                    return False  # Retry after the publisher releases the rename handle.
                if pid_text.isdigit():
                    # PROCESS_TERMINATE (0x0001) | SYNCHRONIZE (0x00100000)
                    h = _winapi.OpenProcess(0x00100001, False, int(pid_text))
                    if _winapi.WaitForSingleObject(h, 0) != 0x102:
                        _winapi.CloseHandle(h)
                        raise AssertionError('grandchild exited before handle was pinned')
                    grandchild_handle = h
                    pinned_flag.write_text('ok', encoding='ascii')
            return False

        def short_join(thread_self, timeout=None):
            if thread_self.name.startswith('gemini-drain-') and timeout is not None and timeout >= 1.0:
                return real_join(thread_self, timeout=min(timeout, 0.02))
            return real_join(thread_self, timeout=timeout)

        try:
            with (
                mock.patch.object(executor, 'create_kill_job', return_value=None),
                _patch_module_time(executor, sleep=lambda s: real_sleep(min(float(s), 0.005))),
                mock.patch.object(threading.Thread, 'join', short_join),
            ):
                res = executor.run_task_process(row, log, 8192, mock.Mock(), pin_grandchild_on_poll)
            self.assertIsNotNone(grandchild_handle, 'grandchild handle was never pinned')
            self.assertIs(res['termination_verified'], False)
            # CancelSynchronousIo closed log_file cleanly so the log file is NOT locked on Windows.
            log.unlink()
            self.assertFalse(log.exists())
        finally:
            if grandchild_handle is not None:
                try:
                    if _winapi.WaitForSingleObject(grandchild_handle, 0) == 0x102:
                        _winapi.TerminateProcess(grandchild_handle, 1)
                        _winapi.WaitForSingleObject(grandchild_handle, 5000)
                finally:
                    _winapi.CloseHandle(grandchild_handle)

    def test_still_blocked_reader_releases_log_and_stdout(self):
        row = make_task_row(self.bus, self.tmp, 'blocked')
        log = Path(row['log_path'])
        entered, release = threading.Event(), threading.Event()
        readers = []

        class BlockedPipe(io.BytesIO):
            def read1(self, size):
                readers.append(threading.current_thread())
                entered.set()
                release.wait(5)
                return super().read1(size)  # ValueError after the main thread closes the pipe.

            def fileno(self):
                return 42

        proc = mock.Mock(stdout=BlockedPipe(), returncode=0)
        proc.poll.return_value = 0

        def short_join(reader, timeout):
            self.assertTrue(entered.wait(2))

        try:
            with (
                mock.patch.object(executor, 'create_kill_job', return_value=None),
                mock.patch.object(executor, 'build_argv', return_value=(['test'], {})),
                mock.patch.object(executor, '_spawn_task_process', return_value=(proc, False)),
                mock.patch.object(threading.Thread, 'join', short_join),
                mock.patch.object(executor._kernel32, 'CancelSynchronousIo', return_value=False) as cancel,
                mock.patch.object(executor.msvcrt, 'get_osfhandle', return_value=101),
                mock.patch.object(executor._kernel32, 'CancelIoEx', return_value=False) as cancel_pipe,
            ):
                result = executor.run_task_process(row, log, 8192, mock.Mock(), lambda: False)
            self.assertFalse(result['termination_verified'])
            cancel.assert_called()
            cancel_pipe.assert_called_once_with(101, None)
            self.assertTrue(readers[0].is_alive())
            self.assertTrue(proc.stdout.closed)
            log.unlink()
        finally:
            release.set()
            for reader in readers:
                reader.join(timeout=2)
                self.assertFalse(reader.is_alive())

    def test_pwsh_long_quote_heavy_cmd_falls_back_to_temp_ps1_without_winerror_206(self):
        # 18 KiB command full of double quotes expands past 32,767 chars under list2cmdline -> temp .ps1 fallback.
        cmd_text = '$x = "' + ('`"' * 8500) + '"; Write-Output ("LEN=" + $x.Length)'
        self.assertLessEqual(len(cmd_text), worker.MAX_CMD_CHARS)
        row = make_task_row(self.bus, self.tmp, 'long-pwsh', kind='cmd', shell='pwsh', cmd=cmd_text, timeout_seconds=15)
        log = self.bus / 'logs/long-pwsh.log'
        real_sleep = time.sleep
        with _patch_module_time(executor, sleep=lambda s: real_sleep(min(float(s), 0.005))):
            res = executor.run_task_process(row, log, 8192, mock.Mock(), lambda: False)
        self.assertEqual((res['status'], res['exit_code']), ('completed', 0), log.read_text(encoding='utf-8'))
        self.assertIn('LEN=8500', log.read_text(encoding='utf-8'))
        self.assertFalse(list((self.state / 'tmp').glob('gemini-bus-long-pwsh-*.ps1')))

    def test_drain_log_write_oserror_records_capped_error_without_breaking_child(self):
        script = 'for i in range(50):\n    print(f"line-{i}-" + "x" * 100, flush=True)\n'
        row = make_task_row(self.bus, self.tmp, 'drain-err', kind='script', engine='python', script=script, timeout_seconds=10)
        log = self.bus / 'logs/drain-err.log'
        real_open = executor._open_safe_log_file

        class _FailingLogFile:
            def __init__(self, inner):
                self._inner = inner
                self._writes = 0
                self.closed = False

            def write(self, b):
                self._writes += 1
                if self._writes >= 2:
                    raise OSError(28, 'No space left on device')
                return self._inner.write(b)

            def flush(self):
                return self._inner.flush()

            def close(self):
                self.closed = True
                return self._inner.close()

        real_sleep = time.sleep
        with (
            mock.patch.object(executor, '_open_safe_log_file', side_effect=lambda p, **kw: _FailingLogFile(real_open(p, **kw))),
            _patch_module_time(executor, sleep=lambda s: real_sleep(min(float(s), 0.005))),
        ):
            res = executor.run_task_process(row, log, 65536, mock.Mock(), lambda: False)
        self.assertEqual((res['status'], res['exit_code']), ('completed', 0))
        self.assertTrue(res['log_capped'])
        self.assertIn('No space left on device', res['drain_error'])

        # BusWorker._execute_task logs drain_error to WORKER_LOG and adds a warning to summary.
        bw = worker.BusWorker()
        self.addCleanup(bw.db.close)
        row_run = make_task_row(self.bus, self.tmp, 'drain-worker', status='running')
        bw.db.insert(row_run)
        bw._active['drain-worker'] = {'channel_dir': str(self.bus), 'workspace_key': row_run['workspace_key'], 'cwd': str(self.tmp)}
        with mock.patch.object(worker, 'run_task_process', return_value=res):
            bw._execute_task(row_run)
        done = bw.db.get('drain-worker')
        self.assertTrue(done['log_capped'])
        self.assertIn('日志写盘失败', done['summary'])
        self.assertIn('drain:drain-worker', cfg.WORKER_LOG.read_text(encoding='utf-8'))

    def test_f16_drain_pipe_read_error_flushes_tail_and_records_drain_error(self):
        row = make_task_row(self.bus, self.tmp, 'pipe-read-err')
        log = Path(row['log_path'])

        class _BrokenPipe(io.BytesIO):
            def __init__(self):
                super().__init__()
                self._step = 0

            def read1(self, size):
                self._step += 1
                if self._step == 1:
                    # Trailing incomplete 2-of-3 UTF-8 sequence must flush as U+FFFD on error.
                    return b'prefix \xe4\xb8'
                raise OSError(109, 'Broken pipe')

        proc = mock.Mock(stdout=_BrokenPipe(), returncode=0)
        proc.poll.return_value = 0
        fake_job = mock.Mock()
        fake_job.active_processes.return_value = 0
        with (
            mock.patch.object(executor, 'create_kill_job', return_value=fake_job),
            mock.patch.object(executor, 'build_argv', return_value=(['test'], {})),
            mock.patch.object(executor, '_spawn_task_process', return_value=(proc, True)),
        ):
            res = executor.run_task_process(row, log, 8192, mock.Mock(), lambda: False)
        self.assertEqual((res['status'], res['exit_code']), ('completed', 0))
        self.assertTrue(res['log_capped'])
        self.assertIn('Broken pipe', res['drain_error'])
        self.assertEqual(log.read_text(encoding='utf-8'), 'prefix \ufffd')
        self.assertTrue(proc.stdout.closed)

    def test_f20_zero_active_job_grants_extra_flush_grace_without_false_quarantine(self):
        row = make_task_row(self.bus, self.tmp, 'av-stall')
        log = Path(row['log_path'])
        proc = mock.Mock(stdout=io.BytesIO(b'ok\n'), returncode=0)
        proc.poll.return_value = 0
        fake_job = mock.Mock()
        fake_job.active_processes.return_value = 0
        real_thread = threading.Thread
        join_calls: list[float | None] = []

        def _slow_flush_reader(**kwargs):
            inner = real_thread(**kwargs)
            wrapper = mock.Mock(wraps=inner)

            def fake_join(timeout=None):
                join_calls.append(timeout)
                inner.join(timeout=2.0)

            def fake_is_alive():
                # Alive through initial 1.0s + 2.0s joins, finishes during the extra flush grace join.
                return len(join_calls) < 3

            wrapper.join.side_effect = fake_join
            wrapper.is_alive.side_effect = fake_is_alive
            return wrapper

        with (
            mock.patch.object(executor, 'create_kill_job', return_value=fake_job),
            mock.patch.object(executor, 'build_argv', return_value=(['test'], {})),
            mock.patch.object(executor, '_spawn_task_process', return_value=(proc, True)),
            mock.patch.object(executor.threading, 'Thread', side_effect=_slow_flush_reader),
            mock.patch.object(executor._kernel32, 'CancelSynchronousIo') as cancel_io,
        ):
            res = executor.run_task_process(row, log, 8192, mock.Mock(), lambda: False)
        self.assertEqual(join_calls, [1.0, 2.0, 2.0])
        self.assertIs(res['termination_verified'], True)
        cancel_io.assert_not_called()
        self.assertTrue(proc.stdout.closed)


class TestLogBounds(IsolatedBusTestCase):
    def test_summary_anchor_range_and_next_read(self):
        path = self.tmp / 'output.log'
        lines = ['before'] * 40 + ['AssertionError: marker'] + ['x' * 900] * 60
        path.write_bytes('\n'.join(lines).encode())
        summary, _, truncated, total = logs.summarize_log(path, 1, 'failed', path.stat().st_size, False)
        self.assertTrue(truncated)
        self.assertIn(lines[40], summary)
        match = re.search(r'\[第 (\d+)–(\d+) 行，共 (\d+) 行\]\n', summary)
        start, end, count = map(int, match.groups())
        self.assertEqual(count, total)
        self.assertEqual(summary[match.end():].split('\n...')[0], '\n'.join(lines[start - 1:end]))
        for n in (3, 100):
            path.write_bytes(b'line\n' * n)
            summary, more, truncated, _ = logs.summarize_log(path, 0, 'completed', 5 * n, False)
            if n == 3:
                self.assertIsNone(more)
                self.assertFalse(truncated)
            else:
                self.assertTrue(truncated)
                self.assertEqual((more['start_line'], more['end_line']), (11, 75))

    def test_empty_crlf_cursor_and_utf8_clamping(self):
        path = self.tmp / 'output.log'
        path.touch()
        self.assertFalse(logs.read_log_slice(path)['has_more'])
        self.assertEqual(logs.read_log_slice(path, cursor='b:1:1')['error'], 'invalid_cursor')
        path.write_bytes(b'a\r\nb\r\n')
        self.assertEqual(logs.read_log_slice(path)['content'], '1: a\n2: b')
        raw = ('字' * 7000).encode()
        path.write_bytes(raw)
        result = logs.read_log_slice(path, max_chars=500)
        self.assertLessEqual(len(result['content']), 500)
        self.assertTrue(result['partial'])
        offset, line = logs.parse_cursor(result['next_cursor'])
        self.assertEqual(line, 1)
        self.assertEqual('1: ' + raw[:offset].decode(), result['content'])
        self.assertTrue(raw[offset:].decode())
        with mock.patch.object(logs, 'MAX_SUMMARY_BYTES', 128):
            result = logs.read_log_slice(path)
        self.assertTrue(result['has_more'])
        self.assertEqual(result['content'], '1: ' + '字' * 42)

    def test_read_log_range_live_partial_line_no_cursor_drift_and_byte_cap(self):
        # Live partial line followed by subsequent append resumes cleanly at the same line without cursor drift.
        for appended, expected_total in [(b' world\n', 1), (b' world\nline2\n', 2), (b' world', 1)]:
            with self.subTest(mode='after_eof', appended=appended):
                path = self.tmp / 'live.log'
                path.write_bytes(b'hello')
                res = logs.read_log_slice(path, start_line=1, end_line=1, max_chars=4000)
                self.assertEqual(res['total_lines'], 1)
                self.assertTrue(res['partial'])
                self.assertEqual(res['next_cursor'], 'b:5:1')
                with path.open('ab') as w:
                    w.write(appended)
                cont = logs.read_log_slice(path, cursor=res['next_cursor'])
                self.assertEqual(cont['content'], appended.decode('utf-8'))
                self.assertEqual(cont['start_line'], 1)

            # Live append arriving between streamed read chunks merges cleanly without cursor drift.
            with self.subTest(mode='mid_stream', appended=appended):
                path = self.tmp / 'live-mid.log'
                path.write_bytes(b'hello')
                with path.open('rb') as raw_f:
                    calls = [0]

                    class _LiveChunkStream:
                        def read(self, size=-1):
                            calls[0] += 1
                            if calls[0] == 2:
                                with path.open('ab') as w:
                                    w.write(appended)
                            return raw_f.read(size)

                    res = logs._read_log_range(_LiveChunkStream(), 1, 1, 4000)
                self.assertEqual(res['total_lines'], expected_total)
                self.assertEqual(res['content'], '1: hello world')
                cont = logs.read_log_slice(path, cursor=res['next_cursor'])
                if expected_total == 2:
                    self.assertEqual((cont['start_line'], cont['content']), (2, 'line2\n'))
                else:
                    self.assertEqual(cont['content'], '')

        # A1-05: _read_log_range streams in <= 64 KiB read() chunks (never readline) on giant single line.
        giant_range = self.tmp / 'giant-range.log'
        giant_raw = b'R' * (256 * 1024)
        giant_range.write_bytes(giant_raw)
        real_open = logs._open_regular_log

        class _NoReadlineSpy:
            def __init__(self, inner):
                self._inner = inner

            def readline(self, *args, **kwargs):
                raise AssertionError('_read_log_range must not call readline()')

            def read(self, size=-1):
                if size < 0 or size > logs._STREAM_CHUNK_BYTES:
                    raise AssertionError(f'unbounded read({size})')
                return self._inner.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        with mock.patch.object(logs, '_open_regular_log', side_effect=lambda p: _NoReadlineSpy(real_open(p))):
            gr = logs.read_log_slice(giant_range, start_line=1, end_line=1, max_chars=40)
        self.assertEqual((gr['total_lines'], gr['partial'], gr['truncated'], gr['has_more']), (1, True, True, True))
        self.assertEqual(gr['content'], '1: ' + 'R' * 37)
        self.assertEqual(gr['next_cursor'], 'b:37:1')

        # Enforce MAX_SUMMARY_BYTES cap in range mode.
        big_single = self.tmp / 'big-single.log'
        big_single.write_bytes(('字' * 100).encode('utf-8'))
        with mock.patch.object(logs, 'MAX_SUMMARY_BYTES', 64):
            res_single = logs.read_log_slice(big_single, start_line=1, end_line=5, max_chars=4000)
        self.assertTrue(res_single['truncated'])
        self.assertTrue(res_single['has_more'])
        self.assertTrue(res_single['partial'])
        self.assertEqual(res_single['content'], '1: ' + '字' * 21)
        self.assertEqual(res_single['next_cursor'], 'b:63:1')

        big_multi = self.tmp / 'big-multi.log'
        big_multi.write_bytes(b'line1\n' + b'x' * 200 + b'\nline3\n')
        with mock.patch.object(logs, 'MAX_SUMMARY_BYTES', 32):
            res_multi = logs.read_log_slice(big_multi, start_line=1, end_line=1, max_chars=4000)
        self.assertTrue(res_multi['truncated'])
        self.assertTrue(res_multi['has_more'])
        self.assertFalse(res_multi['partial'])
        self.assertEqual(res_multi['next_cursor'], 'b:6:2')

    def test_a1_04_search_and_default_anchor_prioritize_key_lines_over_long_prefix(self):
        # 1. Search mode never drops matching line when preceding context exceeds max_chars.
        sp = self.tmp / 'search-long-ctx.log'
        sp.write_text(('A' * 5000) + '\nERROR: real failure here\nafter\n', encoding='utf-8')
        sr = logs.read_log_slice(sp, search='ERROR', context_lines=3, max_chars=200)
        self.assertEqual((sr['matches'], sr['truncated'], sr['has_more']), (1, True, True))
        self.assertIn('2: ERROR: real failure here', sr['content'])
        self.assertLessEqual(len(sr['content']), 200)

        # 2. Default mode expands symmetrically around anchor so oversized preceding lines cannot drop it.
        dp = self.tmp / 'default-long-ctx.log'
        lines = [f'pre-{i}-' + ('X' * 1500) for i in range(1, 6)] + [
            'Traceback (most recent call last):',
            'ValueError: real anchor failure',
            'after-line-1',
            'after-line-2',
        ]
        dp.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        dr = logs.read_log_slice(dp, max_chars=4000)
        self.assertIn('Traceback (most recent call last):', dr['content'])
        self.assertIn('ValueError: real anchor failure', dr['content'])
        self.assertIn('after-line-2', dr['content'])
        self.assertEqual(dr['end_line'], len(lines))
        self.assertEqual(logs.read_log_slice(dp, cursor=dr['next_cursor'])['content'], '')

    def test_read_log_slice_search_zero_matches_multi_gap_and_truncation(self):
        path = self.tmp / 'search.log'
        lines = [f'line-{i:02d} {"NEEDLE" if i in (2, 12) else "filler"}' for i in range(1, 16)]
        path.write_text('\n'.join(lines) + '\n', encoding='utf-8')

        # 0 matches without truncation.
        miss = logs.read_log_slice(path, search='DOES_NOT_EXIST', context_lines=1)
        self.assertEqual(
            (miss['total_lines'], miss['matches'], miss['content'], miss['truncated'], miss['has_more']),
            (15, 0, '', False, False),
        )

        # Non-contiguous multi-gap matches emit '---\n' separator with exact context.
        multi = logs.read_log_slice(path, search='needle', context_lines=1)
        self.assertEqual((multi['matches'], multi['truncated'], multi['has_more']), (2, False, False))
        self.assertEqual(
            multi['content'],
            '1: line-01 filler\n2: line-02 NEEDLE\n3: line-03 filler\n'
            '---\n11: line-11 filler\n12: line-12 NEEDLE\n13: line-13 filler',
        )

        # max_chars truncation stops cleanly and sets truncated=has_more=True.
        clipped = logs.read_log_slice(path, search='needle', context_lines=1, max_chars=40)
        self.assertEqual((clipped['matches'], clipped['truncated'], clipped['has_more']), (2, True, True))
        self.assertLessEqual(len(clipped['content']), 40)
        self.assertIn('1: line-01 filler', clipped['content'])

        # Single-line max_chars smaller than first matching entry still returns bounded prefix.
        tiny = logs.read_log_slice(path, search='needle', context_lines=0, max_chars=8)
        self.assertEqual((tiny['matches'], tiny['truncated'], tiny['has_more']), (2, True, True))
        self.assertEqual(tiny['content'], '2: line-')

        # MAX_SUMMARY_BYTES cap sets truncated=has_more=True for both 0-match and hit cases.
        with mock.patch.object(logs, 'MAX_SUMMARY_BYTES', 50):
            capped_miss = logs.read_log_slice(path, search='DOES_NOT_EXIST', context_lines=0)
            capped_hit = logs.read_log_slice(path, search='needle', context_lines=0)
        self.assertEqual((capped_miss['matches'], capped_miss['truncated'], capped_miss['has_more']), (0, True, True))
        self.assertEqual((capped_hit['matches'], capped_hit['truncated'], capped_hit['has_more']), (1, True, True))

    def test_streaming_large_log_bounded_reads_memory_and_chunk_boundaries(self):
        # 1. Multi-MiB log streams strictly in <= 64 KiB reads with bounded heap allocation.
        large = self.tmp / 'large.log'
        total_lines = 20000
        anchor_line = 12000
        chunks = []
        for i in range(1, total_lines + 1):
            if i == anchor_line:
                chunks.append(f'line-{i:05d} RuntimeError: boom-anchor\n')
            elif i in (5, 18000):
                chunks.append(f'line-{i:05d} SPECIAL_FIND_TOKEN\n')
            else:
                chunks.append(f'line-{i:05d} ' + ('payload-' * 12) + '\n')
        raw_bytes = ''.join(chunks).encode('utf-8')
        large.write_bytes(raw_bytes)
        self.assertGreater(len(raw_bytes), 2 * 1024 * 1024)

        max_read_arg = [0]
        real_open = logs._open_regular_log

        class _SpyStream:
            def __init__(self, inner):
                self._inner = inner

            def read(self, size=-1):
                if size < 0 or size > logs._STREAM_CHUNK_BYTES:
                    raise AssertionError(f'unbounded read({size})')
                max_read_arg[0] = max(max_read_arg[0], size)
                return self._inner.read(size)

            def fileno(self):
                return self._inner.fileno()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        def spy_open(p):
            return _SpyStream(real_open(p))

        with mock.patch.object(logs, '_open_regular_log', spy_open):
            tracemalloc.start()
            try:
                tracemalloc.reset_peak()
                sum_ok, nr_ok, trunc_ok, cnt_ok = logs.summarize_log(large, 0, 'completed', len(raw_bytes), False)
                sum_err, nr_err, trunc_err, cnt_err = logs.summarize_log(large, 1, 'failed', len(raw_bytes), False)
                default_sl = logs.read_log_slice(large)
                search_sl = logs.read_log_slice(large, search='special_find_token', context_lines=1)
                _, peak_after = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

        self.assertGreater(max_read_arg[0], 0)
        self.assertLessEqual(max_read_arg[0], logs._STREAM_CHUNK_BYTES)
        # Peak Python allocation must stay far below the >2 MiB file size (O(1) streaming).
        self.assertLess(peak_after, 1024 * 1024)
        self.assertEqual((cnt_ok, trunc_ok), (total_lines, True))
        self.assertIn('line-00001 ', sum_ok)
        self.assertIn(f'line-{total_lines:05d} ', sum_ok)
        self.assertEqual((nr_ok['start_line'], nr_ok['end_line']), (11, 130))
        self.assertEqual((cnt_err, trunc_err), (total_lines, True))
        self.assertIn('RuntimeError: boom-anchor', sum_err)
        self.assertIsNotNone(nr_err)
        self.assertEqual(default_sl['total_lines'], total_lines)
        self.assertEqual(default_sl['start_line'], anchor_line - 10)
        self.assertIn('RuntimeError: boom-anchor', default_sl['content'])
        cont = logs.read_log_slice(large, cursor=default_sl['next_cursor'], max_chars=40)
        self.assertTrue(cont['content'].startswith(f'line-{default_sl["end_line"] + 1:05d} '))
        self.assertEqual((search_sl['total_lines'], search_sl['matches'], search_sl['truncated']), (total_lines, 2, False))
        self.assertIn('---\n', search_sl['content'])
        self.assertIn('5: line-00005 SPECIAL_FIND_TOKEN', search_sl['content'])
        self.assertIn('18000: line-18000 SPECIAL_FIND_TOKEN', search_sl['content'])

        # 2. Cross-chunk boundaries: UTF-8 char, CRLF split, needle split, FAILEDX false-anchor guard, giant single line.
        cs = logs._STREAM_CHUNK_BYTES
        boundary = self.tmp / 'boundary.log'
        # Line 1: UTF-8 '字' straddles cs (bytes cs-1..cs+1), ends with \r at cs+2 and \n at cs+3.
        # Line 2: 'FAILED' ends at 2*cs, followed by 'X' -> must NOT match FAILED\b; 'NEEDLE_SPLIT' crosses 2*cs+...
        l1 = b'a' * (cs - 1) + '字'.encode('utf-8') + b'z\r\n'
        # Make a second chunk boundary inside line 2 right between 'FAILED' and 'X', and split needle across boundary.
        pad2 = cs - (len(l1) % cs) - 6
        l2 = b'b' * pad2 + b'FAILED' + b'X' + b'c' * (cs - 7) + b'SPL' + b'IT_ME\r\n'
        l3 = b'plain_final_line\n'
        boundary.write_bytes(l1 + l2 + l3)
        sum_b, _, _, cnt_b = logs.summarize_log(boundary, 1, 'failed', boundary.stat().st_size, False)
        self.assertEqual(cnt_b, 3)
        # FAILEDX must NOT be treated as an error anchor, so pivot is the last line (line 3).
        self.assertIn('plain_final_line', sum_b)
        self.assertNotIn('\ufffd', sum_b)
        sl_split = logs.read_log_slice(boundary, search='split_me', context_lines=0, max_chars=24)
        self.assertEqual((sl_split['total_lines'], sl_split['matches'], sl_split['truncated']), (3, 1, True))
        self.assertEqual(sl_split['content'], '2: ' + 'b' * 21)

        # Single 256 KiB line with zero newlines works cleanly across summarize_log / default / search.
        giant = self.tmp / 'giant-single.log'
        giant_raw = (b'HEAD_' + b'x' * (250 * 1024) + b'_MID_NEEDLE_' + b'y' * 1024 + b'_TAIL')
        giant.write_bytes(giant_raw)
        g_sum, g_nr, g_trunc, g_cnt = logs.summarize_log(giant, 0, 'completed', len(giant_raw), False)
        self.assertEqual((g_cnt, g_trunc, g_nr), (1, True, {'file': 'logs/giant-single.log', 'start_line': 1, 'end_line': 1}))
        self.assertIn('HEAD_', g_sum)
        self.assertIn('_TAIL', g_sum)
        g_def = logs.read_log_slice(giant, max_chars=60)
        self.assertEqual((g_def['total_lines'], g_def['partial'], g_def['truncated'], g_def['has_more']), (1, True, True, True))
        self.assertEqual(g_def['content'], '1: ' + giant_raw[:57].decode('ascii'))
        self.assertEqual(g_def['next_cursor'], 'b:57:1')
        g_srch = logs.read_log_slice(giant, search='mid_needle', max_chars=20)
        self.assertEqual((g_srch['total_lines'], g_srch['matches'], g_srch['truncated']), (1, 1, True))
        self.assertEqual(g_srch['content'], '1: HEAD_' + 'x' * 12)

    def test_a2_04_logs_open_regular_log_rejects_junctioned_parent_dir(self):
        secret_dir = self.tmp / 'secret-dir'
        secret_dir.mkdir()
        secret_file = secret_dir / 'leak.log'
        secret_file.write_text('TOP_SECRET_LINE\n', encoding='utf-8')
        jlogs = self.tmp / 'jlogs'
        self._mk_junction(jlogs, secret_dir)
        with self.assertRaises(ValueError):
            logs._open_regular_log(jlogs / 'leak.log')
        sl = logs.read_log_slice(jlogs / 'leak.log')
        self.assertEqual(sl.get('error'), 'log_unavailable')
        self.assertNotIn('TOP_SECRET_LINE', str(sl))
        summary, next_read, truncated, readable = logs.summarize_log(
            jlogs / 'leak.log', 0, 'completed', secret_file.stat().st_size, False,
        )
        self.assertEqual((summary, next_read, truncated, readable), ('', None, False, 0))

    def test_f21_cursor_mode_bounds_excessive_max_chars(self):
        path = self.tmp / 'cursor_cap.log'
        path.write_bytes(b'hello world\n')
        real_open = logs._open_regular_log
        read_sizes: list[int] = []

        class _SpyFile:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

            def fileno(self):
                return self._inner.fileno()

            def seek(self, pos):
                return self._inner.seek(pos)

            def read(self, n=-1):
                read_sizes.append(n)
                return self._inner.read(n)

        with mock.patch.object(logs, '_open_regular_log', side_effect=lambda p: _SpyFile(real_open(p))):
            res = logs.read_log_slice(path, cursor='b:0:1', max_chars=10**12)
        self.assertEqual(res['content'], 'hello world\n')
        self.assertEqual(read_sizes, [logs.MAX_SUMMARY_BYTES])


class TestStartupRegistryHelpers(IsolatedBusTestCase):
    def test_winreg_helpers_roundtrip_and_missing_handling(self):
        store: dict[str, tuple[object, int]] = {}
        fake_key = mock.MagicMock()
        fake_key.__enter__.return_value = fake_key

        def query(_k, name):
            if name not in store:
                raise FileNotFoundError(name)
            return store[name]

        def set_val(_k, name, _res, typ, val):
            store[name] = (val, typ)

        def del_val(_k, name):
            if name not in store:
                raise FileNotFoundError(name)
            del store[name]

        hkcu = object()
        fake_winreg = types.SimpleNamespace(
            HKEY_CURRENT_USER=hkcu,
            KEY_READ=1,
            KEY_SET_VALUE=2,
            REG_SZ=1,
            OpenKey=mock.Mock(return_value=fake_key),
            CreateKeyEx=mock.Mock(return_value=fake_key),
            QueryValueEx=mock.Mock(side_effect=query),
            SetValueEx=mock.Mock(side_effect=set_val),
            DeleteValue=mock.Mock(side_effect=del_val),
        )
        with (
            mock.patch.object(startup, 'winreg', fake_winreg),
            mock.patch.object(startup, '_read_startup_reg', self.real_read_startup_reg),
            mock.patch.object(startup, '_write_startup_reg', self.real_write_startup_reg),
            mock.patch.object(startup, '_delete_startup_reg', self.real_delete_startup_reg),
        ):
            self.assertEqual(startup._read_startup_reg(), (None, None))
            self.assertFalse(startup._delete_startup_reg())
            cmd = r'"C:\py\pythonw.exe" -I -B -X utf8 "E:\app\gemini_bus\run.py" start'
            startup._write_startup_reg(cmd)
            fake_winreg.CreateKeyEx.assert_called_once_with(hkcu, startup.STARTUP_REG_PATH, 0, 2)
            self.assertEqual(startup._read_startup_reg(), (cmd, 1))
            self.assertTrue(startup._delete_startup_reg())
            self.assertEqual(startup._read_startup_reg(), (None, None))
            self.assertFalse(startup._delete_startup_reg())
