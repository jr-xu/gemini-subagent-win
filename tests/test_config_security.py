"""Isolated Windows config security, ACL, path pinning, startup, shims and log unit tests."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import ctypes
from ctypes import wintypes
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gemini_bus.cli as cli
import gemini_bus.config as cfg_mod
import gemini_bus.db as db_mod
import gemini_bus.executor as exec_mod
import gemini_bus.logs as logs_mod
import gemini_bus.shims as shims_mod
import gemini_bus.startup as startup_mod
import gemini_bus.worker as worker_mod

from tests._helpers import CMD, PS5, IsolatedBusTestCase, init_git_dir

_REAL_READ_REGISTRY_PATH = cfg_mod.read_registry_path


class TestConfigSecurity(IsolatedBusTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(cfg_mod._py_version_cache.clear)
        self.proj_a = self.tmp / 'proj_a'
        self.proj_b = self.tmp / 'proj_b'
        for d in (self.proj_a, self.proj_b):
            d.mkdir()
        (self.proj_a / 'README.md').write_text('# Alpha\n', encoding='utf-8')
        (self.proj_b / 'README.md').write_text('# Beta\n', encoding='utf-8')
        # Keep these independent workspaces even when the temp tree is inside a Git checkout.
        init_git_dir(self.proj_a)
        init_git_dir(self.proj_b)

    def _new_worker(self):
        worker = worker_mod.BusWorker()
        self.addCleanup(worker.db.close)
        return worker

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

    def _ingest(self, bw, name, **payload):
        path = self.bus / 'in' / f'{name}.json'
        cfg_mod.atomic_write(path, {'cwd': str(self.proj_a), **payload})
        self.assertTrue(bw._ingest_request(self.bus, path))
        return bw.db.get(name)

    def _cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = cli.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    @contextlib.contextmanager
    def _dacl(self, aces):
        """Feed native SDDL descriptors to the real GetAclInformation/GetAce implementation."""
        api = cfg_mod._win_dll('advapi32')
        original = api.GetNamedSecurityInfoW

        def get_info(path, kind, flags, owner, group, dacl, sacl, sd):
            if flags != 4:
                return original(path, kind, flags, owner, group, dacl, sacl, sd)
            self.assertEqual(kind, 1)
            text = aces(Path(path)) if callable(aces) else aces
            if text is None:
                return 0  # NULL DACL
            if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW('D:' + text, 1, sd, None):
                raise ctypes.WinError(ctypes.get_last_error())
            present, defaulted = wintypes.BOOL(), wintypes.BOOL()
            self.assertTrue(api.GetSecurityDescriptorDacl(
                sd._obj, ctypes.byref(present), dacl, ctypes.byref(defaulted),
            ))
            return 0

        with mock.patch.object(api, 'GetNamedSecurityInfoW', side_effect=get_info):
            yield

    def test_acl_uses_real_identity_and_localized_principals_for_delete_grants(self):
        aces = ('(A;;SD;;;BU)(A;;SD;;;S-1-5-21-2)(A;;FA;;;S-1-5-21-3)'
                '(A;;FA;;;S-1-5-21-1)(A;;FA;;;BA)(A;;FA;;;OW)(A;;FA;;;CO)(A;;FA;;;SY)')
        names = [(r'BUILTIN', 'Users'), ('SPOOF', 'Users'), ('', 'Users')]

        def lookup(system, ptr, name, size, domain, domain_size, use):
            domain.value, name.value = names.pop(0)
            return True

        with (
            mock.patch.dict(os.environ, USERNAME='Users', USERDOMAIN='BUILTIN', COMPUTERNAME='SPOOF'),
            mock.patch.object(cfg_mod, '_win32_user_identity', return_value=('REAL\\Alice', 'S-1-5-21-1')),
            mock.patch.object(cfg_mod, '_file_owner_sid_win32', return_value=('S-1-5-21-1', '')),
            self._dacl(aces),
            mock.patch.object(cfg_mod._win_dll('advapi32'), 'LookupAccountSidW', side_effect=lookup),
        ):
            report, explicit = cfg_mod._inspect_dir_acl(self.state)
        self.assertFalse(report['ok'])
        self.assertEqual(explicit, ['BUILTIN\\Users', 'SPOOF\\Users', 'Users'])

    def test_trusted_installer_only_privileged_for_write_checks(self):
        sid = cfg_mod._TRUSTED_INSTALLER_SID
        pyw = self.proj_a / 'pythonw.exe'
        pyw.touch()
        pkg = self.app / 'gemini_bus'
        pkg.mkdir()
        (pkg / 'run.py').touch()
        with (
            self._dacl(f'(A;;FA;;;{sid})'),
            mock.patch.object(cfg_mod, '_file_owner_sid_win32', return_value=(sid, '')),
            mock.patch.object(cfg_mod, '_lookup_sid_principal', return_value=r'Dienst\Installateur'),
            mock.patch.object(subprocess, 'run') as run,
        ):
            self.assertTrue(self.real_check_startup_pythonw_acl(pyw)['ok'])
            self.assertTrue(cfg_mod.check_app_root_acl(self.app)['ok'])
            run.assert_not_called()
            for directory in (self.state, self.bus):
                self.assertEqual(cfg_mod._inspect_dir_acl(directory)[1], [r'Dienst\Installateur'])

    def test_native_dacl_masks_and_unmapped_sid(self):
        sid = 'S-1-5-21-111-222-333-9999'
        for mask in (0x02000000, 0x100, 0x10, 0x01000000, 0x001201bf, 0x40000000, 0x40, 0x10000000):
            with (
                self.subTest(mask=mask),
                self._dacl(f'(D;;FA;;;WD)(A;;0x{mask:x};;;{sid})'),
                mock.patch.object(cfg_mod._win_dll('advapi32'), 'LookupAccountSidW', return_value=False),
            ):
                issues, explicit = cfg_mod._inspect_path_dacl(self.app, check_read=False)
                self.assertEqual(list(explicit.values()), [sid])
                self.assertEqual(len(issues), 1)
                for part in (str(self.app), '写', sid, f'0x{mask:08X}'):
                    self.assertIn(part, issues[0])
        for mask in (1, 8, 0x20, 0x80, 0x20000, 0x80000000, 0x20000000):
            with self.subTest(read=mask), self._dacl(f'(A;ID;0x{mask:x};;;WD)'):
                self.assertEqual(cfg_mod._inspect_path_dacl(self.state, check_read=False), ([], {}))
                warnings, explicit = cfg_mod._inspect_path_dacl(self.state, check_read=True)
                self.assertIn('读', warnings[0])
                self.assertFalse(explicit)

    def test_native_dacl_fails_closed(self):
        api = cfg_mod._win_dll('advapi32')
        with self._dacl(None):
            self.assertIn('NULL DACL', cfg_mod._inspect_path_dacl(self.app, check_read=False)[0][0])
        for fn, result in (('GetNamedSecurityInfoW', 5), ('GetAclInformation', 0), ('GetAce', 0),
                           ('ConvertSidToStringSidW', 0)):
            with self.subTest(fn=fn), self._dacl('(A;;FA;;;WD)'), mock.patch.object(api, fn, return_value=result):
                self.assertIn(fn, cfg_mod._inspect_path_dacl(self.app, check_read=False)[0][0])
        for kind in (4, 5, 9, 11, 255):
            ace = cfg_mod._ACE_HEADER(kind, 0, 4)
            with self.subTest(kind=kind), mock.patch.object(cfg_mod, '_read_dacl_aces_win32', return_value=[(ace, 0)]):
                self.assertIn('ACE', cfg_mod._inspect_path_dacl(self.app, check_read=False)[0][0])

    def test_drive_root_add_directory_and_inherit_only_apply_only_to_ancestors(self):
        root = Path(self.app.anchor)
        for mask in (4, 2, 0x44, 0x40000):
            def aces(path):
                if path == root:
                    return f'(A;;0x{mask:x};;;AU)(A;OICIIO;0x1301bf;;;AU)'
                return '(A;;FA;;;BA)'

            with self.subTest(mask=mask), self._dacl(aces), mock.patch.object(cfg_mod, '_check_owner_sid'):
                reports = cfg_mod._check_ancestor_dirs_write_acl(self.app)
                self.assertEqual(bool(reports), mask != 4, reports)
                self.assertTrue(cfg_mod._inspect_path_dacl(root, check_read=False)[0])
        with self._dacl('(A;;0x4;;;AU)'), mock.patch.object(cfg_mod, '_check_owner_sid'):
            self.assertIn(str(self.tmp), [c['path'] for c in cfg_mod._check_ancestor_dirs_write_acl(self.app)])

    def test_owner_sid_required_even_with_clean_dacl(self):
        pyw = self.proj_a / 'pythonw.exe'
        pyw.touch()
        current = 'S-1-5-21-1'
        self.enterContext(mock.patch.object(cfg_mod, '_win32_user_identity', return_value=('DOMAIN\\Me', current)))
        self.enterContext(mock.patch.object(cfg_mod, '_inspect_path_dacl', return_value=([], {})))
        owner = self.enterContext(mock.patch.object(cfg_mod, '_file_owner_sid_win32'))
        for sid in (current, 'S-1-5-18', 'S-1-5-32-544', cfg_mod._TRUSTED_INSTALLER_SID):
            with self.subTest(sid=sid):
                owner.return_value = (sid, '')
                private = sid != cfg_mod._TRUSTED_INSTALLER_SID
                self.assertEqual(cfg_mod.check_dir_acl(self.state)['ok'], private)
                self.assertEqual(cfg_mod.check_file_acl_private(pyw)['ok'], private)
                self.assertTrue(self.real_check_startup_pythonw_acl(pyw)['ok'])

        for result in (('S-1-5-21-2', ''), ('', ''), ('', 'access denied')):
            with self.subTest(result=result):
                owner.return_value = result
                for report in (cfg_mod.check_dir_acl(self.state), cfg_mod.check_dir_acl(self.app, check_read=False),
                               cfg_mod._check_file_write_acl(pyw)):
                    self.assertFalse(report['ok'], report)
                    self.assertIn(result[0] or result[1] or 'SID', '\n'.join(report['warnings']))
        owner.return_value = ('S-1-5-21-2', '')
        with mock.patch.object(cfg_mod, '_tighten_dir_acl', return_value='') as tighten:
            report = cfg_mod.ensure_private_dir_acl(self.state)
        tighten.assert_called_once()
        self.assertFalse(report['ok'], report)
        self.assertFalse(report['tightened'])

    def test_version_dll_initialized_once_across_threads(self):
        barrier = threading.Barrier(8)

        def load():
            barrier.wait(timeout=5)
            return cfg_mod._win_dll('version')

        def make_dll(*args, **kwargs):
            time.sleep(0.02)
            return mock.Mock()

        with (
            mock.patch.object(cfg_mod, '_dlls', {}),
            mock.patch.object(ctypes, 'WinDLL', side_effect=make_dll) as loader,
            ThreadPoolExecutor(max_workers=8) as pool,
        ):
            futures = [pool.submit(load) for _ in range(8)]
            results = [f.result(timeout=5) for f in futures]
            loader.assert_called_once_with('version', use_last_error=True)
            self.assertTrue(all(dll is results[0] for dll in results))
            self.assertIs(results[0].VerQueryValueW.restype, wintypes.BOOL)

    def test_f02_acl_flags_broad_writes(self):
        # Real icacls.exe round-trip on an isolated temp directory
        icacls = Path(CMD).with_name('icacls.exe')
        acl_dir = self.tmp / 'real_acl_dir'
        acl_dir.mkdir()
        grant = subprocess.run(
            [str(icacls), str(acl_dir), '/grant', '*S-1-1-0:(OI)(CI)M'],
            capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(grant.returncode, 0, grant.stderr)
        before = cfg_mod.check_dir_acl(acl_dir)
        self.assertFalse(before['ok'], before)
        tightened = cfg_mod.ensure_private_dir_acl(acl_dir)
        self.assertTrue(tightened['ok'], tightened)
        self.assertTrue(tightened['tightened'], tightened)
        self.assertTrue(cfg_mod.check_dir_acl(acl_dir)['ok'])

    def test_state_file_explicit_read_grants_are_detected_and_removed(self):
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.state)['ok'])
        icacls = Path(CMD).with_name('icacls.exe')
        files = [self.state / name for name in (
            'config.json', 'bus.db', 'bus.db-wal', 'worker.lock', 'worker.log.1', 'helper_compile.lock',
            'state.json', 'dock_uia_helper_test.sha256', 'tmp/script.py',
        )]
        (self.state / 'tmp').mkdir()
        for path in files:
            path.touch()
            subprocess.run([str(icacls), str(path), '/grant', '*S-1-1-0:R'], check=True,
                           capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        for report in (cfg_mod.check_dir_acl(self.state), cfg_mod.check_dir_acl(self.state, check_read=True)):
            self.assertFalse(report['ok'], report)
            for path in files:
                self.assertIn(str(path), '\n'.join(report['warnings']))
                self.assertIn(str(path), report['remediation'])
        self.assertTrue(cfg_mod.check_dir_acl(self.state, check_read=False)['ok'])
        result = cfg_mod.ensure_private_dir_acl(self.state)
        self.assertTrue(result['ok'] and result['tightened'], result)
        self.assertTrue(cfg_mod.check_dir_acl(self.state)['ok'])
        self.assertFalse(cfg_mod.ensure_private_dir_acl(self.state)['tightened'])

    def test_bus_files_and_no_icacls_fallback(self):
        for name in ('in', 'out', 'logs'):
            (self.bus / name).mkdir()
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.bus)['ok'])
        paths = [self.bus / name for name in ('state.json', 'in/task.json', 'out/task.json', 'logs/task.log')]
        for path in paths:
            path.touch()
            subprocess.run([str(Path(CMD).with_name('icacls.exe')), str(path), '/grant', '*S-1-1-0:R'],
                           capture_output=True, check=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        report = cfg_mod.check_dir_acl(self.bus)
        for path in paths:
            self.assertIn(str(path), '\n'.join(report['warnings']))
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.bus)['tightened'])
        self.assertTrue(cfg_mod.check_dir_acl(self.bus)['ok'])
        subprocess.run([str(Path(CMD).with_name('icacls.exe')), str(self.bus), '/grant', '*S-1-1-0:R'],
                       capture_output=True, check=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        with (
            mock.patch.object(cfg_mod, '_system32_exe', return_value=None),
            mock.patch.object(cfg_mod, '_set_private_dir_dacl_win32', wraps=cfg_mod._set_private_dir_dacl_win32) as fix,
        ):
            result = cfg_mod.ensure_private_dir_acl(self.bus)
            fix.assert_any_call(self.bus, cfg_mod._win32_user_identity()[1])
            self.assertTrue(result['ok'] and result['tightened'], result)

    def test_private_file_scan_scope_and_directory_shadow(self):
        with mock.patch.object(cfg_mod, '_inspect_state_files') as scan:
            cfg_mod.check_dir_acl(self.app)
            cfg_mod.check_dir_acl(self.bus, check_read=False)
            scan.assert_not_called()
        for name in ('tmp', 'dock', 'quarantined-in'):
            (self.state / name).mkdir()
        with mock.patch.object(cfg_mod, '_inspect_path_dacl', return_value=([], {})):
            self.assertTrue(cfg_mod.check_dir_acl(self.state)['ok'])
            cfg_mod.CONFIG_FILE.mkdir()
            self.assertIn(str(cfg_mod.CONFIG_FILE), '\n'.join(cfg_mod.check_dir_acl(self.state)['warnings']))

    def test_f09_state_file_errors_do_not_skip_later_repairs(self):
        for name in ('config.json', 'bus.db', 'worker.log', 'worker.pid', 'worker.lock'):
            (self.state / name).touch()
        lstat = Path.lstat

        def stat_file(path):
            if path == self.state / 'config.json':
                raise OSError('stat failed')
            return lstat(path)

        def inspect(path, *, check_read):
            if path.name == 'bus.db':
                raise OSError('inspection failed')
            return ([f'{path}: unsafe'], {})

        def tighten(path, st):
            if path.name == 'worker.log':
                raise OSError('busy')
            return ''

        with (
            mock.patch.object(Path, 'lstat', stat_file),
            mock.patch.object(cfg_mod, '_check_owner_sid'),
            mock.patch.object(cfg_mod, '_inspect_path_dacl', side_effect=inspect),
            mock.patch.object(cfg_mod, '_tighten_state_file_acl', side_effect=tighten) as update,
        ):
            result = cfg_mod._inspect_state_files(self.state, tighten=True)
        self.assertFalse(result['ok'])
        self.assertTrue(result['tightened'])
        self.assertCountEqual([c.args[0].name for c in update.call_args_list], ['worker.log', 'worker.pid', 'worker.lock'])
        failures = result['tightening_failures']
        self.assertEqual(len(failures), 3)
        for name, error in (('config.json', 'stat failed'), ('bus.db', 'inspection failed'), ('worker.log', 'busy')):
            self.assertTrue(any(name in w and error in w and w in result['warnings'] for w in failures), failures)

    def test_f09_state_file_handle_errors_and_disappearance(self):
        path = self.state / 'worker.log'
        path.touch()
        original = path.lstat()
        kernel = mock.Mock()
        with mock.patch.object(cfg_mod, '_win_dll', return_value=kernel):
            kernel.CreateFileW.return_value = wintypes.HANDLE(-1).value
            for code in (2, 3, 32):
                with self.subTest(code=code), mock.patch.object(ctypes, 'get_last_error', return_value=code):
                    failure = cfg_mod._tighten_state_file_acl(path, original)
                    if code == 32:
                        self.assertIn('32', failure)
                    else:
                        self.assertEqual(failure, '')
            kernel.CloseHandle.assert_not_called()
            kernel.CreateFileW.return_value = 42
            for error, expected in ((FileNotFoundError('gone'), ''), (OSError('busy'), 'busy')):
                with mock.patch.object(Path, 'lstat', side_effect=error):
                    self.assertEqual(cfg_mod._tighten_state_file_acl(path, original), expected)
            self.assertEqual(kernel.CloseHandle.call_args_list, [mock.call(42), mock.call(42)])

    def test_f09_acl_recheck_keeps_directory_and_file_failures_once(self):
        path = self.state / 'worker.log'
        path.touch()
        (self.state / 'worker.pid').touch()
        with (
            mock.patch.object(cfg_mod, '_inspect_path_dacl', return_value=(['unsafe'], {})),
            mock.patch.object(cfg_mod, '_tighten_dir_acl', return_value='directory busy'),
            mock.patch.object(cfg_mod, '_tighten_state_file_acl', side_effect=lambda p, st: {
                'worker.log': 'file busy', 'worker.pid': 'pid busy',
            }.get(p.name, '')),
            mock.patch.object(cfg_mod, 'check_dir_acl', return_value={
                'ok': False, 'warnings': [f'{path}: 收紧权限失败: file busy'],
            }),
        ):
            report = cfg_mod.ensure_private_dir_acl(self.state)
        self.assertFalse(report['ok'] or report['tightened'])
        self.assertEqual(sum('directory busy' in w for w in report['warnings']), 1)
        self.assertEqual(sum('file busy' in w for w in report['warnings']), 1)
        self.assertTrue(any('worker.pid' in w and 'pid busy' in w for w in report['warnings']))

    def test_state_file_junction_is_never_repaired(self):
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.state)['ok'])
        self._mk_junction(cfg_mod.CONFIG_FILE, self.proj_b)
        with mock.patch.object(cfg_mod, '_set_private_dir_dacl_win32') as update:
            for report in (cfg_mod.check_dir_acl(self.state), cfg_mod.ensure_private_dir_acl(self.state)):
                self.assertFalse(report['ok'], report)
                self.assertIn(str(cfg_mod.CONFIG_FILE), '\n'.join(report['warnings']))
            update.assert_not_called()

    def test_f02_private_acl_fast_path_checks_subdirs_and_files_without_lock(self):
        sub = self.state / 'tmp'
        sub.mkdir()
        private = {'ok': True, 'path': str(self.state), 'warnings': [], 'remediation': ''}
        with (
            mock.patch.object(cfg_mod, '_inspect_dir_acl', return_value=(private, [])) as inspect,
            mock.patch.object(cfg_mod, '_inspect_state_files', return_value={'ok': True}) as files,
            mock.patch.object(cfg_mod, 'single_instance_lock') as lock,
        ):
            self.assertEqual(cfg_mod.ensure_private_dir_acl(self.state), {**private, 'tightened': False})
        self.assertEqual(inspect.call_args_list, [mock.call(d, check_read=True) for d in (self.state, sub)])
        files.assert_called_once_with(self.state, tighten=False)
        lock.assert_not_called()

    def test_f02_acl_lock_failure_refuses_all_repairs(self):
        lock_path = self.state / 'helper_compile.lock'
        for error in (cfg_mod.BusBusy, OSError, ValueError):
            with (
                self.subTest(error=error),
                mock.patch.object(cfg_mod, '_inspect_dir_acl', return_value=({'ok': False}, [])),
                mock.patch.object(cfg_mod, '_inspect_state_files', return_value={'ok': False}) as files,
                mock.patch.object(cfg_mod, 'single_instance_lock') as lock,
                mock.patch.object(cfg_mod, '_tighten_dir_acl') as tighten,
                mock.patch.object(cfg_mod, 'purge_helper_cache_files') as purge,
            ):
                lock.return_value.__enter__.side_effect = error('unavailable')
                result = cfg_mod.ensure_private_dir_acl(self.state)
                self.assertFalse(result['ok'] or result['tightened'])
                self.assertEqual((result['path'], result['remediation']), (str(self.state), ''))
                self.assertIn(str(lock_path), result['warnings'][0])
                lock.assert_called_once_with(lock_path, exclusive=True, retry_timeout=5.0)
                files.assert_called_once_with(self.state, tighten=False)
                tighten.assert_not_called()
                purge.assert_not_called()

    def test_f02_acl_repaired_while_waiting_keeps_new_cache(self):
        cache = self.state / 'dock_uia_helper_example.exe'
        with (
            mock.patch.object(cfg_mod, '_inspect_path_dacl') as inspect,
            mock.patch.object(cfg_mod, 'single_instance_lock') as lock,
            mock.patch.object(cfg_mod, '_tighten_dir_acl') as tighten,
        ):
            inspect.return_value = (['unsafe'], {})

            def repaired(*_):
                inspect.return_value = ([], {})
                cache.touch()

            lock.return_value.__enter__.side_effect = repaired
            result = cfg_mod.ensure_private_dir_acl(self.state)
            self.assertTrue(result['ok'], result)
            self.assertFalse(result['tightened'])
            tighten.assert_not_called()
            self.assertTrue(cache.is_file())

    def test_f02_acl_tightens_and_rechecks(self):
        real = cfg_mod.check_dir_acl(self.state)
        self.assertEqual(real['path'], str(self.state))
        self.assertIsInstance(real['ok'], bool)
        self.assertIsInstance(real['warnings'], list)
        self.assertIn(str(self.state), real['remediation'])
        for clean in (True, False):
            unsafe = (['unsafe'], {'everyone': 'Everyone'})
            reports = iter([unsafe, unsafe, ([], {}) if clean else unsafe])

            def inspect(path, *, check_read):
                return next(reports) if path == self.state else ([], {})

            with (
                self.subTest(clean=clean),
                mock.patch.object(cfg_mod, '_inspect_path_dacl', side_effect=inspect),
                mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)) as run,
            ):
                result = cfg_mod.ensure_private_dir_acl(self.state)
            run.assert_called_once()
            tighten = run.call_args.args[0]
            self.assertEqual(tighten[:5], [str(Path(CMD).with_name('icacls.exe')), str(self.state),
                                           '/inheritance:r', '/remove:g', 'Everyone'])
            self.assertIn('/grant:r', tighten)
            self.assertEqual(result['ok'], clean)
            self.assertEqual(result['tightened'], clean)

    def test_acl_directory_pinned_during_check_and_update(self):
        moved = self.tmp / 'moved'
        lock_path = self.state / 'helper_compile.lock'
        unsafe = (['unsafe'], {'everyone': 'Everyone'})
        reports = iter([unsafe, unsafe, ([], {})])

        def inspect(path, *, check_read):
            return next(reports) if path == self.state else ([], {})

        def assert_locked(target):
            self.assertEqual(target, self.state)
            with self.assertRaises(cfg_mod.BusBusy), cfg_mod.single_instance_lock(lock_path, exclusive=False):
                self.fail('Shared helper access during ACL repair')

        def tighten(directory, explicit, icacls):
            assert_locked(directory)
            with self.assertRaises(PermissionError):
                directory.rename(moved)
            return ''

        with (
            mock.patch.object(cfg_mod, '_inspect_path_dacl', side_effect=inspect),
            mock.patch.object(cfg_mod, '_tighten_dir_acl', side_effect=tighten) as update,
            mock.patch.object(cfg_mod, 'purge_helper_cache_files', side_effect=assert_locked) as purge,
        ):
            self.assertTrue(cfg_mod.ensure_private_dir_acl(self.state)['tightened'])
            update.assert_called_once()
            purge.assert_called_once_with(self.state)
        self.state.rename(moved)
        moved.rename(self.state)
        self._mk_junction(self.state / 'tmp', self.proj_b)
        with (
            mock.patch.object(cfg_mod, '_inspect_path_dacl', return_value=([], {})),
            mock.patch.object(cfg_mod, '_tighten_dir_acl') as update,
        ):
            self.assertFalse(cfg_mod.ensure_private_dir_acl(self.state)['ok'])
            update.assert_not_called()

    def test_host_path_checks_both_project_components_and_resolved_location(self):
        scripts = self.proj_a / '.venv/Scripts'
        other = self.proj_a / 'venv/Scripts'
        node = self.proj_a / 'node_modules/.bin'
        for directory in (scripts, other, node):
            directory.mkdir(parents=True)

        def paths():
            return cfg_mod.build_host_env(self.proj_a, registry_path=[])['PATH'].split(os.pathsep)

        self.assertEqual(paths()[:3], list(map(str, (scripts, other, node))))
        original = scripts.parent.with_name('original')
        scripts.parent.rename(original)
        self._mk_junction(scripts.parent, original)
        node.rmdir()
        self._mk_junction(node, self.proj_b)
        entries = paths()
        self.assertNotIn(str(scripts), entries)
        self.assertNotIn(str(node), entries)
        self.assertEqual(entries[0], str(other))
        resolve = Path.resolve

        def redirected(path, *, strict=False):
            return self.proj_b if path == other else resolve(path, strict=strict)

        with mock.patch.object(Path, 'resolve', redirected):
            self.assertNotIn(str(other), paths())
        other.rmdir()
        other.touch()
        self.assertNotIn(str(other), paths())

    def test_f06_tool_resolution_ignores_project_and_request_decoys(self):
        bins = [self.proj_a, self.proj_a / 'node_modules/.bin', self.proj_a / '.venv/Scripts']
        for directory in [*bins, self.proj_b]:
            directory.mkdir(parents=True, exist_ok=True)
            for name in ('pwsh.cmd', 'pwsh.exe', 'node.cmd', 'node.exe', 'cmd.exe'):
                (directory / name).touch()
        row = {
            'kind': 'cmd', 'cmd': 'echo ok', 'cwd': str(self.proj_a),
            'env_json': json.dumps({'PATH': str(self.proj_b), 'COMSPEC': str(self.proj_b / 'cmd.exe')}),
        }
        search = os.pathsep.join([os.curdir, *map(str, bins)])
        with (
            contextlib.chdir(self.proj_a),
            mock.patch.dict(os.environ, {'PATH': search, 'ProgramFiles': str(self.tmp), 'NVM_SYMLINK': ''}),
        ):
            tools = cfg_mod.detect_tools(registry_path=[])
            self.assertNotIn('node', tools)
            self.assertNotIn('pwsh', tools)
            argv, _ = exec_mod.build_argv(dict(row, shell='cmd'), None, registry_path=[])
            self.assertEqual(Path(argv[0]), Path(CMD))
            argv, _ = exec_mod.build_argv(row, None, registry_path=[])
            self.assertEqual(Path(argv[0]), Path(PS5))
            node = dict(row, kind='script', engine='node')
            with self.assertRaises(FileNotFoundError):
                exec_mod._resolve_trusted_node(bins, self.proj_a)
            with self.assertRaises(FileNotFoundError):
                exec_mod.build_argv(node, self.tmp / 'script.js', registry_path=[])
            trusted = self.tmp / 'trusted'
            trusted.mkdir()
            for name in ('node.exe', 'pwsh.exe'):
                (trusted / name).touch()
            os.environ['PATH'] += os.pathsep + str(trusted)
            self.assertEqual(Path(exec_mod._resolve_trusted_node([*bins, trusted], self.proj_a)), trusted / 'node.exe')
            argv, _ = exec_mod.build_argv(node, self.tmp / 'script.js', registry_path=[])
            self.assertEqual(Path(argv[0]), trusted / 'node.exe')
            argv, _ = exec_mod.build_argv(row, None, registry_path=[])
            self.assertEqual(Path(argv[0]), trusted / 'pwsh.exe')

    def test_f06_venv_python_rejects_junction(self):
        venv = self.proj_a / '.venv'
        (venv / 'Scripts').mkdir(parents=True)
        py = venv / 'Scripts/python.exe'
        py.touch()
        row = {'kind': 'script', 'engine': 'python', 'cwd': str(self.proj_a)}
        script = self.proj_a / 'task.py'
        self.assertEqual(exec_mod._project_python(self.proj_a, self.proj_a.resolve()), py)
        argv, _ = exec_mod.build_argv(row, script, registry_path=[])
        self.assertEqual(Path(argv[0]), py)
        target = self.proj_a / 'real_venv'
        venv.rename(target)
        self._mk_junction(venv, target)
        argv, _ = exec_mod.build_argv(row, script, registry_path=[])
        self.assertEqual(Path(argv[0]), Path(cfg_mod.discover_python()))

    def test_denied_program_roots_survive_missing_or_relative_environment(self):
        drive = Path(cfg_mod._windows_dir().anchor)
        defaults = [drive / name for name in ('Program Files', 'Program Files (x86)', 'ProgramData')]
        keys = ('ProgramFiles', 'ProgramFiles(x86)', 'ProgramData')
        with mock.patch.dict(os.environ):
            for key in keys:
                os.environ.pop(key, None)
            self.assertTrue(set(defaults).issubset(cfg_mod._denied_roots()))
            os.environ.update(dict.fromkeys(keys, 'relative'))
            roots = cfg_mod._denied_roots()
            self.assertTrue(set(defaults).issubset(roots))
            self.assertNotIn(Path('relative').resolve(), roots)
            os.environ.update(ProgramFiles='\\\\?\\' + str(self.proj_a), ProgramData=str(self.proj_a))
            self.assertEqual(cfg_mod._denied_roots().count(self.proj_a), 1)

    def test_f07_validate_cwd_rejects_unsafe_paths_and_junction_to_state(self):
        link = self.proj_a / 'redirect'
        self._mk_junction(link, self.state)
        cfg = cfg_mod.normalize_config()
        self.assertEqual(cfg_mod.validate_cwd(str(self.proj_a), cfg), (self.proj_a, ''))
        for raw in (r'\\?\C:\Windows\System32', r'\\?\UNC\server\share\dir', r'\\server\share\dir',
                    r'\\?\Volume{00000000-0000-0000-0000-000000000000}\dir', 'C:\\', str(link)):
            with self.subTest(raw=raw):
                cwd, error = cfg_mod.validate_cwd(raw, cfg)
                self.assertIsNone(cwd)
                self.assertTrue(error)

    def test_f08_git_exclude_rejects_unsafe_gitdir_and_invalid_metadata(self):
        project = self.tmp / 'worktree'
        project.mkdir()
        init_git_dir(self.state)
        for dest in (r'\\server\share\.git', self.state / '.git'):
            with self.subTest(dest=dest):
                (project / '.git').write_text(f'gitdir: {dest}\n', encoding='utf-8')
                self.assertFalse(shims_mod.add_git_exclude(project))
        self.assertFalse((self.state / '.git/info/exclude').exists())

        git = self.proj_a / '.git'
        exclude = git / 'info/exclude'
        for name in ('HEAD', 'objects'):
            with self.subTest(missing=name):
                saved = (git / name).rename(git / 'saved')
                self.assertFalse(shims_mod.add_git_exclude(self.proj_a))
                self.assertFalse(exclude.exists())
                saved.rename(git / name)
        oversized = b'x' * (256 * 1024 + 1)
        exclude.write_bytes(oversized)
        self.assertFalse(shims_mod.add_git_exclude(self.proj_a))
        self.assertEqual(exclude.read_bytes(), oversized)

    def test_f13_shared_probe_and_retrying_exclusive_worker(self):
        meta = {'pid': os.getpid()}
        cfg_mod.atomic_write(cfg_mod.PID_FILE, meta)
        with cfg_mod.single_instance_lock(exclusive=True):
            self.assertEqual(cfg_mod.worker_is_alive(), (True, meta))
        cfg_mod.PID_FILE.unlink()
        ready = threading.Event()
        release = threading.Event()

        def probe():
            with cfg_mod.single_instance_lock(exclusive=False):
                ready.set()
                release.wait(2)

        def release_probe(delay):
            release.set()
            time.sleep(delay)

        with ThreadPoolExecutor(max_workers=1) as pool:
            held = pool.submit(probe)
            self.assertTrue(ready.wait(2))
            try:
                self.assertEqual(cfg_mod.worker_is_alive(), (False, {}))
                # Release the probe on the first actual lock contention.
                with mock.patch.object(cfg_mod, 'time', wraps=time) as clock:
                    clock.sleep.side_effect = release_probe
                    with cfg_mod.single_instance_lock(exclusive=True, retry_timeout=1.0):
                        self.assertTrue(release.is_set())
            finally:
                release.set()
                held.result()
        self.assertEqual(cfg_mod.worker_is_alive(), (False, {}))

    def test_f14_config_retries_sharing_violations_and_recovers_at_same_mtime(self):
        bw = self._new_worker()
        bw._reload_channels()
        good_mtime = bw._cfg_signature[0]
        busy = PermissionError('sharing violation')
        busy.winerror = 32
        with (
            mock.patch.object(cfg_mod, 'load_json', side_effect=[busy, busy, {'max_workers': 3}]) as read,
            mock.patch.object(cfg_mod, 'time', wraps=time) as clock,
        ):
            clock.sleep.side_effect = lambda _: None
            self.assertEqual(cfg_mod.load_config()['max_workers'], 3)
            self.assertEqual(read.call_count, 3)

        path = cfg_mod.CONFIG_FILE
        stamp = good_mtime + 2_000_000_000
        path.write_bytes(b'{')
        os.utime(path, ns=(stamp, stamp))
        bw._reload_channels()
        self.assertTrue(bw.cfg['_config_error'])
        self.assertEqual(bw._cfg_signature[0], good_mtime)
        cfg_mod.atomic_write(path, {'max_workers': 3})
        os.utime(path, ns=(stamp, stamp))
        bw._last_scan -= 2  # Advance past the scan throttle without forcing a reload.
        bw._reload_channels()
        self.assertNotIn('_config_error', bw.cfg)
        self.assertEqual(bw.cfg['max_workers'], 3)
        self.assertEqual(bw._cfg_signature[0], path.stat().st_mtime_ns)

    def test_f25_line_range_while_log_open_for_write(self):
        shims_mod.sync_channel(self.bus)
        with (self.bus / 'logs/live-lock.log').open('wb') as writer:
            writer.write('first\nERROR: 你好\nlast\n'.encode('utf-8'))
            writer.flush()
            for kwargs in ({'start_line': 1, 'end_line': 5}, {}):
                with self.subTest(kwargs=kwargs):
                    res = logs_mod.read_log_slice(Path(writer.name), **kwargs)
                    self.assertEqual(res['content'], '1: first\n2: ERROR: 你好\n3: last')

    def test_f27_startup_atomic_utf16_and_reparse_guards(self):
        self.enterContext(mock.patch.object(cfg_mod, '_check_ancestor_dirs_write_acl', return_value=[]))
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.app)['ok'])
        run_py = self.app / 'gemini_bus' / 'run.py'
        run_py.parent.mkdir(parents=True, exist_ok=True)
        run_py.write_text('# stub\n', encoding='ascii')
        entry = startup_mod.install_startup()
        self.assertEqual(entry, startup_mod.startup_entry())
        self.assertTrue(startup_mod.is_installed())
        cmd_val, reg_type = startup_mod._read_startup_reg()
        self.assertEqual(reg_type, startup_mod.REG_SZ)
        self.assertIsInstance(cmd_val, str)
        self.assertIn('pythonw.exe', cmd_val.lower())
        self.assertIn(f'"{run_py}" start', cmd_val)
        self.assertNotIn('wscript', cmd_val.lower())
        self.assertNotIn('.vbs', cmd_val.lower())

        # Reparse run.py or non-pythonw executable must be refused
        lstat = Path.lstat
        info = run_py.lstat()
        reparse = mock.Mock(st_mode=info.st_mode,
                            st_file_attributes=info.st_file_attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with mock.patch.object(Path, 'lstat', lambda p: reparse if p == run_py else lstat(p)):
            with self.assertRaises((RuntimeError, ValueError)):
                startup_mod.install_startup()
        with mock.patch.object(startup_mod, 'discover_pythonw', return_value=Path(sys.executable)):
            with self.assertRaises((RuntimeError, ValueError)):
                startup_mod.install_startup()

    def test_readonly_cleanup_and_startup_removal_failure(self):
        folder = self.tmp / 'old'
        folder.mkdir()
        item = folder / 'log'
        item.write_bytes(b'old')
        item.chmod(stat.S_IREAD)
        self.assertTrue(cfg_mod.safe_remove_real_dir(folder))
        with mock.patch.object(startup_mod, '_delete_startup_reg', side_effect=OSError('reg locked')):
            self.assertEqual(self._cli('uninstall-startup')[0], 1)

    def test_f29_dos_names_trailing_dot_and_case_insensitive_task_ids(self):
        for tid in ('CON', 'PRN', 'AUX', 'NUL', 'COM1', 'LPT9', 'NUL.txt', 'con.log', 'bad.'):
            self.assertFalse(cfg_mod.is_valid_task_id(tid), tid)
        for tid in ('normal-1', 'console', 'com10'):
            self.assertTrue(cfg_mod.is_valid_task_id(tid), tid)
        shims_mod.sync_channel(self.bus)
        bw = self._new_worker()
        for tid in ('NUL.txt', 'bad.', '../escape'):
            with self.subTest(tid=tid):
                self.assertIsNone(self._ingest(bw, 'bad-id', id=tid, cmd='echo test'))
                res = cfg_mod.load_json(self.bus / 'out/bad-id.json')
                self.assertEqual(res['error'], 'invalid_parameters')
        row = self._ingest(bw, 'caseid', cmd='echo a')
        with self.assertRaises(sqlite3.IntegrityError):
            bw.db.insert(dict(row, id='CaseId'))
        self.assertEqual(bw.db.get('CASEID'), row)

        # Existing databases may predate the unique LOWER(id) index.
        conn = bw.db._ensure_conn()
        conn.execute('DROP INDEX idx_tasks_id_nocase')
        other = dict(row, id='CaseId')
        conn.execute(f"INSERT INTO tasks ({','.join(other)}) VALUES ({','.join('?' for _ in other)})", list(other.values()))
        self.assertTrue(bw.db.update('CaseId', status='running'))
        self.assertEqual(bw.db.get('CaseId')['status'], 'running')
        self.assertEqual(bw.db.get('caseid')['status'], row['status'])
        self.assertFalse(bw.db.update('CaseId', expected_status=row['status'], status='failed'))
        self.assertTrue(bw.db.update('CASEID', status='failed'))
        self.assertEqual(len(bw.db.by_status('failed')), 1)
        with self.assertRaises(ValueError):
            bw.db.update('caseid', **{'bad column': 'failed'})

    def test_f25_dock_schema_cleanup_and_expected_statuses(self):
        with db_mod.BusDB(cfg_mod.DB_FILE) as db:
            self.assertFalse(hasattr(db, 'list_dock_tasks'))
            self.assertFalse(hasattr(db, 'finish_dock_task'))
            session_cols = {r['name'] for r in db._conn.execute('PRAGMA table_info(dock_sessions)')}
            task_cols = {r['name'] for r in db._conn.execute('PRAGMA table_info(dock_tasks)')}
            indexes = {r[0] for r in db._conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
            self.assertNotIn('use_bus', session_cols)
            self.assertNotIn('mode', session_cols)
            self.assertNotIn('mode', task_cols)
            self.assertNotIn('reply_source', task_cols)
            self.assertNotIn('idx_dock_sessions_conv', indexes)
            db.create_dock_task({'task_id': 'example', 'status': 'queued'})
            self.assertFalse(db.update_dock_task('example', expected_statuses=('running',), summary='skip'))
            self.assertTrue(db.update_dock_task('example', expected_statuses=('queued', 'running'), status='failed'))
            self.assertEqual(db.get_dock_task('example')['status'], 'failed')
            db._conn.execute('ALTER TABLE dock_tasks DROP COLUMN ambiguous')
            self.assertFalse(db._is_schema_ready_locked(db._conn))

        with db_mod.BusDB(cfg_mod.DB_FILE) as db:
            self.assertTrue(db._is_schema_ready_locked(db._conn))
            self.assertEqual(db.get_dock_task('example')['ambiguous'], 0)

    def test_f25_commit_reply_and_session_turn_roll_back_together(self):
        reply = dict(reply_text='answer', summary='done', finished_at=cfg_mod.utc_now())
        with db_mod.BusDB(cfg_mod.DB_FILE) as db:
            db.create_dock_session({'session_id': 'example', 'turns': 4})
            db.create_dock_task({'task_id': 'active', 'session_id': 'example', 'model': 'original'})
            db._conn.execute("""CREATE TRIGGER fail_turn BEFORE UPDATE OF turns ON dock_sessions
                                BEGIN SELECT RAISE(ABORT, 'turn failed'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'turn failed'):
                db.commit_dock_reply('active', **reply)
            row = db.get_dock_task('active')
            self.assertEqual((row['status'], row['reply_text']), ('running', ''))
            self.assertEqual(db.get_dock_session('example')['turns'], 4)
            db._conn.execute('DROP TRIGGER fail_turn')
            # Also exercise a missing column migration on the already-open connection.
            db._conn.execute('ALTER TABLE dock_tasks DROP COLUMN ambiguous')
            self.assertEqual(db.commit_dock_reply('active', **reply), (True, 5))
            self.assertEqual(db.commit_dock_reply('active', **reply, reconcile=True), (False, None))
            row = db.get_dock_task('active')
            self.assertEqual({k: row[k] for k in reply}, reply)
            self.assertEqual((row['status'], row['model']), ('completed', 'original'))
            session = db.get_dock_session('example')
            self.assertEqual((session['turns'], session['updated_at']), (5, reply['finished_at']))

    def test_f25_commit_reply_reconciliation_rules(self):
        reply = dict(reply_text='answer', summary='done', finished_at=cfg_mod.utc_now(), model='new')
        cases = (
            ('queued', '', '', True, False),
            ('needs_approval', '', '', False, True),
            ('timed_out', '', 'finished', False, True),
            ('cancelled', '', '', False, True),
            ('cancelled', '', 'finished', False, False),
            ('interrupted', 'owner_exited', '', False, True),
            ('interrupted', 'stale_lease_expired', '', False, True),
            ('interrupted', 'other', '', False, False),
            ('failed', '', '', False, False),
        )
        with db_mod.BusDB(cfg_mod.DB_FILE) as db:
            db.create_dock_session({'session_id': 'example'})
            turns = 0
            for i, (status, code, finished, normal, late) in enumerate(cases):
                with self.subTest(status=status, code=code, finished=finished):
                    task_id = f'task-{i}'
                    db.create_dock_task({
                        'task_id': task_id, 'session_id': 'example', 'status': status, 'finished_at': finished,
                        'error_code': code, 'error_message': 'old error',
                    })
                    for reconcile, allowed in ((False, normal), (True, late)):
                        saved = db.commit_dock_reply(task_id, **reply, reconcile=reconcile)
                        if allowed:
                            turns += 1
                        self.assertEqual(saved, (allowed, turns if allowed else None))
                    row = db.get_dock_task(task_id)
                    if normal or late:
                        self.assertEqual((row['error_code'], row['error_message'], row['model']), ('', '', 'new'))
                        self.assertEqual(row['status'], 'completed')
                    else:
                        self.assertEqual((row['status'], row['reply_text']), (status, ''))
                    self.assertEqual(db.get_dock_session('example')['turns'], turns)

    def test_f36_connection_reuse_rollback_and_close(self):
        bw = self._new_worker()
        row = self._ingest(bw, 'reuse', cmd='echo ok')
        worker_conn = bw.db._conn
        bw.stop()
        self.assertIsNone(bw.db._conn)
        with self.assertRaises(sqlite3.ProgrammingError):
            worker_conn.execute('SELECT 1')

        folder = self.tmp / 'db-lifetime'
        path = folder / 'bus.db'
        with db_mod.BusDB(path) as db:
            db.insert(row)
            conn = db._conn
            self.assertEqual(db.get('reuse'), row)
            self.assertIs(db._conn, conn)
            with self.assertRaises(sqlite3.IntegrityError):
                db.insert(row)
            self.assertFalse(conn.in_transaction)
            db.insert(dict(row, id='after-rollback'))
            self.assertEqual(len(db.by_status('pending')), 2)
            self.assertIs(db._conn, conn)
            for args in ((-1, 0), (0, -1)):
                with self.assertRaises(ValueError):
                    db.prune(*args)
            db.close()
            self.assertIsNone(db._conn)
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute('SELECT 1')
            self.assertEqual(db.get('reuse'), row)
            reopened = db._conn
        self.assertIsNone(db._conn)
        with self.assertRaises(sqlite3.ProgrammingError):
            reopened.execute('SELECT 1')
        shutil.rmtree(folder)

    def test_f37_cloud_files_and_name_surrogate_guards(self):
        venv = self.proj_a / '.venv'
        py = venv / 'Scripts/python.exe'
        py.parent.mkdir(parents=True)
        py.write_bytes(b'python')
        log = self.bus / 'keep.log'
        log.write_bytes(b'keep')
        lstat = Path.lstat

        def tagged(path):
            info = lstat(path)
            if path not in (self.proj_b, py, log):
                return info
            return os.stat_result(info, {
                'st_file_attributes': info.st_file_attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT,
                'st_reparse_tag': tag,
            })

        for tag in (0x9000001A, 0xA000000C, 0xA0000003, 0):
            with self.subTest(tag=hex(tag)), mock.patch.object(Path, 'lstat', tagged):
                self.assertEqual(cfg_mod.is_name_surrogate_reparse(py.lstat()), tag != 0x9000001A)
                if tag == 0x9000001A:
                    self.assertEqual(cfg_mod.ensure_real_dir(self.proj_b), self.proj_b)
                    self.assertEqual(cfg_mod.read_small_file(py), b'python')
                    self.assertEqual(exec_mod._project_python(self.proj_a, self.proj_a), py)
                    with exec_mod._open_safe_log_file(log) as writer:
                        writer.write(b'keep')
                else:
                    with self.assertRaises(ValueError):
                        cfg_mod.ensure_real_dir(self.proj_b)
                    with self.assertRaises(ValueError):
                        cfg_mod.read_small_file(py)
                    self.assertIsNone(exec_mod._project_python(self.proj_a, self.proj_a))
                    with self.assertRaises(ValueError):
                        exec_mod._open_safe_log_file(log)
                    self.assertEqual(log.read_bytes(), b'keep')

        link = self.proj_b / '.venv'
        self._mk_junction(link, venv)
        with self.assertRaises(ValueError):
            cfg_mod.ensure_real_dir(link / 'Scripts')
        with self.assertRaises(ValueError):
            cfg_mod.read_small_file(link)
        self.assertIsNone(exec_mod._project_python(self.proj_b, self.proj_b))
        with self.assertRaises(ValueError):
            exec_mod._open_safe_log_file(link / 'Scripts/python.exe')
        self.assertEqual(py.read_bytes(), b'python')

    def test_safe_log_pins_channel_and_handles_unsupported_attribute_query(self):
        log = self.bus / 'logs' / 'test.log'
        for error in (1, 50):
            def unsupported(*args):
                ctypes.set_last_error(error)
                return 0

            with (
                self.subTest(error=error),
                mock.patch.object(exec_mod._kernel32, 'GetFileInformationByHandleEx', side_effect=unsupported),
                mock.patch.object(exec_mod, 'pin_dir_handles', wraps=cfg_mod.pin_dir_handles) as pin,
                exec_mod._open_safe_log_file(log) as stream,
            ):
                stream.write(b'safe')
                self.assertEqual(pin.call_args.args[0], (self.bus, self.bus / 'logs'))
            self.assertEqual(log.read_bytes(), b'safe')

    def test_f37_log_handle_tag_checked_before_truncation(self):
        log = self.bus / 'handle.log'
        log.write_bytes(b'original')
        real_query = exec_mod._kernel32.GetFileInformationByHandleEx

        def query_tag(handle, info_class, ptr, size):
            if not real_query(handle, info_class, ptr, size):
                return 0
            info = ctypes.cast(ptr, ctypes.POINTER(cfg_mod._FILE_ATTRIBUTE_TAG_INFO)).contents
            if not (info.FileAttributes & stat.FILE_ATTRIBUTE_DIRECTORY):
                info.FileAttributes |= stat.FILE_ATTRIBUTE_REPARSE_POINT
                info.ReparseTag = tag
            return 1

        with mock.patch.object(exec_mod._kernel32, 'GetFileInformationByHandleEx', side_effect=query_tag):
            for tag in (0xA000000C, 0xA0000003, 0):
                with self.subTest(tag=hex(tag)), self.assertRaises(ValueError):
                    exec_mod._open_safe_log_file(log)
                self.assertEqual(log.read_bytes(), b'original')
            tag = 0x9000001A
            with exec_mod._open_safe_log_file(log) as writer:
                writer.write(b'new')
        self.assertEqual(log.read_bytes(), b'new')

    def test_f44_log_line_separators_and_streamed_crlf_range(self):
        log = self.tmp / 'lines.log'
        first = 'a\x0cb\x0bc\x85d\u2028e\u2029f\rg'
        raw = (first + '\r\nsecond\nthird').encode('utf-8')
        log.write_bytes(raw)
        summary, _, _, count = logs_mod.summarize_log(log, 0, 'completed', len(raw), False)
        self.assertEqual(summary, first + '\nsecond\nthird')
        self.assertEqual(count, 3)
        for start in (0, 1):
            self.assertEqual(logs_mod.read_log_slice(log, start_line=start)['total_lines'], count)

        lines = [f'输出第{i:05d}行' for i in range(1, 10001)]
        raw = '\r\n'.join(lines).encode('utf-8')
        log.write_bytes(raw)
        offset = len(('\r\n'.join(lines[:20]) + '\r\n').encode('utf-8'))
        with mock.patch.object(Path, 'read_bytes', side_effect=AssertionError('full log read')):
            page = logs_mod.read_log_slice(log, start_line=10, end_line=20)
            final = logs_mod.read_log_slice(log, start_line=len(lines) + 1)
        self.assertEqual(page['total_lines'], len(lines))
        self.assertEqual((page['start_line'], page['end_line']), (10, 20))
        self.assertEqual(page['content'], '\n'.join(f'{i}: {lines[i - 1]}' for i in range(10, 21)))
        self.assertFalse(page['partial'])
        self.assertTrue(page['has_more'])
        self.assertEqual(page['next_cursor'], f'b:{offset}:21')
        resume = logs_mod.read_log_slice(log, cursor=page['next_cursor'])
        self.assertEqual(resume['start_line'], 21)
        self.assertTrue(resume['content'].startswith(lines[20] + '\r\n'))
        self.assertEqual((final['total_lines'], final['start_line'], final['end_line']), (10000, 10000, 10000))
        self.assertEqual(final['content'], f'10000: {lines[-1]}')
        self.assertTrue(final['partial'])
        self.assertFalse(final['has_more'])
        self.assertEqual(final['next_cursor'], f'b:{len(raw)}:10000')

    def test_log_readers_reject_symlinks_and_changed_handles_and_bound_summary(self):
        path = self.tmp / 'ref.log'
        other = self.tmp / 'other.log'
        other.write_bytes(b'not log data')
        try:
            path.symlink_to(other)
        except OSError as exc:
            if exc.winerror != 1314:
                raise
            # Hosts without SeCreateSymbolicLinkPrivilege still exercise a real junction.
            self._mk_junction(path, self.proj_b)
        for options in ({}, {'start_line': 1}, {'cursor': 'b:0:1'}, {'search': 'data'}):
            self.assertEqual(logs_mod.read_log_slice(path, **options)['error'], 'log_unavailable')
        self.assertEqual(logs_mod.summarize_log(path, 0, 'completed', 12, False)[0], '')
        # Check the file symlink tag independently of the account's link-creation privilege.
        info = other.lstat()
        link_info = os.stat_result(info, {
            'st_file_attributes': info.st_file_attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT,
            'st_reparse_tag': stat.IO_REPARSE_TAG_SYMLINK,
        })
        with mock.patch.object(Path, 'lstat', return_value=link_info), mock.patch.object(Path, 'open') as opened:
            self.assertEqual(logs_mod.read_log_slice(other)['error'], 'log_unavailable')
            self.assertEqual(logs_mod.summarize_log(other, 0, 'completed', 12, False)[0], '')
            opened.assert_not_called()
        log = self.tmp / 'actual.log'
        log.write_bytes(b'first\nsecond\n')
        with mock.patch.object(Path, 'open', return_value=other.open('rb')):
            self.assertEqual(logs_mod.read_log_slice(log)['error'], 'log_unavailable')
        with mock.patch.object(logs_mod, 'MAX_SUMMARY_BYTES', 6):
            summary = logs_mod.summarize_log(log, 0, 'completed', 13, False)[0]
            self.assertIn('first', summary)
            self.assertNotIn('second', summary)

    def test_f46_crlf_range_cursor(self):
        shims_mod.sync_channel(self.bus)
        log = self.bus / 'logs/cursor-crlf.log'
        log.write_bytes('一\r\nsecond\r\n三\r\nfourth\r\n末行'.encode('utf-8'))
        page = logs_mod.read_log_slice(log, start_line=2, end_line=3)
        self.assertEqual(page['content'], '2: second\n3: 三')
        offset = len('一\r\nsecond\r\n三\r\n'.encode())
        self.assertEqual(page['next_cursor'], f'b:{offset}:4')
        resume = logs_mod.read_log_slice(log, cursor=page['next_cursor'])
        self.assertEqual(resume['start_line'], 4)
        self.assertEqual(resume['content'], 'fourth\r\n末行')
        self.assertTrue(resume['partial'])
        self.assertEqual(resume['next_cursor'], f'b:{log.stat().st_size}:5')

    def test_f18_symlink_markers_do_not_bypass_first_sync_quarantine(self):
        for project, marker in ((self.proj_a, 'state.json'), (self.proj_b, 'INSTRUCTIONS.md')):
            with self.subTest(marker=marker), contextlib.ExitStack() as stack:
                channel = project / cfg_mod.CHANNEL_SUBDIR
                source = project / 'example.txt'
                source.write_text('untouched', encoding='utf-8')
                (channel / 'in').mkdir(parents=True)
                request = channel / 'in' / 'preexisting.json'
                request.touch()
                for name in ('INSTRUCTIONS.md', 'state.json'):
                    if name != marker:
                        (channel / name).touch()
                link = channel / marker
                try:
                    link.symlink_to(source)
                except OSError as exc:
                    if exc.winerror != 1314:
                        raise
                    # Model a file symlink on hosts without link creation privileges.
                    link.touch()
                    info = link.lstat()
                    tagged = os.stat_result(info, {
                        'st_file_attributes': info.st_file_attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT,
                        'st_reparse_tag': stat.IO_REPARSE_TAG_SYMLINK,
                    })
                    lstat = Path.lstat
                    stack.enter_context(mock.patch.object(Path, 'lstat', lambda p: tagged if p == link else lstat(p)))
                self.assertTrue(link.is_file())
                if marker == 'INSTRUCTIONS.md':
                    with self.assertRaises(ValueError):
                        shims_mod.sync_channel(channel)
                else:
                    shims_mod.sync_channel(channel)
                self.assertFalse(request.exists())
                self.assertEqual(cfg_mod.load_json(channel / 'out' / request.name)['error'],
                                 'preexisting_request_quarantined')
                self.assertEqual(source.read_text(encoding='utf-8'), 'untouched')

    def test_sync_channel_only_creates_file_queue_and_instructions(self):
        for local, channel in [(False, self.bus), (True, self.proj_a / '.gemini-bus')]:
            with self.subTest(local=local):
                self.assertEqual(shims_mod.sync_channel(channel), channel)
                self.assertEqual({p.name for p in channel.iterdir()}, {'in', 'out', 'logs', 'INSTRUCTIONS.md'})
                for name in ('in', 'out', 'logs'):
                    self.assertTrue((channel / name).is_dir())
                self.assertFalse(list(channel.rglob('*.ps1')))
                text = shims_mod.render_instructions(local)
                self.assertEqual((channel / 'INSTRUCTIONS.md').read_bytes(), text.encode('utf-8'))
                self.assertNotIn('.ps1', text.lower())
                self.assertIn('.gemini-bus/in/<unique_id>.json', text)
                self.assertIn('.gemini-bus/out/<unique_id>.json', text)
                self.assertIn('gemini-bus.cmd', text)
                examples = [json.loads(line) for line in text.splitlines() if line.startswith('{')]
                self.assertEqual(len(examples), 2)
                for request in examples:
                    self.assertEqual(request['cwd'], '<project-dir>')
                    self.assertNotEqual('cmd' in request, 'script' in request)

    def test_f52_dynamic_startup_empty_appdata_and_stale_target(self):
        self.enterContext(mock.patch.object(cfg_mod, '_check_ancestor_dirs_write_acl', return_value=[]))
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.app)['ok'])
        run_py = self.app / 'gemini_bus' / 'run.py'
        run_py.parent.mkdir(parents=True, exist_ok=True)
        run_py.touch()
        with mock.patch.dict(os.environ, {'APPDATA': ''}):
            entry = startup_mod.install_startup()
            self.assertEqual(entry, startup_mod.startup_entry())
            cmd_val, reg_type = startup_mod._read_startup_reg()
            self.assertEqual(reg_type, startup_mod.REG_SZ)
            self.assertIn(f'-I -B -X utf8 "{run_py}" start', cmd_val)
            self.assertEqual(startup_mod.validate_startup_entry(), (True, ''))
            run_py.rename(self.app / 'gemini_bus' / 'moved.py')
            valid, warning = startup_mod.validate_startup_entry()
            self.assertFalse(valid)
            self.assertIn('install-startup', warning)
            _, report = self._doctor()
            self.assertTrue(report['startup_installed'])
            self.assertIs(report['startup_valid'], False)
            self.assertEqual(report['startup_entry'], startup_mod.startup_entry())
            self.assertIn(warning, report['warnings'])

    def test_f58_primary_gemini_directories(self):
        self.assertEqual(cfg_mod.default_user_gemini_dir(), Path(os.environ['APPDATA']) / 'Gemini')
        self.assertEqual(cfg_mod.default_user_local_gemini_dir(), Path(os.environ['LOCALAPPDATA']) / 'Gemini')

    def test_unsafe_native_targets_and_pin_final_path_mismatch(self):
        for target in (r'\Device\HarddiskVolume2\test', r'\rooted', r'\??\Device\something'):
            self.assertTrue(cfg_mod._is_unsafe_reparse_target(target), target)
        self.assertFalse(cfg_mod._is_unsafe_reparse_target(r'\??\E:\project'))
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)

        def wrong_path(handle, buf, size, flags):
            buf.value = str(self.proj_b)
            return len(buf.value)

        with (
            mock.patch.object(kernel, 'GetFinalPathNameByHandleW', side_effect=wrong_path) as final_path,
            mock.patch.object(cfg_mod, '_win_dll', return_value=kernel),
            contextlib.ExitStack() as stack,
        ):
            self.assertFalse(cfg_mod.pin_real_dir(self.proj_a, stack))
            final_path.assert_called_once()
        self._mk_junction(self.tmp / 'redirect', self.proj_b)
        child = self.proj_b / 'subdir'
        child.mkdir()
        with contextlib.ExitStack() as stack:
            self.assertFalse(cfg_mod.pin_real_dir(self.tmp / 'redirect' / 'subdir', stack))

    def test_pin_real_dir_retries_only_transient_sharing_errors(self):
        kernel = cfg_mod._win_dll('kernel32')
        create = kernel.CreateFileW
        errors = [32, 33]

        def locked(*args):
            if errors:
                ctypes.set_last_error(errors.pop(0))
                return wintypes.HANDLE(-1).value
            return create(*args)

        with (
            mock.patch.object(kernel, 'CreateFileW', side_effect=locked) as opened,
            mock.patch.object(time, 'sleep') as sleep,
            contextlib.ExitStack() as stack,
        ):
            self.assertTrue(cfg_mod.pin_real_dir(self.proj_a, stack))
            self.assertEqual(opened.call_count, 3)
            self.assertEqual(sleep.call_count, 2)
            for err, attempts in ((32, 5), (2, 1), (5, 1)):
                errors[:] = [err] * attempts
                opened.reset_mock()
                sleep.reset_mock()
                with self.assertRaises(OSError) as failed:
                    cfg_mod.pin_real_dir(self.proj_b, stack)
                self.assertEqual(failed.exception.winerror, err)
                self.assertEqual(opened.call_count, attempts)
                self.assertEqual(sleep.call_count, attempts - 1)

    def test_pin_real_dir_and_handle_set_reject_junctions_and_release(self):
        real = self.tmp / 'real'
        real.mkdir()
        link = self.tmp / 'junction'
        self._mk_junction(link, self.proj_b)
        with contextlib.ExitStack() as stack:
            self.assertTrue(cfg_mod.pin_real_dir(real, stack))
            self.assertFalse(cfg_mod.pin_real_dir(link, stack))
            with self.assertRaises(PermissionError):
                real.rmdir()
        with contextlib.ExitStack() as stack:
            self.assertTrue(cfg_mod.pin_dir_handles([self.tmp, real], stack))
            with self.assertRaises(PermissionError):
                real.rmdir()
        with contextlib.ExitStack() as stack:
            self.assertFalse(cfg_mod.pin_dir_handles([real, link], stack))
            real.rmdir()  # A partial acquisition must already have rolled back.

    def test_f20_mixed_case_project_channel_and_handoff_cleanup(self):
        channel = self.proj_a / '.Gemini-Bus'
        handoff = channel / 'dock' / 'example'
        handoff.mkdir(parents=True)
        result = handoff / 'result.md'
        result.touch()
        self.assertTrue(shims_mod.is_project_channel(channel))
        with db_mod.BusDB(cfg_mod.DB_FILE) as db:
            db.create_dock_task({
                'task_id': handoff.name, 'status': 'completed', 'result_path': str(result),
                'created_at': '2000-01-01T00:00:00+00:00',
            })
            pruned = db.prune(1, 0)
        self.assertEqual(pruned['dock_handoff_dirs'], [str(handoff)])
        self.assertEqual(cfg_mod.cleanup_pruned_files(pruned), 1)
        self.assertFalse(handoff.exists())

    def test_prune_handoffs_refuses_junctions(self):
        victim = self.tmp / 'victim'
        victim.mkdir()
        marker = victim / 'result.md'
        marker.write_text('safe', encoding='ascii')
        with db_mod.BusDB(self.state / 'bus.db') as db:
            root = self.proj_a / cfg_mod.CHANNEL_SUBDIR / 'dock'
            root.mkdir(parents=True)
            for tid in ('real-0', 'link-0'):
                handoff = root / tid
                if tid.startswith('link'):
                    self._mk_junction(handoff, victim)
                else:
                    handoff.mkdir()
                    (handoff / 'result.md').touch()
                db.create_dock_task({
                    'task_id': tid, 'status': 'completed', 'created_at': '2000-01-01T00:00:00+00:00',
                    'prompt_path': str(handoff / 'prompt.md'), 'result_path': str(handoff / 'result.md'),
                })
            pruned = db.prune(1, 0)
            self.assertEqual(len(pruned['dock_handoff_dirs']), 2)
            self.assertEqual(cfg_mod.cleanup_pruned_files(pruned), 1)
            for path in map(Path, pruned['dock_handoff_dirs']):
                self.assertEqual(path.exists(), path.name.startswith('link'))
            self.assertEqual(marker.read_text(encoding='ascii'), 'safe')

    def test_startup_file_acl_distinguishes_orphan_sid_from_s_prefixed_account(self):
        pyw = self.proj_a / 'pythonw.exe'
        pyw.touch()
        with (
            self._dacl('(A;;FA;;;WD)(A;;FW;;;S-1-5-21-123)'),
            mock.patch.object(cfg_mod, '_lookup_sid_principal', side_effect=['S-Operators', 'S-1-5-21-123']),
        ):
            report = startup_mod._check_file_write_acl(pyw)
        self.assertFalse(report['ok'])
        hint = report['remediation']
        self.assertIn('/remove:g "S-Operators"', hint)
        self.assertNotIn('/remove:g "*S-', hint)
        self.assertIn('Set-Acl', hint)
        self.assertIn('S-1-5-21-123', hint)
        self.assertIn('/grant:r "*S-1-5-18:F"', hint)
        self.assertNotIn('(OI)', hint)

    def test_f22_acl_remediation_handles_orphan_sids_and_subdirs(self):
        with (
            self._dacl('(A;;FA;;;S-1-5-21-111-222-333)(A;;FW;;;BU)(A;ID;FA;;;WD)(A;ID;FA;;;SY)'),
            mock.patch.object(cfg_mod, '_lookup_sid_principal',
                              side_effect=['S-1-5-21-111-222-333', r'DESKTOP\SandboxUser', 'Everyone']),
        ):
            report, explicit = cfg_mod._inspect_dir_acl(self.app, check_read=False)
        self.assertFalse(report['ok'])
        self.assertEqual(explicit, ['S-1-5-21-111-222-333', 'DESKTOP\\SandboxUser'])
        rem = report['remediation']
        self.assertNotIn('/remove:g "*S-', rem)
        self.assertIn('Set-Acl', rem)
        self.assertIn('S-1-5-21-111-222-333', rem)
        self.assertIn('/remove:g "DESKTOP\\SandboxUser"', rem)
        self.assertNotIn('/remove:g "Everyone"', rem)
        _, current_sid = cfg_mod._win32_user_identity()
        self.assertIn(f'/grant:r "*{current_sid}:(OI)(CI)F"', rem)
        self.assertNotIn('%USERNAME%', rem)
        self.assertIn('*S-1-5-18:(OI)(CI)F', rem)
        self.assertIn('*S-1-5-32-544:(OI)(CI)F', rem)
        self.assertNotIn('"Administrators:(OI)(CI)F"', rem)

        with mock.patch.object(cfg_mod, '_win32_user_identity', return_value=('', '')):
            fallback_rem = cfg_mod._build_acl_remediation(self.app)
        self.assertIn('/grant:r "%USERNAME%:(OI)(CI)F"', fallback_rem)

        # check_dir_acl joins multi-dir remediations with '\n' (PS5 + PS7 + cmd compatible)
        in_dir = self.bus / 'in'
        in_dir.mkdir(parents=True, exist_ok=True)

        with (
            self._dacl(lambda path: '(A;;FA;;;WD)' if path in (self.bus, in_dir) else '(A;;FA;;;SY)'),
            mock.patch.object(cfg_mod, '_lookup_sid_principal', return_value='Everyone'),
        ):
            bus_acl = cfg_mod.check_dir_acl(self.bus)
        self.assertFalse(bus_acl['ok'])
        self.assertNotIn(' && ', bus_acl['remediation'])
        self.assertEqual(len(bus_acl['remediation'].splitlines()), 2)
        self.assertIn(str(self.bus), bus_acl['remediation'])
        self.assertIn(str(in_dir), bus_acl['remediation'])
        self.assertIn('/remove:g "Everyone"', bus_acl['remediation'])

        # A2-05: check_app_root_acl inspects APP_ROOT/gemini_bus even when APP_ROOT itself is clean
        pkg_dir = self.app / 'gemini_bus'
        pkg_dir.mkdir(parents=True, exist_ok=True)

        with self._dacl(lambda path: '(A;;FA;;;WD)' if path == pkg_dir else '(A;;FA;;;SY)'):
            app_acl = cfg_mod.check_app_root_acl(self.app)
        self.assertFalse(app_acl['ok'])
        self.assertIn(str(pkg_dir), app_acl['remediation'])
        self.assertTrue(any(str(pkg_dir) in w for w in app_acl['warnings']))

    def test_discover_pythonw_scans_uv_then_trusted_path_without_executing_candidates(self):
        py = self.proj_a / 'python.exe'
        py.touch()
        real_pyw = Path(sys.executable).with_name('pythonw.exe')
        uv = Path(os.environ['APPDATA']) / 'uv/python'

        def install(directory):
            directory.mkdir(parents=True)
            return Path(shutil.copyfile(real_pyw, directory / 'pythonw.exe'))

        lower = install(uv / 'cpython-3.12.9-windows-x86_64-none')
        x86 = install(uv / 'cpython-3.12.10-windows-x86-none')
        arm = install(uv / 'cpython-3.12.10-windows-aarch64-none')
        install(uv / 'cpython-3.10.9-windows-x86_64-none')
        invalid = uv / 'cpython-3.13.0-windows-x86_64-none'
        invalid.mkdir()
        (invalid / 'pythonw.exe').write_bytes(b'not a PE')
        host = install(self.tmp / 'host')
        self._mk_junction(uv / 'cpython-3.14.1-windows-x86_64-none', host.parent)
        venv = install(self.tmp / '.venv/Scripts')
        stub = install(self.tmp / 'Microsoft/WindowsApps')
        shim = install(self.tmp / 'plugin_cli_shims')
        alias = self.tmp / 'disguised-venv'
        self._mk_junction(alias, venv.parent)
        search = (venv.parent, stub.parent, shim.parent, alias, invalid, host.parent)
        with (
            mock.patch.object(sys, 'executable', str(py)),
            mock.patch.object(cfg_mod, 'trusted_host_path', return_value=os.pathsep.join(map(str, search))),
            mock.patch.object(subprocess, 'run', side_effect=AssertionError('must not execute pythonw')),
        ):
            for expected in (arm, x86, lower, host):
                self.assertEqual(cfg_mod.discover_pythonw(), expected)
                expected.unlink()
            self.assertEqual(cfg_mod.discover_pythonw(), py)

    def test_discover_pythonw_passively_checks_python_fallback_before_startup_acl(self):
        entry = self.app / 'gemini_bus/run.py'
        entry.parent.mkdir()
        entry.touch()
        py = Path(shutil.copyfile(sys.executable, self.proj_a / 'python.exe'))
        pyw = Path(shutil.copyfile(Path(sys.executable).with_name('pythonw.exe'), self.proj_a / 'pythonw.exe'))
        spoof = Path(shutil.copyfile(pyw, self.proj_b / 'python.exe'))
        with (
            mock.patch.object(sys, 'executable', str(self.tmp / '.venv/Scripts/python.exe')),
            mock.patch.object(cfg_mod, '_installed_python_candidates', return_value=[spoof, py]),
            mock.patch.object(subprocess, 'run', side_effect=AssertionError('unexpected executable probe')),
            mock.patch.object(startup_mod, 'check_app_root_acl', return_value={'ok': False}),
        ):
            self.assertEqual(cfg_mod.discover_python(execute_probe=False), py)
            self.assertEqual(cfg_mod.discover_pythonw(), pyw)
            with self.assertRaises(PermissionError):
                startup_mod.install_startup()

    def test_f23_discover_python_semver_reparse_probe_and_versioned_exe(self):
        # 1. Versioned current python3.14.exe reused when sys.version_info >= (3, 11)
        ver_dir = self.tmp / 'ver_py'
        ver_dir.mkdir()
        ver_exe = ver_dir / 'python3.14.exe'
        ver_exe.write_bytes(b'stub')
        with mock.patch.object(cfg_mod.sys, 'executable', str(ver_exe)):
            self.assertEqual(cfg_mod.discover_python(), ver_exe)

        # 2. uv/python semantic version sort, < 3.11 filter, junction skip, stable over prerelease & mtime
        appdata = self.tmp / 'uv_appdata'
        uv_root = appdata / 'uv' / 'python'
        uv_root.mkdir(parents=True)
        for name, mtime_off in (
            ('cpython-3.10.14-windows-x86_64-none', 500),
            ('cpython-3.14.9-windows-x86_64-none', 400),
            ('cpython-3.14.10a1-windows-x86_64-none', 300),
            ('cpython-3.14.10-windows-x86_64-none', 100),
        ):
            d = uv_root / name
            d.mkdir()
            py = d / 'python.exe'
            py.write_bytes(b'fake')
            os.utime(py, (1_700_000_000 + mtime_off, 1_700_000_000 + mtime_off))
        junc_target = self.tmp / 'junc_target_py'
        junc_target.mkdir()
        (junc_target / 'python.exe').write_bytes(b'fake')
        self._mk_junction(uv_root / 'cpython-3.15.0-windows-x86_64-none', junc_target)

        probed: list[str] = []

        def fake_probe(cmd, **kwargs):
            probed.append(cmd[0])
            return subprocess.CompletedProcess(cmd, 0)

        cfg_mod._py_version_cache.clear()
        with (
            mock.patch.object(cfg_mod.sys, 'executable', str(self.proj_a / '.venv/Scripts/python.exe')),
            mock.patch.dict(os.environ, {'APPDATA': str(appdata), 'PATH': ''}),
            mock.patch.object(cfg_mod.subprocess, 'run', side_effect=fake_probe),
        ):
            chosen = cfg_mod.discover_python()
            self.assertEqual(chosen, uv_root / 'cpython-3.14.10-windows-x86_64-none' / 'python.exe')
            # Second call hits version cache
            self.assertEqual(cfg_mod.discover_python(), chosen)
            self.assertEqual(len(probed), 1)

        # 3. PATH fallback skips Python < 3.11 and selects next valid 3.11+
        old_dir = self.tmp / 'py310'
        new_dir = self.tmp / 'py312'
        for d in (old_dir, new_dir):
            d.mkdir()
            (d / 'python.exe').write_bytes(b'fake')

        def path_probe(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1 if str(old_dir) in cmd[0] else 0)

        cfg_mod._py_version_cache.clear()
        with (
            mock.patch.object(cfg_mod.sys, 'executable', str(self.proj_a / '.venv/Scripts/python.exe')),
            mock.patch.dict(os.environ, {'APPDATA': str(self.tmp / 'no_uv'), 'PATH': f'{old_dir};{new_dir}'}),
            mock.patch.object(cfg_mod.subprocess, 'run', side_effect=path_probe),
        ):
            self.assertEqual(cfg_mod.discover_python(), new_dir / 'python.exe')

    def test_f24_pin_real_dir_and_expand_short_path_safe_83_names(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetShortPathNameW.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
        kernel.GetShortPathNameW.restype = wintypes.DWORD

        long_dir = self.tmp / 'Long Directory Name For Short Path'
        long_dir.mkdir()
        buf = ctypes.create_unicode_buffer(32768)
        n = kernel.GetShortPathNameW(str(long_dir), buf, len(buf))
        short_cand = Path(buf.value) if 0 < n < len(buf) and '~' in buf.value else None
        if short_cand is not None:
            self.assertEqual(cfg_mod._expand_short_path_safe(short_cand), long_dir)
            self.assertEqual(
                cfg_mod._expand_short_path_safe(short_cand / 'future_sub'),
                long_dir / 'future_sub',
            )
            with contextlib.ExitStack() as stack:
                self.assertTrue(cfg_mod.pin_real_dir(short_cand, stack))
        else:
            # Non-8.3 volume: never lock system directories with pin_real_dir; test read-only expansion
            # on C:\PROGRA~1 if present (else mock GetLongPathNameW) and pin_real_dir on isolated long_dir.
            if Path(r'C:\PROGRA~1').is_dir():
                self.assertEqual(cfg_mod._expand_short_path_safe(Path(r'C:\PROGRA~1')), Path(r'C:\Program Files'))
                self.assertEqual(
                    cfg_mod._expand_short_path_safe(Path(r'C:\PROGRA~1\future_sub')),
                    Path(r'C:\Program Files\future_sub'),
                )
            else:
                fake_k32 = mock.Mock()

                def fake_long(src, out_buf, size):
                    expanded = str(long_dir)
                    out_buf.value = expanded
                    return len(expanded)

                fake_k32.GetLongPathNameW.side_effect = fake_long
                with mock.patch.object(cfg_mod, '_win_dll', return_value=fake_k32):
                    self.assertEqual(cfg_mod._expand_short_path_safe(long_dir / 'future_sub'), long_dir / 'future_sub')
            with contextlib.ExitStack() as stack:
                self.assertTrue(cfg_mod.pin_real_dir(long_dir, stack))

        # Junctions are still rejected by both _expand_short_path_safe and pin_real_dir
        junc = self.tmp / 'short_junc'
        self._mk_junction(junc, long_dir)
        self.assertEqual(cfg_mod._expand_short_path_safe(junc), junc)
        with contextlib.ExitStack() as stack:
            self.assertFalse(cfg_mod.pin_real_dir(junc, stack))

    def test_f27_f28_f50_all_channels_filter_extended_prefix_and_denied_roots(self):
        # 1. all_channels filters attached_projects by validate_cwd (allowed_roots + _config_error)
        cfg = cfg_mod.normalize_config({
            'allowed_roots': [str(self.proj_a)],
            'attached_projects': [str(self.proj_a), str(self.proj_b)],
        })
        chans = cfg_mod.all_channels(cfg)
        self.assertIn(self.proj_a / '.gemini-bus', chans)
        self.assertNotIn(self.proj_b / '.gemini-bus', chans)
        self.assertEqual(cfg_mod.all_channels({**cfg, '_config_error': 'broken'}), [self.bus])

        # 2. normalize_config accepts \\?\<Drive>:\... consistently with validate_cwd
        ext_a = '\\\\?\\' + str(self.proj_a)
        norm = cfg_mod.normalize_config({'allowed_roots': [ext_a], 'attached_projects': [ext_a]})
        self.assertEqual(norm['allowed_roots'], [str(self.proj_a)])
        self.assertEqual(norm['attached_projects'], [str(self.proj_a)])
        self.assertEqual(cfg_mod.validate_cwd(ext_a, norm), (self.proj_a, ''))

        # 3. validate_cwd calls _check_reparse_targets_safe before resolving allowed_roots
        checked: list[Path] = []
        orig_check = cfg_mod._check_reparse_targets_safe

        def spy_check(p, max_hops=16):
            checked.append(Path(p))
            return orig_check(p, max_hops=max_hops)

        with mock.patch.object(cfg_mod, '_check_reparse_targets_safe', side_effect=spy_check):
            cwd, err = cfg_mod.validate_cwd(str(self.proj_a), norm)
        self.assertEqual((cwd, err), (self.proj_a, ''))
        self.assertGreaterEqual(len(checked), 2)

        # 4. F-28 & F-50: validate_cwd blocks APP_ROOT by default and all unconditional denied roots
        app_sub = self.app / 'docs'
        app_sub.mkdir(parents=True, exist_ok=True)
        app_pkg = self.app / 'gemini_bus'
        app_pkg.mkdir(parents=True, exist_ok=True)
        empty_cfg = cfg_mod.normalize_config()
        # APP_ROOT and its subdirs blocked when allowed_roots is empty or only broad parent is allowed
        for blocked_cfg in (empty_cfg, cfg_mod.normalize_config({'allowed_roots': [str(self.tmp)]})):
            for target in (self.app, app_sub):
                cwd, err = cfg_mod.validate_cwd(str(target), blocked_cfg)
                self.assertIsNone(cwd, (target, blocked_cfg))
                self.assertTrue(err)
        # APP_ROOT explicitly listed in allowed_roots permits APP_ROOT & docs, but STILL blocks internal/system dirs
        app_allowed = cfg_mod.normalize_config({'allowed_roots': [str(self.app)]})
        self.assertEqual(cfg_mod.validate_cwd(str(self.app), app_allowed), (self.app, ''))
        self.assertEqual(cfg_mod.validate_cwd(str(app_sub), app_allowed), (app_sub, ''))
        denied_targets = [self.state, self.bus, app_pkg]
        for env_var in ('ProgramFiles', 'ProgramFiles(x86)', 'ProgramData'):
            val = os.environ.get(env_var)
            if val and Path(val).is_dir():
                denied_targets.append(Path(val))
        for target in denied_targets:
            with self.subTest(denied=target):
                cwd, err = cfg_mod.validate_cwd(str(target), app_allowed)
                self.assertIsNone(cwd, target)
                self.assertTrue(err)

    def test_f36_single_instance_lock_create_if_missing(self):
        lock = self.state / 'helper_test.lock'
        self.assertFalse(lock.exists())
        # Default create_if_missing=False preserves read-only probe semantics
        with cfg_mod.single_instance_lock(lock, exclusive=False):
            self.assertFalse(lock.exists())
        # create_if_missing=True creates lock file, permits concurrent shared locks, blocks exclusive
        with cfg_mod.single_instance_lock(lock, exclusive=False, create_if_missing=True):
            self.assertTrue(lock.is_file())
            with cfg_mod.single_instance_lock(lock, exclusive=False, create_if_missing=True):
                with self.assertRaises(cfg_mod.BusBusy):
                    with cfg_mod.single_instance_lock(lock, exclusive=True, retry_timeout=0.0):
                        pass
        # Held exclusive lock blocks shared lock with create_if_missing=True
        with cfg_mod.single_instance_lock(lock, exclusive=True):
            with self.assertRaises(cfg_mod.BusBusy):
                with cfg_mod.single_instance_lock(lock, exclusive=False, retry_timeout=0.0, create_if_missing=True):
                    pass

    def test_f22_signaled_process_with_exit_code_259_is_dead(self):
        kernel = mock.Mock()
        kernel.OpenProcess.return_value = 42
        kernel.WaitForSingleObject.return_value = 0  # WAIT_OBJECT_0

        def exited(handle, code):
            code._obj.value = 259
            return True

        kernel.GetExitCodeProcess.side_effect = exited
        with mock.patch.object(cfg_mod, '_win_dll', return_value=kernel):
            self.assertIsNone(cfg_mod._process_token_win32(123))
        kernel.OpenProcess.assert_called_once_with(0x00101000, False, 123)
        kernel.WaitForSingleObject.assert_called_once_with(42, 0)
        kernel.GetExitCodeProcess.assert_not_called()
        kernel.GetProcessTimes.assert_not_called()
        kernel.CloseHandle.assert_called_once_with(42)

    def test_f22_process_token_falls_back_to_query_on_access_denied(self):
        for exit_code, expected in ((259, 'filetime:0000000000000000'), (0, None)):
            kernel = mock.Mock()
            kernel.OpenProcess.side_effect = [0, 42]

            def query(handle, code):
                code._obj.value = exit_code
                return True

            kernel.GetExitCodeProcess.side_effect = query
            with (
                self.subTest(exit_code=exit_code),
                mock.patch.object(cfg_mod, '_win_dll', return_value=kernel),
                mock.patch.object(ctypes, 'get_last_error', return_value=5),
            ):
                self.assertEqual(cfg_mod._process_token_win32(123), expected)
            self.assertEqual(kernel.OpenProcess.call_args_list, [
                mock.call(0x00101000, False, 123), mock.call(0x1000, False, 123),
            ])
            kernel.WaitForSingleObject.assert_not_called()
            kernel.GetExitCodeProcess.assert_called_once()
            kernel.CloseHandle.assert_called_once_with(42)

        with mock.patch.object(cfg_mod, '_process_token_win32', return_value='filetime:0000000000000001'):
            self.assertTrue(cfg_mod._is_pid_alive_win32(123))
            self.assertTrue(cfg_mod._is_pid_alive_win32(123, ''))
            self.assertTrue(cfg_mod._is_pid_alive_win32(123, 'filetime:0000000000000001'))
            self.assertFalse(cfg_mod._is_pid_alive_win32(123, 'filetime:0000000000000002'))
            self.assertFalse(cfg_mod._is_pid_alive_win32(123, 'legacy-random-token'))
        with mock.patch.object(cfg_mod, '_process_token_win32', return_value=''):
            self.assertTrue(cfg_mod._is_pid_alive_win32(123, 'filetime:0000000000000001'))
        with mock.patch.object(cfg_mod, '_process_token_win32', return_value=None):
            self.assertFalse(cfg_mod._is_pid_alive_win32(123, ''))

    def test_f49_registry_path_win32_identity_and_process_token_access_denied(self):
        # 1. read_registry_path (unmocked real function, mocking winreg)
        class FakeKey:
            def __init__(self, value):
                self.value = value
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        fake_winreg = mock.Mock(HKEY_CURRENT_USER=1, HKEY_LOCAL_MACHINE=2)

        def fake_open(hive, sub):
            if hive == 1:
                return FakeKey(r'"%TEST_REG_BASE%\bin";C:\UserTools')
            return FakeKey(r'C:\MachineTools; ;')

        fake_winreg.OpenKey.side_effect = fake_open
        fake_winreg.QueryValueEx.side_effect = lambda key, name: (key.value, 1)
        with (
            mock.patch.object(cfg_mod, 'winreg', fake_winreg),
            mock.patch.dict(os.environ, {'TEST_REG_BASE': r'E:\RegRoot'}),
        ):
            entries = _REAL_READ_REGISTRY_PATH()
        self.assertEqual(entries, [r'E:\RegRoot\bin', r'C:\UserTools', r'C:\MachineTools'])

        fake_winreg.OpenKey.side_effect = OSError('missing')
        with mock.patch.object(cfg_mod, 'winreg', fake_winreg):
            self.assertEqual(_REAL_READ_REGISTRY_PATH(), [])
        with mock.patch.object(cfg_mod, 'winreg', None):
            self.assertEqual(_REAL_READ_REGISTRY_PATH(), [])

        # 2. _win32_user_identity() real contract: non-empty (sam, sid)
        sam, sid = cfg_mod._win32_user_identity()
        self.assertTrue(sam, f'Expected non-empty SAM name, got {sam!r}')
        self.assertRegex(sid, r'^S-1-\d+-', f'Expected valid Windows SID, got {sid!r}')

        # 3. _process_token_win32(winerror=5) returns '' (access denied != exited), other errors return None
        fake_k32 = mock.Mock()
        for err_code, expected in ((5, ''), (87, None)):
            def open_fail(*args, code=err_code):
                ctypes.set_last_error(code)
                return 0

            fake_k32.OpenProcess.side_effect = open_fail
            with self.subTest(err_code=err_code), mock.patch.object(cfg_mod, '_win_dll', return_value=fake_k32):
                self.assertEqual(cfg_mod._process_token_win32(12345), expected)

    def test_a2_02_discover_python_resolves_safe_junctions_and_rejects_unsafe_or_unc_path(self):
        # 1. sys.executable via real uv/Scoop-style NTFS junction resolves to real non-reparse executable
        real_dir = self.tmp / 'cpython-3.14.7-real'
        real_dir.mkdir()
        real_py = real_dir / 'python.exe'
        real_pyw = real_dir / 'pythonw.exe'
        shutil.copyfile(sys.executable, real_py)
        shutil.copyfile(Path(sys.executable).with_name('pythonw.exe'), real_pyw)
        junc_dir = self.tmp / 'cpython-3.14-junc'
        self._mk_junction(junc_dir, real_dir)

        with mock.patch.object(cfg_mod.sys, 'executable', str(junc_dir / 'python.exe')):
            self.assertEqual(cfg_mod.discover_python(), real_py)
            self.assertEqual(cfg_mod.discover_pythonw(), real_pyw)

        # Verify resolved pythonw passes startup._is_valid_pythonw when version probe succeeds
        with mock.patch.object(cfg_mod.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
            self.assertTrue(startup_mod._is_valid_pythonw(real_pyw))
            self.assertFalse(startup_mod._is_valid_pythonw(junc_dir / 'pythonw.exe'))

        # 2. PATH entry via Scoop-style junction resolves to real non-reparse target;
        #    junction pointing to .venv\Scripts or Microsoft\WindowsApps is rejected and falls back.
        venv_real = self.tmp / 'proj_x' / '.venv' / 'Scripts'
        venv_real.mkdir(parents=True)
        (venv_real / 'python.exe').write_bytes(b'venv')
        bad_junc = self.tmp / 'disguised_venv'
        self._mk_junction(bad_junc, venv_real)

        store_real = self.tmp / 'Microsoft' / 'WindowsApps'
        store_real.mkdir(parents=True)
        (store_real / 'python.exe').write_bytes(b'stub')
        store_junc = self.tmp / 'disguised_store'
        self._mk_junction(store_junc, store_real)

        with (
            mock.patch.object(cfg_mod.sys, 'executable', str(bad_junc / 'python.exe')),
            mock.patch.dict(os.environ, {
                'APPDATA': str(self.tmp / 'empty_appdata'),
                'PATH': os.pathsep.join((str(bad_junc), str(store_junc), str(junc_dir))),
            }),
            mock.patch.object(cfg_mod.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)),
        ):
            self.assertEqual(cfg_mod.discover_python(), real_py)
            self.assertEqual(cfg_mod.discover_pythonw(), real_pyw)

        # 3. A1-02: _host_path_entries rejects UNC shares, extended UNC, device paths, and ADS colons
        entries = list(cfg_mod._host_path_entries([
            r'\\evil\share\bin',
            r'\\?\UNC\evil\share\bin',
            r'\??\C:\Windows\System32',
            str(real_dir) + ':stream',
            str(real_dir),
        ]))
        self.assertEqual(entries, [real_dir])

    def test_a2_06_ads_colon_lock_fstat_and_pinned_config_writes(self):
        # 1. ADS colons rejected by _is_local_drive_path and normalize_config
        for bad in (r'C:\Windows::$INDEX_ALLOCATION', str(self.proj_a) + ':evilstream', r'E:\a:b\c'):
            self.assertFalse(cfg_mod._is_local_drive_path(Path(bad)), bad)
            for key in ('allowed_roots', 'attached_projects'):
                with self.assertRaises(ValueError):
                    cfg_mod.normalize_config({key: [bad]})

        # 2. single_instance_lock validates fstat/samestat after open (rejects swapped file identity)
        lock = self.state / 'swap_check.lock'
        lock.write_bytes(b'x')
        with mock.patch.object(cfg_mod.os.path, 'samestat', return_value=False):
            with self.assertRaises(ValueError):
                with cfg_mod.single_instance_lock(lock, exclusive=True):
                    pass

        # 3. load_config (initial creation) and save_config use atomic_write_pinned(..., pin_dirs=(STATE_DIR,))
        cfg_mod.CONFIG_FILE.unlink(missing_ok=True)
        with mock.patch.object(cfg_mod, 'atomic_write_pinned', wraps=cfg_mod.atomic_write_pinned) as pinned:
            cfg = cfg_mod.load_config()
            self.assertEqual(pinned.call_count, 1)
            self.assertEqual(pinned.call_args.args[0], cfg_mod.CONFIG_FILE)
            self.assertEqual(pinned.call_args.kwargs['pin_dirs'], (self.state,))
            cfg_mod.save_config(cfg)
            self.assertEqual(pinned.call_count, 2)
            self.assertEqual(pinned.call_args.kwargs['pin_dirs'], (self.state,))

    def test_f19_save_config_holds_reentrant_lock_during_publish(self):
        lock = cfg_mod.single_instance_lock
        write = cfg_mod.atomic_write_pinned

        def publish(*args, **kwargs):
            with self.assertRaises(cfg_mod.BusBusy), lock(cfg_mod.CONFIG_LOCK_FILE, exclusive=False):
                self.fail('Config published outside the exclusive lock')
            write(*args, **kwargs)

        with (
            mock.patch.object(cfg_mod, 'single_instance_lock', wraps=lock) as acquire,
            mock.patch.object(cfg_mod, 'config_lock', wraps=cfg_mod.config_lock) as config_lock,
            mock.patch.object(cfg_mod, 'atomic_write_pinned', side_effect=publish),
        ):
            cfg_mod.save_config({'max_workers': 3})
            self.assertEqual(cfg_mod.load_config()['max_workers'], 3)
            self.assertEqual(acquire.call_count, 1)
            with cfg_mod.config_lock():
                cfg_mod.save_config({'max_workers': 4})
            self.assertEqual(cfg_mod.load_config()['max_workers'], 4)
            self.assertEqual(config_lock.call_count, 3)
            self.assertEqual(acquire.call_count, 2)

    def test_f19_config_first_write_reads_concurrent_winner(self):
        write = cfg_mod.atomic_write_pinned

        def race(path, value, **kwargs):
            write(path, {'max_workers': 4}, replace=False)
            write(path, value, **kwargs)

        with mock.patch.object(cfg_mod, 'atomic_write_pinned', side_effect=race):
            self.assertEqual(cfg_mod.load_config()['max_workers'], 4)
        self.assertEqual(cfg_mod.load_json(cfg_mod.CONFIG_FILE), {'max_workers': 4})

    def test_missing_config_creation_errors_fail_closed_but_read_only_never_creates(self):
        for operation, error in (('config_lock', cfg_mod.BusBusy), ('atomic_write_pinned', PermissionError)):
            with self.subTest(operation=operation), mock.patch.object(cfg_mod, operation, side_effect=error) as fail:
                self.assertEqual(cfg_mod.load_config(read_only=True), cfg_mod.normalize_config())
                fail.assert_not_called()
                failed = cfg_mod.load_config(read_only=False)
                self.assertIn(error.__name__, failed['_config_error'])
                self.assertIsNone(cfg_mod.validate_cwd(str(self.proj_a), failed)[0])
                self.assertFalse(cfg_mod.CONFIG_FILE.exists())
        self.assertNotIn('_config_error', cfg_mod.load_config())
        self.assertTrue(cfg_mod.CONFIG_FILE.is_file())

    def test_a2_02_a2_04_a2_06_config_ancestor_guards_and_pythonw_order(self):
        # 1. assert_real_dir_ancestors is strictly read-only (never calls mkdir)
        missing_child = self.tmp / 'nonexistent_state_dir'
        self.assertEqual(cfg_mod.assert_real_dir_ancestors(missing_child), missing_child)
        self.assertFalse(missing_child.exists())

        # 2. A2-02 & A2-06: STATE_DIR replaced with NTFS junction fails closed in load_config,
        #    read-only single_instance_lock, and worker_is_alive (even when worker.lock is absent or held in target).
        ext_state = self.tmp / 'ext_state_target'
        ext_state.mkdir()
        (ext_state / 'config.json').write_text('{"max_workers": 4}\n', encoding='utf-8')
        junc_state = self.tmp / 'junc_state'
        self._mk_junction(junc_state, ext_state)
        junc_cfg = junc_state / 'config.json'
        junc_lock = junc_state / 'worker.lock'
        junc_pid = junc_state / 'worker.pid'
        with (
            mock.patch.object(cfg_mod, 'STATE_DIR', junc_state),
            mock.patch.object(cfg_mod, 'CONFIG_FILE', junc_cfg),
            mock.patch.object(cfg_mod, 'LOCK_FILE', junc_lock),
            mock.patch.object(cfg_mod, 'PID_FILE', junc_pid),
        ):
            for ro in (True, False):
                loaded = cfg_mod.load_config(read_only=ro)
                self.assertTrue(loaded.get('_config_error'), (ro, loaded))
            with self.assertRaises(ValueError):
                with cfg_mod.single_instance_lock(junc_lock, exclusive=False, create_if_missing=False):
                    pass
            with self.assertRaises(ValueError):
                cfg_mod.worker_is_alive(junc_lock, junc_pid)

        # Missing config.json + junction config.lock must NOT swallow ValueError (fail-closed _config_error)
        cfg_mod.CONFIG_FILE.unlink(missing_ok=True)
        lock_target = self.tmp / 'bad_cfg_lock_dir'
        lock_target.mkdir()
        self._mk_junction(cfg_mod.CONFIG_LOCK_FILE, lock_target)
        try:
            loaded_bad_lock = cfg_mod.load_config(read_only=False)
            self.assertTrue(loaded_bad_lock.get('_config_error'), loaded_bad_lock)
        finally:
            cfg_mod.CONFIG_LOCK_FILE.rmdir()

        # Reading an existing CONFIG_FILE pins STATE_DIR handles
        cfg_mod.save_config({'max_workers': 3})
        with mock.patch.object(cfg_mod, 'pin_dir_handles', wraps=cfg_mod.pin_dir_handles) as pin_spy:
            loaded_ok = cfg_mod.load_config(read_only=True)
        self.assertNotIn('_config_error', loaded_ok)
        self.assertEqual(loaded_ok['max_workers'], 3)
        pin_spy.assert_called()

        # 3. A2-04: discover_pythonw prefers standard pythonw.exe first, falling back to versioned pythonw3.x.exe
        py_dir = self.tmp / 'ver_pythonw_dir'
        py_dir.mkdir()
        py314 = py_dir / 'python3.14.exe'
        pyw_std = py_dir / 'pythonw.exe'
        pyw314 = py_dir / 'pythonw3.14.exe'
        for p in (py314, pyw_std, pyw314):
            p.write_bytes(b'stub')
        with mock.patch.object(cfg_mod.sys, 'executable', str(py314)):
            self.assertEqual(cfg_mod.discover_pythonw(), pyw_std)
            pyw_std.unlink()
            self.assertEqual(cfg_mod.discover_pythonw(), pyw314)

    def test_a6_07_atomic_write_fsync_and_replace_error_rollback(self):
        for fn_name, fn, kwargs in (
            ('atomic_write', cfg_mod.atomic_write, {}),
            ('atomic_write_pinned', cfg_mod.atomic_write_pinned, {'pin_dirs': (self.state,)}),
        ):
            target = self.state / f'{fn_name}_rollback.json'
            target.write_bytes(b'{"keep": 1}\n')
            for fail_target, fail_attr in ((os, 'fsync'), (os, 'replace')):
                with (
                    self.subTest(fn=fn_name, fail=fail_attr),
                    mock.patch.object(fail_target, fail_attr, side_effect=OSError(f'{fail_attr} boom')),
                ):
                    with self.assertRaises(OSError):
                        fn(target, {'keep': 2}, **kwargs)
                self.assertEqual(target.read_bytes(), b'{"keep": 1}\n')
                self.assertEqual(list(self.state.glob('.tmp-*')), [])

    def test_r4_02_purge_helper_cache_and_check_file_acl_private(self):
        # 1. purge_helper_cache_files removes regular helper artifacts, keeps config, refuses junctions
        cache_dir = self.tmp / 'helper_purge_dir'
        cache_dir.mkdir()
        exe = cache_dir / 'dock_uia_helper_abc123def456.exe'
        sha = cache_dir / 'dock_uia_helper_abc123def456.sha256'
        tmp_cs = cache_dir / '.tmp_dock_uia_abc123_1.cs'
        keep_cfg = cache_dir / 'config.json'
        for p in (exe, sha, tmp_cs, keep_cfg):
            p.write_bytes(b'data')
        victim = self.tmp / 'purge_victim'
        victim.mkdir()
        (victim / 'keep.txt').write_text('safe', encoding='ascii')
        link = cache_dir / 'dock_uia_helper_link.exe'
        self._mk_junction(link, victim)

        removed = cfg_mod.purge_helper_cache_files(cache_dir)
        self.assertEqual(removed, 3)
        self.assertFalse(exe.exists())
        self.assertFalse(sha.exists())
        self.assertFalse(tmp_cs.exists())
        self.assertTrue(keep_cfg.is_file())
        self.assertTrue(os.path.lexists(link))
        self.assertTrue((victim / 'keep.txt').is_file())
        link.rmdir()

        # 2. ensure_private_dir_acl auto-purges pre-planted helper files when tightening from unsafe ACL
        icacls = Path(CMD).with_name('icacls.exe')
        acl_dir = self.tmp / 'tighten_purge_dir'
        acl_dir.mkdir()
        grant = subprocess.run(
            [str(icacls), str(acl_dir), '/grant', '*S-1-1-0:(OI)(CI)M'],
            capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(grant.returncode, 0, grant.stderr)
        pre_exe = acl_dir / 'dock_uia_helper_deadbeef0001.exe'
        pre_sha = acl_dir / 'dock_uia_helper_deadbeef0001.sha256'
        pre_exe.write_bytes(b'planted-exe')
        pre_sha.write_text('0' * 64 + '\n', encoding='ascii')

        tight = cfg_mod.ensure_private_dir_acl(acl_dir)
        self.assertTrue(tight['ok'], tight)
        self.assertTrue(tight['tightened'], tight)
        self.assertFalse(pre_exe.exists())
        self.assertFalse(pre_sha.exists())

        # Re-created helper inside already-tightened dir survives subsequent ensure_private_dir_acl
        legit_exe = acl_dir / 'dock_uia_helper_111122223333.exe'
        legit_exe.write_bytes(b'legit')
        second = cfg_mod.ensure_private_dir_acl(acl_dir)
        self.assertTrue(second['ok'], second)
        self.assertFalse(second['tightened'], second)
        self.assertTrue(legit_exe.is_file())

        # 3. check_file_acl_private passes on private file, fails closed on broad read/write ACE or untrusted owner
        ok_res = cfg_mod.check_file_acl_private(legit_exe)
        self.assertTrue(ok_res['ok'], ok_res)
        self.assertNotIn('owner_sid', ok_res)
        self.assertEqual(ok_res['warnings'], [])

        for perm in ('R', 'F'):
            grant_f = subprocess.run(
                [str(icacls), str(legit_exe), '/grant', f'*S-1-1-0:{perm}'],
                capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(grant_f.returncode, 0, grant_f.stderr)
            bad_res = cfg_mod.check_file_acl_private(legit_exe)
            self.assertFalse(bad_res['ok'], (perm, bad_res))
            self.assertTrue(bad_res['warnings'])
            reset_f = subprocess.run(
                [str(icacls), str(legit_exe), '/remove:g', '*S-1-1-0'],
                capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(reset_f.returncode, 0, reset_f.stderr)
        self.assertTrue(cfg_mod.check_file_acl_private(legit_exe)['ok'])

        with mock.patch.object(cfg_mod, '_file_owner_sid_win32', return_value=('S-1-5-21-999-888-777-1001', '')):
            foreign = cfg_mod.check_file_acl_private(legit_exe)
        self.assertFalse(foreign['ok'])
        self.assertTrue(any('所有者' in w for w in foreign['warnings']))

        self.assertFalse(cfg_mod.check_file_acl_private(acl_dir / 'missing.exe')['ok'])
        self.assertFalse(cfg_mod.check_file_acl_private(acl_dir)['ok'])
        junc_parent = self.tmp / 'junc_acl_parent'
        self._mk_junction(junc_parent, acl_dir)
        self.assertFalse(cfg_mod.check_file_acl_private(junc_parent / legit_exe.name)['ok'])

    def test_a1_05_a2_01_a2_02_a2_05_tool_discovery_bus_read_acl_pin_and_safe_removal(self):
        # 1. A1-05: discover_pwsh & discover_node reject UNC, unsafe reparse targets, and disguised project bins
        venv_bin = self.proj_a / 'node_modules' / '.bin'
        venv_bin.mkdir(parents=True)
        (venv_bin / 'node.exe').write_bytes(b'decoy')
        disguised_nvm = self.tmp / 'nvm_bad_link'
        self._mk_junction(disguised_nvm, venv_bin)

        with mock.patch.dict(os.environ, {
            'PATH': '',
            'NVM_SYMLINK': str(disguised_nvm),
            'ProgramFiles': r'\\evil\share\pf',
            'LOCALAPPDATA': r'\\evil\share\local',
        }):
            self.assertIsNone(cfg_mod.discover_node(''))
            self.assertEqual(cfg_mod.discover_pwsh(''), cfg_mod.system_powershell_exe())

        # Valid local NVM_SYMLINK junction pointing to a safe local Node directory is accepted
        real_node_dir = self.tmp / 'nvm_v22'
        real_node_dir.mkdir()
        (real_node_dir / 'node.exe').write_bytes(b'node')
        safe_nvm = self.tmp / 'nvm_safe_link'
        self._mk_junction(safe_nvm, real_node_dir)
        with mock.patch.dict(os.environ, {
            'PATH': '',
            'NVM_SYMLINK': str(safe_nvm),
            'ProgramFiles': str(self.tmp / 'no_pf'),
            'LOCALAPPDATA': str(self.tmp / 'no_local'),
        }):
            self.assertEqual(cfg_mod.discover_node(''), safe_nvm / 'node.exe')

        # Unsafe reparse check runs before is_file()/resolve() on ProgramFiles/NVM_SYMLINK candidates
        with (
            mock.patch.dict(os.environ, {
                'PATH': '',
                'NVM_SYMLINK': str(safe_nvm),
                'ProgramFiles': str(self.tmp / 'pf_reparse'),
                'LOCALAPPDATA': str(self.tmp / 'no_local'),
            }),
            mock.patch.object(cfg_mod, '_check_reparse_targets_safe', return_value=(False, 'unc')) as chk,
        ):
            self.assertIsNone(cfg_mod.discover_node(''))
            self.assertGreaterEqual(chk.call_count, 1)

        # 2. A2-01: CENTRAL_BUS_DIR checks and tightens unauthorized read ACEs (inherited & explicit)
        (self.bus / 'in').mkdir()
        with (
            self._dacl('(A;ID;FR;;;BU)(A;;FR;;;S-1-5-21-2)'),
            mock.patch.object(cfg_mod, '_lookup_sid_principal', side_effect=[r'BUILTIN\Users', r'DESKTOP\Reader']),
        ):
            report, explicit = cfg_mod._inspect_dir_acl(self.bus)
        self.assertFalse(report['ok'])
        self.assertEqual(explicit, ['DESKTOP\\Reader'])
        self.assertTrue(any('读' in w for w in report['warnings']))
        self.assertIn('/remove:g "DESKTOP\\Reader"', report['remediation'])

        icacls = Path(CMD).with_name('icacls.exe')
        self.assertTrue(cfg_mod.ensure_private_dir_acl(self.bus)['ok'])
        grant_r = subprocess.run(
            [str(icacls), str(self.bus), '/grant', '*S-1-1-0:(OI)(CI)R'],
            capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(grant_r.returncode, 0, grant_r.stderr)
        before_bus = cfg_mod.check_dir_acl(self.bus)
        self.assertFalse(before_bus['ok'], before_bus)
        self.assertTrue(any('读' in w for w in before_bus['warnings']))
        after_bus = cfg_mod.ensure_private_dir_acl(self.bus)
        self.assertTrue(after_bus['ok'], after_bus)
        self.assertTrue(after_bus['tightened'], after_bus)
        self.assertTrue(cfg_mod.check_dir_acl(self.bus)['ok'])

        # 3. A2-02: pin_real_dir rejects intermediate reparse ancestors BEFORE calling CreateFileW
        junc_anc = self.tmp / 'pin_junc_anc'
        target_anc = self.tmp / 'pin_real_target'
        (target_anc / 'sub').mkdir(parents=True)
        self._mk_junction(junc_anc, target_anc)
        fake_k32 = mock.Mock()
        with (
            mock.patch.object(cfg_mod, '_win_dll', return_value=fake_k32),
            contextlib.ExitStack() as stack,
        ):
            self.assertFalse(cfg_mod.pin_real_dir(junc_anc / 'sub', stack))
            self.assertFalse(cfg_mod.pin_real_dir(junc_anc, stack))
            fake_k32.CreateFileW.assert_not_called()
        with contextlib.ExitStack() as stack, self.assertRaises(FileNotFoundError):
            cfg_mod.pin_real_dir(self.tmp / 'does_not_exist_dir', stack)

        # 4. A2-05: safe_unlink_real_file and safe_remove_real_dir pin parent & traversed handles
        rm_root = self.tmp / 'pinned_removal'
        rm_sub = rm_root / 'nested'
        rm_sub.mkdir(parents=True)
        f1 = rm_root / 'a.txt'
        f2 = rm_sub / 'b.txt'
        f1.write_text('a', encoding='ascii')
        f2.write_text('b', encoding='ascii')
        f2.chmod(stat.S_IREAD)

        with mock.patch.object(cfg_mod, 'pin_dir_handles', return_value=False):
            self.assertFalse(cfg_mod.safe_unlink_real_file(f1, expected_dir=rm_root))
        self.assertTrue(f1.is_file())

        with mock.patch.object(cfg_mod, 'pin_dir_handles', wraps=cfg_mod.pin_dir_handles) as pin_spy:
            self.assertTrue(cfg_mod.safe_unlink_real_file(f1, expected_dir=rm_root))
        self.assertFalse(f1.exists())
        pin_spy.assert_called_once()
        self.assertIn(rm_root.absolute(), pin_spy.call_args.args[0])

        pinned_dirs: list[Path] = []
        orig_pin_real = cfg_mod.pin_real_dir

        def spy_pin(path, stack):
            pinned_dirs.append(Path(path).absolute())
            return orig_pin_real(path, stack)

        with mock.patch.object(cfg_mod, 'pin_real_dir', side_effect=spy_pin):
            self.assertTrue(cfg_mod.safe_remove_real_dir(rm_root))
        self.assertFalse(rm_root.exists())
        self.assertIn(self.tmp.absolute(), pinned_dirs)
        self.assertIn(rm_root.absolute(), pinned_dirs)
        self.assertIn(rm_sub.absolute(), pinned_dirs)

    def test_tighten_dir_acl_falls_back_after_icacls_failure_only_with_valid_sid(self):
        icacls = Path(CMD).with_name('icacls.exe')
        sid = 'S-1-5-21-1'
        denied = subprocess.CompletedProcess([], 1, stderr=b'access denied')
        for user_sid, fallback_error in ((sid, ''), (sid, 'DACL failed'), ('', ''), ('invalid', '')):
            with (
                self.subTest(sid=user_sid, error=fallback_error),
                mock.patch.object(cfg_mod, '_win32_user_identity', return_value=('DOMAIN\\Me', user_sid)),
                mock.patch.object(subprocess, 'run', return_value=denied) as run,
                mock.patch.object(cfg_mod, '_set_private_dir_dacl_win32', return_value=fallback_error) as fallback,
            ):
                error = cfg_mod._tighten_dir_acl(self.state, ['Everyone'], icacls)
                self.assertIn('/inheritance:r', run.call_args_list[0].args[0])
                if user_sid != sid:
                    fallback.assert_not_called()
                    self.assertIn('access denied', error)
                    continue
                self.assertEqual(run.call_count, 2)
                fallback.assert_called_once_with(self.state, sid)
                if fallback_error:
                    self.assertIn('access denied', error)
                    self.assertIn(fallback_error, error)
                else:
                    self.assertEqual(error, '')

    def test_tighten_dir_acl_uses_win32_sddl_on_orphan_sid(self):
        target = self.tmp / 'orphan_sid_dir'
        target.mkdir()
        _, sid = cfg_mod._win32_user_identity()
        self.assertTrue(sid.upper().startswith('S-1-'))
        # Real Win32 protected DACL application succeeds and passes check_dir_acl(check_read=True).
        self.assertEqual(cfg_mod._set_private_dir_dacl_win32(target, sid), '')
        self.assertTrue(cfg_mod.check_dir_acl(target, check_read=True)['ok'])

        # Avoid icacls /remove:g altogether for unmapped SIDs (Win32 1332).
        icacls = cfg_mod._system32_exe('icacls.exe')
        self.assertIsNotNone(icacls)
        with (
            mock.patch.object(cfg_mod.subprocess, 'run') as run,
            mock.patch.object(cfg_mod, '_set_private_dir_dacl_win32', wraps=cfg_mod._set_private_dir_dacl_win32) as sddl,
        ):
            err = cfg_mod._tighten_dir_acl(target, ['S-1-5-21-111-222-333-9999'], icacls)
        run.assert_not_called()
        self.assertEqual(err, '')
        sddl.assert_called_once_with(target, sid)
        self.assertTrue(cfg_mod.check_dir_acl(target, check_read=True)['ok'])

    def test_f04_central_bus_acl_covers_quarantined_in_and_keeps_lock_in_state(self):
        qdir = self.bus / 'quarantined-in'
        qdir.mkdir(parents=True, exist_ok=True)
        qfile = qdir / 'old.json'
        qfile.write_text('{"id":"old"}\n', encoding='utf-8')
        icacls = str(Path(CMD).with_name('icacls.exe'))
        subprocess.run([icacls, str(qfile), '/grant', '*S-1-1-0:R'],
                       capture_output=True, check=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertIn(qdir, cfg_mod._private_dir_key_subdirs(self.bus))
        report = cfg_mod.check_dir_acl(self.bus)
        self.assertFalse(report['ok'])
        self.assertIn(str(qfile), '\n'.join(report['warnings']))
        with mock.patch.object(cfg_mod, 'purge_helper_cache_files', wraps=cfg_mod.purge_helper_cache_files) as purge:
            res = cfg_mod.ensure_private_dir_acl(self.bus)
            purge.assert_not_called()
        self.assertTrue(res['ok'] and res['tightened'], res)
        self.assertFalse((self.bus / 'helper_compile.lock').exists())
        self.assertTrue((self.state / 'helper_compile.lock').is_file())
        self.assertTrue(cfg_mod.check_dir_acl(self.bus)['ok'])

    def test_f05_startup_pythonw_acl_allows_non_surrogate_reparse_runtime_dll(self):
        py_dir = self.tmp / 'py_wof'
        py_dir.mkdir()
        pyw = py_dir / 'pythonw.exe'
        dll = py_dir / 'python314.dll'
        pyw.touch()
        dll.touch()
        real_scandir = os.scandir

        class _FakeEntry:
            def __init__(self, path: Path, tag: int):
                self.name = path.name
                self.path = str(path)
                self._tag = tag

            def stat(self, *, follow_symlinks=True):
                base = Path(self.path).lstat()
                return mock.Mock(
                    st_mode=base.st_mode,
                    st_file_attributes=base.st_file_attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT,
                    st_reparse_tag=self._tag,
                )

        def fake_scandir(path):
            if Path(path) == py_dir:
                return contextlib.nullcontext([_FakeEntry(dll, current_tag)])
            return real_scandir(path)

        with (
            mock.patch.object(startup_mod, '_check_ancestor_dirs_write_acl', return_value=[]),
            mock.patch.object(startup_mod, 'check_dir_acl', return_value={'ok': True, 'warnings': [], 'remediation': ''}),
            mock.patch.object(startup_mod, '_check_file_write_acl', return_value={'ok': True, 'warnings': [], 'remediation': ''}),
            mock.patch.object(os, 'scandir', side_effect=fake_scandir),
        ):
            current_tag = 0x80000017  # IO_REPARSE_TAG_WOF (CompactOS, non-surrogate)
            self.assertTrue(self.real_check_startup_pythonw_acl(pyw)['ok'])
            current_tag = 0xA000000C  # IO_REPARSE_TAG_SYMLINK (name surrogate)
            res = self.real_check_startup_pythonw_acl(pyw)
            self.assertFalse(res['ok'])
            self.assertIn(str(dll), '\n'.join(res['warnings']))

    def test_f06_ensure_real_dir_normalizes_relative_dotdot_and_extended_paths(self):
        # 1. Relative path under a junctioned CWD rejects the ancestor junction before mkdir.
        target = self.tmp / 'j_target'
        target.mkdir()
        link = self.tmp / 'j_cwd'
        self._mk_junction(link, target)
        with contextlib.chdir(link):
            with self.assertRaises(ValueError):
                cfg_mod.ensure_real_dir(Path('sub/leaf'))
        self.assertFalse((target / 'sub').exists())

        # 2. Path with missing/.. normalizes first and never creates the missing component.
        dotdot = self.tmp / 'never_created' / '..' / 'actual_dir'
        created = cfg_mod.ensure_real_dir(dotdot)
        self.assertEqual(created, self.tmp / 'actual_dir')
        self.assertTrue(created.is_dir())
        self.assertFalse((self.tmp / 'never_created').exists())

        # 3. Extended-length prefix is stripped and normalized.
        ext = cfg_mod.ensure_real_dir(Path('\\\\?\\' + str(self.tmp / 'ext_dir')))
        self.assertEqual(ext, self.tmp / 'ext_dir')
        self.assertTrue(ext.is_dir())

    def test_recursion_guard_env_injection_and_dock_log_cleanup(self):
        # 1. check_recursion_guard blocks host command env, .gemini-bus path, and Gemini.exe ancestor.
        self.assertEqual(
            cfg_mod.check_recursion_guard(
                self.tmp, env_map={}, process_cwd=self.tmp, ancestor_names=['Antigravity.exe', 'explorer.exe'],
            ),
            (False, ''),
        )
        blocked, msg = cfg_mod.check_recursion_guard(
            self.tmp, env_map={'gemini_bus_in_host_command': '1'}, process_cwd=self.tmp, ancestor_names=[],
        )
        self.assertTrue(blocked)
        self.assertIn(cfg_mod.ENV_IN_HOST_COMMAND, msg)
        self.assertEqual(
            cfg_mod.check_recursion_guard(
                self.tmp, env_map={cfg_mod.ENV_IN_HOST_COMMAND: '0'}, process_cwd=self.tmp, ancestor_names=[],
            ),
            (False, ''),
        )
        blocked_cwd, _ = cfg_mod.check_recursion_guard(
            self.tmp / '.gemini-bus' / 'dock' / 't1', env_map={}, process_cwd=self.tmp, ancestor_names=[],
        )
        self.assertTrue(blocked_cwd)
        blocked_pcwd, _ = cfg_mod.check_recursion_guard(
            self.tmp, env_map={}, process_cwd=self.tmp / '.GEMINI-BUS', ancestor_names=[],
        )
        self.assertTrue(blocked_pcwd)
        blocked_proc, proc_msg = cfg_mod.check_recursion_guard(
            self.tmp, env_map={}, process_cwd=self.tmp, ancestor_names=['cmd.exe', 'Gemini.exe'],
        )
        self.assertTrue(blocked_proc)
        self.assertIn('Gemini.exe', proc_msg)
        # Test-only bypass disables all recursion checks.
        self.assertEqual(
            cfg_mod.check_recursion_guard(
                self.tmp / '.gemini-bus',
                env_map={cfg_mod.ENV_IN_HOST_COMMAND: '1', cfg_mod.ENV_ALLOW_NESTED: '1'},
                process_cwd=self.tmp / '.gemini-bus',
                ancestor_names=['Gemini.exe'],
            ),
            (False, ''),
        )
        # Live Win32 ancestor walk works and never false-positives on normal test runner.
        ancestors = cfg_mod._ancestor_process_names_win32()
        self.assertTrue(ancestors)
        self.assertNotIn('gemini.exe', [a.casefold() for a in ancestors])

        # 2. build_host_env strips GEMINI_SUBAGENT_ALLOW_NESTED and build_argv injects host command markers.
        env = cfg_mod.build_host_env(self.tmp, extra={cfg_mod.ENV_ALLOW_NESTED: '1', 'FOO': 'bar'}, registry_path=[])
        self.assertNotIn(cfg_mod.ENV_ALLOW_NESTED, env)
        self.assertEqual(env['FOO'], 'bar')
        row = {
            'id': 'host_cmd_42', 'kind': 'cmd', 'shell': 'cmd', 'cmd': 'echo hi', 'cwd': str(self.tmp),
            'env_json': json.dumps({cfg_mod.ENV_IN_HOST_COMMAND: '0', cfg_mod.ENV_ALLOW_NESTED: '1'}),
        }
        _, child_env = exec_mod.build_argv(row, None, registry_path=[])
        self.assertEqual(child_env[cfg_mod.ENV_IN_HOST_COMMAND], '1')
        self.assertEqual(child_env[cfg_mod.ENV_HOST_TASK_ID], 'host_cmd_42')
        self.assertNotIn(cfg_mod.ENV_ALLOW_NESTED, child_env)

        # 3. cleanup_pruned_files removes pruned dock event logs cleanly.
        dock_logs = self.tmp / 'state_clean' / cfg_mod.DOCK_LOGS_SUBDIR
        dock_logs.mkdir(parents=True)
        pruned_log = dock_logs / 'dock_123_abcd.log'
        kept_log = dock_logs / 'dock_999_keep.log'
        pruned_log.write_text('{"event":"task_created"}\n', encoding='utf-8')
        kept_log.write_text('{"event":"task_created"}\n', encoding='utf-8')
        cfg_mod.cleanup_pruned_files(
            {'tasks': [], 'dock_tasks': [{'task_id': 'dock_123_abcd'}], 'dock_handoff_dirs': []},
            state_dir=self.tmp / 'state_clean',
        )
        self.assertFalse(pruned_log.exists())
        self.assertTrue(kept_log.exists())


if __name__ == '__main__':
    unittest.main()
