"""Isolated Gemini Dock orchestration, handoff, session/DB, cancellation, and CLI dock tests."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from functools import partial
import io
import json
import os
from pathlib import Path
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
import gemini_bus.dock as dock_mod
import gemini_bus.dock_uia as uia_mod
import gemini_bus.shims as shims_mod

from tests._helpers import (
    REPO_ROOT, FakeFastSubmitDriver, IsolatedBusTestCase, PollClock, init_git_dir, read_json_line, seed_bus_db,
)


class TestDockService(IsolatedBusTestCase):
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

    def test_f01_run_task_quarantines_before_channel_sync_and_attach(self):
        channel = self.proj / '.gemini-bus'
        request = channel / 'in' / 'trojan.json'
        request.parent.mkdir(parents=True)
        payload = {'id': 'trojan', 'cwd': str(self.proj), 'cmd': 'echo SHOULD_NOT_RUN'}
        cfg_mod.atomic_write(request, payload)
        svc = dock_mod.GeminiDockService(db=self.db, driver=self.driver)

        late = channel / 'in' / 'late.json'

        def sync(path, **options):
            self.assertTrue(cfg_mod.worker_is_alive(cfg_mod.CONFIG_LOCK_FILE)[0])
            self.assertFalse(request.exists())
            self.assertNotIn(str(self.proj), cfg_mod.load_config()['attached_projects'])
            result = shims_mod.sync_channel(path, **options)
            cfg_mod.atomic_write(late, {**payload, 'id': 'late'})
            return result

        def quarantine(path):
            self.assertTrue(cfg_mod.worker_is_alive(cfg_mod.CONFIG_LOCK_FILE)[0])
            return shims_mod.quarantine_preexisting_requests(path)

        def save(config):
            self.assertTrue(cfg_mod.worker_is_alive(cfg_mod.CONFIG_LOCK_FILE)[0])
            self.assertFalse(late.exists())
            return cfg_mod.save_config(config)

        with (
            mock.patch.object(dock_mod, 'ensure_bus_worker_running', return_value=(True, '')),
            mock.patch.object(dock_mod, 'config_lock', wraps=cfg_mod.config_lock) as lock,
            mock.patch.object(dock_mod, 'quarantine_preexisting_requests', side_effect=quarantine),
            mock.patch.object(dock_mod, 'save_config', side_effect=save),
            mock.patch.object(dock_mod, 'sync_channel', side_effect=sync) as sync_call,
        ):
            result = svc.run_task('Check project', cwd=str(self.proj), new_chat=True)
        self.assertTrue(result['ok'], result)
        lock.assert_called_once()
        sync_call.assert_called_once_with(channel, quarantine_preexisting=False)
        self.assertIn(str(self.proj), cfg_mod.load_config()['attached_projects'])
        for tid in ('trojan', 'late'):
            receipt = cfg_mod.load_json(channel / 'out' / f'{tid}.json')
            self.assertEqual(receipt['error'], 'preexisting_request_quarantined')
        moved = list((channel / 'quarantined-in').glob('trojan-*.json'))
        self.assertEqual(len(moved), 1)
        self.assertEqual(cfg_mod.load_json(moved[0]), payload)

        # A second service holding the old snapshot must leave live requests alone.
        cfg_mod.atomic_write(late, payload)
        with mock.patch.object(dock_mod, 'quarantine_preexisting_requests') as quarantine_call:
            svc.cfg['attached_projects'] = []
            svc._ensure_project_watched(self.proj)
        quarantine_call.assert_not_called()
        self.assertTrue(late.is_file())

    def test_attach_waits_for_worker_publication_outside_config_lock(self):
        svc = dock_mod.GeminiDockService(db=self.db, driver=self.driver)
        central = self.bus / 'state.json'
        for source in ('central', 'channel'):
            project = self.tmp / source
            init_git_dir(project)
            channel = project / cfg_mod.CHANNEL_SUBDIR / 'state.json'
            channel.parent.mkdir()
            cfg_mod.atomic_write(channel, {'worker_alive': True})
            os.utime(channel, (1, 1))
            central.write_bytes(b'{')

            def publish(delay):
                self.assertFalse(cfg_mod.worker_is_alive(cfg_mod.CONFIG_LOCK_FILE)[0])
                self.assertIn(str(project), cfg_mod.load_config()['attached_projects'])
                if source == 'central':
                    cfg_mod.atomic_write(central, {'attached_projects': [str(project).upper()]})
                else:
                    cfg_mod.atomic_write(channel, {'worker_alive': True})
                    os.utime(channel, (time.time() + 1, time.time() + 1))

            with (
                self.subTest(source=source),
                mock.patch.object(dock_mod, 'worker_is_alive', return_value=(True, {})),
                mock.patch.object(dock_mod, 'time', wraps=time) as clock,
            ):
                clock.sleep.side_effect = publish
                svc._ensure_project_watched(project)
                clock.sleep.assert_called_once_with(0.05)

    def test_attach_wait_is_bounded_and_skipped_without_worker(self):
        svc = dock_mod.GeminiDockService(db=self.db, driver=self.driver)
        for alive, budget, expected in ((False, None, 0), (True, None, 2.5), (True, 0.12, 0.12)):
            project = self.tmp / f'attach-{alive}-{budget}'
            init_git_dir(project)
            with (
                self.subTest(alive=alive, budget=budget),
                mock.patch.object(dock_mod, 'worker_is_alive', return_value=(alive, {})),
                mock.patch.object(dock_mod, 'time', wraps=time) as clock,
            ):
                elapsed = 0.0

                def advance(delay):
                    nonlocal elapsed
                    elapsed += delay
                    self.assertLessEqual(elapsed, 2.5)

                clock.monotonic.side_effect = lambda: elapsed
                clock.sleep.side_effect = advance
                svc._ensure_project_watched(project, deadline=budget)
                self.assertAlmostEqual(elapsed, expected)
                if not alive:
                    clock.sleep.assert_not_called()
        cancel = threading.Event()
        with (
            mock.patch.object(dock_mod, 'worker_is_alive', return_value=(True, {})),
            mock.patch.object(cancel, 'wait', return_value=True) as wait,
        ):
            svc._ensure_project_watched(self.proj, cancel_event=cancel)
            wait.assert_called_once_with(0.05)

    def test_commit_reply_delegates_the_whole_transaction_to_db(self):
        fields = dict(reply_text='answer', reply_source='result_file', summary='summary',
                      finished_at=cfg_mod.utc_now(), model='carbon', reconcile=True)
        with (
            mock.patch.object(self.db, 'commit_dock_reply', return_value=(True, 3)) as commit,
            mock.patch.object(self.db, '_ensure_conn') as connect,
            mock.patch.object(self.db, '_tx') as transaction,
        ):
            self.assertEqual(self.svc._commit_reply('task', **fields), (True, 3))
            commit.assert_called_once_with('task', **fields)
            connect.assert_not_called()
            transaction.assert_not_called()

    def test_reply_does_not_migrate_an_initialized_schema(self):
        self.db.create_dock_task(dict(task_id='active', status='running'))
        with mock.patch.object(self.db, '_migrate_dock_task_columns') as migrate:
            saved, _ = self.db.commit_dock_reply(
                'active', reply_text='reply', reply_source='result_file', summary='reply', finished_at=cfg_mod.utc_now(),
            )
            self.assertTrue(saved)
            migrate.assert_not_called()

    def test_f15_reap_dead_and_stale_owners_but_keep_refreshed_task(self):
        old = '2000-01-01T00:00:00+00:00'
        now = cfg_mod.utc_now()
        for tid, status, pid, heartbeat in (
            ('dead', 'running', 101, now), ('stale', 'queued', 102, old), ('live', 'running', 102, old),
        ):
            self.db.create_dock_task({'task_id': tid, 'status': status}, owner_pid=pid,
                                     owner_token=f'owner-{pid}', heartbeat_at=heartbeat)
            row = self.db.get_dock_task(tid)
            self.assertEqual((row['owner_pid'], row['owner_token'], row['heartbeat_at']),
                             (pid, f'owner-{pid}', heartbeat))
        self.assertTrue(self.db.touch_dock_task_heartbeat('live', timestamp=now))
        reaped = self.db.reap_stale_dock_tasks(is_pid_alive=lambda pid: pid == 102)
        self.assertEqual({r['task_id']: r['error_code'] for r in reaped},
                         {'dead': 'owner_exited', 'stale': 'stale_lease_expired'})
        for tid in ('dead', 'stale'):
            row = self.db.get_dock_task(tid)
            self.assertEqual(row['status'], 'interrupted')
            self.assertTrue(row['finished_at'])
            status = self.svc.get_task_status(tid)
            self.assertTrue(status['found'])
            self.assertFalse(status['ok'])
            self.assertEqual(status['status'], 'interrupted')
        live = self.db.get_dock_task('live')
        self.assertEqual((live['status'], live['heartbeat_at'], live['finished_at']), ('running', now, ''))
        with self.assertRaisesRegex(RuntimeError, 'task_cancelled_while_queued'):
            with self.svc._acquire_dispatch_lock(task_id='stale'):
                self.fail('Reaped task acquired the dispatch lock')

    def test_status_reaps_live_watcher_without_stopping_late_result(self):
        self.driver.on_fast_submit = None
        entered, resume = threading.Event(), threading.Event()
        wait = self.svc._wait_for_result

        def pause_watcher(**kwargs):
            entered.set()
            resume.wait(5)
            return wait(**kwargs)

        with (
            mock.patch.object(self.svc, '_wait_for_result', side_effect=pause_watcher),
            mock.patch.object(self.svc, '_stop_once', wraps=self.svc._stop_once) as stop,
        ):
            running = self.svc.run_task('long', cwd=str(self.proj), wait=False)
            tid, sid = running['task_id'], running['session_id']
            try:
                self.assertTrue(entered.wait(3))
                self.assertIn(tid, self.svc._active_tasks)
                self.db.touch_dock_task_heartbeat(tid, timestamp='2000-01-01T00:00:00+00:00')
                status = self.svc.get_task_status(tid)
                self.assertEqual((status['status'], status['error_code']), ('interrupted', 'stale_lease_expired'))
                self.assertNotIn(tid, self.svc._active_tasks)
            finally:
                resume.set()
                self.svc.join_watchers(timeout=3)
            self.assertNotIn(tid, self.svc._watchers)
            stop.assert_not_called()
        self.assertFalse(self.driver.stop_conv_calls)
        Path(running['result_path']).write_bytes(b'late answer\nDONE\n')
        done = self.svc.get_task_status(tid)
        self.assertEqual((done['status'], done['reply_text'], done['turns']), ('completed', 'late answer\nDONE', 1))
        self.assertIs(done.get('reconciled'), True)
        self.assertEqual(self.svc.get_task_status(tid), {k: v for k, v in done.items() if k != 'reconciled'})

    def test_reaped_local_task_does_not_block_followup_before_watcher_exits(self):
        self.svc._DISK_POLL_INTERVAL = 0.01
        self.db.create_dock_session(dict(session_id='old', cwd=str(self.proj), conversation_id='conv123'))
        self.db.create_dock_task(dict(task_id='stale', session_id='old', status='running',
                                      heartbeat_at='2000-01-01T00:00:00+00:00'))
        self.svc._active_tasks['stale'] = dict(session_id='old', status='running', conversation_id='conv123')
        reaped, = self.db.reap_stale_dock_tasks()
        self.assertEqual(reaped['error_code'], 'stale_lease_expired')
        follow = self.svc.followup('old', 'resume')
        self.assertEqual(follow['status'], 'completed', follow)
        self.assertNotIn('stale', self.svc._active_tasks)

    def test_watcher_exits_on_rejected_heartbeat_but_tolerates_unavailable_heartbeat(self):
        for unavailable in (None, mock.Mock(side_effect=OSError('busy'))):
            with mock.patch.object(self.db, 'touch_dock_task_heartbeat', unavailable):
                self.assertIs(self.svc._touch_task_heartbeat('id'), True)
        PollClock(self)
        self.svc._DISK_POLL_INTERVAL = 16
        self.driver.on_fast_submit = None
        with (
            mock.patch.object(self.db, 'touch_dock_task_heartbeat', return_value=False) as touch,
            mock.patch.object(self.svc, '_stop_once') as stop,
        ):
            out = self.svc.run_task('lost lease', cwd=str(self.proj), timeout=60, cancel_event=threading.Event())
        touch.assert_called_once_with(out['task_id'])
        stop.assert_not_called()
        self.assertEqual(out['status'], 'interrupted')
        self.assertFalse(self.svc.has_active_tasks())

    def test_f15_interrupt_stops_generation_and_releases_session(self):
        created = []
        with mock.patch.object(self.svc, '_wait_for_result', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.svc.run_task('interrupt', cwd=str(self.proj), on_task_created=created.append)
        self.assertTrue(self.driver.stop_called.is_set())
        tid, = created
        task = self.db.get_dock_task(tid)
        self.assertEqual(task['status'], 'interrupted')
        self.assertTrue(task['finished_at'])
        self.assertEqual(task['error_code'], 'interrupted_stopped')
        self.assertTrue(self.svc.get_task_status(tid)['stop_confirmed'])
        self.assertFalse(self.svc.cancel_task(tid)['cancelled'])
        self.assertEqual(len(self.driver.stop_conv_calls), 1)
        self.assertNotIn(tid, self.svc._active_tasks)
        retry = self.svc.followup(task['session_id'], 'resume')
        self.assertEqual(retry['status'], 'completed', retry)

    def test_f15_clean_prunes_expired_handoffs_and_refuses_junctions(self):
        root = self.proj / '.gemini-bus/dock'
        old = '2000-01-01T00:00:00+00:00'
        victim = self.tmp / 'outside'
        victim.mkdir()
        sentinel = victim / 'prompt.md'
        sentinel.write_bytes(b'keep')
        root.mkdir(parents=True)
        link = root / 'linked'
        self._mk_junction(link, victim)
        for tid, status, created in (
            ('expired', 'completed', old), ('linked', 'interrupted', old),
            ('active', 'running', old), ('fresh', 'completed', cfg_mod.utc_now()),
            ('pending', 'timed_out', old),
        ):
            folder = root / tid
            if folder != link:
                folder.mkdir()
                (folder / 'prompt.md').write_bytes(b'prompt')
            self.db.create_dock_task({
                'task_id': tid, 'status': status, 'created_at': created,
                'finished_at': created if status in ('completed', 'interrupted') else '',
                'prompt_path': str(folder / 'prompt.md'), 'result_path': str(folder / 'result.md'),
            })
        plan = self.db.prune(1, 0, dry_run=True)
        self.assertCountEqual(plan['dock_handoff_dirs'], [str(root / 'expired'), str(link)])
        self.assertTrue((root / 'expired/prompt.md').exists())
        with mock.patch('sys.stdout', io.StringIO()):
            self.assertEqual(cli.main(['clean', '--days', '1', '--keep', '0']), 0)
        self.assertIsNone(self.db.get_dock_task('expired'))
        self.assertFalse((root / 'expired').exists())
        self.assertTrue(os.path.lexists(link))
        self.assertEqual(sentinel.read_bytes(), b'keep')
        for tid in ('active', 'fresh', 'pending'):
            self.assertIsNotNone(self.db.get_dock_task(tid))
            self.assertTrue((root / tid / 'prompt.md').exists())

    def test_f16_approval_in_other_conversation_preserves_session_identity(self):
        first = self.svc.run_task('original', cwd=str(self.proj))
        sid = first['session_id']
        with mock.patch.object(self.driver, 'ensure_running', return_value={
            'ok': False, 'needs_approval': True, 'url': 'https://gemini.google.com/app/other999',
        }):
            res = self.svc.followup(sid, 'resume')
        self.assertEqual(len(self.driver.fast_submits), 1)
        self.assertEqual(res['error_code'], 'window_blocked_by_approval')
        self.assertEqual(res['blocked_url'], 'https://gemini.google.com/app/other999')
        self.assertNotIn('other999', res['error_message'])
        self.assertEqual(res['status'], 'needs_approval', res)
        saved = self.db.get_dock_session(sid)
        self.assertEqual(saved['conversation_id'], first['conversation_id'])
        self.assertEqual(saved['conversation_url'], first['conversation_url'])

    def test_other_tab_approval_does_not_bind_new_session(self):
        url = 'https://gemini.google.com/app/other123'
        self.driver.next_fast_submit_result = {
            'ok': False, 'error': 'window_blocked_by_approval', 'blocked_url': url,
            'url': url, 'approval_buttons': ['Allow'],
        }
        result = self.svc.run_task('new task', cwd=str(self.proj))
        self.assertEqual(result['error_code'], 'window_blocked_by_approval')
        self.assertEqual(result['blocked_url'], url)
        self.assertEqual(result['conversation_url'], '')
        self.assertEqual(result['approval_buttons'], ['Allow'])
        self.assertEqual(self.db.get_dock_session(result['session_id'])['conversation_id'], '')

    def test_unconfirmed_post_submit_stops_hold_session_until_retry(self):
        self.driver.on_fast_submit = None
        other = dock_mod.GeminiDockService(db=self.enterContext(db_mod.BusDB(self.db.path)),
                                          driver=self.driver, cfg=self.cfg)
        for case, expected in (
            ('timed_out', 'timed_out'), ('send_failed', 'failed'), ('file_error', 'failed'),
            (RuntimeError('driver failure'), 'failed'), (TimeoutError('dispatch_lock_timeout'), 'timed_out'),
            (KeyboardInterrupt(), 'interrupted'),
        ):
            with self.subTest(case=case), mock.patch.object(
                self.driver, 'stop_conversation', return_value={'ok': False, 'error': 'stop_failed'},
            ) as stop:
                created = []
                self.driver.on_fast_submit = None
                if case in ('timed_out', 'send_failed'):
                    self.driver.next_fast_submit_result = dict(
                        ok=False, submitted=True, error=case, conversation_id='retryconv',
                    )
                elif case == 'file_error':
                    self.driver.on_fast_submit = lambda rec: rec['result_path'].mkdir()
                watch = (mock.patch.object(self.svc, '_wait_for_result', side_effect=case)
                         if isinstance(case, BaseException) else nullcontext())
                with watch:
                    try:
                        out = self.svc.run_task('submit', cwd=str(self.proj), on_task_created=created.append)
                    except KeyboardInterrupt:
                        self.assertIsInstance(case, KeyboardInterrupt)
                    else:
                        self.assertNotIsInstance(case, KeyboardInterrupt)
                        self.assertEqual((out['status'], out['finished_at'], out['stop_confirmed']), (expected, '', False))
                tid, = created
                stop.assert_called_once()
                self.db.update_dock_task(tid, owner_pid=0x7fffffff, heartbeat_at='2000-01-01T00:00:00+00:00')
                other.db.reap_stale_dock_tasks()
                row = other.get_task_status(tid)
                self.assertEqual((row['status'], row['finished_at'], row['stop_confirmed']), (expected, '', False))
                self.assertEqual(other.followup(row['session_id'], 'blocked')['error_code'], 'session_busy')
                self.assertFalse(other.db.list_active_dock_tasks(include_unconfirmed_cancelled=False))
                self.assertFalse(other.cancel_task(tid)['stop_confirmed'])
                self.assertFalse(self.db.get_dock_task(tid)['finished_at'])
            retry = other.cancel_task(tid)
            self.assertEqual((retry['stop_confirmed'], retry['status']), (True, expected))
            done = self.svc.get_task_status(tid)
            self.assertTrue(done['finished_at'] and done['stop_confirmed'])
            self.assertEqual(done['status'], expected)
            self.assertEqual(done['error_code'], 'interrupted_stopped' if expected == 'interrupted' else row['error_code'])
            self.assertFalse(self.svc.cancel_task(tid)['cancelled'])
            self.assertFalse(self.svc._find_busy_session_task(row['session_id']))
        self.assertEqual(len(self.driver.stop_conv_calls), 6)

    def test_cancel_retries_pending_database_stop(self):
        self.db.create_dock_session({'session_id': 'pending', 'conversation_id': 'target777'})
        self.db.create_dock_task({'task_id': 'retry', 'session_id': 'pending', 'status': 'running'})
        with mock.patch.object(self.svc, '_stop_driver_locked', side_effect=[
            {'ok': False, 'error': 'stop_lock_timeout'}, {'ok': True, 'stopped': True},
        ]) as stop:
            self.assertFalse(self.svc.cancel_task('retry')['stop_confirmed'])
            self.assertFalse(self.db.get_dock_task('retry')['finished_at'])
            self.assertTrue(self.svc.cancel_task('retry')['stop_confirmed'])
            self.assertTrue(self.db.get_dock_task('retry')['finished_at'])
            self.assertFalse(self.svc.cancel_task('retry')['cancelled'])
        self.assertEqual(stop.call_args_list, [mock.call('target777')] * 2)

    def test_cancel_after_watcher_stop_confirms_without_second_stop(self):
        self.db.create_dock_task(dict(task_id='stopped', status='running'))
        entry = dict(task_id='stopped', conversation_id='conv123', submitted=True, cancel_event=threading.Event())
        self.svc._active_tasks['stopped'] = entry
        self.assertTrue(self.svc._stop_once(entry))
        self.assertTrue(self.svc._stop_once(entry))
        self.assertTrue(entry['stop_dispatched'])
        self.assertEqual(self.db.get_dock_task('stopped')['status'], 'running')
        self.assertTrue(self.svc.cancel_task('stopped')['stop_confirmed'])
        row = self.svc.get_task_status('stopped')
        self.assertEqual((row['status'], row['stop_confirmed']), ('cancelled', True))
        self.assertTrue(row['finished_at'])
        self.assertEqual(self.driver.stop_conv_calls, ['conv123'])

    def test_repeat_cancel_excludes_confirmed_task_while_runner_exits(self):
        self.db.create_dock_task(dict(task_id='first', status='running'))
        self.svc._active_tasks['first'] = dict(
            task_id='first', submitted=True, conversation_id='conv123', cancel_event=threading.Event(),
        )
        first = self.svc.cancel_task('first')
        self.assertTrue(first['cancelled'] and first['stop_confirmed'])
        self.assertEqual(first['status'], 'cancelling')
        self.assertTrue(self.db.get_dock_task('first')['finished_at'])
        repeat = self.svc.cancel_task('first')
        self.assertEqual((repeat['cancelled'], repeat['status'], repeat['stop_confirmed']), (False, 'cancelled', True))

        self.db.create_dock_task(dict(task_id='next', status='queued'))
        self.svc._active_tasks['next'] = dict(task_id='next', status='queued', cancel_event=threading.Event())
        batch = self.svc.cancel_task('')
        self.assertEqual((batch['cancelled'], batch['task_id']), (True, 'next'))
        self.assertNotIn('task_ids', batch)
        self.assertEqual(self.driver.stop_conv_calls, ['conv123'])

    def test_watcher_stop_confirms_cancellation_written_during_driver_call(self):
        self.db.create_dock_task(dict(task_id='stopping', status='running'))
        other = self.enterContext(db_mod.BusDB(self.db.path))
        stop = self.driver.stop_conversation

        def cancel_during_stop(*args, **kwargs):
            other.update_dock_task('stopping', expected_status='running', status='cancelled', finished_at='')
            return stop(*args, **kwargs)

        with mock.patch.object(self.driver, 'stop_conversation', side_effect=cancel_during_stop):
            self.svc._stop_once(dict(task_id='stopping', conversation_id='conv123'))
        row = other.get_dock_task('stopping')
        self.assertEqual(row['status'], 'cancelled')
        self.assertTrue(row['finished_at'])
        self.assertFalse(other.list_active_dock_tasks())

    def test_queued_followup_does_not_supersede_targeted_stop(self):
        self.db.create_dock_session(dict(session_id='session', conversation_id='conv123'))
        self.db.create_dock_task(dict(task_id='current', session_id='session', status='running'))
        self.db.create_dock_task(dict(task_id='next', session_id='session', status='queued'))
        self.svc._active_tasks['next'] = dict(task_id='next', session_id='session', status='queued')
        result = self.svc.cancel_task('current')
        self.assertTrue(result['stop_confirmed'], result)
        self.assertEqual(self.driver.stop_conv_calls, ['conv123'])
        self.assertEqual(self.db.get_dock_task('next')['status'], 'queued')

    def test_cancel_stale_active_entry_reports_actual_terminal_status(self):
        for status, submitted in (('completed', True), ('failed', False)):
            with self.subTest(status=status):
                tid = 'stale-' + status
                self.db.create_dock_task(dict(task_id=tid, status=status, finished_at=cfg_mod.utc_now()))
                self.svc._active_tasks[tid] = dict(
                    task_id=tid, status='running', submitted=submitted,
                    conversation_id='conv123', cancel_event=threading.Event(),
                )
                result = self.svc.cancel_task(tid)
                self.assertTrue(result['ok'] and result['stop_confirmed'], result)
                self.assertFalse(result['cancelled'])
                self.assertEqual((result['task_id'], result['status']), (tid, status))
                self.assertIn(status, result['message'])
        self.assertFalse(self.driver.stop_conv_calls)

    def test_cancel_reports_completion_that_wins_before_or_during_stop(self):
        def finish_and_stop(*args, **kwargs):
            self.svc._commit_reply(tid, reply_text='done', reply_source='result_file', summary='done',
                                   finished_at=cfg_mod.utc_now(), reconcile=True)
            return stop(*args, **kwargs)

        for method in ('_stop_task_under_lock', '_stop_driver_locked'):
            stop = getattr(self.svc, method)
            with mock.patch.object(self.svc, method, side_effect=finish_and_stop):
                for local in (True, False):
                    with self.subTest(local=local, method=method):
                        tid = f'race-{local}-{method}'
                        self.db.create_dock_session(dict(session_id=tid, conversation_id=tid))
                        self.db.create_dock_task(dict(task_id=tid, session_id=tid, status='running'))
                        if local:
                            self.svc._active_tasks[tid] = dict(task_id=tid, submitted=True, conversation_id=tid,
                                                               cancel_event=threading.Event())
                        result = self.svc.cancel_task(tid)
                        self.assertTrue(result['ok'] and result['stop_confirmed'], result)
                        self.assertFalse(result['cancelled'])
                        self.assertEqual((result['task_id'], result['status']), (tid, 'completed'))
                        self.assertEqual(self.db.get_dock_task(tid)['reply_text'], 'done')
                        self.assertEqual(tid in self.driver.stop_conv_calls, method == '_stop_driver_locked')

    def test_four_stops_share_bounded_lock_budgets_and_individual_deadlines(self):
        tids = [f'stop{i}' for i in range(4)]
        for tid in tids:
            self.db.create_dock_session(dict(session_id=tid, conversation_id=tid))
            self.db.create_dock_task(dict(task_id=tid, session_id=tid, status='running'))
        lock = self.svc._acquire_dispatch_lock
        waits, deadlines = [], []
        all_waiting = threading.Event()

        def observe_lock(*, timeout):
            waits.append(timeout)
            if len(waits) == len(tids):
                all_waiting.set()
            return lock(timeout=timeout)

        def stop(conv_id, *, return_to_original, deadline):
            deadlines.append((conv_id, return_to_original, deadline - time.monotonic()))
            return {'ok': True, 'stopped': True}

        with (
            mock.patch.object(self.svc, '_acquire_dispatch_lock', side_effect=observe_lock),
            mock.patch.object(self.driver, 'stop_conversation', stop),
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            with self.svc._dispatch_lock:
                futures = [pool.submit(self.svc.cancel_task, tid) for tid in tids]
                self.assertTrue(all_waiting.wait(3))
            for future in futures:
                self.assertTrue(future.result(4)['stop_confirmed'])
        self.assertEqual(sorted(waits), [20, 40, 60, 75])
        self.assertEqual(self.svc._stop_waiters, 0)
        self.assertCountEqual([conv for conv, _, _ in deadlines], tids)
        self.assertTrue(all(restore and 0 < remaining <= 20 for _, restore, remaining in deadlines))

        def legacy_stop(conv_id, return_to_original=True):
            return dict(ok=return_to_original, stopped=True, conversation_id=conv_id)

        with mock.patch.object(self.driver, 'stop_conversation', legacy_stop):
            self.assertTrue(self.svc._stop_driver('legacy')['ok'])

    def test_concurrent_cancellation_waits_and_retries_only_unconfirmed_stop(self):
        for confirmed in (True, False):
            tid = f'stop-{confirmed}'
            entered, waiting, release = threading.Event(), threading.Event(), threading.Event()
            self.db.create_dock_task({'task_id': tid, 'status': 'running'})
            self.svc._active_tasks[tid] = dict(task_id=tid, conversation_id='conv123', cancel_event=threading.Event())

            def stop(_, **kwargs):
                if not entered.is_set():
                    entered.set()
                    self.assertTrue(release.wait(5))
                    return {'ok': confirmed}
                return {'ok': True}

            wait = self.svc._stop_condition.wait

            def observe_wait(timeout):
                waiting.set()
                return wait(timeout)

            with (
                self.subTest(confirmed=confirmed),
                mock.patch.object(self.svc, '_stop_driver', side_effect=stop) as driver_stop,
                mock.patch.object(self.svc._stop_condition, 'wait', side_effect=observe_wait),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                first = pool.submit(self.svc.cancel_task, tid)
                try:
                    self.assertTrue(entered.wait(3))
                    second = pool.submit(self.svc.cancel_task, tid)
                    self.assertTrue(waiting.wait(3))
                    self.assertFalse(second.done())
                finally:
                    release.set()
                self.assertIs(first.result(3)['stop_confirmed'], confirmed)
                self.assertTrue(second.result(3)['stop_confirmed'])
                self.assertEqual(driver_stop.call_count, 1 if confirmed else 2)
                self.assertTrue(self.db.get_dock_task(tid)['finished_at'])

    def test_dock_status_reports_inspection_errors_and_reaps_dead_or_reused_pid(self):
        for error in ('process_access_denied', ''):
            state = {'ok': False, 'error': error, 'message': '无法获取进程信息。'}
            with mock.patch.object(self.driver, 'inspect_state', return_value=state):
                result = self.svc.dock_info()
            self.assertFalse(result['ok'])
            self.assertEqual(result['error_code'], error or 'inspect_failed')
            self.assertEqual(result['error_message'], state['message'])
        for tid, pid in [('dead', 0x7fffffff), ('reused', os.getpid())]:
            self.db.create_dock_task({'task_id': tid, 'status': 'running'}, owner_pid=pid, owner_token='filetime:0000')
            result = self.svc.get_task_status(tid)
            self.assertEqual((result['status'], result['error_code']), ('interrupted', 'owner_exited'))

    def test_single_cloak_spans_readiness_and_submission_only(self):
        def check_submit(rec):
            self.assertTrue(self.driver.is_primary_cloaked)
            rec['result_path'].write_text('finished\nDONE\n', encoding='utf-8')

        def check_start(**kwargs):
            self.assertTrue(self.driver.is_primary_cloaked)
            return self.driver.inspect_state()

        self.driver.on_fast_submit = check_submit
        with (
            mock.patch.object(self.driver, 'temporary_primary_cloak', wraps=self.driver.temporary_primary_cloak) as cloak,
            mock.patch.object(self.driver, 'ensure_running', side_effect=check_start),
        ):
            result = self.svc.run_task('submit', cwd=str(self.proj))
        self.assertTrue(result['ok'], result)
        cloak.assert_called_once()
        self.assertFalse(self.driver.is_primary_cloaked)

    def test_dock_info_distinguishes_minimized_modal_and_missing_input(self):
        for state, warning in (
            (dict(iconic=True, modal_blocked=True), 'window_minimized_may_suspend'),
            (dict(modal_blocked=True, modal_buttons=['取消生成', '继续'], has_input=True), 'window_modal_or_unloaded'),
            (dict(has_input=False), 'window_modal_or_unloaded'),
            (dict(needs_login=True), ''), (dict(has_input=True), ''), (dict(alive=False), ''),
        ):
            with self.subTest(state=state), mock.patch.object(
                self.driver, 'inspect_state', return_value={'alive': True, **state},
            ):
                info = self.svc.dock_info()
                self.assertEqual(info.get('warnings', []), [warning] if warning else [])
                self.assertEqual(info.get('modal_blocked'), state.get('modal_blocked'))
                if state.get('modal_buttons'):
                    self.assertEqual(info.get('modal_buttons'), state['modal_buttons'])
        with (
            mock.patch.object(
                self.driver, 'inspect_state',
                return_value={'alive': True, 'has_doc': True, 'has_input': False,
                              'modal_blocked': True, 'modal_buttons': ['停止生成']},
            ),
            mock.patch.object(
                self.driver, 'diagnose_uia',
                return_value={'ok': True, 'alive': True, 'has_doc': True,
                              'modal_blocked': True, 'modal_buttons': ['停止生成'], 'landmarks': {}},
            ),
        ):
            diag = self.svc.diagnose_uia()
            self.assertTrue(diag.get('modal_blocked'))
            self.assertEqual(diag.get('modal_buttons'), ['停止生成'])
            smoke = self.svc.smoke_check()
            self.assertTrue(any('modal_blocked' in w for w in smoke['warnings']), smoke['warnings'])

    def test_missing_result_file_triggers_idle_auto_nudge_and_never_uses_uia_fallback(self):
        PollClock(self)
        first = self.svc.run_task('first', cwd=str(self.proj), cancel_event=threading.Event())
        self.assertNotIn('result_file_missing', first)
        self.driver.on_fast_submit = None
        self.svc._DISK_POLL_INTERVAL = 15.0
        self.svc._MOUNTED_HEALTH_CHECK_AFTER = 15.0
        self.svc._MOUNTED_HEALTH_RECHECK_INTERVAL = 15.0
        self.driver.next_inspect_conv['*'] = dict(
            ok=True, busy=False, has_response_actions=True, response_action_count=2, last_reply='chat only error stub',
        )
        failed = self.svc.followup(first['session_id'], 'second', timeout=500, cancel_event=threading.Event())
        self.assertFalse(failed['ok'])
        self.assertEqual((failed['status'], failed['error_code']), ('failed', 'missing_done_marker'))
        self.assertNotIn('result_bytes', failed)
        self.assertNotIn('result_file_missing', failed)
        self.assertFalse(Path(failed['result_path']).exists())
        # Initial followup + 2 automatic [Continue] nudges asking to write result.md.
        self.assertTrue(self.driver.fast_submits[-1]['text'].startswith('[Continue] Write the complete task result to '))
        self.assertTrue(self.driver.fast_submits[-2]['text'].startswith('[Continue] Write the complete task result to '))
        # Writing result.md + DONE on nudge #1 recovers cleanly.
        target_holder: list[Path] = []
        submits_before = len(self.driver.fast_submits)

        def write_on_nudge(rec):
            if len(self.driver.fast_submits) == submits_before + 1:
                target_holder.append(rec['result_path'])
            else:
                target_holder[0].write_text('nudged result\nDONE\n', encoding='utf-8')

        self.driver.on_fast_submit = write_on_nudge
        ok = self.svc.followup(first['session_id'], 'third', timeout=500, cancel_event=threading.Event())
        self.assertTrue(ok['ok'], ok)
        self.assertEqual((ok['status'], ok['reply_source'], ok['reply_text']), ('completed', 'result_file', 'nudged result\nDONE'))

    def test_f17_cancel_lock_timeout_allows_retry_before_finalizing(self):
        drv = FakeFastSubmitDriver()
        svc = dock_mod.GeminiDockService(db=self.db, driver=drv, cfg=self.cfg)
        tid = 'busy-stop'
        self.db.create_dock_task({'task_id': tid, 'mode': 'task', 'status': 'running'})
        entry = svc._active_tasks[tid] = {
            'task_id': tid, 'fast_submit': True, 'conversation_id': 'conv123',
            'cancel_event': threading.Event(), 'stop_dispatched': False,
        }
        with svc._dispatch_lock, mock.patch.object(svc, '_stop_driver', partial(svc._stop_driver, timeout=0.02)):
            res = svc.cancel_task(tid)
        self.assertEqual((res['status'], res['error_code']), ('cancel_unconfirmed', 'stop_lock_timeout'))
        self.assertIs(res['stop_confirmed'], False)
        self.assertFalse(entry['stop_dispatched'])
        self.assertFalse(entry['stop_in_progress'])
        self.assertFalse(self.db.get_dock_task(tid)['finished_at'])
        self.assertFalse(drv.stop_conv_calls)
        retry = svc.cancel_task(tid)
        self.assertTrue(retry['stop_confirmed'], retry)
        self.assertTrue(entry['stop_dispatched'])
        self.assertEqual(drv.stop_conv_calls, ['conv123'])
        task = self.db.get_dock_task(tid)
        self.assertEqual(task['status'], 'cancelled')
        self.assertTrue(task['finished_at'])

    def test_mounted_health_check_intervals(self):
        self.assertEqual(self.svc._MOUNTED_HEALTH_CHECK_AFTER, 75.0)
        self.assertEqual(self.svc._MOUNTED_HEALTH_RECHECK_INTERVAL, 90.0)

    def test_receipts_defer_only_mounted_periodic_checks(self):
        clock = PollClock(self)
        self.svc._DISK_POLL_INTERVAL = 5
        self.driver.on_fast_submit = None
        out = self.proj / cfg_mod.CHANNEL_SUBDIR / 'out'

        for mounted, timeout, expected in ((True, 180, [165, 180]), (False, 20, [15, 20])):
            self.driver.mounted = mounted
            start = clock.now
            visits = []

            def advance(delay):
                clock.wait(delay)
                elapsed = clock.now - start
                if elapsed in (10, timeout - 5):
                    (out / f'{mounted}-{elapsed}.json').write_text('{}', encoding='utf-8')
                return False

            def inspect(*args, **kwargs):
                visits.append(clock.now - start)
                return {'ok': True, 'busy': True}

            with (
                self.subTest(mounted=mounted),
                mock.patch.object(dock_mod._CombinedCancelEvent, 'wait', side_effect=advance),
                mock.patch.object(self.driver, 'inspect_conversation', side_effect=inspect),
            ):
                result = self.svc.run_task('wait', cwd=str(self.proj), timeout=timeout, cancel_event=threading.Event())
                self.assertEqual(result['status'], 'timed_out', result)
                self.assertEqual(visits, expected)

    def test_new_chat_without_binding_checks_approval_early_even_if_mounted(self):
        clock = PollClock(self)
        self.svc._DISK_POLL_INTERVAL = 5
        self.driver.next_fast_submit_result = {'ok': True, 'conversation_id': 'new999', 'folder_bound': False}
        visits = []
        start = clock.now

        def inspect(*args, **kwargs):
            visits.append(clock.now - start)
            if len(visits) == 1:
                return {'ok': True, 'busy': True}
            return {'ok': False, 'needs_approval': True}

        with mock.patch.object(self.driver, 'inspect_conversation', side_effect=inspect):
            result = self.svc.run_task('wait', cwd=str(self.proj), timeout=100, cancel_event=threading.Event())
        self.assertEqual(visits, [15, 40])
        self.assertEqual(result['status'], 'needs_approval')
        self.assertIn(str(self.proj), result['error_message'])

    def test_receipt_scan_tolerates_disappearing_entries_and_uppercase_extension(self):
        channel = self.proj / cfg_mod.CHANNEL_SUBDIR
        out = channel / 'out'
        channel.mkdir()
        self.assertEqual(dock_mod._latest_receipt_mtime(channel), 0)
        out.mkdir()
        receipt = out / 'done.JSON'
        receipt.write_text('{}', encoding='utf-8')
        expected = receipt.stat().st_mtime_ns
        self.assertEqual(dock_mod._latest_receipt_mtime(channel), expected)

        def entry(name, exc=None):
            item = mock.Mock()
            item.name = name
            item.stat.side_effect = exc
            item.stat.return_value = receipt.stat()
            return item

        entries = [entry('deleted.json', FileNotFoundError()), entry('locked.json', PermissionError()), entry('done.JSON')]
        with mock.patch.object(dock_mod.os, 'scandir') as scan:
            scan.return_value.__enter__.return_value = entries
            self.assertEqual(dock_mod._latest_receipt_mtime(channel), expected)
            entries[-1].stat.assert_called_once_with(follow_symlinks=False)
            scan.side_effect = OSError('unavailable')
            self.assertIsNone(dock_mod._latest_receipt_mtime(channel))

    def test_receipt_deferral_has_freshness_limit_and_cannot_starve_inspections(self):
        clock = PollClock(self)
        self.svc._DISK_POLL_INTERVAL = 5
        self.driver.on_fast_submit = None
        wall = time.time_ns()
        for age, expected in ((0, [165, 345, 360]), (65, [75, 165, 255, 345, 360])):
            visits = []
            start = clock.now

            def receipt(channel):
                # A sibling task writes a newer receipt before every check.
                return wall - age * 1_000_000_000 + int(clock.now - start)

            def inspect(*args, **kwargs):
                visits.append(clock.now - start)
                return {'ok': True, 'busy': True}

            with (
                self.subTest(age=age),
                mock.patch.object(dock_mod, '_latest_receipt_mtime', side_effect=receipt),
                mock.patch.object(self.driver, 'inspect_conversation', side_effect=inspect),
            ):
                result = self.svc.run_task('wait', cwd=str(self.proj), timeout=360, cancel_event=threading.Event())
                self.assertEqual(result['status'], 'timed_out', result)
                self.assertEqual(visits, expected)

    def test_receipt_scan_failure_preserves_baseline_and_visits_refresh_it(self):
        clock = PollClock(self)
        self.svc._DISK_POLL_INTERVAL = 5
        self.driver.on_fast_submit = None
        wall = time.time_ns()
        for unavailable, expected in ((True, [75, 180]), (False, [75, 165, 180])):
            visits = []
            start = clock.now

            def receipt(channel):
                if clock.now == start:
                    return wall
                if clock.now == start + 75:
                    if unavailable:
                        return None
                    if not visits:
                        return wall
                # This receipt is new only if the scan failed during the previous visit.
                return wall + 1

            def inspect(*args, **kwargs):
                visits.append(clock.now - start)
                return {'ok': True, 'busy': True}

            with (
                self.subTest(unavailable=unavailable),
                mock.patch.object(dock_mod, '_latest_receipt_mtime', side_effect=receipt),
                mock.patch.object(self.driver, 'inspect_conversation', side_effect=inspect),
            ):
                result = self.svc.run_task('wait', cwd=str(self.proj), timeout=180, cancel_event=threading.Event())
                self.assertEqual(result['status'], 'timed_out', result)
                self.assertEqual(visits, expected)

    def test_result_file_only_completes_on_disk_and_nudges_when_missing(self):
        for write_result in (False, True):
            elapsed = 0
            visits = []

            def advance(delay):
                nonlocal elapsed
                elapsed += delay
                return False

            def inspect(*args, **kwargs):
                visits.append(elapsed)
                if write_result and len(visits) == 2:
                    self.driver.fast_submits[0]['result_path'].write_text('disk\nDONE\n', encoding='utf-8')
                return {'ok': True, 'busy': False, 'last_reply': 'stable', 'has_response_actions': True}

            self.driver.fast_submits.clear()
            self.driver.on_fast_submit = None
            self.svc._DISK_POLL_INTERVAL = 5.0
            with (
                self.subTest(write_result=write_result),
                mock.patch.object(self.driver, 'inspect_conversation', side_effect=inspect),
                mock.patch.object(dock_mod, 'time', wraps=time) as clock,
                mock.patch.object(dock_mod._CombinedCancelEvent, 'wait', side_effect=advance),
            ):
                clock.monotonic.side_effect = lambda: 100 + elapsed
                result = self.svc.run_task('wait', cwd=str(self.proj), timeout=300, cancel_event=threading.Event())
            if write_result:
                self.assertEqual(visits, [75, 165])
                self.assertEqual((result['status'], result['reply_source'], result['reply_text']),
                                 ('completed', 'result_file', 'disk\nDONE'))
            else:
                self.assertEqual(visits, [75, 165, 255])
                self.assertEqual((result['status'], result['error_code']), ('failed', 'missing_done_marker'))

    def test_deadline_rechecks_result_after_interval_and_reports_persistent_approval(self):
        clock = PollClock(self)
        self.driver.on_fast_submit = None
        url = 'https://gemini.google.com/app/blocked888'
        self.driver.next_inspect_conv['*'] = {
            'ok': False, 'error': 'window_blocked_by_approval', 'blocked_url': url,
        }
        result = self.svc.run_task('wait for visit', cwd=str(self.proj), timeout=0.25, cancel_event=threading.Event())
        self.assertEqual(result['error_code'], 'window_blocked_by_approval')
        self.assertEqual(result['blocked_url'], url)
        self.assertNotEqual(result['conversation_url'], url)

        def publish(*args, **kwargs):
            self.driver.fast_submits[-1]['result_path'].write_text('at deadline\nDONE\n', encoding='utf-8')
            return {'ok': True, 'busy': False}

        delays = []
        wait = clock.wait

        def record_wait(event, seconds):
            delays.append(seconds)
            return wait(seconds)

        with (
            mock.patch.object(self.driver, 'inspect_conversation', side_effect=publish),
            mock.patch.object(dock_mod._CombinedCancelEvent, 'wait', record_wait),
        ):
            result = self.svc.run_task('at deadline', cwd=str(self.proj), timeout=0.25, cancel_event=threading.Event())
        self.assertIn(0.15, delays)
        self.assertEqual(result['reply_source'], 'result_file')
        self.assertEqual(result['reply_text'], 'at deadline\nDONE')

    def test_f32_other_tab_approval_does_not_abort_fast_submit(self):
        drv = FakeFastSubmitDriver()
        svc = dock_mod.GeminiDockService(db=self.db, driver=drv, cfg=self.cfg)
        svc._MOUNTED_HEALTH_CHECK_AFTER = svc._MOUNTED_HEALTH_RECHECK_INTERVAL = 0

        def inspect(conv_id, *, return_to_original=True, deadline=None):
            drv.inspect_conv_calls.append(conv_id)
            if len(drv.inspect_conv_calls) == 1:
                return {'ok': False, 'error': 'window_blocked_by_approval',
                        'blocked_url': 'https://gemini.google.com/app/other999'}
            drv.fast_submits[0]['result_path'].write_text('finished on disk\nDONE\n', encoding='utf-8')
            return {'ok': True, 'busy': False}

        drv.inspect_conversation = inspect
        res = svc.run_task('wait for file', cwd=str(self.proj), timeout=2)
        self.assertEqual(res['status'], 'completed', res)
        self.assertEqual((res['reply_source'], res['reply_text']), ('result_file', 'finished on disk\nDONE'))
        self.assertEqual(drv.inspect_conv_calls, [drv.fast_submits[0]['conv_id']] * 2)
        self.assertFalse(drv.stop_conv_calls)

    def test_refresh_preserves_driver_across_bad_config_and_recovery(self):
        svc = dock_mod.GeminiDockService(db=self.db, driver=self.driver)
        cfg_mod.CONFIG_FILE.write_bytes(b'{')
        self.assertTrue(svc._refresh_cfg()['_config_error'])
        self.assertIs(svc.driver, self.driver)
        cfg_mod.save_config({'dock_task_timeout': 245})
        self.assertEqual(svc._refresh_cfg()['dock_task_timeout'], 245)
        self.assertIs(svc.driver, self.driver)

    def test_f34_dispatch_lock_respects_task_deadline(self):
        # Release the lock even if a regression makes the worker wait indefinitely.
        observed_timeouts: list[float] = []
        orig_acquire = self.svc._acquire_dispatch_lock

        def spy_acquire(*args, **kwargs):
            timeout_arg = kwargs.get('timeout', args[0] if args else None)
            if timeout_arg is not None:
                observed_timeouts.append(timeout_arg)
            return orig_acquire(*args, **kwargs)

        with (
            mock.patch.object(self.svc, '_acquire_dispatch_lock', side_effect=spy_acquire),
            ThreadPoolExecutor(max_workers=1) as pool,
            self.svc._dispatch_lock,
        ):
            future = pool.submit(self.svc.run_task, 'queued', cwd=str(self.proj), timeout=0.1)
            res = future.result(timeout=5)
            self.assertTrue(self.svc._dispatch_lock.locked())
        self.assertTrue(observed_timeouts)
        self.assertLessEqual(observed_timeouts[0], 0.1 + 1e-6)
        self.assertEqual((res['status'], res['error_code']), ('timed_out', 'dock_lock_timeout'), res)
        self.assertEqual(self.db.get_dock_task(res['task_id'])['status'], 'timed_out')
        self.assertFalse(self.driver.calls)

    def test_f56_real_dock_lock_between_services_and_processes(self):
        other_db = self.enterContext(db_mod.BusDB(self.db.path))
        other = dock_mod.GeminiDockService(db=other_db, driver=self.driver, cfg=self.cfg)
        lock_path = self.svc._dock_lock_path()
        self.assertEqual(lock_path, self.state / 'dock.lock')

        # Boot the child lock process up front so its Python/import startup overlaps with the in-process check.
        code = (
            'import sys\nfrom pathlib import Path\n'
            'sys.path.insert(0, sys.argv[1])\nfrom gemini_bus.config import single_instance_lock\n'
            'print("ready", flush=True)\nsys.stdin.readline()\n'
            'with single_instance_lock(Path(sys.argv[2])):\n'
            '    print("true", flush=True)\n    sys.stdin.readline()\n'
        )
        with subprocess.Popen(
            [sys.executable, '-I', '-B', '-c', code, str(REPO_ROOT), str(lock_path)],
            cwd=self.tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ) as child:
            try:
                @contextmanager
                def child_lock():
                    self.assertEqual(child.stdout.readline().strip(), b'ready')
                    child.stdin.write(b'\n')
                    child.stdin.flush()
                    self.assertIs(read_json_line(child.stdout), True)
                    try:
                        yield
                    finally:
                        child.stdin.close()
                        try:
                            child.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait(timeout=3)
                            raise
                    self.assertEqual(child.returncode, 0, child.stderr.read())

                for holder in (self.svc._acquire_cross_process_lock, child_lock):
                    with self.subTest(holder=holder.__name__):
                        with holder():
                            result = other.run_task('blocked', cwd=str(self.proj), timeout=0.1)
                            self.assertEqual(result['status'], 'timed_out', result)
                            self.assertEqual(result['error_code'], 'dock_lock_timeout')
                        after = other.run_task('released', cwd=str(self.proj), timeout=3)
                        self.assertEqual(after['status'], 'completed', after)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=3)

    def test_worker_start_lock_observes_cancellation_and_deadline(self):
        cancel = threading.Event()
        with (
            mock.patch.object(dock_mod, '_WORKER_START_LOCK') as lock,
            mock.patch.object(dock_mod, 'worker_is_alive') as probe,
        ):
            def contend(*, timeout):
                self.assertLessEqual(timeout, 0.05)
                cancel.set()
                return False

            lock.acquire.side_effect = contend
            self.assertEqual(dock_mod.ensure_bus_worker_running(cancel_event=cancel), (False, 'cancelled'))
            lock.acquire.assert_called_once()
            lock.release.assert_not_called()
            self.assertEqual(dock_mod.ensure_bus_worker_running(deadline=time.monotonic()), (False, 'timed_out'))
            probe.assert_not_called()

    def test_worker_readiness_poll_observes_cancellation_and_deadline(self):
        clock = PollClock(self)
        with mock.patch.object(dock_mod, 'worker_is_alive', return_value=(True, {})) as probe:
            deadline = clock.now + 0.05
            cancel = dock_mod._CombinedCancelEvent(threading.Event(), None)
            self.assertEqual(dock_mod.ensure_bus_worker_running(cancel_event=cancel, deadline=deadline),
                             (False, 'timed_out'))
            self.assertEqual(clock.now, deadline)
            probe.assert_called_once()
            event = threading.Event()
            with mock.patch.object(event, 'wait', side_effect=lambda _: event.set() or True) as wait:
                self.assertEqual(dock_mod.ensure_bus_worker_running(cancel_event=event), (False, 'cancelled'))
                wait.assert_called_once()
            self.assertFalse(dock_mod._WORKER_START_LOCK.locked())

    def test_worker_start_file_lock_covers_spawn_until_pid_publication(self):
        script = self.app / 'gemini_bus' / 'run.py'
        script.parent.mkdir()
        script.touch()
        start_lock = self.state / 'worker_start.lock'
        lock = dock_mod.single_instance_lock
        spawned, contended, ready = threading.Event(), threading.Event(), threading.Event()

        @contextmanager
        def observe(path, **kwargs):
            try:
                with lock(path, **kwargs):
                    yield
            except cfg_mod.BusBusy:
                if path == start_lock:
                    contended.set()
                raise

        def spawn(*args, **kwargs):
            with lock(cfg_mod.LOCK_FILE, exclusive=True):  # Child can take worker.lock.
                spawned.set()
            return 101

        def probe():
            return (True, {'pid': 101}) if ready.is_set() else (False, {})

        with (
            mock.patch.object(dock_mod, '_WORKER_START_LOCK', mock.Mock()),
            mock.patch.object(dock_mod, 'single_instance_lock', side_effect=observe) as claimed,
            mock.patch.object(dock_mod, 'worker_is_alive', side_effect=probe),
            mock.patch.object(dock_mod, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(dock_mod, '_spawn_detached_win32', side_effect=spawn) as start,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(dock_mod.ensure_bus_worker_running, 3)
            try:
                self.assertTrue(spawned.wait(2))
                second = pool.submit(dock_mod.ensure_bus_worker_running, 3)
                self.assertTrue(contended.wait(2))
            finally:
                ready.set()
            self.assertEqual(first.result(3), (True, ''))
            self.assertEqual(second.result(3), (True, ''))
            start.assert_called_once()
            claimed.reset_mock()
            self.assertEqual(dock_mod.ensure_bus_worker_running(), (True, ''))
            claimed.assert_not_called()
        with lock(start_lock, exclusive=True):
            pass

    def test_worker_start_uses_task_budget_and_maps_interruption(self):
        clock = PollClock(self)
        svc = dock_mod.GeminiDockService(db=self.db, driver=self.driver)
        for code in ('cancelled', 'timed_out'):
            event = threading.Event()
            with (
                self.subTest(code=code),
                mock.patch.object(dock_mod, 'ensure_bus_worker_running', return_value=(False, code)) as start,
            ):
                result = svc.run_task('wait', cwd=str(self.proj), timeout=2, cancel_event=event)
                self.assertEqual((result['status'], result['error_code']), (code, code))
                self.assertEqual(start.call_args.kwargs['deadline'], clock.now + 2)
                event.set()
                self.assertTrue(start.call_args.kwargs['cancel_event'].is_set())
        self.assertFalse(self.driver.calls)

    def test_worker_start_retries_after_abandoned_handoff_and_releases_on_cancel(self):
        script = self.app / 'gemini_bus' / 'run.py'
        script.parent.mkdir()
        script.touch()
        path = self.state / 'worker_start.lock'
        cancel = threading.Event()
        with (
            mock.patch.object(dock_mod, 'worker_is_alive', return_value=(False, {})),
            mock.patch.object(dock_mod, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(dock_mod, '_spawn_detached_win32', side_effect=lambda *a, **kw: cancel.set()) as spawn,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            waiting = threading.Event()
            wait = cancel.wait

            def observe(seconds):
                waiting.set()
                return wait(seconds)

            with mock.patch.object(cancel, 'wait', side_effect=observe):
                with cfg_mod.single_instance_lock(path):
                    result = pool.submit(dock_mod.ensure_bus_worker_running, 3, cancel_event=cancel)
                    self.assertTrue(waiting.wait(2))
                    spawn.assert_not_called()
                self.assertEqual(result.result(3), (False, 'cancelled'))
            spawn.assert_called_once()
            with cfg_mod.single_instance_lock(path):
                pass

    def test_f56_bus_worker_start_failure_paths(self):
        entry = self.app / 'gemini_bus/run.py'

        def fails(message):
            ok, reason = dock_mod.ensure_bus_worker_running(wait_seconds=0.05)
            self.assertFalse(ok)
            self.assertIn(message, reason)

        with (
            mock.patch.object(dock_mod, 'worker_is_alive', return_value=(False, {})),
            mock.patch.object(dock_mod, 'sync_channel', side_effect=OSError('sync failed')) as sync,
            mock.patch.object(dock_mod, 'discover_pythonw', return_value=None) as discover,
            mock.patch.object(dock_mod, '_spawn_detached_win32', side_effect=OSError('spawn failed')) as popen,
        ):
            fails('sync failed')
            discover.assert_not_called()
            sync.side_effect = None
            fails('Python')
            discover.return_value = Path(sys.executable)
            fails(str(entry))
            popen.assert_not_called()
            entry.parent.mkdir()
            entry.touch()
            fails('spawn failed')
            popen.side_effect = None
            self.assertEqual(dock_mod.ensure_bus_worker_running(wait_seconds=0.05),
                             (False, '后台守护进程未在等待时间内就绪。'))

    def test_result_leaf_handle_rejects_swapped_reparse_points_and_directories(self):
        import msvcrt

        result = self.proj / 'result.md'
        result.write_bytes(b'checked')
        for attrs, tag, allowed in (
            (stat.FILE_ATTRIBUTE_DIRECTORY, 0, False),
            (stat.FILE_ATTRIBUTE_REPARSE_POINT, 0xA000000C, False),
            (stat.FILE_ATTRIBUTE_REPARSE_POINT, 0xA0000003, False),
            (stat.FILE_ATTRIBUTE_REPARSE_POINT, 0x9000001A, True),
            (None, None, False),
        ):
            kernel = mock.Mock(wraps=cfg_mod._win_dll('kernel32'))

            def inspect_leaf(handle, info_class, buf, size):
                self.assertEqual(info_class, 9)
                if attrs is None:
                    return False
                buf._obj.FileAttributes = attrs
                buf._obj.ReparseTag = tag
                return True

            kernel.GetFileInformationByHandleEx.side_effect = inspect_leaf
            with (
                self.subTest(attrs=attrs, tag=tag),
                mock.patch.object(dock_mod, '_pin_handoff_path'),
                mock.patch.object(cfg_mod, '_win_dll', return_value=kernel),
                mock.patch.object(msvcrt, 'open_osfhandle', wraps=msvcrt.open_osfhandle) as convert,
            ):
                reply, error, _, read = dock_mod._read_result_file_checked(result, root_dir=self.proj)
                self.assertEqual(kernel.CreateFileW.call_args.args[5], 0x00200000 | 0x80)
                kernel.GetFileInformationByHandleEx.assert_called_once()
                handle = kernel.GetFileInformationByHandleEx.call_args.args[0]
                if allowed:
                    self.assertEqual((reply, error, read), ('checked', '', True))
                    convert.assert_called_once_with(handle, os.O_RDONLY)
                    kernel.CloseHandle.assert_not_called()
                else:
                    self.assertFalse(read)
                    if attrs is not None:
                        self.assertEqual(error, 'invalid_result_file')
                    convert.assert_not_called()
                    kernel.CloseHandle.assert_called_once_with(handle)

    def test_f37_cloud_handoff_ancestors_results_and_helper_files(self):
        folder = self.proj / 'handoff'
        folder.mkdir()
        result = folder / 'result.md'
        result.write_bytes(b'answer')
        lstat = Path.lstat

        def tagged(path):
            info = lstat(path)
            if path != target:
                return info
            return os.stat_result(info, {
                'st_file_attributes': info.st_file_attributes | stat.FILE_ATTRIBUTE_REPARSE_POINT,
                'st_reparse_tag': tag, 'st_mtime_ns': info.st_mtime_ns,
            })

        for target, check in (
            (folder, partial(dock_mod._validate_handoff_ancestors, self.proj, result)),
            (result, partial(uia_mod._assert_not_reparse_regular, result)),
        ):
            for tag in (0x9000001A, 0xA000000C, 0):
                with self.subTest(path=target, tag=hex(tag)), mock.patch.object(Path, 'lstat', tagged):
                    reply = dock_mod._read_result_file_checked(result, root_dir=self.proj)[:3]
                    if tag == 0x9000001A:
                        check()
                        self.assertEqual(reply, ('answer', '', ''))
                    else:
                        with self.assertRaises(ValueError):
                            check()
                        self.assertEqual(reply[1], 'invalid_result_file')

    def test_async_submit_detaches_request_and_watches_until_followup_or_cancel(self):
        self.driver.on_fast_submit = None
        request = threading.Event()
        self.addCleanup(self.svc.cancel_task)
        first = self.svc.run_task('long', cwd=str(self.proj), wait=False, model='carbon', cancel_event=request)
        request.set()
        tid, sid = first['task_id'], first['session_id']
        submitted = self.driver.fast_submits[0]
        self.assertEqual(first, dict(
            ok=True, status='running', task_id=tid, session_id=sid, conversation_id=submitted['conv_id'],
            conversation_url=submitted['url'], model='carbon', mode='task', host_commands=True, cwd=str(self.proj),
            prompt_path=str(submitted['prompt_path']), result_path=str(submitted['result_path']), turns=0, wait=False,
        ))
        self.assertTrue(submitted['prompt_path'].is_file())
        self.assertTrue(self.driver.wait_started.wait(2))
        self.assertTrue(self.svc.has_active_tasks())
        with (
            mock.patch.object(dock_mod, 'time', wraps=time) as clock,
            mock.patch.object(self.db, 'touch_dock_task_heartbeat', wraps=self.db.touch_dock_task_heartbeat) as touch,
        ):
            clock.monotonic.side_effect = lambda: time.monotonic() + 16
            self._wait_until(lambda: touch.called, 'background task heartbeat missing')
            touch.assert_called_once_with(tid)
        self.assertFalse(self.svc.get_task_status(tid)['stop_confirmed'])
        self.assertEqual(self.svc.followup(sid, 'busy', wait=False)['error_code'], 'session_busy')
        submitted['result_path'].write_bytes(b'background reply\nDONE\n')
        self.svc.join_watchers(timeout=3)
        self.assertFalse(self.svc.has_active_tasks())
        self.assertFalse(self.svc._watchers)
        row = self.db.get_dock_task(tid)
        self.assertEqual((row['status'], row['reply_source'], row['reply_text']),
                         ('completed', 'result_file', 'background reply\nDONE'))
        self.assertFalse(self.driver.stop_conv_calls)

        follow = self.svc.followup(sid, 'next', wait=False)
        self.assertEqual((follow['status'], follow['turns'], follow['model']), ('running', 1, 'carbon'))
        self.assertEqual(follow['conversation_id'], first['conversation_id'])
        watcher = self.svc._watchers[follow['task_id']]
        cancelled = self.svc.cancel_task(follow['task_id'])
        self.assertFalse(watcher.is_alive())
        self.assertEqual((cancelled['stop_confirmed'], cancelled['status']), (True, 'cancelled'))
        self.assertEqual(self.driver.stop_conv_calls, [first['conversation_id']])
        status = self.svc.get_task_status(follow['task_id'])
        self.assertEqual((status['status'], status['stop_confirmed'], status['turns']), ('cancelled', True, 1))

    def test_async_blockers_return_inline_and_watcher_failures_stop_generation(self):
        self.driver.on_fast_submit = None
        self.addCleanup(self.svc.cancel_task)
        for error in ('needs_login', 'needs_approval', 'window_blocked_by_approval', 'user_draft_present',
                      'timed_out', 'cancelled'):
            with self.subTest(error=error):
                response = dict(ok=False, error=error)
                if error in ('needs_login', 'needs_approval'):
                    response[error] = True
                self.driver.next_fast_submit_result = response
                out = self.svc.run_task('blocked', cwd=str(self.proj), wait=False)
                self.assertFalse(out['ok'])
                self.assertEqual(out['error_code'], error)
                self.assertFalse(self.svc.has_active_tasks())
                self.assertFalse(self.svc._watchers)
        with mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError('no threads')):
            failed = self.svc.run_task('unable to watch', cwd=str(self.proj), wait=False)
        self.assertEqual(failed['error_code'], 'driver_exception')
        self.assertFalse(self.svc._watchers)
        with mock.patch.object(self.svc, '_wait_for_result', side_effect=OSError('poll failed')):
            running = self.svc.run_task('poll error', cwd=str(self.proj), wait=False)
            self.svc.join_watchers(timeout=3)
        self.assertEqual(self.db.get_dock_task(running['task_id'])['error_code'], 'driver_exception')
        self.assertEqual(self.driver.stop_conv_calls, [failed['conversation_id'], running['conversation_id']])
        self.assertFalse(self.svc.has_active_tasks())

    def test_async_watch_checks_approval_result_file_and_stops_at_deadline(self):
        self.driver.on_fast_submit = None
        self.driver.mounted = False
        self.svc._UNMOUNTED_APPROVAL_CHECK_AFTER = 0
        self.svc._UNMOUNTED_APPROVAL_RECHECK_INTERVAL = 0
        self.addCleanup(self.svc.cancel_task)
        for status, inspection, write_file in (
            ('needs_approval', dict(needs_approval=True), False),
            ('completed', dict(busy=True), True),
            ('timed_out', dict(busy=True), False),
        ):
            with self.subTest(status=status):
                self.driver.next_inspect_conv['*'] = dict(ok=True, **inspection)
                self.driver.on_fast_submit = (
                    (lambda rec: rec['result_path'].write_text('FILE reply\nDONE\n', encoding='utf-8'))
                    if write_file else None
                )
                out = self.svc.run_task('watch', cwd=str(self.proj), wait=False, timeout=0.5)
                self.assertEqual(out['status'], 'running')
                self.svc.join_watchers(timeout=3)
                row = self.svc.get_task_status(out['task_id'])
                self.assertEqual(row['status'], status, row)
                self.assertTrue(row['stop_confirmed'])
                if status == 'completed':
                    self.assertEqual((row['reply_text'], row['reply_source']), ('FILE reply\nDONE', 'result_file'))
                self.assertFalse(self.svc._watchers)
        self.assertEqual(self.driver.stop_conv_calls, [out['conversation_id']])

    def test_status_reconciles_result_after_approval_watcher_exits(self):
        self.driver.on_fast_submit = None
        self.driver.mounted = False
        self.driver.next_inspect_conv['*'] = dict(ok=True, needs_approval=True)
        self.svc._UNMOUNTED_APPROVAL_CHECK_AFTER = 0
        self.addCleanup(self.svc.cancel_task)
        running = self.svc.run_task('review', cwd=str(self.proj), wait=False)
        tid = running['task_id']
        self.svc.join_watchers(timeout=3)
        self.assertNotIn(tid, self.svc._watchers)
        blocked = self.svc.get_task_status(tid)
        self.assertEqual((blocked['status'], blocked['turns']), ('needs_approval', 0))
        self.assertTrue(blocked['error_code'] and blocked['error_message'])

        Path(running['result_path']).write_text('Approved report\nDONE\n', encoding='utf-8')
        done = self.svc.get_task_status(tid)
        self.assertTrue(done['ok'])
        self.assertEqual((done['status'], done['reply_source'], done['turns']), ('completed', 'result_file', 1))
        self.assertEqual((done['reply_text'], done['error_code'], done['error_message']), ('Approved report\nDONE', '', ''))
        self.assertIs(done.get('reconciled'), True)
        self.assertEqual(self.svc.get_task_status(tid), {k: v for k, v in done.items() if k != 'reconciled'})

    def test_status_reconciles_results_arriving_after_startup_reaps_tasks(self):
        for tid, status, pid, heartbeat in (
            ('dead', 'running', 101, cfg_mod.utc_now()),
            ('stale', 'queued', 102, '2000-01-01T00:00:00+00:00'),
        ):
            path = self.proj / tid / 'result.md'
            path.parent.mkdir()
            self.db.create_dock_session(dict(session_id=tid, turns=2))
            self.db.create_dock_task(dict(
                task_id=tid, session_id=tid, status=status, cwd=str(self.proj), result_path=str(path),
                owner_pid=pid, heartbeat_at=heartbeat,
            ))
        self.db.close()
        db = self.enterContext(db_mod.BusDB(self.db.path))
        with mock.patch.object(db_mod, '_is_pid_alive_win32', side_effect=lambda pid, token: pid == 102):
            restarted = dock_mod.GeminiDockService(db=db, driver=self.driver, cfg=self.cfg)

        with mock.patch.object(db, 'reap_stale_dock_tasks') as reap:
            for tid, reason in (('dead', 'owner_exited'), ('stale', 'stale_lease_expired')):
                with self.subTest(reason=reason):
                    before = db.get_dock_task(tid)
                    self.assertEqual((before['status'], before['error_code']), ('interrupted', reason))
                    Path(before['result_path']).write_bytes(b'late reply\nDONE\n')
                    done = restarted.get_task_status(tid)
                    self.assertEqual((done['status'], done['turns']), ('completed', 3))
                    self.assertEqual((done['reply_source'], done['reply_text']), ('result_file', 'late reply\nDONE'))
                    self.assertEqual((done['error_code'], done['error_message']), ('', ''))
                    self.assertIs(done.get('reconciled'), True)
                    self.assertEqual(restarted.get_task_status(tid), {k: v for k, v in done.items() if k != 'reconciled'})
            reap.assert_not_called()

    def test_status_reconciles_only_safe_late_result_after_timeout(self):
        path = self.proj / 'result.md'
        self.db.create_dock_session(dict(session_id='late'))
        self.db.create_dock_task(dict(
            task_id='late', session_id='late', status='timed_out', error_code='timed_out',
            finished_at=cfg_mod.utc_now(), cwd=str(self.proj), result_path=str(path),
        ))
        path.write_bytes(b'x' * (dock_mod.MAX_RESULT_BYTES + 1))
        with mock.patch.object(dock_mod, '_read_result_file_checked') as read:
            self.assertEqual(self.svc.get_task_status('late')['status'], 'timed_out')
            path.write_bytes(b'late reply\nDONE\n')
            # Simulate a symlink leaf without requiring Windows symlink privileges.
            lstat = Path.lstat
            link = os.stat_result(lstat(path), {
                'st_file_attributes': stat.FILE_ATTRIBUTE_REPARSE_POINT, 'st_reparse_tag': stat.IO_REPARSE_TAG_SYMLINK,
            })
            with mock.patch.object(Path, 'lstat', lambda p: link if p == path else lstat(p)):
                self.assertEqual(self.svc.get_task_status('late')['status'], 'timed_out')
            read.assert_not_called()
        done = self.svc.get_task_status('late')
        self.assertEqual((done['status'], done['turns'], done['error_code']), ('completed', 1, ''))
        self.assertEqual((done['reply_source'], done['reply_text']), ('result_file', 'late reply\nDONE'))
        self.assertIs(done.get('reconciled'), True)
        self.assertEqual(self.svc.get_task_status('late'), {k: v for k, v in done.items() if k != 'reconciled'})

    def test_status_preserves_explicit_interruption_even_if_reason_changes_during_reconciliation(self):
        path = self.proj / 'result.md'
        path.write_bytes(b'late reply')
        reaped = self.db.create_dock_task(dict(
            task_id='stop', status='interrupted', error_code='owner_exited', finished_at=cfg_mod.utc_now(),
            cwd=str(self.proj), result_path=str(path),
        ))
        self.db.update_dock_task('stop', error_code='user_interrupted')
        with mock.patch.object(self.svc, '_reconcile_result') as reconcile:
            self.assertEqual(self.svc.get_task_status('stop')['status'], 'interrupted')
            reconcile.assert_not_called()
        self.svc._reconcile_result(reaped)
        row = self.db.get_dock_task('stop')
        self.assertEqual((row['status'], row['error_code']), ('interrupted', 'user_interrupted'))

    def test_status_defers_changed_result_until_next_stable_poll(self):
        path = self.proj / 'result.md'
        self.db.create_dock_task(dict(task_id='writing', status='running', cwd=str(self.proj), result_path=str(path)))
        path.write_bytes(b'partial')
        with (
            mock.patch.object(dock_mod, 'time', wraps=time) as clock,
            mock.patch.object(dock_mod, '_read_result_file_checked', wraps=dock_mod._read_result_file_checked) as read,
        ):
            clock.sleep.side_effect = lambda _: path.write_bytes(b'complete report\nDONE\n')
            self.assertEqual(self.svc.get_task_status('writing')['status'], 'running')
            clock.sleep.assert_called_once_with(0.15)
            read.assert_not_called()
            st = path.lstat()
            clock.sleep.side_effect = lambda _: os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            self.assertEqual(self.svc.get_task_status('writing')['status'], 'running')
            read.assert_not_called()
            clock.sleep.side_effect = None
            done = self.svc.get_task_status('writing')
            st = path.lstat()
            read.assert_called_once_with(path, root_dir=self.proj, expected_signature=(st.st_size, st.st_mtime_ns))
        self.assertEqual((done['status'], done['reply_text']), ('completed', 'complete report\nDONE'))

    def test_status_and_watcher_race_commits_one_turn_and_releases_session(self):
        self.addCleanup(self.svc.cancel_task)
        other_db = self.enterContext(db_mod.BusDB(self.db.path))
        other = dock_mod.GeminiDockService(db=other_db, driver=self.driver, cfg=self.cfg)
        watcher_read, release = threading.Event(), threading.Event()
        original = dock_mod._read_result_file_checked
        both_read = threading.Barrier(2)

        def read_then_pause(*args, **kwargs):
            result = original(*args, **kwargs)
            if not watcher_read.is_set():
                watcher_read.set()
                release.wait(5)
            else:
                both_read.wait(5)
            return result

        with mock.patch.object(dock_mod, '_read_result_file_checked', side_effect=read_then_pause):
            running = self.svc.run_task('race', cwd=str(self.proj), wait=False)
            tid, sid = running['task_id'], running['session_id']
            try:
                self.assertTrue(watcher_read.wait(3))
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = [pool.submit(service.get_task_status, tid) for service in (self.svc, other)]
                    for query in results:
                        row = query.result(6)
                        self.assertEqual((row['status'], row['reply_source'], row['turns']),
                                         ('completed', 'result_file', 1))
                self.assertNotIn(tid, self.svc._active_tasks)
                self.assertFalse(self.svc._find_busy_session_task(sid))
            finally:
                release.set()
                self.svc.join_watchers(timeout=3)
        self.assertEqual(self.db.get_dock_session(sid)['turns'], 1)
        self.assertFalse(self.driver.stop_conv_calls)
        self.assertEqual(self.svc.followup(sid, 'next')['turns'], 2)

    def test_status_reconciles_pending_rows_and_preserves_confirmed_cancellation(self):
        self.db.create_dock_session(dict(session_id='disk', turns=4, cwd=str(self.proj), conversation_id='disk1234'))
        for turn, status in enumerate(('queued', 'running', 'cancelled'), start=5):
            tid = 'disk-' + status
            path = self.proj / tid / 'result.md'
            path.parent.mkdir()
            self.db.create_dock_task(dict(
                task_id=tid, session_id='disk', status=status, cwd=str(self.proj), result_path=str(path),
                error_code='old', error_message='old error',
            ))
            before = self.svc.get_task_status(tid)
            self.assertIs(before['stop_confirmed'], False)
            self.assertEqual(before['status'], status)
            path.write_bytes(b'\xef\xbb\xbf answer\nnext line\nDONE\n')
            done = self.svc.get_task_status(tid)
            self.assertTrue(done['ok'] and done['found'] and done['stop_confirmed'])
            self.assertEqual((done['status'], done['reply_source'], done['turns']), ('completed', 'result_file', turn))
            self.assertEqual((done['reply_text'], done['summary']), ('answer\nnext line\nDONE', 'answer next line DONE'))
            self.assertEqual((done['error_code'], done['error_message']), ('', ''))
            self.assertTrue(done['finished_at'])
            self.assertFalse(self.svc._find_busy_session_task('disk'))
            if status == 'cancelled':
                self.assertIs(done.get('reconciled'), True)
            else:
                self.assertNotIn('reconciled', done)
            path.unlink()
            self.assertEqual(self.svc.get_task_status(tid), {k: v for k, v in done.items() if k != 'reconciled'})

        path.write_bytes(b'late result\nDONE\n')
        self.db.create_dock_task(dict(task_id='confirmed', session_id='disk', status='cancelled',
                                      cwd=str(self.proj), result_path=str(path)))
        original = dock_mod._read_result_file_checked

        def confirm_during_read(*args, **kwargs):
            reply = original(*args, **kwargs)
            self.db.update_dock_task('confirmed', finished_at=cfg_mod.utc_now())
            return reply

        with mock.patch.object(dock_mod, '_read_result_file_checked', side_effect=confirm_during_read):
            cancelled = self.svc.get_task_status('confirmed')
        self.assertEqual((cancelled['status'], cancelled['stop_confirmed'], cancelled['turns']), ('cancelled', True, 7))
        self.assertIs(cancelled.get('result_has_done'), True)
        self.assertEqual(cancelled.get('result_bytes'), len(b'late result\nDONE\n'))
        self.assertEqual(self.svc.get_task_status('confirmed'), cancelled)

    def test_status_ignores_unusable_or_unsafe_result(self):
        path = self.proj / 'result.md'
        self.db.create_dock_task(dict(task_id='pending', status='running', cwd=str(self.proj), result_path=str(path)))
        for raw in (b'', b'\n  ', b'x' * (dock_mod.MAX_RESULT_BYTES + 1)):
            path.write_bytes(raw)
            self.assertEqual(self.svc.get_task_status('pending')['status'], 'running')
        outside = self.tmp / 'result.md'
        outside.write_bytes(b'not in the project')
        self.db.update_dock_task('pending', result_path=str(outside))
        self.assertEqual(self.svc.get_task_status('pending')['status'], 'running')
        path.write_bytes(b'valid')
        self.db.update_dock_task('pending', result_path=str(path))
        for error in (OSError, ValueError, FileNotFoundError):
            with mock.patch.object(dock_mod, '_read_result_file_checked', side_effect=error):
                self.assertEqual(self.svc.get_task_status('pending')['status'], 'running')
        self.db.update_dock_task('pending', status='failed')
        self.assertIs(self.svc.get_task_status('pending')['stop_confirmed'], False)
        self.db.update_dock_task('pending', finished_at=cfg_mod.utc_now())
        self.assertIs(self.svc.get_task_status('pending')['stop_confirmed'], True)

    def test_independent_sessions_followup_inherits_cwd_after_sqlite_restart(self):
        first = self.svc.run_task('first', cwd=str(self.proj))
        sid = first['session_id']
        cid = first['conversation_id']
        self.assertEqual(first['turns'], 1)
        self.assertEqual(self.svc.followup(sid, 'second')['turns'], 2)
        other = self.svc.run_task('other', cwd=str(self.proj), new_chat=True, session_id=sid)
        self.assertNotEqual(other['session_id'], sid)
        self.assertNotEqual(other['conversation_id'], cid)
        self.assertEqual(other['turns'], 1)
        self.db.close()
        with db_mod.BusDB(self.db.path) as db:
            svc = dock_mod.GeminiDockService(db=db, driver=self.driver, cfg=self.cfg)
            self.assertEqual(svc.list_sessions(cwd=str(self.proj))['count'], 2)
            resumed = svc.followup(sid, 'third')
            self.assertTrue(resumed['ok'], resumed)
            self.assertEqual(resumed['session_id'], sid)
            self.assertEqual(resumed['conversation_id'], cid)
            self.assertEqual(Path(resumed['cwd']), self.proj)
            self.assertEqual(Path(resumed['prompt_path']).parents[3], self.proj)
            status = svc.get_task_status(resumed['task_id'])
            self.assertTrue(status['found'] and status['ok'])
            self.assertEqual((status['conversation_id'], status['turns']), (cid, 3))
            self.assertFalse(self.driver.fast_submits[-1]['new_conversation'])

    def test_followup_conversation_identity_is_case_insensitive(self):
        self.db.create_dock_session({'session_id': 'mixed', 'conversation_id': 'AbCd1234', 'cwd': str(self.proj)})

        original = self.driver.fast_submit_task

        def submit(text, **kwargs):
            self.assertEqual(kwargs['conversation_id'], 'AbCd1234')
            return original(text, **{**kwargs, 'conversation_id': 'abcd1234'})

        with mock.patch.object(self.driver, 'fast_submit_task', side_effect=submit):
            reply = self.svc.followup('mixed', 'continue', timeout=2)
        self.assertEqual(reply['status'], 'completed', reply)
        self.assertEqual(self.db.get_dock_session('mixed')['conversation_id'], 'AbCd1234')
        self.driver.next_fast_submit_result = {'ok': True, 'conversation_id': 'unrelated'}
        self.assertEqual(self.svc.followup('mixed', 'again')['error_code'], 'conversation_switch_mismatch')

    def test_session_busy_across_services_for_same_conversation_ignores_case(self):
        for sid, cid in [('owner', 'AbCd1234'), ('alias', 'abcd1234')]:
            self.db.create_dock_session({
                'session_id': sid, 'conversation_id': cid, 'cwd': str(self.proj), 'turns': 1,
            })
        self.db.create_dock_task(
            {'task_id': 'active', 'status': 'running', 'session_id': 'owner'},
            owner_pid=os.getpid(), owner_token='other-service', heartbeat_at=cfg_mod.utc_now(),
        )
        with db_mod.BusDB(self.db.path) as db:
            other = dock_mod.GeminiDockService(db=db, driver=self.driver, cfg=self.cfg)
            for sid in ('owner', 'alias'):
                with self.subTest(session=sid):
                    result = other.followup(sid, 'continue', timeout=2)
                    self.assertEqual(result.get('error_code'), 'session_busy', result)
                    self.assertFalse(self.driver.fast_submits)

    def test_file_handoff_archives_prompt_and_embeds_file_instructions(self):
        prompt = 'Run full repo audit and report findings 中文'
        result = self.svc.run_task(prompt, cwd=str(self.proj))
        self.assertEqual((result['reply_source'], result['reply_text']), ('result_file', 'FILE_REPLY_OK\nDONE'))
        channel = self.proj / '.gemini-bus'
        folder = channel / 'dock' / result['task_id']
        self.assertEqual(Path(result['result_path']), folder / 'result.md')
        self.assertEqual(Path(result['prompt_path']), folder / 'prompt.md')
        self.assertIn('.gemini-bus/', (self.proj / '.git/info/exclude').read_text(encoding='utf-8'))
        record = self.driver.fast_submits[-1]
        for text in (record['text'], record['prompt_path'].read_text(encoding='utf-8')):
            self.assertIn(prompt, text)
            self.assertIn('Only when the task requires running host commands', text)
            self.assertIn(str(folder / 'prompt.md'), text)
            self.assertIn(str(folder / 'result.md'), text)
            for sub in ('in', 'out'):
                self.assertIn(str(channel / sub / '<unique_id>.json'), text)
            self.assertNotIn('.ps1', text)

    def test_large_prompt_pointer_requires_mounted_folder(self):
        PollClock(self)
        for mounted, length in ((True, 6000), (True, 6001), (False, 6001)):
            with self.subTest(mounted=mounted, length=length):
                self.driver.mounted = mounted
                prompt = 'Review\n  files'.ljust(length - 4, 'x') + 'TAIL'
                result = self.svc.run_task(prompt, cwd=str(self.proj), cancel_event=threading.Event())
                self.assertEqual(result['reply_source'], 'result_file', result)
                record = self.driver.fast_submits[-1]
                text = record['text']
                prompt_path = Path(result['prompt_path'])
                result_path = Path(result['result_path'])
                self.assertEqual(record['prompt_path'], prompt_path)
                self.assertEqual(record['result_path'], result_path)
                self.assertIn(prompt, prompt_path.read_text(encoding='utf-8'))
                self.assertIn(dock_mod._bus_instructions(self.proj, result_path), text)
                if mounted and length > 6000:
                    self.assertIn(f'`view_file` on `{prompt_path}`', text)
                    self.assertIn(dock_mod._make_title(prompt, limit=160), text)
                    self.assertNotIn('TAIL', text)
                else:
                    self.assertEqual(text, dock_mod._render_inline_bus_message(
                        self.proj, prompt_path, result_path, prompt,
                    ))

    def test_legacy_submit_selects_pointer_only_for_mounted_folder(self):
        PollClock(self)
        original = self.driver.fast_submit_task

        def legacy_submit(text, *, new_conversation, conversation_id, model, return_to_original):
            return original(text, new_conversation=new_conversation, conversation_id=conversation_id,
                            model=model, return_to_original=return_to_original)

        with mock.patch.object(self.driver, 'fast_submit_task', legacy_submit):
            for mounted in (True, False):
                self.driver.mounted = mounted
                result = self.svc.run_task('x' * 6001 + 'TAIL', cwd=str(self.proj))
                self.assertTrue(result['ok'], result)
                text = self.driver.fast_submits[-1]['text']
                self.assertEqual(f"`view_file` on `{result['prompt_path']}`" in text, mounted)
                self.assertEqual(text.endswith('TAIL'), not mounted)

    def test_large_prompt_waits_for_locked_driver_and_preserves_inline_fallback(self):
        PollClock(self)
        prompt = 'x' * 6001 + 'TAIL'
        created = []
        probes = []
        svc = dock_mod.GeminiDockService(db=self.db, cfg=self.cfg)
        original = self.driver.fast_submit_task

        def create(**kwargs):
            probes.append((len(created), svc._dispatch_lock.locked()))
            return self.driver

        def submit(text, *, pointer_text='', **kwargs):
            self.assertTrue(svc._dispatch_lock.locked())
            self.assertTrue(text.endswith(prompt))
            self.assertIn('view_file', pointer_text)
            self.assertNotIn('TAIL', pointer_text)
            return original(text, **kwargs)

        with (
            mock.patch.object(dock_mod, '_create_default_driver', side_effect=create),
            mock.patch.object(self.driver, 'fast_submit_task', submit),
        ):
            first = svc.run_task(prompt, cwd=str(self.proj), cancel_event=threading.Event(), on_task_created=created.append)
            self.assertTrue(first['ok'], first)
            self.assertEqual(probes, [(1, True)])
            follow = svc.run_task(prompt, cwd=str(self.proj).swapcase(), session_id=first['session_id'],
                                  cancel_event=threading.Event())
            self.assertTrue(follow['ok'], follow)
        other = self.proj / 'another'
        other.mkdir()
        rejected = svc.run_task(prompt, cwd=str(other), session_id=first['session_id'])
        self.assertEqual(rejected['error_code'], 'invalid_cwd')
        self.assertFalse((other / cfg_mod.CHANNEL_SUBDIR).exists())
        self.assertEqual(len(self.driver.fast_submits), 2)

    def test_followup_confirmed_at_deadline_restores_settings_before_file_completion(self):
        clock = PollClock(self)
        driver = uia_mod.GeminiDockDriver()
        service = dock_mod.GeminiDockService(db=self.db, driver=driver, cfg=self.cfg)
        self.db.create_dock_session({'session_id': 'saved', 'conversation_id': 'conv123', 'cwd': str(self.proj)})
        original = {
            'ok': True, 'has_doc': True, 'has_quill': True, 'conversation_id': 'conv123',
            'url': 'https://gemini.google.com/app/conv123', 'ui_mode': 'chat', 'current_model': 'auto',
            'busy': False, 'last_reply': 'same', 'resp_count': 1, 'response_action_count': 1,
        }
        task = dict(original, ui_mode='task', current_model='neon')
        created = []
        sent = False
        restored = []

        def helper(action, *args, **kwargs):
            nonlocal sent
            if action == 'inspect':
                return original
            if action == 'send':
                sent = True
                return task
            if action == 'poll' and sent:
                clock.wait(1)
                result_path = self.db.get_dock_task(created[0])['result_path']
                Path(result_path).write_text('on time\nDONE\n', encoding='utf-8')
                return dict(task, response_action_count=2)
            if sent:
                restored.append((action, args[0], kwargs['timeout']))
                return dict(original, current_model='neon') if action == 'set_mode' else original
            return task if action != 'set_mode' else dict(original, ui_mode='task')

        with (
            mock.patch.object(uia_mod, 'time', dock_mod.time),
            mock.patch.object(driver, 'ensure_running', return_value={'ok': True}),
            mock.patch.object(driver, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(driver, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(driver, '_run_helper', side_effect=helper),
        ):
            result = service.followup('saved', 'continue', timeout=1, cancel_event=threading.Event(),
                                      on_task_created=created.append)
        self.assertEqual(result.get('reply_text'), 'on time\nDONE', result)
        self.assertEqual(restored, [('set_mode', 'chat', 4.0), ('set_model', 'auto', 4.0)])

    def test_login_approval_and_failed_submission(self):
        for status in ('needs_login', 'needs_approval'):
            with self.subTest(status=status), mock.patch.object(self.driver, status, True):
                result = self.svc.run_task('blocked', cwd=str(self.proj))
                self.assertFalse(result['ok'])
                self.assertEqual(result['status'], status)
                self.assertTrue(result[status])
                stored = self.svc.get_task_status(result['task_id'])
                self.assertTrue(stored[status])
                self.assertTrue(stored['finished_at'])
                self.assertFalse(stored['ok'])
        self.driver.next_fast_submit_result = {
            'ok': False,
            'error': 'dock_busy',
            'url': 'https://gemini.google.com/app/unrelated999',
            'conversation_id': 'unrelated999',
        }
        r_fail = self.svc.run_task('Will fail send', cwd=str(self.proj), new_chat=True)
        self.assertFalse(r_fail['ok'])
        self.assertIn('等待完成', r_fail['error_message'])
        self.assertNotIn('新建会话', r_fail['error_message'])
        self.assertEqual(r_fail['conversation_id'], '')
        sess_fail = self.db.get_dock_session(r_fail['session_id'])
        self.assertEqual(sess_fail['conversation_id'], '')

    def test_cli_dock_subcommands_with_mock_service(self):
        def invoke(*args):
            with mock.patch('sys.stdout', io.StringIO()) as out:
                rc = cli.main(['dock', *args, '--json'])
            self.assertEqual(rc, 0, out.getvalue())
            data = json.loads(out.getvalue())
            self.assertIs(data['ok'], True, data)
            return data

        with mock.patch.object(cli, '_build_dock_service', return_value=self.svc):
            status = invoke('status')
            self.assertTrue(status['logged_in'])
            self.assertEqual(status['active_task_ids'], [])
            self.assertEqual(status['default_model'], 'neon')
            run = invoke('run', 'CLI hello', '--new-chat', '--cwd', str(self.proj))
            self.assertEqual(run['status'], 'completed')
            self.assertEqual(run['reply_text'], 'FILE_REPLY_OK\nDONE')
            follow = invoke('followup', run['session_id'], 'More')
            self.assertEqual(follow['turns'], 2)
            self.assertEqual(Path(follow['cwd']), self.proj)
            sessions = invoke('sessions')
            self.assertEqual(sessions['count'], 1)
            self.assertEqual(sessions['sessions'][0]['session_id'], run['session_id'])
            status = invoke('task-status', run['task_id'])
            self.assertNotIn('reply_text', status)
            self.assertIs(status['reply_omitted'], True)
            self.assertEqual(status['reply_chars'], len('FILE_REPLY_OK\nDONE'))
            full_status = invoke('task-status', run['task_id'], '--include-reply')
            self.assertEqual(full_status['reply_text'], 'FILE_REPLY_OK\nDONE')
            ro_run = invoke('run', 'RO CLI', '--new-chat', '--cwd', str(self.proj), '--no-host-commands', '--request-id', 'cli-req-1')
            self.assertIs(ro_run['host_commands'], False)
            self.assertEqual(ro_run['request_id'], 'cli-req-1')
            replay = invoke('run', 'RO CLI', '--new-chat', '--cwd', str(self.proj), '--no-host-commands', '--request-id', 'cli-req-1')
            self.assertIs(replay['idempotent_replay'], True)
            self.assertEqual(replay['task_id'], ro_run['task_id'])
            cancel = invoke('cancel')
            self.assertEqual(cancel['status'], 'idle')
            self.assertFalse(cancel['cancelled'])
            self.db.create_dock_task({'task_id': 'remote', 'status': 'running'}, owner_pid=os.getpid())
            with mock.patch('sys.stdout', io.StringIO()) as out:
                self.assertEqual(cli.main(['dock', 'cancel', '--json']), 1)
            self.assertEqual(json.loads(out.getvalue())['active_task_ids'], ['remote'])
            with mock.patch('sys.stdout', io.StringIO()) as out:
                self.assertEqual(cli.main(['dock', 'cancel']), 1)
            self.assertIn('remote', out.getvalue())
            self.assertIn('<task_id>', out.getvalue())
            self.assertEqual(self.db.get_dock_task('remote')['status'], 'running')

    def test_cli_requires_cwd_and_rejects_removed_commands_and_flags(self):
        for args in (
            'dock run hi', 'dock start', 'dock stop', 'dock login',
            'dock status --target primary', 'dock status --profile-dir x',
            'dock run hi --cwd . --mode chat', 'dock run hi --cwd . --no-bus',
            'dock followup sid hi --mode task', 'dock followup sid hi --no-bus',
            'mcp --target primary', 'mcp --profile-dir x',
        ):
            with self.subTest(args=args), mock.patch('sys.stderr', io.StringIO()), self.assertRaises(SystemExit) as exc:
                cli.build_parser().parse_args(args.split())
            self.assertEqual(exc.exception.code, 2)
        self.assertEqual(self.svc.run_task(prompt='hi')['error_code'], 'invalid_cwd')
        for cwd in ('', '  ', 'relative', str(self.state)):
            self.assertEqual(self.svc.run_task('hi', cwd=cwd)['error_code'], 'invalid_cwd')
        self.assertFalse(self.driver.calls)

    def test_model_selection_defaults_override_legacy_and_fail_closed(self):
        # 1. dock_info exposes current_model and default_model='neon'
        info0 = self.svc.dock_info()
        self.assertEqual(info0['current_model'], 'auto')
        self.assertEqual(info0['default_model'], 'neon')

        # 2. New task without model strictly defaults to 'neon' and persists to session + task
        r1 = self.svc.run_task('Default neon task', cwd=str(self.proj), new_chat=True)
        self.assertTrue(r1['ok'])
        self.assertEqual(r1['model'], 'neon')
        self.assertEqual(self.driver.current_model, 'neon')
        self.assertEqual(self.svc.dock_info()['current_model'], 'neon')
        sess1 = self.db.get_dock_session(r1['session_id'])
        task1 = self.db.get_dock_task(r1['task_id'])
        self.assertEqual(sess1['model'], 'neon')
        self.assertEqual(task1['model'], 'neon')

        # 3. Followup without model inherits 'neon'
        r1_f = self.svc.followup(r1['session_id'], 'Followup default')
        self.assertTrue(r1_f['ok'])
        self.assertEqual(r1_f['model'], 'neon')
        self.assertEqual(self.db.get_dock_task(r1_f['task_id'])['model'], 'neon')

        # 4. Explicit model override (case-insensitive & Chinese '自动' -> 'auto')
        r2 = self.svc.run_task('Carbon task', cwd=str(self.proj), new_chat=True, model='Carbon')
        self.assertTrue(r2['ok'])
        self.assertEqual(r2['model'], 'carbon')
        self.assertEqual(self.driver.current_model, 'carbon')
        self.assertEqual(self.db.get_dock_session(r2['session_id'])['model'], 'carbon')

        # Followup with omitted model inherits 'carbon'
        r2_f1 = self.svc.followup(r2['session_id'], 'Stay on carbon')
        self.assertTrue(r2_f1['ok'])
        self.assertEqual(r2_f1['model'], 'carbon')

        # Followup with explicit override updates session model
        r2_f2 = self.svc.followup(r2['session_id'], 'Switch to auto', model='自动')
        self.assertTrue(r2_f2['ok'])
        self.assertEqual(r2_f2['model'], 'auto')
        self.assertEqual(self.driver.current_model, 'auto')
        self.assertEqual(self.db.get_dock_session(r2['session_id'])['model'], 'auto')

        # 5. Legacy session with empty model='' defaults strictly to 'neon' on followup
        legacy_conv = 'convlegacy99'
        self.driver.conversations[legacy_conv] = ['old turn']
        self.db.create_dock_session({
            'session_id': 'sess_legacy_empty',
            'conversation_id': legacy_conv,
            'conversation_url': f'https://gemini.google.com/app/{legacy_conv}',
            'title': 'Legacy', 'cwd': str(self.proj),
            'turns': 1,
        })
        # Force empty model string directly via SQLite to simulate a pre-existing legacy row
        with closing(self.db._connect()) as conn:
            conn.execute("UPDATE dock_sessions SET model = '' WHERE session_id = 'sess_legacy_empty'")
        # Failed explicit override on legacy empty-model session must NOT persist the failed model
        self.driver.next_fast_submit_result = {
            'ok': False,
            'error': 'model_select_failed',
            'current_model': 'auto',
            'message': 'Mode picker failed for helium.',
        }
        r_leg_fail = self.svc.followup('sess_legacy_empty', 'Legacy helium fail', model='helium')
        self.assertFalse(r_leg_fail['ok'])
        self.assertEqual(r_leg_fail['error_code'], 'model_select_failed')
        self.assertEqual(self.db.get_dock_session('sess_legacy_empty')['model'], '')

        self.driver.current_model = 'auto'
        r_leg = self.svc.followup('sess_legacy_empty', 'Legacy followup')
        self.assertTrue(r_leg['ok'])
        self.assertEqual(r_leg['model'], 'neon')
        self.assertEqual(self.driver.current_model, 'neon')
        self.assertEqual(self.db.get_dock_session('sess_legacy_empty')['model'], 'neon')

        # 6. Invalid model rejected immediately before touching driver
        calls_before = len(self.driver.calls)
        r_bad = self.svc.run_task('Bad model', cwd=str(self.proj), new_chat=True, model='unknown-model')
        self.assertFalse(r_bad['ok'])
        self.assertEqual(r_bad['error_code'], 'invalid_model')
        self.assertEqual(len(self.driver.calls), calls_before)

        # 7. Fail closed when select_model fails; must not corrupt existing session model
        self.driver.next_fast_submit_result = {
            'ok': False,
            'error': 'model_select_failed',
            'current_model': 'auto',
            'message': 'Mode picker remained on auto.',
        }
        r_fail = self.svc.followup(r1['session_id'], 'Try helium fail', model='helium')
        self.assertFalse(r_fail['ok'])
        self.assertEqual(r_fail['status'], 'failed')
        self.assertEqual(r_fail['error_code'], 'model_select_failed')
        self.assertEqual(r_fail['model'], 'helium')
        self.assertEqual(self.db.get_dock_session(r1['session_id'])['model'], 'neon')

    def test_fast_submit_true_concurrent_tasks_and_selective_cancel(self):
        drv = FakeFastSubmitDriver()
        svc = dock_mod.GeminiDockService(db=self.db, driver=drv, cfg=self.cfg)

        both_submitted = threading.Event()
        first_submitted = threading.Event()
        submits_seen: list[dict] = []

        def on_sub(rec: dict) -> None:
            submits_seen.append(rec)
            if len(submits_seen) == 1:
                first_submitted.set()
            elif len(submits_seen) >= 2:
                both_submitted.set()

        drv.on_fast_submit = on_sub
        results: dict[str, dict] = {}
        task_ids: dict[str, str] = {}

        t_a = threading.Thread(
            target=lambda: results.__setitem__(
                'a',
                svc.run_task(
                    'Concurrent task A',
                    cwd=str(self.proj),
                    new_chat=True,
                    timeout=10,
                    on_task_created=lambda tid: task_ids.__setitem__('a', tid),
                ),
            ),
            daemon=True,
        )
        t_b = threading.Thread(
            target=lambda: results.__setitem__(
                'b',
                svc.run_task(
                    'Concurrent task B',
                    cwd=str(self.proj),
                    new_chat=True,
                    timeout=10,
                    on_task_created=lambda tid: task_ids.__setitem__('b', tid),
                ),
            ),
            daemon=True,
        )
        try:
            t_a.start()
            self.assertTrue(first_submitted.wait(timeout=3.0))

            # Task B MUST submit while Task A is still waiting for result.md (proves dispatch lock was released!)
            t_b.start()
            self.assertTrue(both_submitted.wait(timeout=3.0))
            self.assertTrue(t_a.is_alive(), 'Task A should still be waiting on disk when Task B submits')
            self.assertTrue(t_b.is_alive(), 'Task B should still be waiting on disk before result.md is written')

            info_mid = svc.dock_info()
            self.assertEqual(set(info_mid['active_task_ids']), {task_ids['a'], task_ids['b']})

            # Verify Task Mode prompt & shims instructions promote pure-file .gemini-bus/in/ queue
            prompt_a_txt = submits_seen[0]['prompt_path'].read_text(encoding='utf-8')
            self.assertIn(r'.gemini-bus\in\<unique_id>.json', prompt_a_txt)
            self.assertIn(r'.gemini-bus\out\<unique_id>.json', prompt_a_txt)
            self.assertIn('write_to_file', prompt_a_txt)
            self.assertIn('result.md', submits_seen[0]['text'])
            instr_txt = shims_mod.render_instructions(True)
            self.assertIn('.gemini-bus/in/<unique_id>.json', instr_txt)
            self.assertIn('.gemini-bus/out/<unique_id>.json', instr_txt)
            self.assertNotIn('.ps1', instr_txt)

            # Write result_b first, then result_a -> both complete cleanly with distinct conversation_ids
            submits_seen[1]['result_path'].write_text('RESULT_B_DONE\nDONE\n', encoding='utf-8')
            submits_seen[0]['result_path'].write_text('RESULT_A_DONE\nDONE\n', encoding='utf-8')
            t_a.join(timeout=5.0)
            t_b.join(timeout=5.0)
            self.assertFalse(t_a.is_alive(), 'Task A did not finish')
            self.assertFalse(t_b.is_alive(), 'Task B did not finish')
        finally:
            if t_a.is_alive() or t_b.is_alive():
                svc.cancel_task('')
                t_a.join(timeout=5.0)
                t_b.join(timeout=5.0)

        self.assertTrue(results['a']['ok'])
        self.assertTrue(results['b']['ok'])
        self.assertEqual(results['a']['reply_source'], 'result_file')
        self.assertEqual(results['b']['reply_source'], 'result_file')
        self.assertEqual(results['a']['reply_text'], 'RESULT_A_DONE\nDONE')
        self.assertEqual(results['b']['reply_text'], 'RESULT_B_DONE\nDONE')
        self.assertEqual(results['a']['mode'], 'task')
        self.assertEqual(results['b']['mode'], 'task')
        self.assertEqual(results['a']['model'], 'neon')
        self.assertEqual(results['b']['model'], 'neon')
        self.assertNotEqual(results['a']['conversation_id'], results['b']['conversation_id'])
        self.assertIsNotNone(results['a'].get('borrow_seconds'))

        # Selective cancellation: cancel Task C without disturbing concurrent Task D
        submits_seen.clear()
        first_submitted.clear()
        both_submitted.clear()
        results.clear()
        task_ids.clear()
        drv.stop_conv_calls.clear()

        t_c = threading.Thread(
            target=lambda: results.__setitem__(
                'c',
                svc.run_task(
                    'Cancel me C',
                    cwd=str(self.proj),
                    new_chat=True,
                    timeout=10,
                    on_task_created=lambda tid: task_ids.__setitem__('c', tid),
                ),
            ),
            daemon=True,
        )
        t_d = threading.Thread(
            target=lambda: results.__setitem__(
                'd',
                svc.run_task(
                    'Keep running D',
                    cwd=str(self.proj),
                    new_chat=True,
                    timeout=10,
                    on_task_created=lambda tid: task_ids.__setitem__('d', tid),
                ),
            ),
            daemon=True,
        )
        try:
            t_c.start()
            self.assertTrue(first_submitted.wait(timeout=3.0))
            t_d.start()
            self.assertTrue(both_submitted.wait(timeout=3.0))

            # Ensure active_entry['conversation_id'] is populated before cancelling C
            def _c_has_conv_id():
                with svc._state_lock:
                    return bool(svc._active_tasks.get(task_ids.get('c', ''), {}).get('conversation_id'))

            self._wait_until(_c_has_conv_id, 'Task C conversation_id not populated', timeout=3.0)

            cancel_c = svc.cancel_task(task_ids['c'])
            self.assertTrue(cancel_c['ok'])
            self.assertTrue(cancel_c['cancelled'])
            t_c.join(timeout=5.0)
            self.assertFalse(t_c.is_alive(), 'Task C did not finish after cancel')
            self.assertEqual(results['c']['status'], 'cancelled')
            self.assertEqual(drv.stop_conv_calls, [submits_seen[0]['conv_id']])
            self.assertTrue(t_d.is_alive(), 'Cancelling C must NOT disturb sibling Task D')
            self.assertEqual(svc.dock_info()['active_task_ids'], [task_ids['d']])

            submits_seen[1]['result_path'].write_text('RESULT_D_SURVIVED\nDONE\n', encoding='utf-8')
            t_d.join(timeout=5.0)
            self.assertFalse(t_d.is_alive(), 'Task D did not finish')
        finally:
            if t_c.is_alive() or t_d.is_alive():
                svc.cancel_task('')
                t_c.join(timeout=5.0)
                t_d.join(timeout=5.0)
        self.assertTrue(results['d']['ok'])
        self.assertEqual(results['d']['reply_source'], 'result_file')
        self.assertEqual(results['d']['reply_text'], 'RESULT_D_SURVIVED\nDONE')
        self.assertNotIn(submits_seen[1]['conv_id'], drv.stop_conv_calls)

    def _poll_fast_result(self, driver, on_wait=None):
        svc = dock_mod.GeminiDockService(db=self.db, driver=driver, cfg=self.cfg)
        svc._DISK_POLL_INTERVAL = 1
        if driver.mounted:
            svc._MOUNTED_HEALTH_CHECK_AFTER = 1
        else:
            svc._UNMOUNTED_APPROVAL_CHECK_AFTER = svc._UNMOUNTED_APPROVAL_RECHECK_INTERVAL = 1
        # Advance only at poll boundaries so disk writes never race a read.
        tick = 0

        def advance(delay):
            nonlocal tick
            tick += 1
            if on_wait:
                on_wait(tick, driver.fast_submits[-1]['result_path'])
            return False

        with (
            mock.patch.object(dock_mod, 'time', wraps=time) as clock,
            mock.patch.object(dock_mod._CombinedCancelEvent, 'wait', side_effect=advance),
        ):
            clock.monotonic.side_effect = lambda: 100.0 + tick
            result = svc.run_task('disk reply', cwd=str(self.proj), new_chat=True,
                                  timeout=20, cancel_event=threading.Event())
        self.assertTrue(driver.fast_submits, result)
        self.assertLess(tick, 20, 'Only checked at timeout')
        return result, tick

    def test_f60_empty_result_does_not_suppress_unmounted_approval_check(self):
        driver = FakeFastSubmitDriver()
        driver.mounted = False
        driver.on_fast_submit = lambda rec: rec['result_path'].touch()
        driver.next_inspect_conv['*'] = {'ok': True, 'needs_approval': True}
        result, _ = self._poll_fast_result(driver)
        self.assertEqual(result['status'], 'needs_approval', result)
        self.assertEqual(driver.inspect_conv_calls, [result['conversation_id']])
        self.assertEqual(driver.fast_submits[0]['result_path'].stat().st_size, 0)

    def test_f60_cache_whitespace_until_changed_while_inspecting(self):
        driver = FakeFastSubmitDriver()
        driver.mounted = False
        driver.on_fast_submit = lambda rec: rec['result_path'].write_bytes(b'  \r\n\t ')
        reads_before_write = []

        def write_answer(tick, path):
            if tick == 6:
                reads_before_write.append(read.call_count)
                path.write_text('FINAL_REAL_ANSWER\nDONE\n', encoding='utf-8')

        with mock.patch.object(dock_mod, '_read_result_file_checked', wraps=dock_mod._read_result_file_checked) as read:
            result, _ = self._poll_fast_result(driver, write_answer)
        self.assertEqual(reads_before_write, [1])
        self.assertEqual(read.call_count, 2)
        self.assertGreaterEqual(len(driver.inspect_conv_calls), 2)
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual((result['reply_source'], result['reply_text']), ('result_file', 'FINAL_REAL_ANSWER\nDONE'))

    def test_f60_sharing_violation_retries_unchanged_result(self):
        driver = FakeFastSubmitDriver()
        attempts = []
        read = dock_mod._read_result_file_checked

        def publish(rec):
            nonlocal writer
            path = rec['result_path']
            path.write_bytes(b'AVAILABLE\nDONE\n')
            writer = self.enterContext(path.open('r+b'))

        def observe(path, **kwargs):
            reply = read(path, **kwargs)
            attempts.append((path.stat().st_mtime_ns, reply))
            return reply

        writer = None
        driver.on_fast_submit = publish
        with mock.patch.object(dock_mod, '_read_result_file_checked', side_effect=observe):
            result, _ = self._poll_fast_result(driver, lambda *_: writer.close() if attempts else None)
        self.assertEqual(len(attempts), 2, result)
        self.assertEqual(attempts[0][0], attempts[1][0])
        self.assertEqual(attempts[0][1], ('', '', '', False))
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual((result['reply_source'], result['reply_text']), ('result_file', 'AVAILABLE\nDONE'))

    def test_result_arriving_during_final_inspection_takes_precedence_over_uia(self):
        PollClock(self)
        self.driver.on_fast_submit = None

        def inspect(conv_id, **kwargs):
            record = self.driver.fast_submits[-1]
            record['result_path'].write_bytes(b'FINAL_DISK_REPLY\nDONE\n')
            return {'ok': True, 'busy': False, 'has_response_actions': True, 'last_reply': 'UI preview', 'conversation_id': conv_id}

        with mock.patch.object(self.driver, 'inspect_conversation', side_effect=inspect):
            result = self.svc.run_task('late disk reply', cwd=str(self.proj), timeout=0.15, cancel_event=threading.Event())
        self.assertEqual((result['reply_source'], result['reply_text']), ('result_file', 'FINAL_DISK_REPLY\nDONE'))
        self.assertFalse(self.driver.stop_conv_calls)

    def test_f56_debounce_partial_result_until_two_unchanged_polls(self):
        driver = FakeFastSubmitDriver()
        driver.on_fast_submit = lambda rec: rec['result_path'].write_bytes(b'P')

        # One quiet interval between chunks must not commit a partial answer.
        def write_segment(tick, path):
            if tick in (1, 2, 4):
                path.write_bytes({1: b'PA', 2: b'PARTIAL', 4: b'COMPLETE_ANSWER\nDONE\n'}[tick])

        with mock.patch.object(dock_mod, '_read_result_file_checked', wraps=dock_mod._read_result_file_checked) as read:
            result, tick = self._poll_fast_result(driver, write_segment)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual((result['reply_source'], result['reply_text']), ('result_file', 'COMPLETE_ANSWER\nDONE'))
        self.assertEqual(tick, 6)
        read.assert_called_once()

    def test_f56_mounted_health_check_detects_approval_and_login(self):
        for status in ('needs_approval', 'needs_login'):
            with self.subTest(status=status):
                driver = FakeFastSubmitDriver()
                driver.mounted = True
                driver.next_inspect_conv['*'] = {'ok': True, status: True}
                result, tick = self._poll_fast_result(driver)
                self.assertEqual(tick, 1)
                self.assertEqual(result['status'], status, result)
                self.assertEqual(driver.inspect_conv_calls, [result['conversation_id']])
                self.assertEqual(self.db.get_dock_task(result['task_id'])['status'], status)

    def test_fast_submit_unmounted_needs_approval_and_timeout_fallbacks(self):
        clock = PollClock(self)
        drv = FakeFastSubmitDriver()
        svc = dock_mod.GeminiDockService(db=self.db, driver=drv, cfg=self.cfg)
        svc._DISK_POLL_INTERVAL = 0.02
        svc._UNMOUNTED_APPROVAL_CHECK_AFTER = 0.05

        # 1. Unmounted folder proactively inspects conversation and returns needs_approval well before timeout
        drv.mounted = False
        drv.next_inspect_conv['*'] = {
            'ok': True,
            'busy': False, 'has_response_actions': True,
            'needs_login': False,
            'needs_approval': True,
            'approval_buttons': ['跳过', '允许'],
            'last_reply': '',
        }
        t0 = clock.now
        r_app = svc.run_task('Unmounted folder check', cwd=str(self.proj), new_chat=True, timeout=10.0, cancel_event=threading.Event())
        elapsed = clock.now - t0
        self.assertLess(elapsed, 3.0)
        self.assertFalse(r_app['ok'])
        self.assertEqual(r_app['status'], 'needs_approval')
        self.assertTrue(r_app['needs_approval'])
        self.assertEqual(r_app.get('approval_buttons'), ['跳过', '允许'])
        self.assertIn('允许', r_app['error_message'])
        self.assertIn(r_app['conversation_id'], r_app['error_message'])

        # 2. Timeout without result.md never completes from UIA chat text (stops and returns timed_out).
        drv.mounted = True
        drv.stop_conv_calls.clear()
        drv.next_inspect_conv['*'] = {
            'ok': True,
            'busy': False, 'has_response_actions': True,
            'needs_login': False,
            'needs_approval': False,
            'last_reply': 'ANSWERED_IN_CHAT_ONLY',
        }
        r_no_file = svc.run_task('No result file timeout', cwd=str(self.proj), new_chat=True, timeout=0.12, cancel_event=threading.Event())
        self.assertFalse(r_no_file['ok'])
        self.assertEqual((r_no_file['status'], r_no_file['error_code']), ('timed_out', 'timed_out'))
        self.assertEqual(r_no_file['turns'], 0)
        self.assertEqual(drv.stop_conv_calls, [r_no_file['conversation_id']])

        # 3. Timeout while still busy calls stop_conversation and returns timed_out
        drv.stop_conv_calls.clear()
        drv.next_inspect_conv['*'] = {
            'ok': True,
            'busy': True,
            'needs_login': False,
            'needs_approval': False,
            'last_reply': '',
        }
        r_to = svc.run_task('Still busy timeout', cwd=str(self.proj), new_chat=True, timeout=0.12, cancel_event=threading.Event())
        self.assertFalse(r_to['ok'])
        self.assertEqual(r_to['status'], 'timed_out')
        self.assertEqual(r_to['error_code'], 'timed_out')
        self.assertEqual(drv.stop_conv_calls, [r_to['conversation_id']])

    def test_db_mode_migration(self):
        # 1. Idempotent DB migration adding `mode` column to dock_sessions & dock_tasks
        legacy_db_path = self.tmp / 'legacy_no_mode.db'
        with closing(sqlite3.connect(str(legacy_db_path))) as conn:
            conn.execute(
                """
                CREATE TABLE dock_sessions (
                    session_id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    conversation_url TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    cwd TEXT NOT NULL DEFAULT '',
                    use_bus INTEGER NOT NULL DEFAULT 1,
                    model TEXT NOT NULL DEFAULT 'neon',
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
                    model TEXT NOT NULL DEFAULT '',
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
                "INSERT INTO dock_sessions (session_id, conversation_id, created_at, updated_at) VALUES ('s_mig', 'c_mig', '2026-01-01', '2026-01-01')"
            )
            conn.commit()
        db_m1 = self.enterContext(db_mod.BusDB(legacy_db_path))
        db_m2 = self.enterContext(db_mod.BusDB(legacy_db_path))
        self.assertEqual(db_m2.get_dock_session('s_mig')['mode'], '')
        db_m1.create_dock_task({'task_id': 't_mode', 'session_id': 's_mig', 'status': 'completed', 'model': 'neon', 'mode': 'task'})
        self.assertEqual(db_m2.get_dock_task('t_mode')['mode'], 'task')

    def test_followup_requires_result_file_and_never_accepts_chat_only_reply(self):
        clock = PollClock(self)
        drv = FakeFastSubmitDriver()
        svc = dock_mod.GeminiDockService(db=self.db, driver=drv, cfg=self.cfg)
        svc._DISK_POLL_INTERVAL = 0.02
        svc._UNMOUNTED_APPROVAL_CHECK_AFTER = 0.04
        svc._MOUNTED_HEALTH_CHECK_AFTER = 0.04

        def on_turn1(rec: dict) -> None:
            drv.last_replies[rec['conv_id']] = 'PREVIOUS_TURN_REPLY'
            rec['result_path'].write_text('TURN1_FILE_RESULT\nDONE\n', encoding='utf-8')

        drv.on_fast_submit = on_turn1
        r1 = svc.run_task('Turn 1 task', cwd=str(self.proj), new_chat=True, cancel_event=threading.Event())
        self.assertTrue(r1['ok'])
        self.assertEqual(r1['turns'], 1)
        sess_id = r1['session_id']
        conv_id = r1['conversation_id']

        # Turn 2 follow-up: no result.md written, even with fresh chat reply -> MUST NOT complete via UIA!
        drv.on_fast_submit = None
        drv.next_inspect_conv[conv_id] = {
            'ok': True, 'busy': False, 'has_response_actions': True,
            'needs_login': False, 'needs_approval': False,
            'last_reply': 'GENUINE_TURN2_CHAT_ONLY', 'resp_count': 2,
        }
        r2_no_file = svc.followup(sess_id, 'Follow-up without result file', timeout=0.14, cancel_event=threading.Event())
        self.assertFalse(r2_no_file['ok'])
        self.assertEqual((r2_no_file['status'], r2_no_file['error_code']), ('timed_out', 'timed_out'))
        self.assertEqual(self.db.get_dock_session(sess_id)['turns'], 1)

        # Turn 2 succeeds only when result.md + DONE is written on disk.
        drv.on_fast_submit = lambda rec: rec['result_path'].write_text('TURN2_FILE_RESULT\nDONE\n', encoding='utf-8')
        r2_ok = svc.followup(sess_id, 'Follow-up with result file', timeout=2.0, cancel_event=threading.Event())
        self.assertTrue(r2_ok['ok'])
        self.assertEqual((r2_ok['status'], r2_ok['reply_source'], r2_ok['reply_text'], r2_ok['turns']),
                         ('completed', 'result_file', 'TURN2_FILE_RESULT\nDONE', 2))
        self.assertGreaterEqual(clock.now, 100.0)

    def test_session_busy_approval_identity_and_cas(self):
        drv = FakeFastSubmitDriver()
        svc = dock_mod.GeminiDockService(db=self.db, driver=drv, cfg=self.cfg)

        # 1. P1-1: Concurrent follow-ups on same session_id fail fast with session_busy
        submits: list[dict] = []
        sub_ev = threading.Event()
        drv.on_fast_submit = lambda rec: (submits.append(rec), sub_ev.set())
        out_t1: dict = {}
        t1 = threading.Thread(
            target=lambda: out_t1.update(svc.run_task('Initial long task', cwd=str(self.proj), timeout=10)),
            daemon=True,
        )
        try:
            t1.start()
            self.assertTrue(sub_ev.wait(timeout=3.0))

            def _first_active_sess():
                with svc._state_lock:
                    return next(iter(svc._active_tasks.values()))['session_id'] if svc._active_tasks else ''

            active_sess = self._wait_until(_first_active_sess, 'Active session did not appear', timeout=3.0)
            r_busy = svc.followup(active_sess, 'Concurrent conflicting followup')
            self.assertFalse(r_busy['ok'])
            self.assertEqual(r_busy['error_code'], 'session_busy')
            submits[0]['result_path'].write_text('DONE_T1\nDONE\n', encoding='utf-8')
            t1.join(timeout=5.0)
            self.assertFalse(t1.is_alive(), 't1 did not finish')
            self.assertTrue(out_t1['ok'])
        finally:
            if t1.is_alive():
                svc.cancel_task('')
                t1.join(timeout=5.0)

        # 2. P1-2: needs_approval during fast_submit_task syncs & returns real conversation_id/conversation_url
        drv.on_fast_submit = None
        drv.next_fast_submit_result = {
            'ok': False,
            'needs_approval': True,
            'error': 'needs_approval',
            'conversation_id': 'appconv888',
            'url': 'https://gemini.google.com/app/appconv888',
            'approval_buttons': ['跳过', '允许'],
            'message': 'Waiting for folder approval.',
        }
        r_app = svc.run_task('Needs folder approval', cwd=str(self.proj), new_chat=True)
        self.assertFalse(r_app['ok'])
        self.assertEqual(r_app['status'], 'needs_approval')
        self.assertEqual(r_app['conversation_id'], 'appconv888')
        self.assertEqual(r_app['conversation_url'], 'https://gemini.google.com/app/appconv888')
        self.assertEqual(self.db.get_dock_session(r_app['session_id'])['conversation_id'], 'appconv888')
        self.assertIn('appconv888', r_app['error_message'])

        # 3. P1-3: _finish_task CAS never overwrites 'cancelled' (even when finishing as timed_out/completed)
        sess_cas = self.db.create_dock_session({
            'session_id': 'sess_cas_1', 'conversation_id': 'casconv1', 'turns': 0, 'mode': 'task',
        })
        self.db.create_dock_task({'task_id': 'task_cas_1', 'session_id': 'sess_cas_1', 'status': 'running', 'mode': 'task'})
        self.assertTrue(self.db.update_dock_task(
            'task_cas_1', expected_status='running', status='cancelled', finished_at=cfg_mod.utc_now(),
            error_code='cancelled', error_message='Cancelled by request.',
        ))
        res_cas = svc._finish_task(
            task_id='task_cas_1', session=dict(sess_cas), status='timed_out',
            error_code='timed_out', error_message='Late timeout',
        )
        self.assertEqual(res_cas['status'], 'cancelled')
        self.assertEqual(self.db.get_dock_task('task_cas_1')['status'], 'cancelled')
        self.assertEqual(self.db.get_dock_session('sess_cas_1')['turns'], 0)

        # Cross-process cancel on running mode='task' with empty conv_id leaves finished_at='' and skips unlocked stop_generation
        self.db.create_dock_session({'session_id': 'sess_xproc', 'conversation_id': '', 'mode': 'task'})
        self.db.create_dock_task({'task_id': 'task_xproc', 'session_id': 'sess_xproc', 'status': 'running', 'mode': 'task'})
        drv.stop_called.clear()
        xcan = svc.cancel_task('task_xproc')
        self.assertFalse(xcan['stop_confirmed'])
        self.assertEqual(xcan['status'], 'cancel_unconfirmed')
        self.assertTrue(xcan['cancelled'])
        self.assertFalse(drv.stop_called.is_set())
        self.assertEqual(self.db.get_dock_task('task_xproc')['finished_at'], '')

    def test_oversize_and_junction_results_stop_only_the_target(self):
        clock = PollClock(self)
        drv = FakeFastSubmitDriver()
        svc = dock_mod.GeminiDockService(db=self.db, driver=drv, cfg=self.cfg)
        svc._DISK_POLL_INTERVAL = 0.02
        drv.stop_conv_calls.clear()
        drv.on_fast_submit = lambda rec: rec['result_path'].write_bytes(b'A' * (dock_mod.MAX_RESULT_BYTES + 16))
        t0 = clock.now
        r_big = svc.run_task('Oversize result', cwd=str(self.proj), new_chat=True, timeout=15.0,
                             cancel_event=threading.Event())
        self.assertLess(clock.now - t0, 1.0)
        self.assertFalse(r_big['ok'])
        self.assertEqual(r_big['error_code'], 'result_too_large')
        self.assertEqual(drv.stop_conv_calls, [r_big['conversation_id']])

        # Reparse point (directory junction at result.md) -> invalid_result_file fast failure
        junc_target = self.tmp / 'res_junc_target'
        junc_target.mkdir(parents=True, exist_ok=True)
        def _make_result_junction(rec: dict) -> None:
            self._mk_junction(rec['result_path'], junc_target)

        drv.stop_conv_calls.clear()
        drv.on_fast_submit = _make_result_junction
        t0 = clock.now
        r_junc = svc.run_task('Junction result', cwd=str(self.proj), new_chat=True, timeout=15.0,
                              cancel_event=threading.Event())
        self.assertLess(clock.now - t0, 1.0)
        self.assertFalse(r_junc['ok'])
        self.assertEqual(r_junc['error_code'], 'invalid_result_file')
        self.assertEqual(drv.stop_conv_calls, [r_junc['conversation_id']])
        drv.on_fast_submit = None

    def test_legacy_session_resumes_in_task_mode_and_config_fails_closed(self):
        drv = self.driver
        svc = self.svc
        drv.conversations['legconv1'] = ['old']
        self.db.create_dock_session({
            'session_id': 'sess_legacy_mode', 'conversation_id': 'legconv1',
            'conversation_url': 'https://gemini.google.com/app/legconv1',
            'cwd': str(self.proj), 'mode': '', 'turns': 1,
        })
        r_leg = svc.followup('sess_legacy_mode', 'Continue legacy session')
        self.assertTrue(r_leg['ok'])
        self.assertEqual(r_leg['mode'], 'task')
        self.assertEqual(self.db.get_dock_session('sess_legacy_mode')['mode'], 'task')

        # 5. P1-9: load_config() parse error fails closed in validate_cwd()
        (self.state / 'config.json').write_text('{corrupt json!!!', encoding='utf-8')
        bad_cfg = cfg_mod.load_config()
        self.assertTrue(bad_cfg.get('_config_error'))
        cwd_ok, cwd_err = cfg_mod.validate_cwd(str(self.proj), bad_cfg)
        self.assertIsNone(cwd_ok)
        self.assertIn('config.json', cwd_err)

        # 6. P2: CLI rejects non-finite/non-positive --timeout and dock_info exposes db_active_task_ids
        with mock.patch('sys.stderr', io.StringIO()):
            for bad_to in ('nan', 'inf', '0', '-3'):
                with self.assertRaises(SystemExit):
                    cli.build_parser().parse_args(['dock', 'run', 'hi', '--cwd', str(self.proj), '--timeout', bad_to])
        self.db.create_dock_task({'task_id': 'remote_active_1', 'session_id': 'sess_legacy_mode', 'status': 'running', 'mode': 'task'})
        info = svc.dock_info()
        self.assertIn('remote_active_1', info['db_active_task_ids'])
        self.assertIn('remote_active_1', info['active_task_ids'])

    def test_worker_autostart_bilingual_approval_and_cli_status(self):
        cfg_mod.save_config({})
        drv = FakeFastSubmitDriver()
        drv.alive = True
        drv.pid = 26944
        drv.list_mounted_folders = lambda: [r'E:\Work\MountedA', r'E:\Work\MountedB']
        orig_inspect = drv.inspect_state
        drv.inspect_state = lambda: {**orig_inspect(), 'has_doc': False, 'iconic': True, 'logged_in': False}

        svc_auto = dock_mod.GeminiDockService(db=self.db, driver=drv)
        self.assertFalse(svc_auto._cfg_explicit)

        with mock.patch.object(dock_mod, 'worker_is_alive', return_value=(True, {'pid': 9999})):
            info = svc_auto.dock_info()
        self.assertTrue(info['ok'])
        self.assertTrue(info['bus_worker_alive'])
        self.assertEqual(info['mounted_folders'], [r'E:\Work\MountedA', r'E:\Work\MountedB'])
        self.assertFalse(info['has_doc'])
        self.assertTrue(info['iconic'])
        self.assertEqual(info['default_task_timeout'], 300)

        # Fail fast with worker_not_running when auto-start fails (never touches driver!)
        calls_before = len(drv.calls)
        with mock.patch.object(dock_mod, 'ensure_bus_worker_running', return_value=(False, 'spawn_failed')):
            r_dead = svc_auto.run_task('Needs bus worker', cwd=str(self.proj), new_chat=True)
        self.assertFalse(r_dead['ok'])
        self.assertEqual(r_dead['status'], 'failed')
        self.assertEqual(r_dead['error_code'], 'worker_not_running')
        self.assertIn('gemini-bus.cmd start', r_dead['error_message'])
        self.assertIn('spawn_failed', r_dead['error_message'])
        self.assertEqual(len(drv.calls), calls_before)

        # Auto-start succeeds when ensure_bus_worker_running returns (True, '')
        drv.on_fast_submit = lambda rec: rec['result_path'].write_text('AUTO_WORKER_OK\nDONE\n', encoding='utf-8')
        with mock.patch.object(dock_mod, 'ensure_bus_worker_running', return_value=(True, '')) as m_ensure:
            r_alive = svc_auto.run_task('Auto-starts worker', cwd=str(self.proj), new_chat=True)
        self.assertTrue(r_alive['ok'])
        self.assertEqual(r_alive['reply_text'], 'AUTO_WORKER_OK\nDONE')
        m_ensure.assert_called_once()
        drv.on_fast_submit = None

        # Unit check on ensure_bus_worker_running() spawning detached worker and polling until alive
        alive_seq = iter([(False, {}), (False, {}), (True, {'pid': 54321})])
        fake_entry = self.app / 'gemini_bus' / 'run.py'
        fake_entry.parent.mkdir(parents=True, exist_ok=True)
        fake_entry.write_text('# stub\n', encoding='utf-8')
        with (
            mock.patch.object(dock_mod, 'worker_is_alive', side_effect=lambda *a, **kw: next(alive_seq)),
            mock.patch.object(dock_mod, 'discover_pythonw', return_value=Path(sys.executable)),
            mock.patch.object(dock_mod, '_spawn_detached_win32', return_value=54321) as m_popen,
            mock.patch.object(dock_mod, 'time', wraps=time) as clock,
        ):
            clock.sleep.return_value = None
            ok_w, err_w = dock_mod.ensure_bus_worker_running(wait_seconds=1.0)
        self.assertTrue(ok_w)
        self.assertEqual(err_w, '')
        m_popen.assert_called_once()
        self.assertEqual(m_popen.call_args[0][0][-1], 'worker')

        drv.mounted = False
        # 2. Fast-path needs_approval returns bilingual guidance (resolved_cwd, '允许', conversation_url)
        #    and CLI dock run prints url=...; dock status prints minimized hint, mounted_folders, bus_worker_alive, no active_task_id
        drv.next_fast_submit_result = {
            'ok': False,
            'needs_approval': True,
            'error': 'needs_approval',
            'conversation_id': 'appbiling01',
            'url': 'https://gemini.google.com/app/appbiling01',
            'approval_buttons': ['跳过', '允许'],
        }
        with mock.patch.object(dock_mod, 'ensure_bus_worker_running', return_value=(True, '')):
            r_app = svc_auto.run_task('First visit dir', cwd=str(self.proj), new_chat=True)
        self.assertFalse(r_app['ok'])
        self.assertEqual(r_app['status'], 'needs_approval')
        self.assertIn(str(self.proj), r_app['error_message'])
        self.assertIn('允许', r_app['error_message'])
        self.assertNotIn('Approval buttons:', r_app['error_message'])
        self.assertIn('https://gemini.google.com/app/appbiling01', r_app['error_message'])

        # CLI dock run prints url=... on non-JSON output (including needs_approval)
        drv.next_fast_submit_result = {
            'ok': False,
            'needs_approval': True,
            'error': 'needs_approval',
            'conversation_id': 'appcliurl02',
            'url': 'https://gemini.google.com/app/appcliurl02',
            'approval_buttons': ['跳过', '允许'],
        }
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(cli, '_build_dock_service', return_value=svc_auto),
            mock.patch.object(dock_mod, 'ensure_bus_worker_running', return_value=(True, '')),
            mock.patch('sys.stdout', out_buf),
            mock.patch('sys.stderr', err_buf),
        ):
            rc_app = cli.main(['dock', 'run', 'Need approval via CLI', '--cwd', str(self.proj)])
        self.assertEqual(rc_app, 1)
        self.assertIn('url=https://gemini.google.com/app/appcliurl02', out_buf.getvalue())
        self.assertIn('允许', err_buf.getvalue())

        # CLI dock status human output: bus_worker_alive, mounted_folders, minimized hint, no redundant active_task_id line
        st_buf = io.StringIO()
        with (
            mock.patch.object(cli, '_build_dock_service', return_value=svc_auto),
            mock.patch.object(dock_mod, 'worker_is_alive', return_value=(True, {'pid': 9999})),
            mock.patch('sys.stdout', st_buf),
        ):
            rc_st = cli.main(['dock', 'status'])
        self.assertEqual(rc_st, 0)
        st_txt = st_buf.getvalue()
        self.assertIn('bus_worker_alive: True', st_txt)
        self.assertIn(r'E:\Work\MountedA', st_txt)
        self.assertIn('最小化或加载中', st_txt)
        self.assertNotIn('active_task_id  :', st_txt)

    def test_task_timeout_default_and_error_url(self):
        PollClock(self)
        drv_to = FakeFastSubmitDriver()
        svc_to = dock_mod.GeminiDockService(db=self.db, driver=drv_to, cfg=self.cfg)
        with mock.patch.object(svc_to, '_wait_for_result', wraps=svc_to._wait_for_result) as wait:
            drv_to.on_fast_submit = lambda rec: rec['result_path'].write_bytes(b'done\nDONE\n')
            result = svc_to.run_task('default timeout', cwd=str(self.proj), cancel_event=threading.Event())
            self.assertTrue(result['ok'], result)
            self.assertEqual(wait.call_args.kwargs['timeout'], 300.0)
        drv_to.on_fast_submit = None
        svc_to._DISK_POLL_INTERVAL = 0.02
        drv_to.next_inspect_conv['*'] = {'ok': True, 'busy': True, 'needs_login': False, 'needs_approval': False, 'last_reply': ''}
        r_task_to = svc_to.run_task('Task timeout URL check', cwd=str(self.proj), new_chat=True, timeout=0.1, cancel_event=threading.Event())
        self.assertEqual(r_task_to['status'], 'timed_out')
        self.assertIn(r_task_to['conversation_url'], r_task_to['error_message'])
        self.assertIn('dock_task_timeout', r_task_to['error_message'])

    def test_invalid_config_blocks_info_run_and_clean(self):
        (self.state / 'config.json').write_text('{broken json!!!', encoding='utf-8')
        svc_err = dock_mod.GeminiDockService(db=self.db, driver=self.driver)
        for name, res in (
            ('dock_info', svc_err.dock_info()),
            ('run_task', svc_err.run_task('Hello', cwd=str(self.proj))),
        ):
            self.assertFalse(res['ok'], f'{name} must fail closed on _config_error')
            self.assertEqual(res['error_code'], 'config_error', f'{name} wrong error_code')
            self.assertIn('state/config.json', res['error_message'], f'{name} missing config.json hint')

        clean_err = io.StringIO()
        with (
            mock.patch.object(db_mod.BusDB, 'prune', side_effect=AssertionError('prune must not run on _config_error')),
            mock.patch('sys.stderr', clean_err),
        ):
            rc_clean = cli.main(['clean'])
        self.assertEqual(rc_clean, 1)
        self.assertIn('state/config.json', clean_err.getvalue())

    def test_a6_05_combined_cancel_event_wakes_on_secondary_only(self):
        primary = threading.Event()
        secondary = threading.Event()
        combined = dock_mod._CombinedCancelEvent(primary, secondary)
        self.assertFalse(combined.wait(0.01))
        self.assertFalse(combined.is_set())

        def trigger():
            time.sleep(0.02)
            secondary.set()

        t = threading.Thread(target=trigger, daemon=True)
        t.start()
        try:
            t0 = time.monotonic()
            self.assertTrue(combined.wait(2.0))
            self.assertLess(time.monotonic() - t0, 1.0)
        finally:
            t.join(timeout=2.0)
        self.assertFalse(primary.is_set())
        self.assertTrue(combined.is_set())

    def test_a6_05_handoff_prepare_failed_and_cross_process_lock_queued_cancel(self):
        # 1. Handoff preparation OSError returns structured handoff_prepare_failed.
        with mock.patch.object(dock_mod, 'add_git_exclude', side_effect=OSError('disk full')):
            res_prep = self.svc.run_task('prep fail', cwd=str(self.proj), new_chat=True)
        self.assertFalse(res_prep['ok'])
        self.assertEqual((res_prep['status'], res_prep['error_code']), ('failed', 'handoff_prepare_failed'))
        self.assertIn('disk full', res_prep['error_message'])

        # 2. Cancelling while queued on _acquire_cross_process_lock aborts cleanly without invoking driver.
        other_svc = dock_mod.GeminiDockService(db=self.db, driver=self.driver, cfg=self.cfg)
        cancel_ev = threading.Event()
        orig_lock = dock_mod.single_instance_lock
        busy_seen = threading.Event()

        @contextmanager
        def cancel_on_busy(path, *args, **kwargs):
            try:
                with orig_lock(path, *args, **kwargs):
                    yield
            except cfg_mod.BusBusy:
                busy_seen.set()
                cancel_ev.set()
                raise

        with (
            orig_lock(self.svc._dock_lock_path()),
            mock.patch.object(dock_mod, 'single_instance_lock', side_effect=cancel_on_busy),
        ):
            res_q = other_svc.run_task('queued xproc cancel', cwd=str(self.proj), new_chat=True, cancel_event=cancel_ev)
        self.assertTrue(busy_seen.is_set())
        self.assertFalse(res_q['ok'])
        self.assertEqual((res_q['status'], res_q['error_code']), ('cancelled', 'cancelled'))
        self.assertFalse(self.driver.calls)

    def test_f17_pre_submit_base_exception_marks_interrupted_stop_confirmed(self):
        first = self.svc.run_task('seed session', cwd=str(self.proj), new_chat=True)
        self.assertTrue(first['ok'], first)
        self.driver.stop_conv_calls.clear()

        for label, invoke in (
            ('new_chat', lambda on_created: self.svc.run_task('pre-submit', cwd=str(self.proj), new_chat=True, on_task_created=on_created)),
            ('followup', lambda on_created: self.svc.followup(first['session_id'], 'pre-submit followup', on_task_created=on_created)),
        ):
            with self.subTest(case=label):
                created: list[str] = []
                with (
                    mock.patch.object(self.driver, 'ensure_running', side_effect=KeyboardInterrupt),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    invoke(created.append)
                tid, = created
                row = self.db.get_dock_task(tid)
                self.assertEqual((row['status'], row['error_code']), ('interrupted', 'interrupted_stopped'))
                self.assertTrue(row['finished_at'])
                status = self.svc.get_task_status(tid)
                self.assertTrue(status['stop_confirmed'])
                cancel = self.svc.cancel_task(tid)
                self.assertEqual((cancel['ok'], cancel['cancelled'], cancel['stop_confirmed'], cancel['status']),
                                 (True, False, True, 'interrupted'))
                self.assertFalse(self.svc._find_busy_session_task(row['session_id']))
        self.assertEqual(self.driver.stop_conv_calls, [])

    def test_f18_finish_task_reconciles_reaped_result_file_only(self):
        # 1. Validated result.md survives a concurrent stale_lease_expired reap right before commit.
        self.driver.on_fast_submit = lambda rec: rec['result_path'].write_text('VALIDATED_AFTER_REAP\nDONE\n', encoding='utf-8')
        other_db = self.enterContext(db_mod.BusDB(self.db.path))
        orig_commit = self.svc._commit_reply
        reaped = [False]

        def reap_before_commit(task_id, **kwargs):
            if not reaped[0] and not kwargs.get('reconcile'):
                reaped[0] = True
                other_db.update_dock_task(task_id, heartbeat_at='2000-01-01T00:00:00+00:00')
                other_db.reap_stale_dock_tasks()
                self.assertEqual(other_db.get_dock_task(task_id)['error_code'], 'stale_lease_expired')
            return orig_commit(task_id, **kwargs)

        with mock.patch.object(self.svc, '_commit_reply', side_effect=reap_before_commit):
            res = self.svc.run_task('reaped race', cwd=str(self.proj), new_chat=True)
        self.assertTrue(reaped[0])
        self.assertTrue(res['ok'], res)
        self.assertEqual((res['status'], res['reply_source'], res['reply_text'], res['turns']),
                         ('completed', 'result_file', 'VALIDATED_AFTER_REAP\nDONE', 1))
        self.assertEqual(self.db.get_dock_task(res['task_id'])['status'], 'completed')

        # 2. owner_exited reaped row also reconciles for result_file, while UIA and confirmed stops never overwrite.
        for label, status_in, code_in, fin_in, source, expected_status, expected_turns in (
            ('owner_exited_file', 'interrupted', 'owner_exited', cfg_mod.utc_now(), 'result_file', 'completed', 1),
            ('stale_uia', 'interrupted', 'stale_lease_expired', cfg_mod.utc_now(), 'uia', 'interrupted', 0),
            ('interrupted_stopped_file', 'interrupted', 'interrupted_stopped', cfg_mod.utc_now(), 'result_file', 'interrupted', 0),
            ('confirmed_cancelled_file', 'cancelled', 'cancelled', cfg_mod.utc_now(), 'result_file', 'cancelled', 0),
        ):
            with self.subTest(case=label):
                sid = f'sess_f18_{label}'
                tid = f'task_f18_{label}'
                sess = self.db.create_dock_session(dict(session_id=sid, cwd=str(self.proj), conversation_id=tid))
                self.db.create_dock_task(dict(
                    task_id=tid, session_id=sid, status=status_in, error_code=code_in, finished_at=fin_in,
                ))
                out = self.svc._finish_task(
                    task_id=tid, session=dict(sess), status='completed', reply_text='RECONCILED_OK',
                    reply_source=source, increment_turn=True, cwd=self.proj,
                )
                self.assertEqual(out['status'], expected_status)
                self.assertEqual(self.db.get_dock_session(sid)['turns'], expected_turns)

    def test_f24_inspect_result_tail_allows_wof_and_rejects_junction(self):
        # 1. Non-surrogate reparse point (e.g., CompactOS/WOF) is allowed by _inspect_result_tail.
        path = self.proj / 'wof_result.md'
        path.write_text('VALID_WOF_REPLY\nDONE\n', encoding='utf-8')
        real_stat = path.lstat()
        wof_stat = mock.Mock(
            st_mode=real_stat.st_mode,
            st_size=real_stat.st_size,
            st_mtime_ns=real_stat.st_mtime_ns,
            st_ino=real_stat.st_ino,
            st_dev=real_stat.st_dev,
            st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
            st_reparse_tag=0x80000017,
        )
        orig_lstat = Path.lstat
        with mock.patch.object(Path, 'lstat', lambda p: wof_stat if p == path else orig_lstat(p)):
            size, capped, has_done = dock_mod._inspect_result_tail(path, root_dir=self.proj)
        self.assertEqual((size, capped, has_done), (real_stat.st_size, False, True))

        # 2. Real name-surrogate reparse point (directory junction) is rejected.
        target = self.tmp / 'f24_junc_target'
        target.mkdir()
        junc = self.proj / 'junc_result.md'
        self._mk_junction(junc, target)
        self.assertEqual(dock_mod._inspect_result_tail(junc, root_dir=self.proj), (0, False, False))

    def test_oversized_result_surfaces_file_truncated_and_false_has_done(self):
        oversized = self.proj / 'big_result.md'
        oversized.write_bytes(b'x' * dock_mod.MAX_RESULT_BYTES + b'\nDONE\n')
        size, capped, has_done = dock_mod._inspect_result_tail(oversized, root_dir=self.proj, check_done=True)
        self.assertEqual((size, capped, has_done), (oversized.stat().st_size, True, False))

        # Active running task with oversized result.md -> file_truncated=True, omits result_bytes & result_has_done.
        self.db.create_dock_session({'session_id': 's_big', 'cwd': str(self.proj)})
        self.db.create_dock_task({
            'task_id': 't_big_run', 'session_id': 's_big', 'status': 'running',
            'cwd': str(self.proj), 'result_path': str(oversized),
            'owner_pid': os.getpid(), 'owner_token': self.svc._owner_token, 'heartbeat_at': cfg_mod.utc_now(),
        })
        st_run = self.svc.get_task_status('t_big_run')
        self.assertEqual(st_run['status'], 'running')
        self.assertIs(st_run.get('file_truncated'), True)
        self.assertNotIn('result_bytes', st_run)
        self.assertNotIn('result_has_done', st_run)

        # Non-completed terminal task with oversized result.md (even ending in DONE) ->
        # file_truncated=True, result_has_done=False, no result_bytes, never reconciles to completed.
        for status, err_code in (('timed_out', 'timed_out'), ('failed', 'result_too_large'), ('cancelled', 'cancelled')):
            tid = f't_big_{status}'
            self.db.create_dock_task({
                'task_id': tid, 'session_id': 's_big', 'status': status, 'error_code': err_code,
                'cwd': str(self.proj), 'result_path': str(oversized), 'finished_at': cfg_mod.utc_now(),
            })
            st = self.svc.get_task_status(tid)
            self.assertEqual(st['status'], status)
            self.assertIs(st.get('file_truncated'), True)
            self.assertIs(st.get('result_has_done'), False)
            self.assertNotIn('result_bytes', st)

        # Completed task never attaches file_truncated / result_bytes / result_has_done.
        self.db.create_dock_task({
            'task_id': 't_big_done', 'session_id': 's_big', 'status': 'completed',
            'cwd': str(self.proj), 'result_path': str(oversized), 'finished_at': cfg_mod.utc_now(),
        })
        st_done = self.svc.get_task_status('t_big_done')
        for key in ('file_truncated', 'result_bytes', 'result_has_done'):
            self.assertNotIn(key, st_done)

    def test_host_commands_false_skips_worker_watch_and_command_instructions(self):
        svc = dock_mod.GeminiDockService(driver=self.driver, db=self.db, cfg=None)
        with (
            mock.patch.object(dock_mod, 'load_config', return_value=self.cfg),
            mock.patch.object(dock_mod, 'ensure_bus_worker_running', side_effect=AssertionError('worker must not start')),
            mock.patch.object(svc, '_ensure_project_watched', side_effect=AssertionError('watch must not attach')),
        ):
            res = svc.run_task('Audit only', cwd=str(self.proj), host_commands=False)
        self.assertTrue(res['ok'], res)
        self.assertIs(res['host_commands'], False)
        prompt_text = Path(res['prompt_path']).read_text(encoding='utf-8')
        outbound_text = self.driver.fast_submits[-1]['text']
        for body in (prompt_text, outbound_text):
            self.assertIn('Host commands are DISABLED', body)
            self.assertNotIn('<unique_id>.json', body)
            self.assertIn('DONE', body)
            self.assertNotIn('draft.md', body)

    def test_request_id_idempotent_replay_conflict_and_race_cleanup(self):
        self.driver.on_fast_submit = None
        self.addCleanup(self.svc.cancel_task)
        first = self.svc.run_task('idempotent task', cwd=str(self.proj), wait=False, request_id='req-alpha')
        self.assertEqual(first['status'], 'running')
        self.assertEqual(first['request_id'], 'req-alpha')
        # Replaying identical params while still running returns the same task instead of session_busy / duplicate chat.
        replay_running = self.svc.run_task('idempotent task', cwd=str(self.proj), wait=False, request_id='req-alpha')
        self.assertTrue(replay_running['idempotent_replay'])
        self.assertEqual(replay_running['task_id'], first['task_id'])
        self.assertEqual(len(self.driver.fast_submits), 1)
        # Reusing request_id with different prompt or host_commands returns request_id_conflict.
        conflict = self.svc.run_task('different task', cwd=str(self.proj), wait=False, request_id='req-alpha')
        self.assertFalse(conflict['ok'])
        self.assertEqual(conflict['error_code'], 'request_id_conflict')
        self.assertEqual(conflict['existing_task_id'], first['task_id'])
        # Complete task and verify replay returns completed status without resubmitting.
        Path(first['result_path']).write_bytes(b'IDEMPOTENT_DONE\nDONE\n')
        self.svc.join_watchers(timeout=3)
        replay_done = self.svc.run_task('idempotent task', cwd=str(self.proj), wait=False, request_id='req-alpha')
        self.assertTrue(replay_done['idempotent_replay'])
        self.assertEqual((replay_done['status'], replay_done['reply_text']), ('completed', 'IDEMPOTENT_DONE\nDONE'))
        self.assertEqual(len(self.driver.fast_submits), 1)
        # Concurrent race: pre-check misses, DB unique index raises IntegrityError -> cleans orphan session and replays.
        sessions_before = self.db.list_dock_sessions()['count'] if isinstance(self.db.list_dock_sessions(), dict) else len(self.db.list_dock_sessions())
        with mock.patch.object(self.svc, '_replay_request_id', side_effect=[None, self.svc._replay_request_id('req-alpha', self.db.get_dock_task(first['task_id'])['request_sha'])]):
            raced = self.svc.run_task('idempotent task', cwd=str(self.proj), wait=False, request_id='req-alpha')
        self.assertTrue(raced['idempotent_replay'])
        self.assertEqual(raced['task_id'], first['task_id'])
        self.assertEqual(len(self.db.list_dock_sessions()), sessions_before)
        # Invalid request_id rejected cleanly.
        self.assertEqual(self.svc.run_task('x', cwd=str(self.proj), request_id='   ')['error_code'], 'invalid_request_id')
        self.assertEqual(self.svc.run_task('x', cwd=str(self.proj), request_id='a' * 129)['error_code'], 'invalid_request_id')

    def test_wait_task_status_long_poll_wakes_on_completion_and_cancel_preserves_task(self):
        self.driver.on_fast_submit = None
        self.addCleanup(self.svc.cancel_task)
        running = self.svc.run_task('long poll task', cwd=str(self.proj), wait=False, timeout=30.0)
        tid = running['task_id']
        self.assertTrue(running['ok'])
        self.assertEqual(running['status'], 'running')

        # 1. Expiring wait_seconds returns live running status without cancelling the task.
        mid = self.svc.wait_task_status(tid, wait_seconds=0.05)
        self.assertTrue(mid['found'] and mid['ok'])
        self.assertEqual(mid['status'], 'running')
        self.assertFalse(self.driver.stop_conv_calls)

        # 2. Cancelling wait_task_status via cancel_event stops ONLY waiting; task stays running.
        read_cancel = threading.Event()
        timer = threading.Timer(0.05, read_cancel.set)
        timer.start()
        try:
            unblocked = self.svc.wait_task_status(tid, wait_seconds=5.0, cancel_event=read_cancel)
        finally:
            timer.cancel()
        self.assertEqual(unblocked['status'], 'running')
        self.assertFalse(self.driver.stop_conv_calls)

        # 3. Writing result.md with standalone DONE wakes wait_task_status immediately.
        def write_late():
            time.sleep(0.08)
            Path(running['result_path']).write_bytes(b'LATE_RESULT_OK\nDONE\n')

        writer = threading.Thread(target=write_late, daemon=True)
        writer.start()
        try:
            done = self.svc.wait_task_status(tid, wait_seconds=5.0)
        finally:
            writer.join(2.0)
        self.assertEqual((done['status'], done['reply_text']), ('completed', 'LATE_RESULT_OK\nDONE'))
        self.assertFalse(self.driver.stop_conv_calls)

    def test_single_file_done_marker_progress_and_idle_auto_nudge(self):
        from gemini_bus import cli as cli_mod

        # 1. DONE marker boundary helper: accepts standalone DONE variants, rejects mid-line/truncated DONE.
        self.assertTrue(dock_mod._has_done_marker('body\nDONE\n'))
        self.assertTrue(dock_mod._has_done_marker('body\r\n**DONE**  '))
        self.assertTrue(dock_mod._has_done_marker('body\n`DONE`'))
        self.assertTrue(dock_mod._has_done_marker('DONE', truncated_prefix=False))
        self.assertFalse(dock_mod._has_done_marker('DONE', truncated_prefix=True))
        self.assertFalse(dock_mod._has_done_marker('body\nNOT_DONE\n'))
        self.assertFalse(dock_mod._has_done_marker('body\nDONE.\n'))

        # 2. Incremental writes to result.md without DONE stay running and surface O(1) result_bytes only
        #    (omitting result_has_done while active so callers never race the stability window).
        self.driver.on_fast_submit = None
        self.addCleanup(self.svc.cancel_task)
        running = self.svc.run_task('long review', cwd=str(self.proj), wait=False, timeout=30.0)
        result_path = Path(running['result_path'])
        result_path.write_text('partial finding 1\n', encoding='utf-8')
        time.sleep(0.25)
        st = self.svc.get_task_status(running['task_id'])
        self.assertEqual(st['status'], 'running')
        self.assertEqual(st['result_bytes'], result_path.stat().st_size)
        self.assertNotIn('result_has_done', st)
        self.assertNotIn('draft_path', st)
        # Appending standalone DONE completes cleanly.
        result_path.write_text('partial finding 1\nfinding 2\nDONE\n', encoding='utf-8')
        self.svc.join_watchers(timeout=3)
        done = self.svc.get_task_status(running['task_id'])
        self.assertEqual(done['status'], 'completed')
        self.assertEqual(done['reply_text'], 'partial finding 1\nfinding 2\nDONE')
        self.assertNotIn('result_bytes', done)

        # 3. Idle auto-nudge: partial result.md + idle Gemini triggers up to 2 nudges, then fails missing_done_marker
        #    (and late DONE reconciles missing_done_marker -> completed).
        PollClock(self)
        driver = FakeFastSubmitDriver()
        driver.mounted = True
        driver.on_fast_submit = lambda rec: (
            rec['result_path'].write_text('partial without done\n', encoding='utf-8')
            if rec['result_path'] and not rec['result_path'].exists() else None
        )
        driver.next_inspect_conv['*'] = {'ok': True, 'busy': False, 'has_response_actions': True, 'last_reply': 'chat'}
        svc = dock_mod.GeminiDockService(db=self.db, driver=driver, cfg=self.cfg)
        svc._DISK_POLL_INTERVAL = 15.0
        svc._MOUNTED_HEALTH_CHECK_AFTER = 15.0
        svc._MOUNTED_HEALTH_RECHECK_INTERVAL = 15.0
        failed = svc.run_task('forget done', cwd=str(self.proj), wait=True, timeout=500.0, cancel_event=threading.Event())
        self.assertEqual((failed['status'], failed['error_code']), ('failed', 'missing_done_marker'))
        self.assertIs(failed.get('result_has_done'), False)
        self.assertGreater(failed.get('result_bytes', 0), 0)
        self.assertFalse(cli_mod._dock_snapshot_final(failed))
        # Initial submit + 2 automatic continue nudges = 3 fast_submits total.
        self.assertEqual(len(driver.fast_submits), 3)
        self.assertTrue(driver.fast_submits[1]['text'].startswith('[Continue] '))
        self.assertTrue(driver.fast_submits[2]['text'].startswith('[Continue] '))
        events = [json.loads(ln)['event'] for ln in Path(failed['event_log_path']).read_text(encoding='utf-8').splitlines()]
        self.assertEqual(events.count('continue_nudge'), 2)
        # Appending DONE afterward auto-reconciles missing_done_marker -> completed!
        Path(failed['result_path']).write_text('partial without done\nDONE\n', encoding='utf-8')
        reconciled = svc.get_task_status(failed['task_id'])
        self.assertTrue(reconciled['ok'])
        self.assertEqual(reconciled['status'], 'completed')
        self.assertIs(reconciled.get('reconciled'), True)
        self.assertEqual(reconciled['reply_text'], 'partial without done\nDONE')
        self.assertNotIn('reconciled', svc.get_task_status(failed['task_id']))

        # 4. Idle auto-nudge succeeds when Gemini appends DONE on nudge #1.
        driver2 = FakeFastSubmitDriver()
        driver2.mounted = True
        target_path_holder: list[Path] = []

        def on_sub2(rec):
            if len(driver2.fast_submits) == 1:
                target_path_holder.append(rec['result_path'])
                rec['result_path'].write_text('part 1\n', encoding='utf-8')
            else:
                target_path_holder[0].write_text('part 1\npart 2\nDONE\n', encoding='utf-8')

        driver2.on_fast_submit = on_sub2
        driver2.next_inspect_conv['*'] = {'ok': True, 'busy': False, 'has_response_actions': True, 'last_reply': 'chat'}
        svc2 = dock_mod.GeminiDockService(db=self.db, driver=driver2, cfg=self.cfg)
        svc2._DISK_POLL_INTERVAL = 15.0
        svc2._MOUNTED_HEALTH_CHECK_AFTER = 15.0
        svc2._MOUNTED_HEALTH_RECHECK_INTERVAL = 15.0
        nudged_ok = svc2.run_task('nudge recover', cwd=str(self.proj), wait=True, timeout=500.0, cancel_event=threading.Event())
        self.assertTrue(nudged_ok['ok'], nudged_ok)
        self.assertEqual((nudged_ok['status'], nudged_ok['reply_text']), ('completed', 'part 1\npart 2\nDONE'))
        self.assertEqual(len(driver2.fast_submits), 2)

        # 5. Expiring while partial result.md lacks DONE must time out (never fall back to UIA chat reply).
        driver3 = FakeFastSubmitDriver()
        driver3.mounted = True
        driver3.on_fast_submit = lambda rec: rec['result_path'].write_text('half written\n', encoding='utf-8')
        driver3.next_inspect_conv['*'] = {'ok': True, 'busy': False, 'has_response_actions': True, 'last_reply': 'chat fallback'}
        svc3 = dock_mod.GeminiDockService(db=self.db, driver=driver3, cfg=self.cfg)
        svc3._DISK_POLL_INTERVAL = 5.0
        svc3._MOUNTED_HEALTH_CHECK_AFTER = 60.0
        timed = svc3.run_task('partial timeout', cwd=str(self.proj), wait=True, timeout=20.0, cancel_event=threading.Event())
        self.assertEqual((timed['status'], timed['error_code']), ('timed_out', 'timed_out'))
        self.assertEqual(timed.get('result_has_done'), False)
        self.assertGreater(timed.get('result_bytes', 0), 0)

        # 6. Byte growth between nudges resets no-progress budget up to _MAX_TOTAL_NUDGES (8).
        driver4 = FakeFastSubmitDriver()
        driver4.mounted = True
        holder4: list[Path] = []

        def on_sub4(rec):
            n = len(driver4.fast_submits)
            if n == 1:
                holder4.append(rec['result_path'])
                rec['result_path'].write_text('chapter 1\n', encoding='utf-8')
            else:
                prev = holder4[0].read_text(encoding='utf-8')
                holder4[0].write_text(f'{prev}chapter {n}\n', encoding='utf-8')

        driver4.on_fast_submit = on_sub4
        driver4.next_inspect_conv['*'] = {'ok': True, 'busy': False, 'has_response_actions': True, 'last_reply': 'chat'}
        svc4 = dock_mod.GeminiDockService(db=self.db, driver=driver4, cfg=self.cfg)
        svc4._DISK_POLL_INTERVAL = 15.0
        svc4._MOUNTED_HEALTH_CHECK_AFTER = 15.0
        svc4._MOUNTED_HEALTH_RECHECK_INTERVAL = 15.0
        capped = svc4.run_task('growing chapters', cwd=str(self.proj), wait=True, timeout=2000.0, cancel_event=threading.Event())
        self.assertEqual((capped['status'], capped['error_code']), ('failed', 'missing_done_marker'))
        # 1 initial submit + 8 nudges (each followed by byte growth resetting no_progress) = 9 fast_submits total.
        self.assertEqual(len(driver4.fast_submits), 9)

    def test_active_progress_extends_deadline_up_to_max_timeout(self):
        clock = PollClock(self)
        cfg_cap = dict(self.cfg, max_timeout=150.0)

        # 1. Active result.md byte growth near deadline extends deadline until DONE arrives (within max_timeout).
        drv1 = FakeFastSubmitDriver()
        drv1.mounted = True
        path_holder: list[Path] = []
        drv1.on_fast_submit = lambda rec: path_holder.append(rec['result_path'])
        drv1.next_inspect_conv['*'] = {'ok': True, 'busy': True}
        svc1 = dock_mod.GeminiDockService(db=self.db, driver=drv1, cfg=cfg_cap)
        svc1._DISK_POLL_INTERVAL = 10.0
        svc1._MOUNTED_HEALTH_CHECK_AFTER = 200.0
        orig_wait = clock.wait

        def write_progress(seconds):
            ret = orig_wait(seconds)
            elapsed = clock.now - 100.0
            if path_holder:
                if elapsed == 40.0:
                    path_holder[0].write_text('chunk 1\n', encoding='utf-8')
                elif elapsed == 80.0:
                    path_holder[0].write_text('chunk 1\nchunk 2\n', encoding='utf-8')
                elif elapsed == 100.0:
                    path_holder[0].write_text('chunk 1\nchunk 2\nDONE\n', encoding='utf-8')
            return ret

        with mock.patch.object(dock_mod._CombinedCancelEvent, 'wait', side_effect=write_progress):
            res1 = svc1.run_task('long active write', cwd=str(self.proj), wait=True, timeout=60.0, cancel_event=threading.Event())
        self.assertTrue(res1['ok'], res1)
        self.assertEqual(res1['reply_text'], 'chunk 1\nchunk 2\nDONE')
        events = [json.loads(ln)['event'] for ln in Path(res1['event_log_path']).read_text(encoding='utf-8').splitlines()]
        self.assertIn('deadline_extended', events)

        # 2. Continuous growth still obeys max_timeout ceiling (never extends infinitely).
        clock.now = 100.0
        drv2 = FakeFastSubmitDriver()
        drv2.mounted = True
        holder2: list[Path] = []
        drv2.on_fast_submit = lambda rec: holder2.append(rec['result_path'])
        drv2.next_inspect_conv['*'] = {'ok': True, 'busy': True}
        svc2 = dock_mod.GeminiDockService(db=self.db, driver=drv2, cfg=cfg_cap)
        svc2._DISK_POLL_INTERVAL = 10.0
        svc2._MOUNTED_HEALTH_CHECK_AFTER = 500.0
        step_n = [0]

        def endless_growth(seconds):
            ret = orig_wait(seconds)
            step_n[0] += 1
            if holder2:
                holder2[0].write_text('x' * (step_n[0] * 10) + '\n', encoding='utf-8')
            return ret

        with mock.patch.object(dock_mod._CombinedCancelEvent, 'wait', side_effect=endless_growth):
            res2 = svc2.run_task('bounded cap', cwd=str(self.proj), wait=True, timeout=60.0, cancel_event=threading.Event())
        self.assertEqual((res2['status'], res2['error_code']), ('timed_out', 'timed_out'))
        self.assertAlmostEqual(clock.now - 100.0, 150.0, delta=15.0)
        self.assertIn('150.0', res2['error_message'])

        # 3. Partial result.md + fresh .gemini-bus/out/ receipt grants at most one receipt-only extension
        # so a sibling task spamming receipts cannot extend a stalled task up to max_timeout.
        clock.now = 100.0
        drv3 = FakeFastSubmitDriver()
        drv3.mounted = True
        holder3: list[Path] = []
        drv3.on_fast_submit = lambda rec: holder3.append(rec['result_path'])
        drv3.next_inspect_conv['*'] = {'ok': True, 'busy': True}
        svc3 = dock_mod.GeminiDockService(db=self.db, driver=drv3, cfg=cfg_cap)
        svc3._DISK_POLL_INTERVAL = 10.0
        svc3._MOUNTED_HEALTH_CHECK_AFTER = 500.0
        wall = time.time_ns()
        wrote_initial = [False]

        def receipt_only_wait(seconds):
            ret = orig_wait(seconds)
            if holder3 and not wrote_initial[0]:
                wrote_initial[0] = True
                holder3[0].write_text('initial partial draft\n', encoding='utf-8')
            return ret

        def advancing_receipt(_channel):
            return wall + int(clock.now - 100.0)

        with (
            mock.patch.object(dock_mod, '_latest_receipt_mtime', side_effect=advancing_receipt),
            mock.patch.object(dock_mod._CombinedCancelEvent, 'wait', side_effect=receipt_only_wait),
        ):
            res3 = svc3.run_task('receipt bounded', cwd=str(self.proj), wait=True, timeout=60.0, cancel_event=threading.Event())
        self.assertEqual((res3['status'], res3['error_code']), ('timed_out', 'timed_out'))
        self.assertAlmostEqual(clock.now - 100.0, 120.0, delta=15.0)
        events3 = [json.loads(line) for line in Path(res3['event_log_path']).read_text(encoding='utf-8').splitlines() if line.strip()]
        ext_events = [e for e in events3 if e['event'] == 'deadline_extended']
        self.assertEqual(len(ext_events), 1)
        self.assertEqual(ext_events[0].get('reason'), 'host_receipt')

    def test_recursion_guard_blocks_run_task_and_followup(self):
        with mock.patch.dict(os.environ, {cfg_mod.ENV_IN_HOST_COMMAND: '1'}, clear=False):
            res = self.svc.run_task('nested', cwd=str(self.proj))
        self.assertFalse(res['ok'])
        self.assertEqual(res['error_code'], 'recursion_blocked')

        bus_dir = self.proj / cfg_mod.CHANNEL_SUBDIR
        bus_dir.mkdir(exist_ok=True)
        res_dir = self.svc.run_task('in bus dir', cwd=str(bus_dir))
        self.assertFalse(res_dir['ok'])
        self.assertEqual(res_dir['error_code'], 'recursion_blocked')

    def test_ambiguous_send_failure_persists_event_log_and_reconciles_late_result(self):
        from gemini_bus import cli as cli_mod

        # 1. Ambiguous post-send failure persists ambiguous=1 + send_invoked_at and reconciles late result.md.
        def ambiguous_submit(*args, **kwargs):
            return {
                'ok': False, 'error': 'send_not_confirmed', 'message': '无法确认消息是否已发送。',
                'submitted': False, 'ambiguous': True, 'send_invoked_at': cfg_mod.utc_now(),
                'conversation_id': '', 'url': '', 'borrow_seconds': 0.2,
            }

        with mock.patch.object(self.driver, 'fast_submit_task', side_effect=ambiguous_submit):
            failed = self.svc.run_task('ambiguous prompt SECRET_TOKEN', cwd=str(self.proj), wait=True, timeout=5.0)
        self.assertFalse(failed['ok'])
        self.assertEqual((failed['status'], failed['error_code']), ('failed', 'send_not_confirmed'))
        self.assertIs(failed.get('ambiguous'), True)
        self.assertTrue(failed.get('send_invoked_at'))
        self.assertTrue(failed.get('event_log_path'))
        self.assertFalse(cli_mod._dock_snapshot_final(failed))

        st = self.svc.get_task_status(failed['task_id'])
        self.assertEqual(st['status'], 'failed')
        self.assertIs(st.get('ambiguous'), True)
        self.assertEqual(st.get('send_invoked_at'), failed['send_invoked_at'])
        self.assertEqual(st.get('event_log_path'), failed['event_log_path'])

        # Late result.md reconciles ambiguous failure to completed and clears ambiguous.
        Path(failed['result_path']).write_bytes(b'LATE_AMBIGUOUS_SUCCESS\nDONE\n')
        recovered = self.svc.get_task_status(failed['task_id'])
        self.assertTrue(recovered['ok'])
        self.assertEqual((recovered['status'], recovered['reply_source']), ('completed', 'result_file'))
        self.assertNotIn('ambiguous', recovered)
        self.assertEqual(recovered['reply_text'], 'LATE_AMBIGUOUS_SUCCESS\nDONE')

        # Event log contains structured lifecycle events without prompt/reply text leakage.
        log_text = Path(failed['event_log_path']).read_text(encoding='utf-8')
        self.assertNotIn('SECRET_TOKEN', log_text)
        self.assertNotIn('LATE_AMBIGUOUS_SUCCESS', log_text)
        events = [json.loads(line)['event'] for line in log_text.splitlines() if line.strip()]
        self.assertEqual(events, ['task_created', 'dispatch_started', 'submit_finished', 'task_finished', 'reconciled'])

        # 2. Definite pre-send failure (ambiguous=False) does NOT reconcile late result.md.
        def presend_fail(*args, **kwargs):
            return {
                'ok': False, 'error': 'send_invoke_failed', 'message': '无法点击发送按钮。',
                'submitted': False, 'ambiguous': False, 'send_invoked_at': cfg_mod.utc_now(),
                'conversation_id': '', 'url': '', 'borrow_seconds': 0.1,
            }

        with mock.patch.object(self.driver, 'fast_submit_task', side_effect=presend_fail):
            pre_fail = self.svc.run_task('presend fail', cwd=str(self.proj), wait=True, timeout=5.0)
        self.assertNotIn('ambiguous', pre_fail)
        self.assertTrue(cli_mod._dock_snapshot_final(pre_fail))
        Path(pre_fail['result_path']).write_bytes(b'SHOULD_NOT_RECONCILE\nDONE\n')
        self.assertEqual(self.svc.get_task_status(pre_fail['task_id'])['status'], 'failed')

    def test_extract_task_title_and_opening_prompt_header(self):
        # 1. Title extraction strips markdown, Goal/Task prefixes, fenced code, control chars, and caps at 60 chars.
        self.assertEqual(
            dock_mod.extract_task_title('```python\nignored()\n```\n\n## **Goal: Check parser   empty input**\nBody'),
            'Check parser empty input',
        )
        self.assertEqual(dock_mod.extract_task_title('任务：审计回测引擎\n细节'), '审计回测引擎')
        self.assertEqual(dock_mod.extract_task_title('```\nonly code\n```'), '')
        long_title = dock_mod.extract_task_title('A' * 80)
        self.assertEqual(len(long_title), 60)

        # 2. Fresh conversation prefixes "Task: <title>" (inline and pointer) and stores clean session title.
        first = self.svc.run_task('# Task: Audit parser edge cases\nRead src/parser.py.', cwd=str(self.proj))
        self.assertTrue(first['ok'])
        self.assertTrue(self.driver.fast_submits[-1]['text'].startswith('Task: Audit parser edge cases\n'))
        self.assertEqual(self.db.get_dock_session(first['session_id'])['title'], 'Audit parser edge cases')

        # 3. Follow-up prefixes "[Follow-up]" instead of repeating "Task: ...".
        fu = self.svc.followup(first['session_id'], 'Check error paths too.')
        self.assertTrue(fu['ok'])
        self.assertTrue(self.driver.fast_submits[-1]['text'].startswith('[Follow-up] '))

        # 4. Empty-title brief (code-only) falls back to task_id for both header and session title.
        code_only = self.svc.run_task('```text\nhello\n```', cwd=str(self.proj))
        self.assertTrue(code_only['ok'])
        self.assertTrue(self.driver.fast_submits[-1]['text'].startswith(f"Task: {code_only['task_id']}\n"))
        self.assertEqual(self.db.get_dock_session(code_only['session_id'])['title'], code_only['task_id'])


if __name__ == '__main__':
    unittest.main()
