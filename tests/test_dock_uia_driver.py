"""Isolated Windows UI Automation driver, cloak, folder grant, and compiled helper tests."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import shutil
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
import gemini_bus.dock as dock_mod
import gemini_bus.dock_uia as uia_mod
import gemini_bus.dock_uia_win32 as win32_mod

from tests._helpers import CompiledHelperCase, IsolatedBusTestCase, has_interactive_desktop


class TestDockUiaDriverUnit(IsolatedBusTestCase):
    _doc = staticmethod(CompiledHelperCase._doc)

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(os, 'fsync', lambda _fd: None))
        self.drv = uia_mod.GeminiDockDriver()

    def test_a6_07_unit_class_blocks_unmocked_run_helper(self):
        self.assertFalse(self._allow_real_helper)
        with self.assertRaisesRegex(AssertionError, r'Unmocked GeminiDockDriver\._run_helper'):
            self.drv._run_helper('inspect')

    def test_driver_inherits_isolated_runtime_paths(self):
        self.assertEqual(self.drv.state_dir, self.state)
        self.assertEqual(self.drv._cloak_state_path().parent, self.state)
        self.assertEqual(cli.DB_FILE, self.state / 'bus.db')
        self.assertEqual(dock_mod.DB_FILE, cli.DB_FILE)
        self.assertEqual(cfg_mod.CENTRAL_BUS_DIR, self.bus)
        self.assertFalse(self.drv.is_folder_mounted(self.app))

    def test_tightened_helper_cache_excludes_readers_and_rejects_surviving_files(self):
        stub = 'class Helper {}'
        stub_cs = self.tmp / 'helper.cs'
        stub_cs.write_text(stub, encoding='utf-8')
        digest = win32_mod.helper_sources_digest([(stub_cs.name, stub)])
        exe = self.state / f'dock_uia_helper_{digest}.exe'
        sha = exe.with_suffix('.sha256')
        exe.write_bytes(b'old')
        sha.write_text(hashlib.sha256(b'old').hexdigest(), encoding='ascii')
        lock_states = []

        def failed_purge(target):
            self.assertEqual(target, self.state)
            lock_states.append(win32_mod._COMPILE_LOCK.locked())
            reader = pool.submit(win32_mod.verify_helper_integrity_locked, exe, sha,
                                 retry_timeout=0, raise_on_busy=True)
            with self.assertRaises(cfg_mod.BusBusy):
                reader.result(timeout=3)
            return 0

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            mock.patch.object(cfg_mod, '_inspect_dir_acl', return_value=({'ok': False}, [])),
            mock.patch.object(cfg_mod, '_tighten_dir_acl', return_value=''),
            mock.patch.object(cfg_mod, 'check_dir_acl', return_value={'ok': True}),
            mock.patch.object(cfg_mod, 'purge_helper_cache_files', failed_purge),
            mock.patch.object(win32_mod, 'purge_helper_cache_files', failed_purge),
            mock.patch.object(win32_mod, 'ensure_private_dir_acl', wraps=cfg_mod.ensure_private_dir_acl) as acl,
            mock.patch.object(win32_mod, '_verify_helper_integrity') as verify,
            self.assertRaises(win32_mod._UiaHelperUnsafeError),
        ):
            win32_mod.ensure_compiled_helper(self.state, helper_cs_files=(stub_cs,), find_csc=win32_mod._find_csc)
        acl.assert_called_once_with(self.state)
        self.assertEqual(lock_states, [False, True])
        verify.assert_not_called()

    def test_compile_timeout_respects_remaining_budget_without_tripping_breaker(self):
        stub_cs = self.tmp / 'helper_timeout.cs'
        stub_cs.write_text('class Helper {}', encoding='utf-8')

        def check_acl(target):
            clock.monotonic.return_value += 0.25
            return {'ok': True}

        with (
            mock.patch.object(win32_mod, 'time') as clock,
            mock.patch.object(uia_mod, 'time', clock),
            mock.patch.object(uia_mod, 'HELPER_CS_FILES', (stub_cs,)),
            mock.patch.object(win32_mod, 'ensure_private_dir_acl', check_acl),
            mock.patch.object(uia_mod, '_find_csc', return_value=(Path('csc.exe'), Path('WPF'))),
            mock.patch.object(win32_mod, '_compile_helper', wraps=win32_mod._compile_helper) as compile_helper,
            mock.patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('csc', 0.25)) as run,
        ):
            clock.monotonic.return_value = 10.0
            with self.assertRaises(cfg_mod.BusBusy):
                uia_mod._ensure_compiled_helper(self.state, lock_timeout=0.25)
            compile_helper.assert_not_called()
            with self.assertRaises(cfg_mod.BusBusy) as busy:
                uia_mod._ensure_compiled_helper(self.state, lock_timeout=0.5)
            self.assertEqual(str(busy.exception), str(self.state / 'helper_compile.lock'))
            self.assertEqual(compile_helper.call_args.kwargs['timeout'], 0.25)
            self.assertEqual(run.call_args.kwargs['timeout'], 0.25)
            result = self.real_run_helper(self.drv, 'inspect', timeout=0.5)
            self.assertEqual(result['error'], 'uia_timeout')
            self.assertEqual(self.drv._helper_fail_error, '')
            with self.assertRaises(RuntimeError):
                uia_mod._ensure_compiled_helper(self.state, lock_timeout=31.0)
            self.assertEqual(run.call_args.kwargs['timeout'], 30.0)
        self.assertFalse(list(self.state.glob('.tmp_dock_uia_*')))

    def test_f55_stop_conversation_requires_running_and_restores_original(self):
        drv = self.drv
        with mock.patch.object(drv, '_find_primary_pids', return_value=(None, [])) as lookup:
            self.assertEqual(drv.stop_conversation('!')['error'], 'invalid_conversation_id')
            lookup.assert_not_called()
            self.assertEqual(drv.stop_conversation('target_conv')['error'], 'dock_not_running')

        original = dict(ok=True, has_doc=True, conversation_id='orig_conv', ui_mode='chat', current_model='carbon')
        with (
            mock.patch.object(drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(drv, '_inspect_before_borrow', return_value=original) as inspect_state,
            mock.patch.object(drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(drv, '_open_conversation', return_value=self._doc('target_conv')) as navigate,
            mock.patch.object(drv, '_stop_generation', wraps=drv._stop_generation) as stop,
            mock.patch.object(
                drv, '_run_helper', return_value={'ok': True, 'stopped': True, 'conversation_id': 'target_conv'},
            ) as helper,
            mock.patch.object(drv, '_restore_after_borrow') as restore,
        ):
            for field, error in [('input_has_draft', 'user_draft_present'),
                                 ('needs_approval', 'window_blocked_by_approval')]:
                inspect_state.return_value = {**original, field: True}
                refused = drv.stop_conversation('target_conv')
                self.assertFalse(refused['ok'])
                self.assertEqual(refused['error'], error)
            navigate.assert_not_called()
            stop.assert_not_called()
            restore.assert_not_called()
            inspect_state.return_value = original
            result = drv.stop_conversation('target_conv')
        self.assertTrue(result['ok'] and result['stopped'], result)
        navigate.assert_called_once_with(['42'], 'target_conv', cancel_event=None)
        helper.assert_called_once_with('stop_gen', '--conversation=target_conv', '42', timeout=mock.ANY)
        stop.assert_called_once_with(['42'], 'target_conv')
        restore.assert_called_once()
        self.assertEqual(restore.call_args.args, (['42'], 'orig_conv', ''))
        self.assertEqual(restore.call_args.kwargs['orig_model'], '')

    def test_confirmed_helper_results_survive_deadline_boundary(self):
        for command, reply in (
            ('stop_gen', {'ok': True, 'stopped': True}),
            ('set_mode', {'ok': True, 'ui_mode': 'task'}),
            ('set_model', {'ok': True, 'current_model': 'neon'}),
            ('set_folder', {'ok': True, 'bound': True}),
        ):
            with (
                self.subTest(command=command),
                mock.patch.object(uia_mod, 'time') as clock,
                mock.patch.object(self.drv, '_run_helper', return_value=reply) as run,
            ):
                clock.monotonic.side_effect = [9.0, 10.0]
                state = self.drv._run_before_deadline(command, timeout=15.0, deadline=10.0)
                run.assert_called_once_with(command, timeout=1.0)
                self.assertEqual(state, reply)

    def test_f55_new_chat_clean_guards_and_transient_retry(self):
        bare = self._doc(current_model='carbon')
        with (
            mock.patch.object(self.drv, '_run_helper', return_value=bare) as helper,
            mock.patch.object(uia_mod, 'time', wraps=time) as clock,
        ):
            clock.sleep.return_value = None
            self.assertEqual(self.drv._new_chat(['42']), bare)
            helper.assert_called_once_with('new_chat', '42', timeout=mock.ANY)
            for field, error in [('input_has_draft', 'user_draft_present'),
                                 ('needs_login', 'needs_login'), ('needs_approval', 'needs_approval')]:
                helper.return_value = {**bare, field: True}
                result = self.drv._new_chat(['42'])
                self.assertFalse(result['ok'])
                self.assertEqual(result['error'], error)
            helper.reset_mock()
            helper.side_effect = [
                {'ok': False, 'error': 'new_chat_not_found'},
                {'ok': False, 'error': 'new_chat_not_navigated'},
                self._doc('orig_conv', resp_count=1), bare,
            ]
            result = self.drv._new_chat(['42'])
        self.assertEqual([c.args[0] for c in helper.call_args_list], ['new_chat'] * 3 + ['inspect'])
        self.assertEqual(result, bare)

    def test_open_conversation_retries_and_verifies_returned_document(self):
        target = self._doc('AbCd1234')
        responses = [
            {'ok': False, 'error': 'conversation_not_found'},
            {'ok': False, 'error': 'open_conversation_not_navigated'}, target, self._doc('other123'),
        ]
        with (
            mock.patch.object(self.drv, '_run_helper', side_effect=responses) as run,
            mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False),
        ):
            self.assertEqual(self.drv._open_conversation(['42'], 'abcd1234'), target)
            self.assertEqual(self.drv._open_conversation(['42'], 'abcd1234')['error'], 'conversation_switch_mismatch')
        self.assertEqual([c.args for c in run.call_args_list], [('open_conv', uia_mod._b64('abcd1234'), '42')] * 4)

    def test_f55_gemini_exe_override_version_and_direct_fallback(self):
        base = Path(os.environ['LOCALAPPDATA']) / 'Google/Gemini'
        override = self.tmp / 'override.exe'
        with mock.patch.dict(os.environ, GEMINI_DESKTOP_EXE=str(override)):
            self.assertIsNone(self.drv.discover_gemini_exe())
            base.mkdir(parents=True)
            direct = base / 'Gemini.exe'
            direct.touch()
            self.assertEqual(self.drv.discover_gemini_exe(), direct)
            for version in ('1.10.10', '1.9.5', '1.10.2'):
                folder = base / f'app-{version}'
                folder.mkdir()
                (folder / 'Gemini.exe').touch()
            self.assertEqual(self.drv.discover_gemini_exe(), base / 'app-1.10.10/Gemini.exe')
            override.touch()
            self.assertEqual(self.drv.discover_gemini_exe(), override)

    def test_f55_primary_minimized_ready_and_timeout(self):
        drv = uia_mod.GeminiDockDriver(state_dir=self.state, startup_timeout=5)
        minimized = dict(ok=True, iconic=True, window_visible=False, has_doc=False)
        ready = dict(ok=True, logged_in=True, has_quill=True, controls_summary={'has_new_chat': True})
        with (
            mock.patch.object(drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})) as cloak,
            mock.patch.object(drv, '_run_helper', side_effect=[minimized, ready]) as helper,
        ):
            result = drv.ensure_running()
            self.assertTrue(result['ok'] and result['logged_in'], result)
            cloak.assert_called_once_with()
            self.assertTrue(result['was_cloaked_for_ready'])
            self.assertEqual([call.args[0] for call in helper.call_args_list], ['inspect', 'inspect'])
        with (
            mock.patch.object(drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(drv, '_run_helper', return_value={'ok': True, 'has_doc': True}),
            mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False),
            mock.patch.object(uia_mod, 'time') as clock,
        ):
            clock.monotonic.side_effect = [0, 1, 6]
            result = drv.ensure_running()
        self.assertFalse(result['ok'])
        self.assertEqual(result['error'], 'startup_timeout')

    def test_shell_readiness_requires_gemini_login_and_new_chat_on_non_composer_routes(self):
        base = 'https://gemini.google.com'
        shell = self._doc(has_quill=False, logged_in=True, controls_summary={'has_new_chat': True})
        ready = self._doc(logged_in=True, controls_summary={'has_new_chat': True})
        self.enterContext(mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])))
        self.enterContext(mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False))
        for path in ('/usage', '/u/2/settings', '/gems', '/mystuff', '/apparel',
                     '/app/gems', '/u/2/app/Settings/profile', '/app/mystuff'):
            state = dict(shell, url=base + path + '?private=1#section')
            with self.subTest(path=path), mock.patch.object(self.drv, '_run_helper', side_effect=[state]):
                result = self.drv.ensure_running()
                self.assertTrue(result['ok'] and result['logged_in'], result)
                self.assertEqual(result['url'], base + path)
        for fields in (
            {'url': base + '/app'}, {'url': base + '/u/2/app/abc123'}, {'url': base + '/APP/settings'},
            {'url': base + '/app/abc123/settings'}, {'url': base + '/app/mini'},
            {'url': base + '/u/2/app/signin'}, {'url': base + '/app/login'},
            {'url': base + '/app/logout'}, {'url': base + '/app/auth/session'},
            {'url': base + '/login'}, {'url': base + '/mini'},
            {'url': base + '/u/2/signin'}, {'url': 'https://other.test/usage'},
            {'url': 'https://user@gemini.google.com/usage'}, {'url': base + ':444/usage'},
            {'url': base + '/usage', 'logged_in': False}, {'url': base + '/usage', 'controls_summary': {}},
        ):
            with self.subTest(fields=fields), mock.patch.object(
                self.drv, '_run_helper', side_effect=[dict(shell, **fields), ready],
            ) as run:
                self.assertTrue(self.drv.ensure_running()['ok'])
                self.assertEqual(run.call_count, 2)

    def test_failed_shell_navigation_preserves_same_route_only(self):
        base = 'https://gemini.google.com/u/1'
        initial = self._doc(has_quill=False, logged_in=True, controls_summary={'has_new_chat': True})
        self.enterContext(mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])))
        self.enterContext(mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})))
        self.enterContext(mock.patch.object(self.drv, '_inspect_before_borrow', return_value=initial))
        for invoke, method, error in (
            (lambda: self.drv.fast_submit_task('test'), '_new_chat', 'new_chat_not_found'),
            (lambda: self.drv.inspect_conversation('target01'), '_open_conversation', 'conversation_not_found'),
        ):
            for origin, path, clicked, restore_expected in (
                ('/usage', '/usage#after', False, False), ('/usage', '/usage/', True, False),
                ('/usage', '/settings', False, True), ('/usage', '/app/other01', True, True),
                ('/app/gems', '/app/gems#after', False, False), ('/app/gems', '/app/settings', False, True),
            ):
                initial['url'] = base + origin + '?before=1'
                failure = dict(ok=False, error=error, url=base + path, clicked=clicked)
                with (
                    self.subTest(method=method, path=path),
                    mock.patch.object(self.drv, method, return_value=failure) as navigate,
                    mock.patch.object(self.drv, '_restore_after_borrow') as restore,
                ):
                    self.assertEqual(invoke()['error'], error)
                    navigate.assert_called_once()
                    self.assertIs(restore.called, restore_expected)

    def test_modal_state_blocks_startup_and_submit_without_waking(self):
        summary = dict(edits=0, buttons=2, hyperlinks=0, modal_blocked=True)
        state = self._doc('target01', has_quill=False, modal_blocked=True, window_visible=False,
                          modal_buttons=['取消生成', None, '继续'], controls_summary=summary)
        with (mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
              mock.patch.object(self.drv, '_run_helper', return_value=state) as run,
              mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})) as cloak):
            ready = self.drv.ensure_running()
            self.assertEqual(run.call_count, 1)
            cloak.assert_not_called()
            self.assertFalse(ready['ok'])
            self.assertEqual(ready['error'], 'modal_blocked')
            self.assertFalse(uia_mod._wake_stalled(state))
            timeout = uia_mod._startup_timeout(state, 10, suspended=True)
            self.assertNotIn('挂起', timeout['message'])
            self.assertNotIn('webview_blank', timeout)
            inspect = self.drv.inspect_state()
            self.assertEqual(inspect['controls_summary'], summary)
            submitted = self.drv.fast_submit_task('test')
            self.assertEqual(submitted['error'], 'modal_blocked')
            for res in (inspect, self.drv.diagnose_uia(), submitted, timeout, ready):
                self.assertTrue(res['modal_blocked'])
                self.assertEqual(res['modal_buttons'], ['取消生成', '继续'])
        with mock.patch.object(self.drv, '_find_primary_pids', return_value=(None, [])):
            for res in (self.drv.inspect_state(), self.drv.diagnose_uia()):
                self.assertFalse(res['modal_blocked'])
                self.assertEqual(res['modal_buttons'], [])

    def test_stop_pending_keeps_modal_diagnostics_at_deadline(self):
        for error in ('cancel_confirm_pending', 'modal_blocked'):
            state = dict(ok=False, stopped=False, modal_blocked=True, modal_buttons=['Stop', 'Cancel'], error=error)
            with (mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
                  mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
                  mock.patch.object(self.drv, '_inspect_before_borrow', return_value=self._doc('target01', modal_blocked=True)),
                  mock.patch.object(self.drv, '_run_helper', return_value=state)):
                result = self.drv.stop_conversation('target01')
                for key, value in state.items():
                    self.assertEqual(result[key], value)
                with mock.patch.object(uia_mod.time, 'monotonic', side_effect=[9.0, 10.0]):
                    self.assertEqual(self.drv._run_before_deadline('stop_gen', timeout=3, deadline=10), state)

    def test_sidebar_expansion_survives_retries_and_failed_navigation(self):
        missing = dict(ok=False, error='conversation_not_found')
        expanded = dict(missing, sidebar_expanded=True)
        with (mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False),
              mock.patch.object(self.drv, '_run_helper', side_effect=[expanded, self._doc('target01')])):
            self.assertTrue(self.drv._open_conversation(['42'], 'target01')['sidebar_expanded'])
        with (mock.patch.object(uia_mod.time, 'monotonic', side_effect=[9.0, 10.0]),
              mock.patch.object(self.drv, '_run_helper', return_value=expanded)):
            timeout = self.drv._open_conversation(['42'], 'target01', deadline=10)
            self.assertTrue(timeout['sidebar_expanded'])
            self.assertEqual(timeout['error'], 'timed_out')
        self.enterContext(mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False))
        self.enterContext(mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])))
        self.enterContext(mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})))
        self.enterContext(mock.patch.object(self.drv, '_inspect_before_borrow', return_value=self._doc('origin01')))
        for submit in (False, True):
            with mock.patch.object(self.drv, '_run_helper', side_effect=[expanded, missing, missing, missing, {}]) as run:
                if submit:
                    res = self.drv.fast_submit_task('test', new_conversation=False, conversation_id='target01')
                else:
                    res = self.drv.inspect_conversation('target01')
                self.assertEqual(res['error'], 'conversation_not_found')
                self.assertEqual([c.args[0] for c in run.call_args_list], ['open_conv'] * 4 + ['collapse_sidebar'])

    def test_sidebar_cleanup_after_restoring_settings_skips_approval_and_cancellation(self):
        with mock.patch.object(self.drv, '_run_helper', side_effect=[
            self._doc('origin01', ui_mode='task'), self._doc('origin01', ui_mode='chat'),
            self._doc('origin01', current_model='auto'), {},
        ]) as run:
            self.drv._restore_after_borrow(['42'], 'origin01', 'chat', orig_model='auto', collapse_sidebar=True)
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             ['open_conv', 'set_mode', 'set_model', 'collapse_sidebar'])
            self.assertLessEqual(run.call_args.kwargs['timeout'], 3.0)
            run.reset_mock()
            cancel = threading.Event()
            cancel.set()
            for kwargs in ({'cancel_event': cancel}, {'observed_needs_approval': True}):
                self.drv._restore_after_borrow(['42'], '', '', restore_navigation=False, collapse_sidebar=True, **kwargs)
            run.assert_not_called()

    def test_stalled_wake_uses_elapsed_time_and_sanitized_diagnostics(self):
        minimized = dict(ok=True, iconic=True, has_doc=False)
        empty = dict(edits=0, hyperlinks=0, has_account=False, has_new_chat=False)
        self.enterContext(mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])))
        for iconic, summary, elapsed in (
            (True, {}, 15), (False, empty, 15), (False, {}, 60), (False, {'edits': 0}, 60),
            (False, dict(empty, has_account=True), 60), (False, dict(empty, hyperlinks=1), 60),
        ):
            state = self._doc(has_quill=False, iconic=iconic, controls_summary=dict(summary, draft='private'))
            with (
                self.subTest(iconic=iconic, summary=summary),
                mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
                mock.patch.object(self.drv, '_run_helper', side_effect=[minimized] + [state] * 120),
                mock.patch.object(uia_mod, 'time') as clock,
            ):
                clock.monotonic.side_effect = lambda: clock.sleep.call_count * 0.5
                result = self.drv.ensure_running()
            self.assertEqual(clock.sleep.call_count * 0.5, elapsed)
            self.assertEqual(result['error'], 'startup_timeout')
            self.assertIs(result['iconic'], iconic)
            self.assertTrue(result['has_doc'])
            self.assertFalse(result['has_quill'])
            self.assertEqual(result['controls_summary'], summary)
            self.assertIn('挂起' if elapsed == 15 else '对话页面', result['message'])

    def test_outer_cloak_stall_resets_on_progress_and_releases_after_timeout(self):
        empty = self._doc(has_quill=False, controls_summary={'edits': 0, 'hyperlinks': 0})
        progress = self._doc(has_quill=False, controls_summary={'edits': 1, 'hyperlinks': 0})
        begin = dict(ok=True, cloaked=True, was_iconic=True, iconic=False, hwnd=123)
        states = [begin] + [empty] * 20 + [progress] + [empty] * 31 + [dict(ok=True, restored=True)]
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, '_spawn_cloak_watchdog', return_value=True),
            mock.patch.object(self.drv, '_run_helper', side_effect=states) as run,
            mock.patch.object(uia_mod, 'time') as clock,
        ):
            clock.monotonic.side_effect = lambda: clock.sleep.call_count * 0.5
            with self.drv.temporary_primary_cloak():
                result = self.drv.ensure_running(deadline=45.0)
                self.assertTrue(self.drv.is_primary_cloaked)
        self.assertEqual(result['error'], 'startup_timeout')
        self.assertEqual(clock.sleep.call_count, 51)
        self.assertEqual(run.call_args.args[:2], ('primary_cloak', 'end'))
        self.assertFalse(self.drv.is_primary_cloaked)

    def test_a4_01_ensure_running_real_cloak_lifo_pid_cache_and_already_foreground(self):
        # A4-01: Exercise ensure_running with REAL temporary_primary_cloak (no nullcontext mock).
        drv = uia_mod.GeminiDockDriver(state_dir=self.state, startup_timeout=5)
        minimized = dict(ok=True, iconic=True, window_visible=False, has_doc=False)
        ready = dict(ok=True, logged_in=True, has_quill=True, controls_summary={'has_new_chat': True})
        begin_cloaked = {
            'ok': True, 'cloaked': True, 'hwnd': 123, 'orig_ex_style': 0, 'prev_fg': 0,
            'was_iconic': True, 'was_visible': False,
        }

        # 1. Standalone ensure_running wakes minimized window with real cloak and leaves _pid_cache clean.
        with (
            mock.patch.object(drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(drv, '_spawn_cloak_watchdog', return_value=True),
            mock.patch.object(drv, '_run_helper', side_effect=[
                minimized, begin_cloaked, ready, {'ok': True, 'restored': True},
            ]) as helper,
        ):
            res = drv.ensure_running()
        self.assertTrue(res['ok'] and res['was_cloaked_for_ready'], res)
        self.assertIsNone(getattr(drv._pid_cache, 'entry', None))
        self.assertEqual([c.args[0] for c in helper.call_args_list], ['inspect', 'primary_cloak', 'inspect', 'primary_cloak'])

        # 2. Outer already_foreground borrow + multiple has_doc=False polls + PID change (42 -> 99):
        #    must NOT repeat primary_cloak begin every poll and must NOT roll back PID 99 -> 42.
        no_doc = dict(ok=True, iconic=False, window_visible=True, has_doc=False)
        begin_fg = {'ok': True, 'cloaked': False, 'already_foreground': True}
        fresh_calls = 0

        def fake_find_pids(*, fresh=False, timeout=10.0):
            nonlocal fresh_calls
            cached = getattr(drv._pid_cache, 'entry', None)
            if not fresh and cached is not None:
                return cached[0], list(cached[1])
            fresh_calls += 1
            root = 42 if fresh_calls == 1 else 99
            pids = [root]
            if cached is not None:
                drv._pid_cache.entry = (root, tuple(pids))
            return root, pids

        cloak_begins = 0
        inspect_calls = 0

        def fake_helper(cmd, *args, **kwargs):
            nonlocal cloak_begins, inspect_calls
            if cmd == 'primary_cloak' and args and args[0] == 'begin':
                cloak_begins += 1
                return dict(begin_fg)
            if cmd == 'inspect':
                inspect_calls += 1
                return ready if inspect_calls >= 4 else dict(no_doc)
            return {'ok': True}

        with (
            mock.patch.object(drv, '_find_primary_pids', side_effect=fake_find_pids),
            mock.patch.object(drv, '_run_helper', side_effect=fake_helper),
            mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False),
        ):
            with drv.temporary_primary_cloak() as outer:
                self.assertTrue(outer.get('already_foreground'))
                self.assertEqual(drv._pid_cache.entry, (42, (42,)))
                res2 = drv.ensure_running()
                self.assertTrue(res2['ok'], res2)
                self.assertEqual(res2['pid'], 99)
                # Fresh PID update (99) preserved inside outer borrow, NOT rolled back to 42.
                self.assertEqual(drv._pid_cache.entry, (99, (99,)))
            self.assertIsNone(getattr(drv._pid_cache, 'entry', None))
        # Outer borrow called begin once; inner ensure_running tried once then skipped repeated fg wakes.
        self.assertEqual(cloak_begins, 2)

    def test_f55_fast_submit_timeouts_switch_races_and_approval_safe_restore(self):
        orig = self._doc('orig_conv')
        target = self._doc('target_conv', resp_count=1)
        wrong = self._doc('other_conv')
        bare = self._doc()
        for stage, error in [
            ('new', 'conversation_id_timeout'),
            ('followup', 'response_start_timeout'),
            ('pre', 'conversation_switch_mismatch'),
            ('post', 'conversation_switch_mismatch'),
            ('approval', 'needs_approval'),
        ]:
            new = stage == 'new'
            state = bare if new else target
            after = {'post': wrong, 'approval': dict(target, needs_approval=True)}.get(stage, state)
            with (
                self.subTest(stage=stage),
                mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
                mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
                mock.patch.object(self.drv, '_inspect_before_borrow', return_value=orig),
                mock.patch.object(self.drv, '_new_chat', return_value=bare),
                mock.patch.object(self.drv, '_open_conversation', return_value=target),
                mock.patch.object(self.drv, '_poll_before_send', return_value=wrong if stage == 'pre' else state),
                mock.patch.object(self.drv, '_run_helper', side_effect=[{'ok': True}, after]) as helper,
                mock.patch.object(self.drv, '_restore_after_borrow') as restore,
                mock.patch.object(uia_mod, 'time') as clock,
            ):
                # Start the borrow, set the deadline, poll once, then cross the deadline.
                clock.monotonic.side_effect = [0, 0, 1, 26, 26, 26]
                result = self.drv.fast_submit_task(
                    'test', new_conversation=new, conversation_id='' if new else 'target_conv',
                )
                self.assertFalse(result['ok'], result)
                self.assertEqual(result['error'], error, result)
                if stage == 'pre':
                    helper.assert_not_called()
                else:
                    self.assertEqual([c.args[0] for c in helper.call_args_list], ['send', 'inspect'])
                restore.assert_called_once()
                self.assertEqual(restore.call_args.args[1], 'orig_conv')
                self.assertIs(restore.call_args.kwargs['observed_needs_approval'], stage == 'approval')

    def test_f55_mounted_folders_local_account_hash_and_extended_unc(self):
        self.enterContext(mock.patch.object(uia_mod.GeminiDockDriver, 'is_folder_mounted', self.real_is_folder_mounted))
        drv = self.drv
        local = Path(os.environ['LOCALAPPDATA']) / 'Gemini'
        email = 'Active@Example.test'
        key = hashlib.sha256(email.lower().encode('utf-8')).hexdigest()
        cfg_mod.atomic_write(cfg_mod.default_user_gemini_dir() / 'settings.json', {'theme': 'light'})
        cfg_mod.atomic_write(local / 'settings.json', {'userEmail': email})
        unc = r'\\fileserver\share\repo'
        folder = str(self.tmp / 'project')
        cfg_mod.atomic_write(local / 'connected_folders.json', {'accounts': {
            'unrelated': {'mounted': [str(self.tmp / 'wrong-account')]},
            key: {'mounted': [r'\\?\UNC\fileserver\share\repo', unc.upper(),
                              '\\\\?\\' + folder, {'path': folder.upper()}]},
        }})
        resolve = Path.resolve

        def offline_resolve(path, *args, **kwargs):
            # Never contact an SMB server while normalizing synthetic UNC paths.
            return path if path.drive.startswith('\\\\') else resolve(path, *args, **kwargs)

        with mock.patch.object(Path, 'resolve', offline_resolve):
            self.assertEqual(drv.list_mounted_folders(), [unc, folder])
            self.assertTrue(drv.is_folder_mounted(unc + r'\src'))
            self.assertFalse(drv.is_folder_mounted(unc + '-other'))

    def test_mounted_hashed_hint_matches_plain_key_and_falls_back_safely(self):
        email = 'Active@Example.test'
        wanted, active, legacy, other = (str(self.tmp / name) for name in ('wanted', 'active', 'legacy', 'other'))
        accounts = {email: {'mounted': [wanted]}, 'other': {'mounted': [other]}}
        data = {'accounts': accounts, 'mounted': [legacy]}
        with mock.patch.object(uia_mod, 'load_json', return_value=data):
            for name in (email, email.casefold()):
                data['activeAccount'] = hashlib.sha256(name.encode('utf-8')).hexdigest()
                self.assertEqual(self.drv.list_mounted_folders(), [wanted])
            data['activeAccount'] = 'unmatched'
            for marker in ('active', 'isActive'):
                accounts['selected'] = {marker: True, 'mounted': [active]}
                self.assertEqual(self.drv.list_mounted_folders(), [active])
            del accounts['selected']
            self.assertEqual(self.drv.list_mounted_folders(), [legacy])
            del data['mounted']
            self.assertEqual(self.drv.list_mounted_folders(), [])

    def test_f03_cloak_persists_lease_retries_and_clears_only_on_restore(self):
        prim = self.drv
        path = self.state / 'primary_cloak.json'
        window = {'hwnd': 1234, 'orig_ex_style': 42, 'prev_fg': 99, 'was_iconic': False, 'was_visible': False}
        # Use a local stand-in so watchdog argument construction runs without spawning a process.
        exe = self.state / 'helper.exe'
        exe.write_bytes(b'stub')
        exe.with_suffix('.sha256').write_text(hashlib.sha256(b'stub').hexdigest(), encoding='ascii')
        prim._helper_exe = exe
        for retry_ok, fallback_ok in ((True, False), (False, True), (False, False)):
            with self.subTest(retry_ok=retry_ok, fallback_ok=fallback_ok):
                snapshots = []

                def helper(*args, **kwargs):
                    snapshots.append(cfg_mod.load_json(path))
                    if args[:2] == ('primary_cloak', 'begin'):
                        return {'ok': True, 'cloaked': True, **window}
                    if len(snapshots) == 2:
                        raise OSError('transient helper failure')
                    return {'ok': retry_ok, 'restored': retry_ok}

                with (
                    mock.patch.object(prim, '_find_primary_pids', return_value=(101, [101])),
                    mock.patch.object(prim, '_run_helper', side_effect=helper) as run,
                    mock.patch.object(uia_mod, '_spawn_detached_win32') as spawn,
                    mock.patch.object(uia_mod, '_uncloak_hwnd_win32_fallback', return_value={'ok': fallback_ok}) as fallback,
                    mock.patch.object(uia_mod, 'time', wraps=time) as clock,
                ):
                    clock.sleep.return_value = None
                    with prim.temporary_primary_cloak():
                        self.assertTrue(prim.is_primary_cloaked)
                        pending, = snapshots
                        self.assertEqual(pending['state'], 'pending')
                        self.assertEqual(pending['owner_pid'], os.getpid())
                        self.assertTrue(pending['created_at'])
                        self.assertEqual(pending['owner_token'], uia_mod._process_token_win32(os.getpid()))
                        self.assertTrue(pending['owner_token'])
                        self.assertTrue(pending['token'])
                        active = cfg_mod.load_json(path)
                        self.assertEqual(active['state'], 'active')
                        for key in ('token', 'owner_pid', 'owner_token', 'created_at'):
                            self.assertEqual(active[key], pending[key])
                        self.assertEqual({k: active[k] for k in window}, window)
                        spawn.assert_called_once()
                        watchdog = spawn.call_args.args[0]
                        self.assertEqual(watchdog[1:5], ['primary_cloak', 'watchdog', str(os.getpid()), str(path)])
                        self.assertEqual(watchdog[-1], active['token'])
                self.assertFalse(prim.is_primary_cloaked)
                end = ('primary_cloak', 'end', '42', '99', '--was-hidden', '--hwnd=1234', '101')
                self.assertEqual([c.args for c in run.call_args_list[1:]], [end, end])
                self.assertEqual(snapshots[1:], [active, active])
                if retry_ok:
                    fallback.assert_not_called()
                else:
                    fallback.assert_called_once_with(
                        1234, 42, False, False, {101}, prev_fg=99, was_topmost=False,
                        restore_maximized=False, orig_prev_hwnd=0,
                    )
                if retry_ok or fallback_ok:
                    self.assertFalse(path.exists())
                else:
                    self.assertEqual(cfg_mod.load_json(path), active)

    def test_pending_cloak_cleanup_gets_lock_grace_after_deadline(self):
        drv = self.drv
        write = drv._write_cloak_state

        def write_pending(state, **kwargs):
            path = write(state, **kwargs)
            if expire_at == 'write':
                clock.monotonic.return_value = 102.0
            return path

        def begin(*args, **kwargs):
            clock.monotonic.return_value = 102.0
            return {'ok': True, 'cloaked': False, 'already_foreground': True}

        for expire_at in ('write', 'begin'):
            with (
                self.subTest(expire_at=expire_at),
                mock.patch.object(uia_mod, 'time', wraps=time) as clock,
                mock.patch.object(drv, '_find_pids_before', return_value=(42, [42])),
                mock.patch.object(drv, '_write_cloak_state', side_effect=write_pending),
                mock.patch.object(drv, '_run_helper', side_effect=begin) as run,
                mock.patch.object(drv, '_clear_cloak_state', wraps=drv._clear_cloak_state) as clear,
            ):
                clock.monotonic.return_value = 100.0
                with drv.temporary_primary_cloak(deadline=101.0) as result:
                    if expire_at == 'write':
                        self.assertEqual(result['error'], 'timed_out')
                        run.assert_not_called()
                    else:
                        self.assertTrue(result['already_foreground'])
                        run.assert_called_once()
                clear.assert_called_once_with(mock.ANY, lock_timeout=1.0)
                self.assertFalse(drv._cloak_state_path().exists())

    def test_f03_emergency_uncloak_respects_live_external_owner(self):
        prim = self.drv
        path = self.state / 'primary_cloak.json'
        owner_pid = os.getpid() + 1
        lease = {
            'owner_pid': owner_pid, 'owner_token': 'birth', 'created_at': cfg_mod.utc_now(), 'token': 'lease', 'state': 'active',
            'hwnd': 123, 'orig_ex_style': 42, 'prev_fg': 77, 'was_visible': True, 'was_iconic': False,
        }
        cfg_mod.atomic_write(path, lease)
        with (
            mock.patch.object(uia_mod, '_is_pid_alive_win32', side_effect=[True, False]) as alive,
            mock.patch.object(prim, '_find_primary_pids', return_value=(101, [101])) as find,
            mock.patch.object(prim, '_run_helper', return_value={'ok': True, 'restored': True}) as run,
        ):
            self.assertEqual(prim.emergency_uncloak_primary(force=True)['reason'], 'owned_by_live_process')
            self.assertEqual(cfg_mod.load_json(path), lease)
            find.assert_not_called()
            run.assert_not_called()
            recovered = prim.emergency_uncloak_primary()
        self.assertEqual(alive.call_args_list, [mock.call(owner_pid, 'birth')] * 2)
        self.assertTrue(recovered['recovered'])
        self.assertEqual(run.call_args.args, ('primary_cloak', 'end', '42', '77', '--hwnd=123', '101'))
        self.assertFalse(path.exists())

    def test_f04_fast_submit_cancels_before_start_and_during_poll(self):
        cancel = threading.Event()
        cancel.set()
        sent = False

        def helper(command, *args, **kwargs):
            nonlocal sent
            if command == 'send':
                sent = True
                return {'ok': True}
            if command == 'inspect':
                if sent:
                    cancel.set()
                    return self._doc('sent1234')
                return {'ok': True, 'has_doc': True, 'has_quill': True, 'resp_count': 0,
                        'url': 'https://gemini.google.com/app', 'ui_mode': 'task', 'current_model': 'neon'}
            return {'ok': True}

        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(101, [101])) as find,
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_run_helper', side_effect=helper) as run,
            mock.patch.object(self.drv, '_restore_after_borrow', wraps=self.drv._restore_after_borrow) as restore,
            mock.patch.object(uia_mod, '_wait_or_cancel', side_effect=AssertionError('polled after cancellation')),
        ):
            pre = self.drv.fast_submit_task('cancelled', cancel_event=cancel)
            find.assert_not_called()
            run.assert_not_called()
            cancel.clear()
            mid = self.drv.fast_submit_task('cancel during poll', cancel_event=cancel)
        self.assertEqual([call.args[0] for call in run.call_args_list], ['inspect', 'send', 'inspect', 'new_chat'])
        self.assertEqual(mid['conversation_id'], 'sent1234')
        self.assertIs(restore.call_args.kwargs['cancel_event'], cancel)
        for result in (pre, mid):
            self.assertFalse(result['ok'])
            self.assertTrue(result['cancelled'])
            self.assertEqual(result['error'], 'cancelled')

    def test_f16_new_chat_rejects_successful_click_without_navigation(self):
        stale = {'ok': True, 'has_quill': True, 'url': 'https://gemini.google.com/app/old123'}
        with (
            mock.patch.object(self.drv, '_run_helper', side_effect=[stale, stale]) as helper,
            mock.patch.object(uia_mod, 'time', wraps=time) as clock,
        ):
            clock.sleep.return_value = None
            clock.monotonic.side_effect = [0.0, 0.0, 0.0, 1.0, 1.0, 7.0]
            res = self.drv._new_chat(['42'])
        self.assertEqual([c.args[0] for c in helper.call_args_list], ['new_chat', 'inspect'])
        # A4-06: inspect timeout is capped by remaining nav_deadline (6.0 - 1.0 = 5.0s), not 12.0s.
        self.assertAlmostEqual(helper.call_args_list[1].kwargs['timeout'], 5.0, places=3)
        self.assertFalse(res['ok'])
        self.assertEqual(res['error'], 'new_chat_not_navigated')

    def test_f20_primary_cloak_records_and_restores_placement(self):
        prim = self.drv
        placement = {'was_topmost': True, 'restore_maximized': True, 'orig_prev_hwnd': 456}
        begin = {'ok': True, 'cloaked': True, 'hwnd': 123, 'orig_ex_style': 8, 'prev_fg': 99, **placement}
        path = self.state / 'primary_cloak.json'
        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(uia_mod, '_process_token_win32', return_value='filetime:0000000000001234'),
            mock.patch.object(prim, '_spawn_cloak_watchdog', return_value=True),
            mock.patch.object(prim, '_run_helper', side_effect=[begin, {'ok': True, 'restored': True}]) as helper,
            mock.patch.object(uia_mod, '_uncloak_hwnd_win32_fallback') as fallback,
        ):
            with prim.temporary_primary_cloak():
                saved = cfg_mod.load_json(path)
                self.assertEqual(saved['pid_tokens'], {'42': 'filetime:0000000000001234'})
                self.assertEqual({key: saved[key] for key in placement}, placement)
            fallback.assert_not_called()
        end = helper.call_args.args
        self.assertEqual(end[:2], ('primary_cloak', 'end'))
        for flag in ('--was-topmost', '--restore-maximized', '--prev-hwnd=456'):
            self.assertIn(flag, end)
        self.assertFalse(path.exists())

    def test_fallback_restores_hidden_window_placement_before_removing_transparency(self):
        for iconic, show_cmd, expected in (
            (False, 1, ['foreground', 3, 'foreground', 0, 'opaque']),
            (False, 3, ['foreground', 0, 'opaque']),
            (True, 1, ['foreground', 7, 'placement', 0, 'opaque']),
        ):
            events = []
            user = mock.Mock()

            def placement(hwnd, wp):
                wp._obj.showCmd = show_cmd
                return True

            user.GetWindowPlacement.side_effect = placement
            user.ShowWindow.side_effect = lambda hwnd, cmd: events.append(cmd)
            user.SetWindowPlacement.side_effect = lambda *_: events.append('placement')
            user.SetLayeredWindowAttributes.side_effect = lambda *_: events.append('opaque') or True
            with (
                self.subTest(iconic=iconic, show_cmd=show_cmd),
                mock.patch.object(win32_mod, '_win_dll', return_value=user),
                mock.patch.object(win32_mod, '_uncloak_target_error', return_value=None),
                mock.patch.object(win32_mod, '_read_style', side_effect=lambda *_: (
                    0 if user.SetLayeredWindowAttributes.called else win32_mod.CLOAK_MASK
                )),
                mock.patch.object(win32_mod, '_read_alpha', side_effect=[0, 255]),
                mock.patch.object(win32_mod, '_restore_foreground', side_effect=lambda *_: events.append('foreground')),
            ):
                result = win32_mod._uncloak_hwnd_win32_fallback(42, 0, iconic, False, restore_maximized=True)
                self.assertTrue(result['restored'], result)
                self.assertEqual(events, expected)

    def test_inspect_minimized_does_not_retry_empty_document(self):
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(
                self.drv, '_run_helper', return_value={'ok': False, 'iconic': True, 'has_doc': False},
            ) as helper,
        ):
            state = self.drv.inspect_state()
            self.assertTrue(state['alive'])
            self.assertTrue(state['iconic'])
            self.assertFalse(state['has_doc'])
            self.assertNotIn('error', state)
            self.assertIsNot(state.get('ok'), False)
        helper.assert_called_once()

    def test_f39_primary_lookup_error_never_launches_duplicate(self):
        prim = self.drv
        for code in ('wmi_query_failed', 'process_access_denied'):
            failure = {'ok': False, 'error': code, 'message': 'lookup refused'}
            with (
                self.subTest(code=code),
                mock.patch.object(prim, '_run_helper', return_value=failure) as helper,
                mock.patch.object(prim, 'discover_gemini_exe', return_value=self.tmp / 'Gemini.exe'),
                mock.patch.object(uia_mod, '_spawn_detached_win32', side_effect=AssertionError('duplicate launch')) as spawn,
            ):
                result = prim.ensure_running()
                self.assertFalse(result['ok'])
                self.assertFalse(result['launched'])
                self.assertEqual(result['error'], code)
                self.assertEqual(result['message'], failure['message'])
                self.assertEqual(helper.call_args.args, ('find_primary_pids',))
                spawn.assert_not_called()

    def test_f39_f40_primary_submit_reuses_pid_lookup_and_restores_model(self):
        prim = self.drv
        state = {'ok': True, 'has_doc': True, 'has_quill': True, 'resp_count': 0, 'ui_mode': 'task',
                 'url': 'https://gemini.google.com/app', 'current_model': 'auto'}

        def helper(command, *args, **kwargs):
            if command == 'find_primary_pids':
                return {'ok': True, 'root_pid': 101, 'pids': [101, 102]}
            if command == 'primary_cloak':
                return {'ok': True, 'cloaked': False}
            if command == 'set_model':
                state['current_model'] = args[0]
            elif command == 'send':
                state['url'] = 'https://gemini.google.com/app/new12345'
            elif command == 'new_chat':
                state['url'] = 'https://gemini.google.com/app'
            elif command != 'inspect':
                self.fail(command)
            return state.copy()

        with (
            mock.patch.object(prim, '_run_helper', side_effect=helper) as run,
            mock.patch.object(prim, '_select_model', wraps=prim._select_model) as select,
            mock.patch.object(prim, '_restore_after_borrow', wraps=prim._restore_after_borrow) as restore,
        ):
            reply = prim.fast_submit_task('submit', model='neon')
        self.assertTrue(reply['ok'], reply)
        self.assertEqual(reply['conversation_id'], 'new12345')
        self.assertEqual(restore.call_args.kwargs['orig_model'], 'auto')
        self.assertEqual([c.args[1] for c in select.call_args_list], ['neon', 'auto'])
        self.assertEqual(state['current_model'], 'auto')
        # Nested _find_primary_pids calls hit the borrow cache. Count actual WMI lookups.
        commands = [c.args[0] for c in run.call_args_list]
        self.assertEqual(commands.count('find_primary_pids'), 1)
        self.assertLess(commands.index('send'), commands.index('new_chat'))
        self.assertEqual([c.args[1] for c in run.call_args_list if c.args[0] == 'set_model'], ['neon', 'auto'])

    def test_f40_blank_app_with_draft_is_never_sent(self):
        prim = self.drv
        draft = {'ok': True, 'has_doc': True, 'has_quill': True, 'resp_count': 0,
                 'url': 'https://gemini.google.com/app', 'input_has_draft': True, 'input_draft_len': 7}
        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(101, [101])),
            mock.patch.object(prim, '_run_helper', side_effect=[{'ok': True, 'cloaked': False}, draft]) as run,
        ):
            reply = prim.fast_submit_task('preserve draft')
        self.assertFalse(reply['ok'])
        self.assertEqual(reply['error'], 'user_draft_present')
        self.assertNotIn('input_draft_len', reply)
        self.assertEqual([c.args[0] for c in run.call_args_list], ['primary_cloak', 'inspect'])

    def test_f39_f42_primary_followup_reuses_current_mixed_case_conversation(self):
        prim = self.drv
        current = {'ok': True, 'has_doc': True, 'has_quill': True, 'conversation_id': 'AbCd1234',
                   'current_model': 'neon', 'ui_mode': 'task'}
        active = dict(current, conversation_id='abcd1234')
        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(101, [101])) as find,
            mock.patch.object(prim, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(prim, '_run_helper', side_effect=[current, active, active, dict(active, busy=True)]) as run,
            mock.patch.object(prim, '_open_conversation') as navigate,
            mock.patch.object(prim, '_restore_after_borrow') as restore,
        ):
            reply = prim.fast_submit_task('continue', new_conversation=False, conversation_id='abcd1234')
        self.assertTrue(reply['ok'], reply)
        self.assertEqual(reply['conversation_id'], 'abcd1234')
        find.assert_called_once_with()
        navigate.assert_not_called()
        self.assertEqual([c.args[0] for c in run.call_args_list], ['inspect', 'inspect', 'send', 'inspect'])
        restore.assert_not_called()

    def test_conversation_id_and_version_helpers(self):
        self.assertEqual(uia_mod._extract_conversation_id('https://gemini.google.com/app/a80847583f12b293'), 'a80847583f12b293')
        self.assertEqual(uia_mod._extract_conversation_id('a80847583f12b293'), 'a80847583f12b293')
        self.assertEqual(uia_mod._extract_conversation_id('https://gemini.google.com/app'), '')
        self.assertEqual(uia_mod._normalize_model('自动'), 'auto')
        self.assertEqual(uia_mod._normalize_model('自動'), 'auto')
        self.assertGreater(uia_mod._version_sort_key('app-1.29.3'), uia_mod._version_sort_key('app-1.9.9'))

    def test_mode_and_model_selection_reuse_state_retry_and_fail_closed(self):
        for select, command, key, value, retry, failure in [
            (self.drv._select_mode, 'set_mode', 'ui_mode', 'task', 'mode_button_not_found', 'mode_select_failed'),
            (self.drv._select_model, 'set_model', 'current_model', 'neon', 'mode_picker_not_found', 'model_select_failed'),
        ]:
            with (
                self.subTest(command=command),
                mock.patch.object(self.drv, '_run_helper') as helper,
                mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False),
            ):
                self.assertTrue(select(['42'], value, self._doc())['already_selected'])
                helper.assert_not_called()
                helper.side_effect = [
                    {'ok': False, 'error': 'no_main_doc'}, {'ok': False, 'error': retry},
                    self._doc(), {'ok': True, key: 'other'}, {'ok': False, 'error': 'user_draft_present'},
                ]
                self.assertTrue(select(['42'], value, {})['ok'])
                self.assertEqual(helper.call_count, 3)
                self.assertEqual(select(['42'], value, {})['error'], failure)
                self.assertEqual(select(['42'], value, {})['error'], 'user_draft_present')
                self.assertEqual([c.args for c in helper.call_args_list], [(command, value, '42')] * 5)

        with mock.patch.object(self.drv, '_find_primary_pids') as find:
            self.assertEqual(self.drv.fast_submit_task('test', model='bogus')['error'], 'invalid_model')
            self.assertEqual(self.drv.fast_submit_task(' ')['error'], 'empty_message')
            self.assertEqual(self.drv.fast_submit_task('x', new_conversation=False)['error'], 'invalid_conversation_id')
            find.assert_not_called()

    def test_ensure_running_attaches_or_launches_without_modifying_primary_settings(self):
        drv_def = self.drv
        settings = cfg_mod.default_user_gemini_dir() / 'settings.json'
        cfg_mod.atomic_write(settings, {'theme': 'user'})
        before = settings.read_bytes()
        # Primary ensure_running attaches to running primary without seeding settings or altering window styles
        helper_calls: list[tuple] = []
        with (
            mock.patch.object(drv_def, '_find_primary_pids', return_value=(26944, [26944])),
            mock.patch.object(
                drv_def,
                '_run_helper',
                side_effect=lambda *a, **kw: helper_calls.append(a) or {
                    'ok': True, 'has_doc': True, 'logged_in': True, 'needs_login': False,
                    'has_quill': True, 'url': 'https://gemini.google.com/app', 'conversation_id': '',
                    'current_model': 'neon', 'ui_mode': 'chat',
                    'controls_summary': {'has_new_chat': True, 'has_ui_mode_toggle': True, 'buttons': 10},
                },
            ),
        ):
            r_att = drv_def.ensure_running()
        self.assertTrue(r_att['ok'])
        self.assertFalse(r_att['launched'])
        self.assertEqual([c[0] for c in helper_calls], ['inspect'])

        # The primary cold launch uses the default account.
        fake_exe = self.tmp / 'Gemini.exe'
        fake_exe.write_bytes(b'MZ')
        spawn_argv: list[list[str]] = []
        pid_seq = iter([(None, []), (31000, [31000])])
        with (
            mock.patch.object(drv_def, 'discover_gemini_exe', return_value=fake_exe),
            mock.patch.object(drv_def, '_find_primary_pids', side_effect=lambda *a, **kw: next(pid_seq)),
            mock.patch.object(uia_mod, '_spawn_detached_win32', side_effect=lambda argv, cwd, **kw: spawn_argv.append(argv) or 31000),
            mock.patch.object(
                drv_def,
                '_run_helper',
                return_value={
                    'ok': True, 'has_doc': True, 'logged_in': True, 'needs_login': False,
                    'has_quill': True, 'url': 'https://gemini.google.com/app', 'conversation_id': '',
                    'current_model': 'neon', 'ui_mode': 'chat',
                    'controls_summary': {'has_new_chat': True, 'buttons': 10},
                },
            ),
        ):
            r_cold = drv_def.ensure_running()
        self.assertTrue(r_cold['ok'])
        self.assertTrue(r_cold['launched'])
        self.assertEqual(len(spawn_argv), 1)
        self.assertFalse(any('--user-data-dir' in a for a in spawn_argv[0]))
        self.assertIn('--force-renderer-accessibility', spawn_argv[0])
        self.assertEqual(settings.read_bytes(), before)

    def test_primary_cloak_nested_exception_foreground_and_busy_guard(self):
        prim = self.drv
        cloak_calls: list[tuple] = []

        def fake_cloak(*args, **kwargs):
            cloak_calls.append(args)
            if args[:2] == ('primary_cloak', 'begin'):
                return {'ok': True, 'cloaked': True, 'orig_ex_style': 0x200100, 'prev_fg': 9999}
            return {'ok': True, 'restored': True}

        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(26944, [26944, 26945])),
            mock.patch.object(prim, '_run_helper', side_effect=fake_cloak),
        ):
            with self.assertRaises(RuntimeError):
                with prim.temporary_primary_cloak() as outer:
                    self.assertTrue(outer['cloaked'])
                    with prim.temporary_primary_cloak() as inner:
                        self.assertTrue(inner['skipped'])
                    raise RuntimeError('boom inside cloak')
        self.assertEqual(cloak_calls[0][:2], ('primary_cloak', 'begin'))
        self.assertEqual(cloak_calls[1], ('primary_cloak', 'end', str(0x200100), '9999', '26944', '26945'))
        self.assertEqual(len(cloak_calls), 2)

        # Already foreground -> skips end
        cloak_calls.clear()
        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(26944, [26944])),
            mock.patch.object(prim, '_run_helper', side_effect=lambda *a, **kw: cloak_calls.append(a) or {'ok': True, 'cloaked': False, 'already_foreground': True}),
        ):
            with prim.temporary_primary_cloak() as fg:
                self.assertFalse(fg['cloaked'])
                self.assertTrue(fg['already_foreground'])
        self.assertEqual(len(cloak_calls), 1)

        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(26944, [26944])),
            mock.patch.object(prim, '_run_helper', side_effect=lambda *a, **kw: (
                {'ok': True, 'cloaked': False, 'already_foreground': True} if a[0] == 'primary_cloak'
                else {'ok': True, 'has_doc': True, 'busy': True}
            )),
        ):
            r_busy = prim.fast_submit_task('Should reject busy')
        self.assertFalse(r_busy['ok'])
        self.assertEqual(r_busy['error'], 'dock_busy')

    def test_fast_submit_can_leave_a_busy_background_chat_but_cannot_send_to_one(self):
        origin = self._doc('origin01', busy=True)
        target = self._doc('target01')
        generating = dict(target, busy=True)
        self.enterContext(mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])))
        self.enterContext(mock.patch.object(self.drv, 'temporary_primary_cloak',
                                            return_value=nullcontext({'ok': True, 'cloaked': True})))
        for conv_id, replies, commands, error in (
            ('', [self._doc(), generating, origin], ['new_chat', 'send', 'open_conv'], ''),
            ('target01', [target, target, target, generating, origin],
             ['open_conv', 'inspect', 'send', 'inspect', 'open_conv'], ''),
            ('ORIGIN01', [], [], 'dock_busy'),
            ('target01', [target, generating, origin], ['open_conv', 'inspect', 'open_conv'], 'dock_busy'),
        ):
            with (
                self.subTest(conv_id=conv_id, error=error),
                mock.patch.object(self.drv, '_run_helper', side_effect=[origin, *replies]) as helper,
            ):
                result = self.drv.fast_submit_task('test', new_conversation=not conv_id, conversation_id=conv_id)
                self.assertEqual(result['error'], error, result)
                self.assertEqual(result['submitted'], not error)
                self.assertEqual([c.args[0] for c in helper.call_args_list], ['inspect', *commands])

    def test_is_folder_mounted_v1_v2_and_prefix_safety(self):
        self.enterContext(mock.patch.object(uia_mod.GeminiDockDriver, 'is_folder_mounted', self.real_is_folder_mounted))
        fake_appdata = self.tmp / 'roaming_app'
        fake_local = self.tmp / 'local_app'
        cf = fake_local / 'Gemini' / 'connected_folders.json'
        cf.parent.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {'APPDATA': str(fake_appdata), 'LOCALAPPDATA': str(fake_local)}):
            drv = self.drv
            cfg_mod.atomic_write(fake_appdata / 'Gemini/settings.json', {'selectedAccount': 'acct1'})
            self.assertFalse(drv.is_folder_mounted(r'E:\Work\Proj'))

            # v2 accounts map schema
            cf.write_text(json.dumps({
                'version': 2,
                'accounts': {
                    'acct1': {'mounted': [r'E:\Work\Proj', r'D:/Data/Research/']},
                    'acct2': {'mounted': [r'E:\Other']},
                },
            }), encoding='utf-8')
            with mock.patch.object(uia_mod, 'load_json', wraps=cfg_mod.load_json) as read:
                self.assertTrue(drv.is_folder_mounted(r'E:\Work\Proj'))
            self.assertEqual(read.call_args_list, [mock.call(cf), mock.call(fake_appdata / 'Gemini' / 'settings.json')])
            self.assertFalse(drv.is_folder_mounted(r'E:\Other'))
            self.assertTrue(drv.is_folder_mounted(r'e:/work/proj/sub/nested'))
            self.assertTrue(drv.is_folder_mounted(r'D:\Data\Research'))
            self.assertFalse(drv.is_folder_mounted(r'E:\Work\Proj2'))
            self.assertFalse(drv.is_folder_mounted(r'E:\Work'))

            # v1 top-level mounted list schema
            cf.write_text(json.dumps({'mounted': [r'E:\LegacyMounted']}), encoding='utf-8')
            self.assertTrue(drv.is_folder_mounted(r'E:\LegacyMounted\child'))
            self.assertFalse(drv.is_folder_mounted(r'E:\LegacyMountedOther'))

    def test_p0_1_primary_cloak_recloak_uncloaked_end_was_iconic_and_thread_safety(self):
        # Check iconic forwarding, cleanup and thread safety in the Python context manager.
        prim = self.drv

        # was_iconic=True passes --was-iconic to primary_cloak end
        calls: list[tuple] = []
        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(26944, [26944])),
            mock.patch.object(prim, '_run_helper', side_effect=lambda *a, **kw: calls.append(a) or (
                {'ok': True, 'cloaked': True, 'orig_ex_style': 0x200100, 'prev_fg': 777, 'was_iconic': True}
                if a[:2] == ('primary_cloak', 'begin') else {'ok': True, 'restored': True}
            )),
        ):
            with prim.temporary_primary_cloak() as st:
                self.assertTrue(st['was_iconic'])
        self.assertEqual(calls[1], ('primary_cloak', 'end', str(0x200100), '777', '--was-iconic', '26944'))
        self.assertEqual(prim._primary_cloak_depth, 0)

        # Failed begin (cloak_failed) does NOT increment depth or call end
        calls.clear()
        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(26944, [26944])),
            mock.patch.object(prim, '_run_helper', side_effect=lambda *a, **kw: calls.append(a) or {'ok': False, 'cloaked': False, 'error': 'cloak_failed'}),
        ):
            with prim.temporary_primary_cloak() as st:
                self.assertFalse(st['ok'])
                self.assertEqual(prim._primary_cloak_depth, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(prim._primary_cloak_depth, 0)

        # Ambiguous uia_timeout on begin triggers best-effort recovery end(-1, 0, ...) and keeps depth 0
        calls.clear()
        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(26944, [26944])),
            mock.patch.object(prim, '_run_helper', side_effect=lambda *a, **kw: calls.append(a) or (
                {'ok': False, 'error': 'uia_timeout'} if a[:2] == ('primary_cloak', 'begin') else {'ok': True}
            )),
        ):
            with prim.temporary_primary_cloak() as st:
                self.assertEqual(st['error'], 'uia_timeout')
                self.assertEqual(prim._primary_cloak_depth, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], ('primary_cloak', 'end', '-1', '0', '26944'))

        # Thread-safety: concurrent threads serialize cleanly (begin -> end -> begin -> end, never interleaved)
        trace: list[str] = []
        t1_inside = threading.Event()
        release_t1 = threading.Event()

        def serial_helper(*a, **kw):
            trace.append(a[1])
            if a[1] == 'begin':
                return {'ok': True, 'cloaked': True, 'orig_ex_style': 0x200100, 'prev_fg': 0}
            return {'ok': True, 'restored': True}

        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(26944, [26944])),
            mock.patch.object(prim, '_run_helper', side_effect=serial_helper),
        ):
            waiting = threading.Event()
            wait = prim._cloak_cond.wait

            def observe_wait(*args, **kwargs):
                waiting.set()
                return wait(*args, **kwargs)

            self.enterContext(mock.patch.object(prim._cloak_cond, 'wait', observe_wait))

            def worker_1():
                with prim.temporary_primary_cloak():
                    t1_inside.set()
                    release_t1.wait(timeout=3.0)

            def worker_2():
                self.assertTrue(t1_inside.wait(timeout=3.0))
                with prim.temporary_primary_cloak():
                    pass

            with ThreadPoolExecutor(2) as pool:
                first = pool.submit(worker_1)
                second = pool.submit(worker_2)
                try:
                    self.assertTrue(t1_inside.wait(3))
                    self.assertTrue(waiting.wait(2))
                    self.assertEqual(trace, ['begin'])
                finally:
                    release_t1.set()
                first.result(3)
                second.result(3)
        self.assertEqual(trace, ['begin', 'end', 'begin', 'end'])
        self.assertEqual(prim._primary_cloak_depth, 0)

    def test_hidden_toggle_skips_selection_and_forwards_action_count(self):
        initial = self._doc('conv123', ui_mode='', controls_summary={'has_ui_mode_toggle': False},
                            response_action_count=2, resp_count=1)
        after = dict(initial, has_response_actions=True, response_action_count=4, busy=False)
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_run_helper', side_effect=[initial, initial, initial, after, after, after]),
            mock.patch.object(self.drv, '_select_mode', side_effect=AssertionError('hidden toggle')),
        ):
            sent = self.drv.fast_submit_task('follow', new_conversation=False, conversation_id='conv123')
            self.assertTrue(sent['ok'], sent)
            self.assertNotIn('baseline_response_action_count', sent)
            visited = self.drv.inspect_conversation('conv123')
            self.assertTrue(visited['has_response_actions'])
            self.assertEqual(visited['response_action_count'], 4)

    def test_followup_without_mode_toggle_uses_fresh_baseline_and_checks_mode(self):
        origin = self._doc('other123')
        target = self._doc('conv555', ui_mode='', resp_count=3)
        missing = {'ok': False, 'error': 'mode_button_not_found'}
        for mode in ('', 'task', 'chat'):
            with self.subTest(mode=mode):
                before = dict(target, ui_mode=mode)
                responses = [origin, target, missing, missing, missing, before]
                if mode != 'chat':
                    responses.extend([target, dict(target, resp_count=4), origin])
                else:
                    responses.append(origin)
                with (
                    mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])) as find,
                    mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
                    mock.patch.object(self.drv, '_run_helper', side_effect=responses) as run,
                    mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False),
                ):
                    reply = self.drv.fast_submit_task('follow', new_conversation=False, conversation_id='conv555')
                find.assert_called_once_with()
                commands = [c.args[0] for c in run.call_args_list]
                self.assertEqual(commands[:6], ['inspect', 'open_conv', 'set_mode', 'set_mode', 'set_mode', 'inspect'])
                if mode == 'chat':
                    self.assertEqual(reply['error'], 'mode_select_failed')
                    self.assertEqual(commands[6:], ['open_conv'])
                else:
                    self.assertTrue(reply['ok'], reply)
                    self.assertNotIn('baseline_resp_count', reply)
                    self.assertEqual(commands[6:], ['send', 'inspect', 'open_conv'])
                    self.assertEqual(run.call_args_list[6].args, ('send', '-', '--conversation=conv555', '42'))

    def test_switch_mode_rechecks_model_then_restores_before_uncloaking(self):
        original = self._doc(ui_mode='chat', current_model='neon')
        task = self._doc(current_model='auto')
        events = []

        @contextmanager
        def cloak():
            events.append('begin')
            try:
                yield {'ok': True}
            finally:
                events.append('end')

        replies = iter([original, task, self._doc(), self._doc(), self._doc('new1234'), task, original])

        def helper(cmd, *args, **kwargs):
            events.append(cmd)
            return next(replies)

        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', cloak),
            mock.patch.object(self.drv, '_run_helper', side_effect=helper) as run,
        ):
            reply = self.drv.fast_submit_task('task')
        self.assertTrue(reply['ok'], reply)
        self.assertEqual(events, ['begin', 'inspect', 'set_mode', 'set_model', 'inspect', 'send',
                                  'new_chat', 'set_mode', 'end'])
        self.assertEqual([c.args[1] for c in run.call_args_list if c.args[0] == 'set_mode'], ['task', 'chat'])

    def test_selection_failure_restores_only_potential_changes_without_navigation(self):
        self.enterContext(mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])))
        self.enterContext(mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})))
        self.enterContext(mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False))
        for cmd, mode, missing in (
            ('set_mode', 'chat', 'mode_button_not_found'),
            ('set_model', 'task', 'model_option_not_found'),
        ):
            original = self._doc(ui_mode=mode, current_model='auto')
            for failure, expired, dirty in (
                ({'error': 'uia_timeout', 'clicked': True}, False, True),
                ({'error': 'uia_timeout', 'clicked': False}, True, False),
                ({'error': cmd[4:] + '_select_failed', 'clicked': False}, False, False),
                ({'error': 'uia_timeout'}, True, True),
                ({'error': 'timed_out'}, False, True),
                ({'error': 'uia_invalid_json'}, False, True),
                ({'uia_error': 'unreadable'}, False, True),
                ({'error': missing}, False, False),
                ({'error': missing}, True, False),
                ({'error': 'user_draft_present'}, False, False),
            ):
                def helper(command, *args, **kwargs):
                    self.assertEqual(command, cmd)
                    if expired:
                        clock.monotonic.return_value = 10.0
                    return {'ok': False, **failure}

                with (
                    self.subTest(cmd=cmd, failure=failure, expired=expired),
                    mock.patch.object(uia_mod, 'time') as clock,
                    mock.patch.object(self.drv, '_inspect_before_borrow', return_value=original),
                    mock.patch.object(self.drv, '_run_helper', side_effect=helper) as run,
                    mock.patch.object(self.drv, '_restore_after_borrow') as restore,
                ):
                    clock.monotonic.return_value = 9.0
                    result = self.drv.fast_submit_task('task', deadline=10.0)
                    self.assertFalse(result['submitted'])
                    self.assertTrue(run.called)
                    if expired:
                        self.assertEqual(result['error'], 'timed_out')
                    if dirty:
                        restore.assert_called_once_with(
                            ['42'], '', 'chat' if cmd == 'set_mode' else '', orig_model='auto',
                            restore_navigation=False, collapse_sidebar=False, observed_needs_approval=False,
                            cancel_event=None, deadline=10.0,
                        )
                    else:
                        restore.assert_not_called()

    def test_selection_deadline_before_helper_does_not_restore(self):
        for mode, checks in (('chat', 0), ('chat', 1), ('task', 1), ('task', 2)):
            with (
                self.subTest(mode=mode, checks=checks),
                mock.patch.object(uia_mod, 'time') as clock,
                mock.patch.object(self.drv, '_run_helper') as run,
                mock.patch.object(self.drv, '_restore_after_borrow') as restore,
            ):
                # Expire either on entering the selector or just as it tries to run the helper.
                clock.monotonic.side_effect = [9.0] * checks + [10.0]
                error = self.drv._submit_from_composer(
                    ['42'], self._doc(ui_mode=mode, current_model='auto'), '',
                    {'model': 'neon', 'needs_approval': False}, lambda code, state: state,
                    'task', '', None, cancel_event=None, deadline=10.0,
                )
                self.assertEqual(error['error'], 'timed_out')
                run.assert_not_called()
                restore.assert_not_called()

    def test_submit_fails_closed_before_and_after_send_without_stopping_other_tabs(self):
        original = self._doc('original')
        new = self._doc(current_model='auto')
        failure = {'ok': False, 'error': 'uia_exec_failed'}
        for error, replies, commands in [
            ('mode_button_not_found', [self._doc(ui_mode='')] + [{'ok': False, 'error': 'mode_button_not_found'}] * 3,
             ['new_chat'] + ['set_mode'] * 3),
            ('model_select_failed', [new, new], ['new_chat', 'set_model']),
            ('uia_exec_failed', [new, self._doc(), failure], ['new_chat', 'set_model', 'inspect']),
            ('user_draft_present', [new, self._doc(), self._doc(input_has_draft=True)], ['new_chat', 'set_model', 'inspect']),
            ('send_failed', [self._doc(), {'ok': False, 'error': 'send_failed'}], ['new_chat', 'send']),
        ]:
            with (
                self.subTest(error=error),
                mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
                mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
                mock.patch.object(self.drv, '_run_helper', side_effect=[original, *replies, original]) as run,
                mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False),
            ):
                reply = self.drv.fast_submit_task('private prompt')
                self.assertFalse(reply['ok'], reply)
                self.assertEqual(reply['error'], error)
                self.assertEqual([c.args[0] for c in run.call_args_list], ['inspect', *commands, 'open_conv'])

    def test_inspect_conversation_restores_view_and_guards_other_tabs(self):
        original = self._doc('original')
        target = self._doc('target123')
        ready = dict(target, resp_count=1)
        for final, expected in [(ready, ''), (original, 'conversation_switch_mismatch'),
                                (dict(original, needs_approval=True), 'window_blocked_by_approval')]:
            with (
                self.subTest(expected=expected),
                mock.patch.object(self.drv, '_run_helper', side_effect=[
                    {'ok': True, 'pids': [42]}, {'ok': True, 'cloaked': False},
                    original, target, target, final, original,
                ]) as run,
                mock.patch.object(uia_mod, '_wait_or_cancel', return_value=False),
            ):
                reply = self.drv.inspect_conversation('target123')
                self.assertEqual(reply['error'], expected)
                if not expected:
                    self.assertTrue(reply['ok'])
                    self.assertEqual(reply['resp_count'], 1)
                    self.assertNotIn('last_reply', reply)
                self.assertEqual([c.args[0] for c in run.call_args_list],
                                 ['find_primary_pids', 'primary_cloak', 'inspect', 'open_conv', 'inspect', 'inspect', 'open_conv'])

    def test_restore_after_borrow_leaves_pending_approval_and_user_draft_alone(self):
        for field in ('needs_approval', 'needs_login', 'input_has_draft'):
            with self.subTest(field=field), mock.patch.object(
                self.drv, '_run_helper', return_value=self._doc('saved123', **{field: True}),
            ) as helper:
                self.drv._restore_after_borrow(['42'], 'saved123', 'chat', orig_model='auto')
                self.assertEqual([c.args[0] for c in helper.call_args_list], ['open_conv'])
                helper.reset_mock()
                self.drv._restore_after_borrow(['42'], '', 'chat', orig_model='auto',
                                               restore_navigation=False, observed_needs_approval=True)
                helper.assert_not_called()

    def test_restore_falls_back_to_blank_only_after_an_unblocked_failed_reopen(self):
        cancel = threading.Event()
        deadline = time.monotonic() + 30.0
        missing = {'ok': False, 'error': 'conversation_not_found'}
        for state, fallback in (
            (missing, True), (self._doc('saved123', uia_error='unreadable'), True),
            (self._doc('other123', busy=True), True), (self._doc('saved123'), False),
            (dict(missing, input_has_draft=True), False), (dict(missing, error='user_draft_present'), False),
            (dict(missing, needs_login=True), False), (dict(missing, needs_approval=True), False),
        ):
            with (
                self.subTest(state=state),
                mock.patch.object(self.drv, '_open_conversation', return_value=state),
                mock.patch.object(self.drv, '_new_chat', return_value=self._doc()) as blank,
            ):
                self.drv._restore_after_borrow(['42'], 'saved123', '', cancel_event=cancel, deadline=deadline)
                if fallback:
                    blank.assert_called_once_with(['42'], cancel_event=cancel, deadline=deadline)
                else:
                    blank.assert_not_called()

    def test_restore_rechecks_cancellation_and_remaining_time_after_failed_reopen(self):
        for cancelled, remaining in ((True, 5.0), (False, 0.0), (False, 1.0)):
            cancel = threading.Event()

            def reopen(*args, **kwargs):
                if cancelled:
                    cancel.set()
                clock.return_value = 10.0 - remaining
                return {'ok': False, 'error': 'conversation_not_found'}

            with (
                self.subTest(cancelled=cancelled, remaining=remaining),
                mock.patch.object(uia_mod.time, 'monotonic', return_value=0.0) as clock,
                mock.patch.object(self.drv, '_open_conversation', side_effect=reopen) as opened,
                mock.patch.object(self.drv, '_new_chat') as blank,
                mock.patch.object(self.drv, '_run_helper') as helper,
            ):
                self.drv._restore_after_borrow(['42'], 'saved123', '', cancel_event=cancel, deadline=10.0)
                opened.assert_called_once()
                blank.assert_not_called()
                if remaining and not cancelled:
                    helper.assert_called_once_with('new_chat', '42', timeout=remaining)
                else:
                    helper.assert_not_called()

    def test_mounted_folders_iconic_inspection_and_missing_desktop(self):
        # Missing/corrupt grants and v1/v2 display casing and deduplication.
        fake_appdata = self.tmp / 'roaming_list_test'
        fake_local = self.tmp / 'local_list_test'
        cf = fake_local / 'Gemini' / 'connected_folders.json'
        cf.parent.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {'APPDATA': str(fake_appdata), 'LOCALAPPDATA': str(fake_local)}):
            prim = self.drv
            self.assertEqual(prim.list_mounted_folders(), [])

            cf.write_text('{bad json', encoding='utf-8')
            self.assertEqual(prim.list_mounted_folders(), [])

            cf.write_text(json.dumps({
                'version': 2,
                'activeAccount': 'acct_main',
                'accounts': {
                    'acct_main': {'mounted': [r'E:\Work\Alpha', r'e:/work/alpha/', r'D:\Research\Beta']},
                    'acct_other': {'mounted': [r'C:\OtherAccountOnly']},
                },
            }), encoding='utf-8')
            self.assertEqual(prim.list_mounted_folders(), [r'E:\Work\Alpha', r'D:\Research\Beta'])

            cf.write_text(json.dumps({'mounted': [{'path': r'E:\Legacy\ProjA/'}, r'e:\legacy\proja']}), encoding='utf-8')
            self.assertEqual(prim.list_mounted_folders(), [r'E:\Legacy\ProjA'])

        # 3. inspect_state() exposes has_doc & iconic (False when stopped, reflects helper iconic even when has_doc=False)
        with mock.patch.object(prim, '_find_primary_pids', return_value=(None, [])):
            st_dead = prim.inspect_state()
        self.assertFalse(st_dead['alive'])
        self.assertFalse(st_dead['has_doc'])
        self.assertFalse(st_dead['iconic'])

        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(26944, [26944])),
            mock.patch.object(prim, '_run_helper', return_value={'ok': False, 'has_doc': False, 'iconic': True}),
            mock.patch.object(uia_mod, 'time', wraps=time) as clock,
        ):
            clock.sleep.return_value = None
            st_min = prim.inspect_state()
        self.assertTrue(st_min['alive'])
        self.assertFalse(st_min['has_doc'])
        self.assertTrue(st_min['iconic'])
        self.assertNotIn('error', st_min)

        # 4. Primary gemini_not_found includes %LOCALAPPDATA%\Google\Gemini & GEMINI_DESKTOP_EXE;
        with (
            mock.patch.object(prim, '_find_primary_pids', return_value=(None, [])),
            mock.patch.object(prim, 'discover_gemini_exe', return_value=None),
        ):
            r_nf = prim.ensure_running()
            r_fs_dead = prim.fast_submit_task('hello')
            r_ic_dead = prim.inspect_conversation('conv123456')
        self.assertEqual(r_nf['error'], 'gemini_not_found')
        self.assertIn(r'%LOCALAPPDATA%\Google\Gemini', r_nf['message'])
        self.assertIn('GEMINI_DESKTOP_EXE', r_nf['message'])
        self.assertEqual(r_fs_dead['error'], 'dock_not_running')
        self.assertEqual(r_fs_dead['message'], 'Gemini Desktop 未运行。')
        self.assertEqual(r_ic_dead['error'], 'dock_not_running')
        self.assertEqual(r_ic_dead['message'], 'Gemini Desktop 未运行。')

    def test_a6_05_fast_submit_send_not_confirmed_invoked_preserves_submitted_and_redacts_url(self):
        orig = self._doc('orig123')
        target = self._doc('target123', url='https://gemini.google.com/app/target123?secret=1#frag')
        sent_unconfirmed = {
            'ok': False, 'invoked': True, 'error': 'send_not_confirmed',
            'url': 'https://gemini.google.com/app/target123?oauth=leak#sec',
            'conversation_id': 'target123',
        }
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_inspect_before_borrow', return_value=orig),
            mock.patch.object(self.drv, '_open_conversation', return_value=target),
            mock.patch.object(self.drv, '_poll_before_send', return_value=target),
            mock.patch.object(self.drv, '_run_helper', return_value=sent_unconfirmed),
            mock.patch.object(self.drv, '_restore_after_borrow'),
        ):
            res = self.drv.fast_submit_task('hi', new_conversation=False, conversation_id='target123')
        self.assertFalse(res['ok'])
        self.assertEqual(res['error'], 'send_not_confirmed')
        self.assertTrue(res['submitted'])
        self.assertEqual(res['conversation_id'], 'target123')
        self.assertEqual(res['url'], 'https://gemini.google.com/app/target123')

    def test_followup_send_mismatch_at_deadline_keeps_only_observed_route(self):
        target = self._doc('target123')
        for observed in ('', 'other123'):
            sent = self._doc(observed, ok=False, invoked=True, error='conversation_switch_mismatch')
            url = sent['url']
            sent['url'] += '?private=1#fragment'

            def send(*args, **kwargs):
                clock.monotonic.return_value = 10.0
                return sent

            with (
                self.subTest(observed=observed),
                mock.patch.object(uia_mod, 'time') as clock,
                mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
                mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
                mock.patch.object(self.drv, '_inspect_before_borrow', return_value=target),
                mock.patch.object(self.drv, '_poll_before_send', return_value=target),
                mock.patch.object(self.drv, '_run_helper', side_effect=send) as run,
            ):
                clock.monotonic.return_value = 9.0
                result = self.drv.fast_submit_task('hi', new_conversation=False, conversation_id='target123', deadline=10.0)
                run.assert_called_once_with('send', '-', '--conversation=target123', '42', timeout=1.0, stdin_text='hi')
                self.assertEqual(result['error'], 'conversation_switch_mismatch')
                self.assertIs(result['submitted'], False)
                self.assertEqual((result['conversation_id'], result['url']), (observed, url))

    def test_a6_05_emergency_uncloak_active_in_current_process_lock_timeout_and_launch_failed(self):
        # 1. active_in_current_process when same PID holds active cloak
        path = self.state / 'primary_cloak.json'
        cfg_mod.atomic_write(path, {
            'owner_pid': os.getpid(), 'owner_token': cfg_mod._process_token_win32(os.getpid()) or '',
            'created_at': cfg_mod.utc_now(), 'token': 'tok_cur', 'state': 'active', 'hwnd': 123, 'pids': [42],
        })
        self.drv._primary_cloak_depth = 1
        try:
            active_res = self.drv.emergency_uncloak_primary(force=False)
        finally:
            self.drv._primary_cloak_depth = 0
        self.assertEqual((active_res['ok'], active_res['recovered'], active_res['reason']),
                         (True, False, 'active_in_current_process'))

        # 2. cloak_lock_timeout when primary_cloak.lock raises BusBusy
        with mock.patch.object(self.drv, '_cloak_file_lock', side_effect=cfg_mod.BusBusy('locked')):
            busy_res = self.drv.emergency_uncloak_primary(force=False)
        self.assertEqual((busy_res['ok'], busy_res['recovered'], busy_res['error']),
                         (False, False, 'cloak_lock_timeout'))
        path.unlink(missing_ok=True)

        # 3. ensure_running returns launch_failed when _spawn_detached_win32 raises OSError
        fake_exe = self.tmp / 'Gemini.exe'
        fake_exe.write_bytes(b'MZ')
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(None, [])),
            mock.patch.object(self.drv, 'discover_gemini_exe', return_value=fake_exe),
            mock.patch.object(uia_mod, '_spawn_detached_win32', side_effect=OSError('spawn denied')),
        ):
            launch_res = self.drv.ensure_running()
        self.assertFalse(launch_res['ok'])
        self.assertEqual(launch_res['error'], 'launch_failed')
        self.assertIn('spawn denied', launch_res['message'])

    def test_select_folder_sends_normalized_mounted_path(self):
        cwd = self.app / 'state' / '..' / 'bus'
        with mock.patch.object(self.drv, '_run_helper', return_value={'ok': True}) as run:
            self.drv._select_folder(['42'], cwd)
        run.assert_called_once_with('set_folder', uia_mod._b64(uia_mod.norm_path_key(self.bus)), '42', timeout=15.0)

    def test_fast_submit_binds_mounted_folder_only_on_new_chat(self):
        bare = self._doc()
        sent = self._doc('new999')
        self.assertTrue(self.drv._clean_composer(bare))
        self.assertFalse(self.drv._clean_composer(dict(bare, has_folder_selection=True)))
        self.enterContext(mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])))
        self.enterContext(mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})))
        for mounted, selection, expected, bound in (
            (True, {'ok': True, 'bound': True, 'already_selected': False}, 'pointer', True),
            (True, {'ok': True, 'bound': True, 'already_selected': True}, 'pointer', True),
            (True, {'ok': True, 'bound': False, 'reason': 'folder_chip_not_found'}, 'inline', False),
            (False, None, 'inline', False),
        ):
            steps = [('inspect', bare)]
            if selection:
                steps.append(('set_folder', selection))
            if bound and not selection['already_selected']:
                steps.append(('inspect', bare))
            steps.extend([('send', sent), ('new_chat', bare)])
            with (
                self.subTest(selection=selection),
                mock.patch.object(self.drv, 'is_folder_mounted', return_value=mounted),
                mock.patch.object(self.drv, '_run_helper', side_effect=[state for _, state in steps]) as run,
            ):
                result = self.drv.fast_submit_task('inline', pointer_text='pointer', cwd=self.app)
                self.assertTrue(result['ok'], result)
                self.assertIs(result['folder_bound'], bound)
                self.assertEqual([c.args[0] for c in run.call_args_list], [name for name, _ in steps])
                self.assertEqual(run.call_args_list[-2].kwargs['stdin_text'], expected)
                if mounted:
                    self.assertEqual(run.call_args_list[1].args[1], uia_mod._b64(uia_mod.norm_path_key(self.app)))

        for mounted in (True, False):
            before = self._doc('conv123', response_action_count=2)
            after = dict(before, response_action_count=3)
            with (
                self.subTest(followup=True, mounted=mounted),
                mock.patch.object(self.drv, 'is_folder_mounted', return_value=mounted),
                mock.patch.object(self.drv, '_run_helper', side_effect=[before, before, before, after]) as run,
            ):
                result = self.drv.fast_submit_task(
                    'inline', new_conversation=False, conversation_id='conv123', pointer_text='pointer', cwd=self.app,
                )
                self.assertTrue(result['ok'], result)
                self.assertEqual([c.args[0] for c in run.call_args_list], ['inspect', 'inspect', 'send', 'inspect'])
                self.assertEqual(run.call_args_list[2].kwargs['stdin_text'], 'pointer' if mounted else 'inline')

    def test_folder_errors_abort_before_send(self):
        self.enterContext(mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])))
        self.enterContext(mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})))
        self.enterContext(mock.patch.object(self.drv, 'is_folder_mounted', return_value=True))
        ambiguous = {'uia_empty_output', 'uia_invalid_json', 'uia_timeout', 'timed_out'}
        for code in ('no_main_doc', 'invalid_cwd', 'uia_empty_output', 'uia_invalid_json', 'uia_unhandled_exception',
                     'dock_busy', 'user_draft_present', 'needs_login', 'needs_approval', 'uia_timeout', 'timed_out'):
            failure = {'ok': False, 'error': code, 'input_draft_len': 5}
            steps = [self._doc(), failure, self._doc()] if code in ambiguous else [self._doc(), failure]
            expected_cmds = ['inspect', 'set_folder', 'new_chat'] if code in ambiguous else ['inspect', 'set_folder']
            with (
                self.subTest(code=code),
                mock.patch.object(self.drv, '_run_helper', side_effect=steps) as run,
            ):
                result = self.drv.fast_submit_task('inline', pointer_text='pointer', cwd=self.app)
                self.assertFalse(result['ok'])
                self.assertFalse(result['submitted'])
                self.assertEqual(result['error'], code)
                self.assertEqual([c.args[0] for c in run.call_args_list], expected_cmds)
                self.assertNotIn('input_draft_len', result)
        with mock.patch.object(
            self.drv, '_run_helper', side_effect=[self._doc(), {'ok': False, 'error': 'uia_timeout', 'clicked': False}],
        ) as run:
            result = self.drv.fast_submit_task('inline', pointer_text='pointer', cwd=self.app)
            self.assertEqual(result['error'], 'uia_timeout')
            self.assertEqual([c.args[0] for c in run.call_args_list], ['inspect', 'set_folder'])

    def test_aborted_folder_change_clears_bare_composer(self):
        self.enterContext(mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])))
        self.enterContext(mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})))
        self.enterContext(mock.patch.object(self.drv, 'is_folder_mounted', return_value=True))
        for selection in ({'ok': True, 'bound': True},
                          {'ok': True, 'bound': False, 'reason': 'folder_select_unconfirmed'}):
            with (
                self.subTest(selection=selection),
                mock.patch.object(self.drv, '_run_helper', side_effect=[self._doc(), selection, self._doc()]) as run,
                mock.patch.object(self.drv, '_poll_before_send', return_value={'ok': False, 'error': 'timed_out'}),
                mock.patch.object(self.drv, '_restore_after_borrow', wraps=self.drv._restore_after_borrow) as restore,
            ):
                result = self.drv.fast_submit_task('inline', cwd=self.app)
                self.assertEqual(result['error'], 'timed_out')
                self.assertTrue(restore.call_args.kwargs['restore_navigation'])
                self.assertEqual([c.args[0] for c in run.call_args_list], ['inspect', 'set_folder', 'new_chat'])

    def test_near_deadline_cleanup_gives_navigation_and_settings_minimum_grace(self):
        for conv, command in (('', 'new_chat'), ('original01', 'open_conv')):
            with (
                self.subTest(conv=conv),
                mock.patch.object(uia_mod.time, 'monotonic', return_value=12.0),
                mock.patch.object(self.drv, '_run_helper', return_value=self._doc(conv)) as run,
                mock.patch.object(self.drv, '_select_mode', return_value=self._doc(conv)) as mode,
                mock.patch.object(self.drv, '_select_model') as model,
            ):
                self.drv._restore_after_borrow(['42'], conv, 'chat', orig_model='auto', deadline=12.1)
            run.assert_called_once()
            self.assertEqual((run.call_args.args[0], run.call_args.kwargs['timeout']), (command, 3.0))
            self.assertEqual(mode.call_args.kwargs['deadline'], 16.0)
            self.assertEqual(model.call_args.kwargs['deadline'], 16.0)

    def test_expired_borrow_restores_mode_and_model_with_shared_grace(self):
        with (
            mock.patch.object(uia_mod.time, 'monotonic', return_value=12.0),
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                self._doc(), self._doc(ui_mode='chat'), self._doc(ui_mode='chat', current_model='auto'),
            ]) as run,
        ):
            self.drv._restore_after_borrow(['42'], '', 'chat', orig_model='auto', deadline=10.0)
        self.assertEqual([c.args[0] for c in run.call_args_list], ['new_chat', 'set_mode', 'set_model'])
        self.assertEqual([c.kwargs['timeout'] for c in run.call_args_list], [3.0, 4.0, 4.0])

    def test_run_helper_marks_ambiguous_only_on_post_spawn_failures(self):
        fake_exe = self.state / 'fake_helper.exe'
        fake_exe.write_bytes(b'MZ')
        with mock.patch.object(self.drv, '_helper', return_value=fake_exe):
            with mock.patch.object(uia_mod.subprocess, 'run', side_effect=subprocess.TimeoutExpired('h', 1.0)):
                r_to = self.real_run_helper(self.drv, 'send', '-', timeout=1.0)
            self.assertEqual(r_to['error'], 'uia_timeout')
            self.assertIs(r_to.get('ambiguous'), True)

            with mock.patch.object(
                uia_mod.subprocess, 'run', return_value=subprocess.CompletedProcess(['h'], 1, stdout='', stderr='boom'),
            ):
                r_empty = self.real_run_helper(self.drv, 'send', '-', timeout=1.0)
            self.assertEqual(r_empty['error'], 'uia_empty_output')
            self.assertIs(r_empty.get('ambiguous'), True)

            with mock.patch.object(
                uia_mod.subprocess, 'run', return_value=subprocess.CompletedProcess(['h'], 0, stdout='{broken', stderr=''),
            ):
                r_json = self.real_run_helper(self.drv, 'send', '-', timeout=1.0)
            self.assertEqual(r_json['error'], 'uia_invalid_json')
            self.assertIs(r_json.get('ambiguous'), True)

            with mock.patch.object(uia_mod.subprocess, 'run', side_effect=OSError('spawn failed')):
                r_spawn = self.real_run_helper(self.drv, 'send', '-', timeout=1.0)
            self.assertEqual(r_spawn['error'], 'uia_exec_failed')
            self.assertNotIn('ambiguous', r_spawn)
        # Pre-spawn compile-lock timeout is NOT ambiguous.
        with mock.patch.object(self.drv, '_helper', side_effect=cfg_mod.BusBusy('locked')):
            r_lock = self.real_run_helper(self.drv, 'send', '-', timeout=1.0)
        self.assertEqual(r_lock['error'], 'uia_timeout')
        self.assertIs(r_lock.get('clicked'), False)
        self.assertNotIn('ambiguous', r_lock)

    def test_fast_submit_distinguishes_presend_vs_postsend_ambiguity(self):
        orig = self._doc('orig123')
        target = self._doc('target123')
        # 1. Pre-send failure (send_invoke_failed with invoked=False) is NOT ambiguous.
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_inspect_before_borrow', return_value=orig),
            mock.patch.object(self.drv, '_open_conversation', return_value=target),
            mock.patch.object(self.drv, '_poll_before_send', return_value=target),
            mock.patch.object(
                self.drv, '_run_helper', return_value={'ok': False, 'invoked': False, 'error': 'send_invoke_failed'},
            ),
            mock.patch.object(self.drv, '_restore_after_borrow'),
        ):
            r_pre = self.drv.fast_submit_task('hi', new_conversation=False, conversation_id='target123')
        self.assertFalse(r_pre['ok'])
        self.assertEqual(r_pre['error'], 'send_invoke_failed')
        self.assertFalse(r_pre['submitted'])
        self.assertFalse(r_pre['ambiguous'])
        self.assertTrue(r_pre['send_invoked_at'])

        # 2. Helper transport timeout during send marks both submitted=True and ambiguous=True.
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_inspect_before_borrow', return_value=orig),
            mock.patch.object(self.drv, '_open_conversation', return_value=target),
            mock.patch.object(self.drv, '_poll_before_send', return_value=target),
            mock.patch.object(
                self.drv, '_run_helper', return_value={'ok': False, 'error': 'uia_timeout', 'ambiguous': True},
            ),
            mock.patch.object(self.drv, '_restore_after_borrow'),
        ):
            r_amb = self.drv.fast_submit_task('hi', new_conversation=False, conversation_id='target123')
        self.assertFalse(r_amb['ok'])
        self.assertEqual(r_amb['error'], 'uia_timeout')
        self.assertTrue(r_amb['submitted'])
        self.assertTrue(r_amb['ambiguous'])
        self.assertTrue(r_amb['send_invoked_at'])

        # 3. conversation_switch_mismatch with invoked=True keeps submitted=False (safe stop) but marks ambiguous=True.
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_inspect_before_borrow', return_value=orig),
            mock.patch.object(self.drv, '_open_conversation', return_value=target),
            mock.patch.object(self.drv, '_poll_before_send', return_value=target),
            mock.patch.object(
                self.drv, '_run_helper',
                return_value=self._doc('other999', ok=False, invoked=True, error='conversation_switch_mismatch'),
            ),
            mock.patch.object(self.drv, '_restore_after_borrow'),
        ):
            r_mis = self.drv.fast_submit_task('hi', new_conversation=False, conversation_id='target123')
        self.assertEqual(r_mis['error'], 'conversation_switch_mismatch')
        self.assertFalse(r_mis['submitted'])
        self.assertTrue(r_mis['ambiguous'])


class TestDockUiaDriverCompiled(CompiledHelperCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(os, 'fsync', lambda _fd: None))

    def test_f02_helper_rechecks_hash_rebuilds_and_refuses_unsafe_acl(self):
        stub = 'class Helper {\n    static void Main() {}\n}\n'
        stub_cs = self.tmp / 'stub_helper.cs'
        stub_cs.write_text(stub, encoding='utf-8', newline='\n')
        self.enterContext(mock.patch.object(uia_mod, 'HELPER_CS_FILES', (stub_cs,)))
        digest = win32_mod.helper_sources_digest([(stub_cs.name, stub)])

        def assert_verified(e_path, s_path):
            self.assertEqual(s_path.read_text(encoding='ascii').strip(), hashlib.sha256(e_path.read_bytes()).hexdigest())

        def _link_or_copy(src: Path, dst: Path) -> None:
            try:
                os.link(src, dst)
            except OSError:
                shutil.copyfile(src, dst)

        def _check_valid():
            exe = self.state / f'dock_uia_helper_{digest}.exe'
            sidecar = exe.with_suffix('.sha256')
            _link_or_copy(self._shared_helper_exe, exe)
            shutil.copyfile(self._shared_helper_sha, sidecar)
            assert_verified(exe, sidecar)
            return exe, self.drv._helper(), self.drv._helper()

        def _rebuild_damaged(damage: str):
            sub = self.state / damage.replace(' ', '_')
            sub.mkdir()
            d_exe = sub / f'dock_uia_helper_{digest}.exe'
            d_sidecar = d_exe.with_suffix('.sha256')
            if damage == 'tamper':
                d_exe.write_bytes(b'tampered')
                shutil.copyfile(self._shared_helper_sha, d_sidecar)
            else:
                _link_or_copy(self._shared_helper_exe, d_exe)
            drv = uia_mod.GeminiDockDriver(state_dir=sub, recover_on_init=False)
            rebuilt = drv._helper()
            return damage, rebuilt, d_exe, d_sidecar

        orig_run = subprocess.run
        valid_dir_prefix = str(self.state) + os.sep
        damaged_prefixes = (str(self.state / 'tamper') + os.sep, str(self.state / 'missing_hash') + os.sep)

        def spy_run(argv, **kwargs):
            if Path(argv[0]).name.lower() == 'csc.exe':
                joined = ' '.join(map(str, argv))
                if valid_dir_prefix in joined and not any(p in joined for p in damaged_prefixes):
                    raise AssertionError('valid cache recompiled')
            return orig_run(argv, **kwargs)

        # Each subdir owns its own real helper_compile.lock; run valid-cache check and both real csc.exe rebuilds concurrently.
        with (
            mock.patch.object(win32_mod, 'ensure_private_dir_acl', return_value={'ok': True}),
            mock.patch.object(win32_mod, '_COMPILE_LOCK', threading.Lock()),
            mock.patch.object(subprocess, 'run', side_effect=spy_run),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            f_tamper = pool.submit(_rebuild_damaged, 'tamper')
            f_missing = pool.submit(_rebuild_damaged, 'missing hash')
            exe, r1, r2 = _check_valid()
            self.assertEqual((r1, r2), (exe, exe))
            outcomes = [f_tamper.result(timeout=20), f_missing.result(timeout=20)]
        for damage, rebuilt, d_exe, d_sidecar in outcomes:
            with self.subTest(damage=damage):
                self.assertEqual(rebuilt, d_exe)
                self.assertEqual(d_exe.read_bytes()[:2], b'MZ')
                assert_verified(d_exe, d_sidecar)
        with mock.patch.object(win32_mod, 'ensure_private_dir_acl', return_value={'ok': False}):
            with self.assertRaises(PermissionError):
                uia_mod._ensure_compiled_helper(self.state)

    def test_f55_helper_command_errors(self):
        cases = [
            ([], 'missing_command'),
            (['bogus_cmd', '999999'], 'unknown_command'),
            (['primary_cloak', 'end', 'notanint', '0'], 'invalid_cloak_args'),
            (['primary_cloak', 'watchdog', '0'], 'invalid_cloak_args'),
        ]
        with ThreadPoolExecutor(max_workers=len(cases)) as pool:
            results = list(pool.map(lambda c: self._helper_command(*c[0], error=c[1]), cases))
        for (args, error), result in zip(cases, results):
            with self.subTest(args=args):
                if not args:
                    self.assertEqual(result, {'ok': False, 'error': error})

    def test_f55_real_primary_cloak_round_trips_window_placement(self):
        if not has_interactive_desktop():
            self.skipTest('No interactive input desktop')
        mask = 0x08080020
        cases = [
            ('snapshot', []),
            ('iconic', ['--was-iconic', '--restore-maximized']),
            ('hidden', ['--was-hidden']),
            ('topmost', ['--was-topmost']),
        ]
        # A6-05: Serialize global desktop focus/Z-order window tests to prevent cross-window races.
        for state, flags in cases:
            with self.subTest(state=state), self._dummy_window() as (child, query):
                before = query(state)
                hwnd = before['hwnd']
                begin = self._helper_command('primary_cloak', 'begin', child.pid)
                during = query()
                args = ('primary_cloak', 'end', begin['orig_ex_style'], begin['prev_fg'],
                        *flags, f'--hwnd={hwnd}', child.pid)
                end = self._helper_command(*args)
                after = query()
                again = self._helper_command(*args) if state == 'snapshot' else None

                iconic, visible, topmost = state == 'iconic', state != 'hidden', state == 'topmost'
                self.assertFalse(before['foreground'], before)
                self.assertIs(before['iconic'], iconic)
                self.assertIs(before['visible'], visible)
                self.assertIs(bool(before['ex_style'] & 8), topmost)
                self.assertEqual(before['ex_style'] & mask, 0)
                if iconic:
                    self.assertTrue(before['placement_flags'] & 2, before)

                self.assertTrue(begin['cloaked'], begin)
                self.assertEqual(begin['hwnd'], hwnd)
                self.assertEqual(begin['orig_ex_style'], before['ex_style'])
                self.assertIs(begin['was_iconic'], iconic)
                self.assertIs(begin['was_visible'], visible)
                self.assertIs(begin['was_topmost'], topmost)
                self.assertIs(begin['restore_maximized'], iconic)
                self.assertTrue(during['visible'])
                self.assertFalse(during['iconic'])
                self.assertIs(begin['iconic'], during['iconic'])
                self.assertFalse(during['foreground'])
                for observed in (begin, during):
                    self.assertEqual(observed['alpha'], 0)
                    self.assertEqual(observed['ex_style'] & mask, mask)
                    self.assertEqual(observed['ex_style'] & 0x80, 0)

                self.assertTrue(end['restored'], end)
                self.assertIs(end['was_visible'], visible)
                self.assertIs(end['was_iconic'], iconic)
                for observed in (end, after):
                    self.assertEqual(observed['hwnd'], hwnd)
                    self.assertIs(observed['iconic'], iconic)
                    self.assertEqual(observed['alpha'], 255)
                    self.assertEqual(observed['ex_style'], before['ex_style'])
                self.assertIs(after['visible'], visible)
                if iconic:
                    self.assertTrue(after['placement_flags'] & 2, after)
                if state == 'snapshot':
                    self.assertFalse(again['restored'])
                    self.assertTrue(again['already_uncloaked'])

    def test_uncloak_rejects_topmost_anchor_in_helper_and_win32_fallback(self):
        # A6-05: Run helper and Win32 fallback sequentially against the shared topmost anchor.
        with self._dummy_windows(sys.executable, sys.executable) as ((_, query_anchor), (child, query)):
            anchor = query_anchor('topmost')
            self.assertTrue(anchor['ex_style'] & 8)
            prev = anchor['hwnd']
            for fallback in (False, True):
                with self.subTest(fallback=fallback):
                    before = query()
                    hwnd = before['hwnd']
                    begin = self._helper_command('primary_cloak', 'begin', child.pid)
                    during = query()
                    if fallback:
                        wrong = win32_mod._uncloak_hwnd_win32_fallback(hwnd, 0, False, True, {anchor['pid']})
                        end = win32_mod._uncloak_hwnd_win32_fallback(
                            hwnd, begin['orig_ex_style'], False, True, {child.pid}, orig_prev_hwnd=prev,
                        )
                    else:
                        wrong = None
                        end = self._helper_command('primary_cloak', 'end', begin['orig_ex_style'], begin['prev_fg'],
                                                   f'--prev-hwnd={prev}', f'--hwnd={hwnd}', child.pid)
                    after = query()
                    self.assertFalse(before['ex_style'] & 8)
                    self.assertTrue(begin['cloaked'])
                    self.assertNotEqual(begin['orig_prev_hwnd'], prev)
                    self.assertEqual(during['alpha'], 0)
                    if fallback:
                        self.assertEqual(wrong['error'], 'pid_mismatch')
                    self.assertTrue(end['restored'], end)
                    self.assertEqual(after['alpha'], 255)
                    self.assertEqual(after['ex_style'], before['ex_style'])
            self.assertTrue(query_anchor()['ex_style'] & 8)

    def test_cloak_end_without_hwnd_retries_after_compile_failure(self):
        with (
            mock.patch.object(self.drv, '_helper', side_effect=[RuntimeError('compile failed'), self._shared_helper_exe]) as prepare,
            mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 0, '{"ok":true,"restored":true}',
            )) as run,
        ):
            failed = self.drv._run_helper('inspect')
            self.assertEqual(failed['error'], 'uia_compile_failed')
            self.assertEqual(self.drv._run_helper('primary_cloak', 'begin', '42'), failed)
            prepare.assert_called_once()
            run.assert_not_called()
            result = self.drv._run_helper('primary_cloak', 'end', '0', '0', '42')
        self.assertTrue(result['restored'])
        self.assertEqual(self.drv._helper_fail_error, '')
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][1:6], ['primary_cloak', 'end', '0', '0', '42'])

    def test_f38_missing_dotnet_breaker_and_reset(self):
        with (
            mock.patch.object(win32_mod, 'ensure_private_dir_acl', return_value={'ok': True}),
            mock.patch.object(uia_mod, '_find_csc', return_value=(None, None)) as find,
            mock.patch.object(uia_mod, '_ensure_compiled_helper', wraps=uia_mod._ensure_compiled_helper) as compile_helper,
        ):
            first = self.drv._run_helper('inspect')
            self.assertIs(first['ok'], False)
            self.assertEqual(first['error'], 'uia_dotnet_missing')
            self.assertEqual(self.drv._run_helper('diagnose_uia'), first)
            self.assertEqual(self.drv._run_helper('primary_cloak', 'end', '0', '0', '42'), first)
            compile_helper.assert_called_once()
            find.assert_called_once()
            self.drv.reset_helper_breaker()
            self.assertEqual(self.drv._run_helper('inspect'), first)
            self.assertEqual(compile_helper.call_count, 2)
            self.assertEqual(find.call_count, 2)

    def test_new_task_reuses_new_chat_state_and_sends_large_utf8_on_stdin(self):
        prompt = '测试🚀' * 20000
        original = self._doc('original')
        responses = [
            {'ok': True, 'root_pid': 42, 'pids': [42]}, {'ok': True, 'cloaked': False},
            original, self._doc(), self._doc('new12345'), original,
        ]
        with mock.patch.object(self.drv, '_run_helper', side_effect=responses) as run:
            reply = self.drv.fast_submit_task(prompt)
        self.assertTrue(reply['ok'], reply)
        self.assertEqual(reply['conversation_id'], 'new12345')
        self.assertEqual([c.args[0] for c in run.call_args_list],
                         ['find_primary_pids', 'primary_cloak', 'inspect', 'new_chat', 'send', 'open_conv'])
        send = run.call_args_list[4]
        self.assertEqual(send.args, ('send', '-', '--conversation=', '42'))
        self.assertEqual(send.kwargs['stdin_text'], prompt)
        with (
            mock.patch.object(self.drv, '_helper', return_value=self._shared_helper_exe),
            mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{"ok":true}')) as launch,
        ):
            self.assertTrue(self.drv._run_helper(*send.args, **send.kwargs)['ok'])
        self.assertEqual(launch.call_args.kwargs['input'], prompt)
        self.assertEqual(launch.call_args.kwargs['encoding'], 'utf-8')
        self.assertNotIn(prompt, launch.call_args.args[0])

    def test_compiled_helper_warnaserror_and_lock(self):
        # The full helper is compiled in setUpClass. A stub exercises cache cleanup and lock handling.
        stale = self.state / '.tmp_dock_uia_abandoned.cs'
        stale.touch()
        lock_path = self.state / 'helper_compile.lock'
        run = subprocess.run
        compiler_args = []

        def check_compile(argv, **kwargs):
            if Path(argv[0]).name.lower() == 'csc.exe':
                self.assertTrue(cfg_mod.worker_is_alive(lock_path, self.state / 'unused.pid')[0])
                self.assertFalse(stale.exists())
                compiler_args.extend(argv)
            return run(argv, **kwargs)

        stub_cs = self.tmp / 'check_helper.cs'
        stub_cs.write_text('class Check { static void Main() {} }', encoding='utf-8')
        with (
            mock.patch.object(uia_mod, 'HELPER_CS_FILES', (stub_cs,)),
            mock.patch.object(win32_mod, 'single_instance_lock', wraps=cfg_mod.single_instance_lock) as lock,
            mock.patch.object(subprocess, 'run', side_effect=check_compile),
        ):
            exe_file, exe_sha = uia_mod._ensure_compiled_helper(self.state)
        lock.assert_called_once_with(lock_path, exclusive=True, retry_timeout=mock.ANY)
        for flag in ('/warnaserror+', '/utf8output', '/codepage:65001'):
            self.assertIn(flag, compiler_args)
        self.assertFalse(list(self.state.glob('.tmp_dock_uia_*')))
        self.assertTrue(exe_file.is_file())
        self.assertEqual(exe_sha, hashlib.sha256(exe_file.read_bytes()).hexdigest())

    def test_compiled_helper_reflection(self):
        exe_path = self._shared_helper_exe
        self.assertTrue(exe_path.is_file())

        payload = json.dumps({
            'send': [
                ['停止回答', 'send-button'],
                ['Stop response', 'send-button'],
                ['停止', 'send-button'],
                ['发送', 'send-button'],
                ['Send', ''],
                ['', 'send-button'],
            ],
            'parse': [
                '打开模式选择器，当前模式为“自动”',
                '打开模式选择器，当前模式为“Neon”',
                'Open mode picker, current mode is Carbon',
                '已选中 自动 根据需求调整回答',
                '日常帮助 Helium',
                '更深入的分析 Neon',
                '代码和复杂工作 Carbon',
                'Automation settings',
                '任务',
                'Auto\nUses Neon or Carbon depending on task',
                'Carbon\nFaster than Neon',
                'Helium\r\nSwitch to Auto or Neon for other tasks',
            ],
            'picker': [
                ['打开模式选择器，当前模式为“自动”', 'mat-mdc-button input-area-switch'],
                ['Open mode picker, Neon', ''],
                ['任务', 'mode-chip'],
                ['对话', 'mode-chip'],
                ['上传和工具', 'upload-btn'],
                ['共享屏幕', 'screen-btn'],
                ['语音输入', 'mic-btn'],
                ['发送', 'send-button input-area-switch'],
                ['停止回答', 'stop-button input-area-switch'],
            ],
            'norm': ['Neon', 'CARBON', '自动', 'helium', 'unknown'],
            'modes': ['任务', 'Task', 'Tasks', '对话', 'Chat', 'other'],
            'btn_name': '任务 模式',
            'btn_cls': 'gem-segmented-button-action',
        }, ensure_ascii=False)
        ps_script = (
            "$t = $__type;"
            "$bf = [System.Reflection.BindingFlags]'Static,NonPublic,Public';"
            "$inp = $env:REFLECT_PAYLOAD | ConvertFrom-Json;"
            "$mSend = $t.GetMethod('IsSendButton', $bf);"
            "$mParse = $t.GetMethod('ParseModelFromLabel', $bf);"
            "$mPicker = $t.GetMethod('IsModePickerButton', $bf);"
            "$mNorm = $t.GetMethod('NormalizeModel', $bf);"
            "$mCurr = $t.GetMethod('IsPrimaryWindowCurrentlyCloaked', $bf);"
            "$mSan = $t.GetMethod('SanitizePrimaryOrigExStyle', $bf);"
            "$mRest = $t.GetMethod('ComputePrimaryRestoreExStyle', $bf);"
            "$origLayered = [int64]0x280100;"
            "$cloakedTop = [int64](0x200100 -bor 0x08080020 -bor 0x8);"
            "$deny = [string[]]$t.GetField('DENY_NAMES', $bf).GetValue($null);"
            "$mMode = $t.GetMethod('NormalizeUiMode', $bf);"
            "$mBtn = $t.GetMethod('ParseUiModeFromButton', $bf);"
            "$mMain = $t.GetMethod('IsPrimaryMainWindowMeta', $bf);"
            "$mCloakEx = $t.GetMethod('ComputePrimaryCloakExStyle', $bf);"
            "$mIsCloak = $t.GetMethod('IsPrimaryCloakedExStyle', $bf);"
            "$mSelPrim = $t.GetMethod('SelectPrimaryProcs', $bf);"
            "$orig = [int64]0x200100;"
            "$cloaked = [int64]$mCloakEx.Invoke($null, [object[]]@($orig));"
            "$list = [System.Collections.Generic.List[System.Tuple[int,int,string]]]::new();"
            "$list.Add([System.Tuple]::Create(100, 1, '\"Gemini.exe\"'));"
            "$list.Add([System.Tuple]::Create(101, 100, '\"Gemini.exe\" --type=renderer'));"
            "$list.Add([System.Tuple]::Create(200, 1, '\"Gemini.exe\" --user-data-dir=E:\\dock-profile'));"
            "$list.Add([System.Tuple]::Create(201, 200, '\"Gemini.exe\" --type=renderer'));"
            "$selArgs = [object[]]::new(2);"
            "$selArgs[0] = $list;"
            "$selArgs[1] = 'c:\\users\\user\\appdata\\roaming\\gemini';"
            "$sel = $mSelPrim.Invoke($null, $selArgs);"
            "$out = @{ "
            "send = @(foreach ($x in $inp.send) { [bool]$mSend.Invoke($null, [object[]]@([string]$x[0], [string]$x[1])) }); "
            "parse = @(foreach ($x in $inp.parse) { [string]$mParse.Invoke($null, [object[]]@([string]$x)) }); "
            "picker = @(foreach ($x in $inp.picker) { [bool]$mPicker.Invoke($null, [object[]]@([string]$x[0], [string]$x[1])) }); "
            "norm = @(foreach ($x in $inp.norm) { [string]$mNorm.Invoke($null, [object[]]@([string]$x)) }); "
            "curr_cloaked = [bool]$mCurr.Invoke($null, [object[]]@($cloakedTop, [int]0)); "
            "curr_normal = [bool]$mCurr.Invoke($null, [object[]]@($orig, [int]255)); "
            "san_cloaked = [int64]$mSan.Invoke($null, [object[]]@($cloakedTop, [int]0)); "
            "san_normal = [int64]$mSan.Invoke($null, [object[]]@($orig, [int]255)); "
            "rest_fallback = [int64]$mRest.Invoke($null, [object[]]@([int64]-1, $cloakedTop)); "
            "rest_polluted = [int64]$mRest.Invoke($null, [object[]]@($cloakedTop, $cloakedTop)); "
            "rest_prelayered = [int64]$mRest.Invoke($null, [object[]]@($origLayered, $cloakedTop)); "
            "deny = $deny; "
            "actions = [string[]]$t.GetField('RESPONSE_ACTION_NAMES', $bf).GetValue($null); "
            "pinned = [bool]$mMain.Invoke($null, [object[]]@("
            "'Chrome_WidgetWin_1', 'Gemini', 1200, 800, [int64]8)); "
            "tool = [bool]$mMain.Invoke($null, [object[]]@("
            "'Chrome_WidgetWin_1', 'Gemini', 1200, 800, [int64]0x80)); "
            "modes = @(foreach ($x in $inp.modes) { [string]$mMode.Invoke($null, [object[]]@([string]$x)) }); "
            "btn_seg = [string]$mBtn.Invoke($null, [object[]]@([string]$inp.btn_name, [string]$inp.btn_cls)); "
            "btn_plain = [string]$mBtn.Invoke($null, [object[]]@([string]$inp.btn_name, 'plain-button')); "
            "cloaked_ex = $cloaked; "
            "is_cloak_a0 = [bool]$mIsCloak.Invoke($null, [object[]]@($cloaked, [int]0)); "
            "is_cloak_a255 = [bool]$mIsCloak.Invoke($null, [object[]]@($cloaked, [int]255)); "
            "is_cloak_tool = [bool]$mIsCloak.Invoke($null, [object[]]@([int64]($cloaked -bor 0x80), [int]0)); "
            "prim_root = [int]$sel['root_pid']; "
            "prim_pids = @($sel['pids']) "
            "};"
            "ConvertTo-Json -InputObject $out -Compress"
        )
        res = json.loads(self._run_ps_reflection(ps_script, env={'REFLECT_PAYLOAD': payload}, timeout=15.0))
        self.assertEqual(res['send'], [False, False, False, True, True, True])
        self.assertEqual(res['parse'], [
            'auto', 'neon', 'carbon', 'auto', 'helium', 'neon', 'carbon', '', '', 'auto', 'carbon', 'helium',
        ])
        self.assertEqual(res['picker'], [True, True, False, False, False, False, False, False, False])
        self.assertEqual(res['norm'], ['neon', 'carbon', 'auto', 'helium', ''])
        self.assertTrue(res['curr_cloaked'])
        self.assertFalse(res['curr_normal'])
        self.assertEqual(int(res['san_cloaked']), 0x200100)
        self.assertEqual(int(res['san_normal']), 0x200100)
        self.assertEqual(int(res['rest_fallback']), 0x200100)
        self.assertEqual(int(res['rest_polluted']), 0x200100)
        self.assertEqual(int(res['rest_prelayered']), 0x280100)
        self.assertIn('跳过', res['deny'])
        self.assertIn('Skip', res['deny'])
        self.assertTrue(res['pinned'])  # A user-pinned WS_EX_TOPMOST main window is valid.
        self.assertFalse(res['tool'])
        self.assertIn('Good response', res['actions'])
        self.assertNotIn('复制', res['actions'])
        self.assertNotIn('Copy', res['actions'])
        self.assertEqual(res['modes'], ['task', 'task', 'task', 'chat', 'chat', ''])
        self.assertEqual(res['btn_seg'], 'task')
        self.assertEqual(res['btn_plain'], '')

        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_LAYERED = 0x00080000
        WS_EX_NOACTIVATE = 0x08000000
        CLOAK_MASK = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
        cloaked = int(res['cloaked_ex'])
        self.assertEqual(cloaked & CLOAK_MASK, CLOAK_MASK)
        self.assertEqual(cloaked & WS_EX_TOOLWINDOW, 0)
        self.assertTrue(res['is_cloak_a0'])
        self.assertFalse(res['is_cloak_a255'])
        self.assertFalse(res['is_cloak_tool'])
        self.assertEqual(res['prim_root'], 100)
        self.assertEqual(res['prim_pids'], [100, 101])


if __name__ == '__main__':
    unittest.main()
