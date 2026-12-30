"""Compiled UIA, Win32 recovery, and service/driver integration regressions."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, contextmanager, nullcontext, suppress
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
import time
from unittest import mock

from gemini_bus import config as cfg, db, dock, dock_uia as uia, dock_uia_win32 as win
from scripts import verify
from tests._helpers import (
    CompiledHelperCase, FakeFastSubmitDriver, IsolatedBusTestCase, PS5, PollClock,
    REAL_STATE_DIR, REPO_ROOT, has_interactive_desktop, init_git_dir, read_json_line,
    seed_bus_db, shared_dummy_gemini_exe,
)


def _open_process_query_handle(pid: int) -> int:
    if os.name != 'nt' or pid <= 0:
        return 0
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    return int(k32.OpenProcess(0x1000, False, pid) or 0)  # PROCESS_QUERY_LIMITED_INFORMATION


def _process_lifetime_seconds(handle: int) -> float:
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL
    c_ft, e_ft, k_ft, u_ft = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    if not k32.GetProcessTimes(handle, ctypes.byref(c_ft), ctypes.byref(e_ft), ctypes.byref(k_ft), ctypes.byref(u_ft)):
        raise ctypes.WinError(ctypes.get_last_error())
    created = (c_ft.dwHighDateTime << 32) | c_ft.dwLowDateTime
    exited = (e_ft.dwHighDateTime << 32) | e_ft.dwLowDateTime
    return (exited - created) / 1e7


def _close_win32_handle(handle: int) -> None:
    if os.name != 'nt' or not handle:
        return
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle(handle)


def _open_process_control_handle(pid: int) -> int:
    if os.name != 'nt' or pid <= 0:
        return 0
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    # PROCESS_TERMINATE | SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    return int(k32.OpenProcess(0x0001 | 0x00100000 | 0x1000, False, pid) or 0)


def _terminate_handle_if_active(handle: int, timeout_ms: int = 5000) -> None:
    """Terminate a process ONLY through an already-held handle while GetExitCodeProcess == STILL_ACTIVE."""
    if os.name != 'nt' or not handle:
        return
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    try:
        code = wintypes.DWORD(0)
        if k32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259:  # STILL_ACTIVE
            k32.TerminateProcess(handle, 1)
            k32.WaitForSingleObject(handle, timeout_ms)
    finally:
        k32.CloseHandle(handle)


class TestCompiledHelper(CompiledHelperCase):
    def test_detached_errors_and_empty_pid_guard(self):
        def run_detached(args):
            return subprocess.run(
                [str(self._shared_helper_exe), *args], stdin=subprocess.DEVNULL,
                capture_output=True, timeout=10, cwd=self.tmp, creationflags=0x8,  # DETACHED_PROCESS
            )

        cases = [([], 'missing_command'), (['open_conv', '!!!not-b64!!!', '999999'], 'uia_unhandled_exception')]
        with ThreadPoolExecutor(max_workers=3) as pool:
            detached_futs = [(args, err, pool.submit(run_detached, args)) for args, err in cases]
            empty_pid_fut = pool.submit(
                self._helper_command, 'primary_cloak', 'end', 0, 0, '--hwnd=12345', error='pid_mismatch',
            )
            for _args, error, fut in detached_futs:
                proc = fut.result(timeout=15)
                self.assertEqual(proc.returncode, 1, (proc.stdout, proc.stderr))
                self.assertNotIn(b'IOException', proc.stdout + proc.stderr)
                data = json.loads(proc.stdout)
                self.assertIs(data['ok'], False)
                self.assertEqual(data['error'], error)
            empty_pid_fut.result(timeout=15)

    def test_send_and_stop_guards_without_desktop(self):
        # Keep the pre-send, keyboard and retry paths covered when WPF probes are skipped.
        helper_src = uia.HELPER_CS.read_text(encoding='utf-8')

        def method(signature):
            start = helper_src.index('static ' + signature + '(')
            return helper_src[start:helper_src.index('\n    }', start)]

        read = method('bool TryReadInputText')
        self.assertIn('TryReadValue(edit, out text)', read)
        self.assertIn('text == "" && !IsQuillBlankEditor(edit)', read)
        self.assertIn('TryReadText(edit, maxChars, out text', read)
        send = method('Dictionary<string, object> CmdSend')
        self.assertIn('RefuseConcurrentDraft(res, written, cleanExpected)', send)
        self.assertIn('ClearUnsentPrompt(cand.Doc, edit, cleanExpected, uncloaked)', send)
        self.assertNotIn('ClearUnsentPrompt(cand.Doc, edit);', send)
        self.assertEqual(method('void NudgeInput').count('TryReadInputText('), 4)
        cleanup = method('bool ClearUnsentPrompt')
        self.assertIn('_cmdSw.ElapsedMilliseconds + 500', cleanup)
        self.assertRegex(cleanup, r'finally\s*\{\s*_cmdBudgetMs = savedBudget;')
        self.assertIn('TryReadInputText(', cleanup)
        self.assertIn('if (clean != expectedCleanText) return false;', cleanup)

        stop = method('Dictionary<string, object> CmdStopGen')
        self.assertLess(stop.index('TryResolveStopConfirmModal('), stop.index('res["stopped"] ='))
        self.assertIn('CheckStopConversation(', stop)
        self.assertIn('attempted |= dispatch', stop)
        self.assertIn('attempted ? "stop_not_confirmed"', stop)
        self.assertNotIn('ReleaseCloakFocusNow()', stop)

    def test_commands_refuse_invalid_targets_without_a_document(self):
        cases = [
            ('open_conv', uia._b64('https://evil.com/app/abc123'), 'invalid_conversation_id'),
            ('open_conv', uia._b64('mini'), 'invalid_conversation_id'),
            ('send', uia._b64('test'), 'invalid_send_args'),
            ('stop_gen', '--conversation=abc123', 'no_main_doc'),
            ('set_model', 'unknown', 'invalid_model'),
            ('set_mode', 'unknown', 'invalid_mode'),
            ('set_folder', uia._b64(''), 'invalid_cwd'),
            ('set_folder', uia._b64(r'E:\Work\Repo'), 'no_main_doc'),
        ]
        with ThreadPoolExecutor(max_workers=len(cases)) as pool:
            futures = [(cmd, arg, pool.submit(self._helper_command, cmd, arg, 999999, error=err))
                       for cmd, arg, err in cases]
            for cmd, arg, fut in futures:
                with self.subTest(command=cmd, arg=arg):
                    fut.result(timeout=20)

    def test_compiled_url_composer_profile_and_lease_rules(self):
        self._mk_junction(self.tmp / 'link', self.bus)
        script = r"""
$type = $__type
$flags = [Reflection.BindingFlags]'Static,NonPublic,Public'
function Invoke-HelperMethod($name, [object[]]$values) {
    $type.GetMethod($name, $flags).Invoke($null, $values)
}
function Read-LeaseStatus($path) {
    (Invoke-HelperMethod TryReadCloakStateStatus @($path, $null)).ToString()
}
$out = @{}
$base = 'https://gemini.google.com'
$out.urls = foreach ($url in @("$base/u/0/app/abc", "$base/u/1/app", "$base/app/",
        'http://gemini.google.com/app/abc', 'https://evil.com/app/abc',
        "https://accounts.google.com/login?continue=$base/app/abc", "$base/app/settings", "$base/app/mini")) {
    @{
        id = Invoke-HelperMethod ExtractConvId @($url)
        bare = Invoke-HelperMethod IsBareAppUrl @($url)
        app = Invoke-HelperMethod IsGeminiAppUrl @($url)
    }
}
$out.labels = foreach ($label in @('自动化测试', '自动保存', 'auto-save', '打开模式选择器，当前模式为“自动”')) {
    Invoke-HelperMethod ParseModelFromLabel @($label)
}
foreach ($field in @('APPROVAL_NAMES', 'HIGH_CONF_APPROVAL_NAMES')) {
    $out[$field] = $type.GetField($field, $flags).GetValue($null)
}
$out.key = (Invoke-HelperMethod MakeKeyLParam @([uint32]0x23, $false)).ToInt64()
$line = 'x' + [char]10 + 'y'
$out.inserted = Invoke-HelperMethod HasSingleInsertedSpace @($line, $line.Insert(2, ' '))
$out.changed = Invoke-HelperMethod HasSingleInsertedSpace @($line, $line.Insert(2, 'a'))
$out.clean = Invoke-HelperMethod CleanText @((' x' + [char]0xfffc + [char]13 + [char]10 + 'y '))
$out.stop = Invoke-HelperMethod IsStopButton @('停止', '')
$out.send = Invoke-HelperMethod IsStopButton @('Send', 'send-button')
$out.input = Invoke-HelperMethod IsMainInput @('', 'ql-editor')
$out.search = Invoke-HelperMethod IsMainInput @('Search', '')
$out.primary = Invoke-HelperMethod IsPrimaryMainWindowMeta @('Chrome_WidgetWin_1','Gemini',820,620,[long]0)
$out.mini = Invoke-HelperMethod IsPrimaryMainWindowMeta @('Chrome_WidgetWin_1','Gemini Mini',820,620,[long]0)
$out.failed = Invoke-HelperMethod InspectionFailed @([Collections.Generic.Dictionary[string,object]]::new(), 'bad tree')
$refused = [Collections.Generic.Dictionary[string,object]]::new()
$out.blocked = Invoke-HelperMethod ComposerBlocked @($out.failed, $refused)
$out.refused = $refused
$out.noDoc = Invoke-HelperMethod InspectDoc @($null, [IntPtr]::Zero)
$cmd = '"C:\A B\Gemini.exe" --user-data-dir="E:\My Profile"'
$out.parts = @(Invoke-HelperMethod SplitCmdLine @($cmd))
$values = [object[]]@($cmd, $null)
$out.found = Invoke-HelperMethod TryExtractUserDataDir $values
$out.dir = $values[1]
$out.norm = Invoke-HelperMethod NormPath @('\\?\UNC\Server\Share\')
$out.paths = foreach ($path in @('\\?\C:\Work\\.\Old/../Repo\', 'C:/Work/../',
        '\\?\UnC\Server\Share\.\Work\\Old/../', 'Work\..\Repo')) {
    Invoke-HelperMethod NormPath @($path)
}
$procs = [Collections.Generic.List[Tuple[int,int,string]]]::new()
$procs.Add([Tuple]::Create(100, 1, $cmd))
$procs.Add([Tuple]::Create(101, 100, 'Gemini.exe --type=renderer'))
$procs.Add([Tuple]::Create(200, 1, 'Gemini.exe --user-data-dir E:\Main'))
$values = [object[]]@($procs, 'E:\Main', $null)
$out.other = @(Invoke-HelperMethod OtherProfilePids $values)
$out.main = @($values[2])
[string]$file = Join-Path $env:TEMP 'lease.json'
[string]$link = Join-Path $env:TEMP 'link'
$out.absent = Read-LeaseStatus $file
[IO.File]::WriteAllText($file, '{}')
$out.ok = Read-LeaseStatus $file
$out.link = Invoke-HelperMethod IsNameSurrogateReparse @($link)
$out.real = Invoke-HelperMethod IsNameSurrogateReparse @($file)
foreach ($share in @('ReadWrite','None')) {
    $writer = [IO.File]::Open($file, 'Open', 'Write', $share)
    try { $out[$share] = Read-LeaseStatus $file } finally { $writer.Dispose() }
}
[IO.File]::WriteAllText($file, '{')
$out.invalid = Read-LeaseStatus $file
ConvertTo-Json -InputObject $out -Depth 6 -Compress
"""
        result = json.loads(self._run_ps_reflection(script))
        self.assertEqual([(u['id'], u['bare'], u['app']) for u in result['urls']],
                         [('abc', False, True)] + [('', True, True)] * 2 + [('', False, False)] * 3
                         + [('', False, True)] * 2)
        self.assertEqual(result['labels'], ['', '', '', 'auto'])
        for field in ('APPROVAL_NAMES', 'HIGH_CONF_APPROVAL_NAMES'):
            self.assertTrue({'允许一次', '仅允许一次'}.issubset(result[field]))
        self.assertTrue(result['key'] & 0x01000000)
        for field in ('inserted', 'stop', 'input', 'primary', 'found', 'link'):
            self.assertIs(result[field], True, field)
        for field in ('changed', 'send', 'search', 'mini', 'real'):
            self.assertIs(result[field], False, field)
        self.assertEqual(result['clean'], 'x\ny')
        self.assertEqual(result['parts'], [r'C:\A B\Gemini.exe', r'--user-data-dir=E:\My Profile'])
        self.assertEqual(result['dir'], r'e:\my profile')
        self.assertEqual(result['norm'], r'\\server\share')
        self.assertEqual(result['paths'], [r'c:\work\repo', 'c:\\', r'\\server\share\work', r'work\..\repo'])
        self.assertCountEqual(result['other'], [100, 101])
        self.assertEqual(result['main'], [200])
        self.assertEqual([result[k] for k in ('absent', 'ok', 'ReadWrite', 'None', 'invalid')],
                         ['NotFound', 'Ok', 'Ok', 'TransientError', 'Invalid'])
        self.assertFalse(result['noDoc']['has_doc'])
        self.assertNotIn('response_truncated', result['noDoc'])
        self.assertTrue(result['blocked'])
        self.assertEqual(result['refused']['uia_error'], 'bad tree')
        failure = result['failed']
        self.assertEqual((failure['ok'], failure['error'], failure['uia_error']), (False, 'uia_inspect_failed', 'bad tree'))
        self.assertFalse({'busy', 'input_has_draft', 'needs_approval'} & failure.keys())

    def test_watchdog_recovers_only_our_dummy_after_owner_exit(self):
        # A6-05: Guard interactive desktop BEFORE copying runtime or spawning owner.
        if not has_interactive_desktop():
            self.skipTest('No interactive input desktop')
        # WMI selects by image name. Run two dummy Python windows under that name
        # and pass ONLY the target HWND and PID in the lease to verify isolation.
        dummy = shared_dummy_gemini_exe()
        path = self.state / 'primary_cloak.json'
        with (
            subprocess.Popen(
                [sys.executable, '-I', '-B', '-c', 'import sys; sys.stdin.buffer.read(1)'],
                cwd=self.tmp, stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
            ) as owner,
            self._dummy_windows(dummy, dummy) as ((child, query), (sibling, sib_query)),
        ):
            before = query()
            sib_before = sib_query()
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_begin = pool.submit(self._helper_command, 'primary_cloak', 'begin', child.pid)
                f_sib = pool.submit(self._helper_command, 'primary_cloak', 'begin', sibling.pid)
                begin = f_begin.result(timeout=15)
                sib_begin = f_sib.result(timeout=15)
            self.assertEqual(begin['hwnd'], before['hwnd'])
            self.assertEqual(sib_begin['hwnd'], sib_before['hwnd'])
            self.assertEqual(sib_query()['alpha'], 0)
            cfg.atomic_write(path, dict(begin, owner_pid=owner.pid, token='lease', state='active', pids=[child.pid]))
            watchdog_pid = win._spawn_detached_win32(
                [str(self._shared_helper_exe), 'primary_cloak', 'watchdog', str(owner.pid), str(path), '20', 'lease'],
                self.state, show_window=0, create_no_window=True,
            )
            # R3-07 (A6-01): Hold an explicit process handle so teardown checks STILL_ACTIVE and never
            # terminates a recycled Windows PID after watchdog exits.
            wd_handle = _open_process_control_handle(watchdog_pid)
            try:
                self.assertTrue(uia._is_pid_alive_win32(watchdog_pid))
                self.assertEqual(query()['alpha'], 0)
                owner.stdin.close()
                self.assertEqual(owner.wait(3), 0)
                self._wait_until(lambda: not uia._is_pid_alive_win32(watchdog_pid), 'watchdog did not exit', 15)
                self.assertFalse(path.exists())
                after = query()
                self.assertEqual((after['alpha'], after['ex_style']), (255, before['ex_style']))
                # Sibling cloaked dummy window must NOT be touched by the target watchdog.
                sib_after = sib_query()
                self.assertEqual(sib_after['alpha'], 0)
                # A5-01: explicit --hwnd mismatch must fail strictly with pid_mismatch (never fall back).
                self._helper_command(
                    'primary_cloak', 'end', sib_begin['orig_ex_style'], 0,
                    f"--hwnd={sib_before['hwnd']}", child.pid, error='pid_mismatch',
                )
                self.assertEqual(sib_query()['alpha'], 0)
            finally:
                # Terminate watchdog via held handle BEFORE dummy windows close (no-op if already exited).
                _terminate_handle_if_active(wd_handle)

        # A5-01: when an explicit --hwnd has already closed, primary_cloak end must return no_window
        # and MUST NOT fall back to uncloak a live cloaked sibling window in the same PID list.
        with self._dummy_window() as (sib_live, sib_live_query):
            sib_live_before = sib_live_query()
            sib_live_begin = self._helper_command('primary_cloak', 'begin', sib_live.pid)
            self.assertEqual(sib_live_query()['alpha'], 0)
            try:
                with self._dummy_window() as (ephemeral, eph_query):
                    dead_hwnd = eph_query()['hwnd']
                    dead_pid = ephemeral.pid
                # ephemeral is now closed so dead_hwnd is invalid; sibling is still cloaked & alive.
                self._helper_command(
                    'primary_cloak', 'end', sib_live_begin['orig_ex_style'], 0,
                    f'--hwnd={dead_hwnd}', dead_pid, sib_live.pid, error='no_window',
                )
                self.assertEqual(sib_live_query()['alpha'], 0)
            finally:
                with suppress(Exception):
                    self._helper_command(
                        'primary_cloak', 'end', sib_live_before['ex_style'], 0,
                        f"--hwnd={sib_live_before['hwnd']}", sib_live.pid,
                    )

    def test_offscreen_normal_rectangle(self):
        with self._dummy_window() as (_, query):
            hwnd = query()['hwnd']
            script = r"""
$type = $__type
$method = $type.GetMethod('GetNormalWindowRect', [Reflection.BindingFlags]'Static,NonPublic')
$values = [object[]]@([IntPtr]::new([int64]$env:DUMMY_HWND), $null)
if (-not $method.Invoke($null, $values)) { throw 'GetNormalWindowRect failed' }
$rect = $values[1]
Write-Output ($rect.Right - $rect.Left)
Write-Output ($rect.Bottom - $rect.Top)
"""
            out = self._run_ps_reflection(script, env={'DUMMY_HWND': str(hwnd)})
            self.assertEqual(out.split(), ['820', '620'])

    def test_hidden_maximized_and_minimized_primary_cloak(self):
        if not has_interactive_desktop():
            self.skipTest('No interactive input desktop')
        user = ctypes.WinDLL('user32', use_last_error=True)
        user.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
        user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user.IsZoomed.argtypes = [wintypes.HWND]
        for iconic in (False, True):
            with self.subTest(iconic=iconic), self._dummy_window() as (child, query):
                if iconic:
                    query('iconic')
                hwnd = query('hidden')['hwnd']
                if not iconic:
                    # Set WS_MAXIMIZE while hidden so the dummy never takes foreground.
                    style = user.GetWindowLongW(hwnd, -16)
                    self.assertTrue(user.SetWindowLongW(hwnd, -16, style | 0x01000000))
                    self.assertTrue(user.IsZoomed(hwnd))
                begin = self._helper_command('primary_cloak', 'begin', child.pid)
                self.assertTrue(begin['cloaked'], begin)
                self.assertFalse(begin['was_visible'])
                self.assertIs(begin['was_iconic'], iconic)
                self.assertTrue(begin['restore_maximized'], begin)
                self.assertFalse(query()['foreground'])
                if not iconic:
                    self.assertTrue(user.IsZoomed(hwnd))
                    # Also exercise recovery if the app returns to normal during the cloak.
                    user.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
                    self.assertFalse(user.IsZoomed(hwnd))
                flags = ['--was-iconic'] if iconic else []
                end = self._helper_command('primary_cloak', 'end', begin['orig_ex_style'], begin['prev_fg'],
                                           '--was-hidden', '--restore-maximized', *flags, f'--hwnd={hwnd}', child.pid)
                self.assertTrue(end['restored'], end)
                after = query()
                self.assertFalse(after['visible'])
                self.assertIs(after['iconic'], iconic)
                if iconic:
                    self.assertTrue(after['placement_flags'] & 2)
                else:
                    self.assertTrue(user.IsZoomed(hwnd))

    def test_can_anchor_requires_same_topmost_band(self):
        probe = r"""
$t = [Reflection.Assembly]::LoadFile($env:HELPER).GetType('GeminiDockUiaHelper')
$m = $t.GetMethod('CanAnchor', [Reflection.BindingFlags]'NonPublic,Static')
$h = [IntPtr][long]$env:ANCHOR_HWND
@($m.Invoke($null, @($h, $false)), $m.Invoke($null, @($h, $true))) | ConvertTo-Json -Compress
"""
        with self._dummy_window() as (_, query):
            for command, expected in [('snapshot', [True, False]), ('topmost', [False, True])]:
                env = {'ANCHOR_HWND': str(query(command)['hwnd'])}
                self.assertEqual(json.loads(self._run_ps_reflection(probe, env=env)), expected)

    def test_saved_pid_requires_gemini_image_and_matching_creation_token(self):
        probe = r"""
$t = [Reflection.Assembly]::LoadFile($env:HELPER).GetType('GeminiDockUiaHelper')
$flags = [Reflection.BindingFlags]'NonPublic,Static'
$m = $t.GetMethod('IsVerifiedSavedGeminiPid', $flags)
$tokens = [Collections.Generic.Dictionary[uint32,string]]::new()
$p = [uint32]$env:CHECK_PID
$argv = @($p, $tokens, [IntPtr]::Zero, $p, $true)
$live = $t.GetMethod('IsLivePid', $flags).Invoke($null, @($p))
$legacy = $m.Invoke($null, $argv)
$tokens[$p] = $env:CHECK_TOKEN
$matched = $m.Invoke($null, $argv)
$tokens[$p] = 'filetime:0000000000000001'
@($live, $legacy, $matched, $m.Invoke($null, $argv)) | ConvertTo-Json -Compress
"""
        def check(pid, gemini):
            env = {'CHECK_PID': str(pid), 'CHECK_TOKEN': cfg._process_token_win32(pid)}
            self.assertTrue(env['CHECK_TOKEN'])
            self.assertEqual(json.loads(self._run_ps_reflection(probe, env=env)), [True, gemini, gemini, False])

        check(os.getpid(), False)
        with subprocess.Popen([str(shared_dummy_gemini_exe()), '-I', '-B', '-S', '-c', 'input()'],
                              cwd=self.tmp, stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            try:
                check(proc.pid, True)
            finally:
                proc.communicate(b'\n', timeout=5)

    def test_topmost_anchor_roundtrip(self):
        with self._dummy_windows(sys.executable, sys.executable) as ((_, anchor), (child, query)):
            before = query('topmost')
            prev = anchor('topmost')['hwnd']
            begin = self._helper_command('primary_cloak', 'begin', child.pid)
            self.assertTrue(begin['was_topmost'])
            self._helper_command('primary_cloak', 'end', before['ex_style'], 0, '--was-topmost',
                                 f'--prev-hwnd={prev}', f"--hwnd={before['hwnd']}", child.pid)
            self.assertTrue(query()['ex_style'] & 8)
            self.assertTrue(anchor()['ex_style'] & 8)

    def test_win32_fallback_placement_and_invalid_handles(self):
        restore = win._uncloak_hwnd_win32_fallback
        if not has_interactive_desktop():
            self.skipTest('No interactive input desktop')

        # A6-05: Serialize global desktop fallback window cases to prevent cross-window focus/Z-order races.
        for command in ('iconic', 'hidden', 'topmost', 'snapshot'):
            with self.subTest(command=command):
                with self._dummy_window() as (child, query):
                    before = query(command)
                    hwnd = before['hwnd']
                    begin = self._helper_command('primary_cloak', 'begin', child.pid)
                    self.assertEqual(restore(hwnd, -1, False, True, set())['error'], 'pid_mismatch')
                    self.assertEqual(query()['alpha'], 0)
                    result = restore(hwnd, -1 if command == 'snapshot' else before['ex_style'],
                                     before['iconic'], before['visible'], {child.pid}, prev_fg=begin['prev_fg'],
                                     restore_maximized=command == 'iconic', was_topmost=command == 'topmost')
                    self.assertTrue(result['restored'], result)
                    after = query()
                    self.assertEqual(after['alpha'], 255)
                    for key in ('ex_style', 'iconic', 'visible'):
                        self.assertEqual(after[key], before[key], key)
                    if command == 'iconic':
                        self.assertTrue(after['placement_flags'] & 2)
                self.assertEqual(restore(hwnd, -1, False, True, {child.pid})['error'], 'no_window')

    def test_win32_failure_reports_os_error(self):
        with self._dummy_window() as (child, query):
            hwnd = query()['hwnd']
            user = ctypes.WinDLL('user32', use_last_error=True)
            user.IsWindow.argtypes = (wintypes.HWND,)
            user.IsWindow.restype = wintypes.BOOL
            user.GetWindowThreadProcessId = mock.Mock(side_effect=ctypes.WinError(5))
            with mock.patch.object(win, '_win_dll', return_value=user):
                result = win._uncloak_hwnd_win32_fallback(hwnd, -1, False, True, {child.pid})
            self.assertEqual((result['error'], result['winerror']), ('restore_failed', 5))

    def test_integrity_read_lock_and_rebuilt_pair_refresh(self):
        exe = self.state / self._shared_helper_exe.name
        sha = exe.with_suffix('.sha256')
        try:
            os.link(self._shared_helper_exe, exe)
        except OSError:
            shutil.copyfile(self._shared_helper_exe, exe)
        shutil.copyfile(self._shared_helper_sha, sha)
        self.drv._helper_exe = exe
        self.drv._helper_sha256 = '0' * 64
        lock = self.state / 'helper_compile.lock'
        with cfg.single_instance_lock(lock):
            self.assertFalse(win.verify_helper_integrity_locked(exe, sha, retry_timeout=0)[0])
        with (
            cfg.single_instance_lock(lock, exclusive=False),
            mock.patch.object(win, 'ensure_private_dir_acl', return_value={'ok': True}),
            mock.patch.object(win, 'retry_fs', wraps=cfg.retry_fs) as retry,
            mock.patch.object(uia, '_ensure_compiled_helper', side_effect=AssertionError('unnecessary rebuild')),
        ):
            self.assertEqual(self.drv._helper(), exe)
            self.assertEqual(self.drv._helper_sha256, hashlib.sha256(exe.read_bytes()).hexdigest())
            retry.assert_any_call(win._sha256_regular_file, exe)
            retry.assert_any_call(win.read_small_file, sha, limit=4096)

    def test_compiler_discovery_rejects_x86_fallback_and_redirected_framework(self):
        net = self.tmp / 'Microsoft.NET'
        base = net / 'Framework' / 'v4.0.30319'
        wpf = base / 'WPF'
        wpf.mkdir(parents=True)
        (base / 'csc.exe').touch()
        for dll in ('UIAutomationClient.dll', 'UIAutomationTypes.dll', 'WindowsBase.dll'):
            (wpf / dll).touch()

        with mock.patch.object(win, '_windows_dir', return_value=self.tmp):
            for redirected in (False, True):
                with self.subTest(redirected=redirected):
                    if redirected:
                        self._mk_junction(net / 'Framework64', net / 'Framework')
                    self.assertEqual(win._find_csc(), (None, None))
                    with self.assertRaises(FileNotFoundError):
                        verify._find_csc_64()

    def test_verify_rejects_name_surrogate_compiler_and_wpf_files(self):
        base = self.tmp / 'Microsoft.NET' / 'Framework64' / 'v4.0.30319'
        wpf = base / 'WPF'
        wpf.mkdir(parents=True)
        files = (
            base / 'csc.exe',
            *(base / name for name in win._FRAMEWORK_REFS),
            *(wpf / name for name in win._WPF_REFS),
        )
        for path in files:
            path.touch()
        real_lstat = Path.lstat
        with mock.patch.object(cfg, '_win_dll', side_effect=OSError), mock.patch.dict(os.environ, SystemRoot=str(self.tmp)):
            self.assertEqual(verify._find_csc_64(), (files[0], wpf))
            for redirected in files:
                def lstat(path):
                    info = real_lstat(path)
                    if path != redirected:
                        return info
                    return mock.Mock(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                                     st_reparse_tag=stat.IO_REPARSE_TAG_SYMLINK)

                with self.subTest(file=redirected.name), mock.patch.object(Path, 'lstat', lstat):
                    with self.assertRaises(FileNotFoundError):
                        verify._find_csc_64()

    def test_verify_uses_windows_directory_and_targets_x64(self):
        with mock.patch.dict(os.environ, SystemRoot=str(self.tmp)):
            compiler, wpf = verify._find_csc_64()
        self.assertIn('Framework64', compiler.parts)
        self.assertEqual(wpf.parent, compiler.parent)

        def compile_cs(argv, **kwargs):
            self.assertEqual(Path(argv[0]), compiler)
            self.assertIn('/platform:x64', argv)
            self.assertIn('/warnaserror+', argv)
            Path(next(a[5:] for a in argv if a.startswith('/out:'))).write_bytes(b'MZ')
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(subprocess, 'run', side_effect=compile_cs) as run, mock.patch('builtins.print'):
            self.assertEqual(verify.step_csc_compile(), [])
        run.assert_called_once()

    def test_compiler_and_helper_stdin_and_lock(self):
        with mock.patch.dict(os.environ, SystemRoot=''), mock.patch.object(
            win, '_assert_not_reparse_regular', wraps=win._assert_not_reparse_regular
        ) as regular:
            compiler, wpf = win._find_csc()
        self.assertTrue(compiler.is_absolute())
        for name in ('UIAutomationClient.dll', 'UIAutomationTypes.dll', 'WindowsBase.dll'):
            regular.assert_any_call(wpf / name)
        regular.assert_any_call(compiler)
        code = 'class Program { static void Main() {} }'
        code_cs = self.tmp / 'program.cs'
        code_cs.write_text(code, encoding='utf-8', newline='\n')
        bad_cs = self.tmp / 'bad.cs'
        bad_cs.write_text('invalid syntax', encoding='utf-8', newline='\n')
        run = subprocess.run
        cache = self.tmp / '@cache'

        def compile_cs(argv, **kwargs):
            if Path(argv[0]) != compiler:
                return run(argv, **kwargs)
            self.assertIn('/noconfig', argv)
            self.assertIn('/platform:x64', argv)
            self.assertIn('/warnaserror+', argv)
            self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)
            self.assertTrue(Path(argv[-1]).is_absolute())
            with self.assertRaises(cfg.BusBusy), cfg.single_instance_lock(cache / 'helper_compile.lock'):
                pass
            return run(argv, **kwargs)

        with chdir(self.tmp), mock.patch.object(win, 'ensure_private_dir_acl', return_value={'ok': True}), mock.patch.object(subprocess, 'run', compile_cs):
            exe, exe_sha = win.ensure_compiled_helper(Path('@cache'), helper_cs_files=(code_cs,), find_csc=win._find_csc)
        self.assertEqual(exe.parent, cache)
        self.assertEqual(exe_sha, hashlib.sha256(exe.read_bytes()).hexdigest())
        self.assertTrue((cache / 'helper_compile.lock').is_file())
        self._mk_junction(self.tmp / 'alias', cache)
        with self.assertRaises(ValueError):
            uia._ensure_compiled_helper(self.tmp / 'alias')
        helper_calls: list[dict] = []

        def spy_run(argv, **kwargs):
            if argv and str(argv[0]) == str(self._shared_helper_exe):
                helper_calls.append(kwargs)
            return run(argv, **kwargs)

        def _run_invalid_compile():
            with self.assertRaises(RuntimeError):
                win.ensure_compiled_helper(cache, helper_cs_files=(bad_cs,), find_csc=win._find_csc)

        with (
            mock.patch.object(win, 'ensure_private_dir_acl', return_value={'ok': True}),
            mock.patch.object(self.drv, '_helper', return_value=self._shared_helper_exe),
            mock.patch.object(subprocess, 'run', side_effect=spy_run),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            f_bad = pool.submit(_run_invalid_compile)
            f_hlp = pool.submit(self.drv._run_helper)
            f_bad.result(timeout=20)
            self.assertEqual(f_hlp.result(timeout=20)['error'], 'missing_command')
        self.assertEqual(len(helper_calls), 1)
        self.assertEqual(helper_calls[0]['stdin'], subprocess.DEVNULL)

    def test_executable_in_use_is_not_unsafe(self):
        app_cs = self.tmp / 'app_in_use.cs'
        app_cs.write_text('class App {static void Main(){}}', encoding='utf-8', newline='\n')
        with (
            mock.patch.object(win, 'ensure_private_dir_acl', return_value={'ok': True}),
            mock.patch.object(uia, 'HELPER_CS_FILES', (app_cs,)),
            mock.patch.object(os, 'replace', side_effect=PermissionError('in use')) as replace,
        ):
            self.assertEqual(self.drv._run_helper()['error'], 'uia_compile_failed')
            self.assertEqual(replace.call_args.args[1].suffix, '.exe')
        self.drv.reset_helper_breaker()
        with mock.patch.object(self.drv, '_helper', side_effect=win._UiaHelperUnsafeError('bad path')):
            self.assertEqual(self.drv._run_helper()['error'], 'uia_helper_unsafe')

    def test_send_dash_large_utf8_stdin_and_malformed_cli_flags(self):
        # F-14: Real compiled helper `send -` large UTF-8 stdin (>50 KB with CJK, emoji, quotes, zero-width chars)
        large_utf8 = ('测试🚀 "quoted" 行1\r\nline2\u200b\ufeff\n') * 1800
        self.assertGreater(len(large_utf8.encode('utf-8')), 50_000)

        # Malformed CLI flags, unknown commands, and trailing/invalid --timeout-ms flags
        flag_cases = [
            (('unknown_cmd', '999999'), 'unknown_command'),
            (('primary_cloak', 'end'), 'invalid_cloak_args'),
            (('primary_cloak', 'end', 'notanint', '0', '999999'), 'invalid_cloak_args'),
            (('primary_cloak', 'end', '0', 'notanint', '999999'), 'invalid_cloak_args'),
            (('primary_cloak', 'end', '0', '0', '--was-iconic', '--hwnd=bad', '--prev-hwnd=bad', '999999'), 'no_window'),
            (('primary_cloak', 'end', '0', '0', '--unknown-flag', '999999'), 'no_window'),
            (('primary_cloak', 'watchdog'), 'invalid_cloak_args'),
            (('primary_cloak', 'watchdog', '0', str(self.state / 'cloak.json'), '5', 'tok'), 'invalid_cloak_args'),
            (('stop_gen', '--conversation=abc123', '999999', '--timeout-ms=5000'), 'no_main_doc'),
            (('stop_gen', '--conversation=abc123', '999999', '--timeout-ms=-5'), 'no_main_doc'),
            (('stop_gen', '--conversation=abc123', '999999', '--timeout-ms=notnum'), 'no_main_doc'),
            (('--timeout-ms=5000',), 'unknown_command'),
        ]

        def run_flag_case(args):
            proc = subprocess.run(
                [str(self._shared_helper_exe), *args], cwd=self.tmp, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding='utf-8', errors='replace',
                timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return json.loads(proc.stdout)

        with (
            mock.patch.object(self.drv, '_helper', return_value=self._shared_helper_exe),
            ThreadPoolExecutor(max_workers=14) as pool,
        ):
            fut_direct = pool.submit(
                self._helper_command, 'send', '-', '--conversation=abc123', '999999', '--timeout-ms=5000',
                error='no_main_doc', stdin_text=large_utf8,
            )
            fut_drv = pool.submit(
                self.drv._run_helper, 'send', '-', '--conversation=abc123', '999999',
                timeout=10.0, stdin_text=large_utf8,
            )
            futures = [(args, expected, pool.submit(run_flag_case, args)) for args, expected in flag_cases]
            self.assertEqual(fut_direct.result(timeout=20)['error'], 'no_main_doc')
            via_drv = fut_drv.result(timeout=20)
            self.assertIs(via_drv['ok'], False)
            self.assertEqual(via_drv['error'], 'no_main_doc')
            for args, expected, fut in futures:
                with self.subTest(args=args):
                    data = fut.result(timeout=20)
                    self.assertIs(data['ok'], False, data)
                    self.assertEqual(data['error'], expected, data)

    _PROCESS_ACCESS_PS = r"""
$type = $__type
$flags = [Reflection.BindingFlags]'Static,NonPublic,Public'
function Invoke-Helper($name, [object[]]$values) {
    $type.GetMethod($name, $flags).Invoke($null, $values)
}
$out = @{}

# 1. CheckProcessAccess
$mainDir = 'E:\Main'
$resWithPid = [Collections.Generic.Dictionary[string,object]]::new()
$resWithPid['ok'] = $true
$resWithPid['pids'] = [Collections.Generic.List[int]]::new([int[]]@(101))
$emptyProcs = [Collections.Generic.List[Tuple[int,int,string]]]::new()
$out.access_ok = (Invoke-Helper CheckProcessAccess @($resWithPid, $emptyProcs, $mainDir))['ok']

$resEmpty = [Collections.Generic.Dictionary[string,object]]::new()
$resEmpty['ok'] = $true
$resEmpty['pids'] = [Collections.Generic.List[int]]::new()
$blankMain = [Collections.Generic.List[Tuple[int,int,string]]]::new()
$blankMain.Add([Tuple]::Create(300, 1, ''))
$denied = Invoke-Helper CheckProcessAccess @($resEmpty, $blankMain, $mainDir)
$out.access_denied = @{ ok = $denied['ok']; error = $denied['error'] }

$blankOther = [Collections.Generic.List[Tuple[int,int,string]]]::new()
$blankOther.Add([Tuple]::Create(400, 1, 'Gemini.exe --user-data-dir="E:\Other"'))
$blankOther.Add([Tuple]::Create(401, 400, ''))
$out.access_other_ok = (Invoke-Helper CheckProcessAccess @($resEmpty, $blankOther, $mainDir))['ok']

# 2. CloakStateMatches
$d = [Collections.Generic.Dictionary[string,object]]::new()
$d['owner_pid'] = 4242
$d['token'] = 'tokA'
$out.match_exact = Invoke-Helper CloakStateMatches @($d, [uint32]4242, 'tokA')
$out.match_bad_pid = Invoke-Helper CloakStateMatches @($d, [uint32]9999, 'tokA')
$out.match_bad_tok = Invoke-Helper CloakStateMatches @($d, [uint32]4242, 'tokB')
$out.match_empty_tok = Invoke-Helper CloakStateMatches @($d, [uint32]4242, '')

# 3. ReadWatchdogState
[string]$wdFile = Join-Path $env:TEMP 'wd_state.json'
$missingArgs = [object[]]@($wdFile, [uint32]4242, 'tokA', $null)
$out.wd_missing = (Invoke-Helper ReadWatchdogState $missingArgs)['reason']

[IO.File]::WriteAllText($wdFile, '{"owner_pid":4242,"token":"tokA","hwnd":123}')
$okArgs = [object[]]@($wdFile, [uint32]4242, 'tokA', $null)
$okFail = Invoke-Helper ReadWatchdogState $okArgs
$out.wd_ok_null = ($null -eq $okFail)
$out.wd_ok_hwnd = $okArgs[3]['hwnd']

$wrongArgs = [object[]]@($wdFile, [uint32]4242, 'tokOther', $null)
$out.wd_replaced = (Invoke-Helper ReadWatchdogState $wrongArgs)['reason']

[IO.File]::WriteAllText($wdFile, '{corrupt')
$badArgs = [object[]]@($wdFile, [uint32]4242, 'tokA', $null)
$out.wd_invalid = (Invoke-Helper ReadWatchdogState $badArgs)['error']

# 4. CleanInputText & ParseModelFromLabel (F-44, F-41)
[string]$rawInput = ([char]0xFEFF) + ' hi' + ([char]0x200B) + ([char]0xFFFC) + "`r`nthere "
$out.clean_input = Invoke-Helper CleanInputText @($rawInput)
$out.zh_models = foreach ($lbl in @('自动', '自动模式', '自动选择', '自动化测试', '自动保存', '自动模式说明', '系统自动选择最佳模型')) {
    Invoke-Helper ParseModelFromLabel @([string]$lbl)
}

# 5. Strict URI helpers (F-11)
$out.login_urls = foreach ($u in @(
    'https://accounts.google.com/v3/signin/identifier',
    'https://accounts.google.com/ServiceLogin?continue=x',
    'https://accounts.google.com/RotateCookiesPage',
    'https://accounts.google.com/ListAccounts',
    'https://evil.com/accounts.google.com/ServiceLogin',
    'https://gemini.google.com/u/0/signin'
)) {
    @{ acct = (Invoke-Helper IsAccountsLoginUrl @([string]$u)); login = (Invoke-Helper IsLoginUrl @([string]$u)) }
}
$out.mini_urls = foreach ($u in @(
    'https://gemini.google.com/mini',
    'https://gemini.google.com/app/mini',
    'https://gemini.google.com/app/abc123/mini',
    'https://evil.com/mini'
)) {
    Invoke-Helper IsMiniUrl @([string]$u)
}

# 6. MakeKeyLParam 64-bit keyUp high-32-bits zero (F-62)
$out.key_up = (Invoke-Helper MakeKeyLParam @([uint32]0x23, $true)).ToInt64()

# 7. TryGetProcessToken, IsOwnerProcessAlive, IsLivePid, TryGetExStyle (F-08, F-39)
$tokArgs = [object[]]@([uint32]$PID, $null)
$out.tok_ok = Invoke-Helper TryGetProcessToken $tokArgs
[string]$tokStr = [string]$tokArgs[1]
$out.tok_val = $tokStr
$out.owner_alive_match = Invoke-Helper IsOwnerProcessAlive @([uint32]$PID, $tokStr)
$out.owner_alive_reused = Invoke-Helper IsOwnerProcessAlive @([uint32]$PID, 'filetime:0000000000000001')
$out.live_self = Invoke-Helper IsLivePid @([uint32]$PID)
$out.live_zero = Invoke-Helper IsLivePid @([uint32]0)
$exArgs = [object[]]@([IntPtr]::Zero, [int64]0, [int]0)
$out.ex_zero = Invoke-Helper TryGetExStyle $exArgs
$alphaArgs = [object[]]@([IntPtr]::Zero, [int]0, [int]0)
$out.alpha_ok = Invoke-Helper TryGetWindowAlpha $alphaArgs
$out.alpha = $alphaArgs[1]
$out.alpha_error = $alphaArgs[2]

# 8. CloakFileLock respects Python single_instance_lock on primary_cloak.lock (F-08)
$lockType = $type.GetNestedType('CloakFileLock', [Reflection.BindingFlags]'NonPublic')
$tryAcq = $lockType.GetMethod('TryAcquire', [Reflection.BindingFlags]'Static,Public')
$acqArgs = [object[]]@([string]$env:LOCK_STATE_PATH, [int]100, $null)
$out.lock_while_py_held = $tryAcq.Invoke($null, $acqArgs)
if ($null -ne $acqArgs[2]) { $acqArgs[2].Dispose() }

ConvertTo-Json -InputObject $out -Depth 6 -Compress
"""

    def test_compiled_reflection_process_access_watchdog_helpers_and_new_rules(self):
        # F-14: Reflection tests covering CheckProcessAccess, CloakStateMatches, ReadWatchdogState,
        # CleanInputText, ParseModelFromLabel, strict URI helpers, MakeKeyLParam 64-bit, TryGetProcessToken,
        # IsOwnerProcessAlive, TryGetExStyle, IsLivePid, and CloakFileLock bidirectional LockFileEx exclusion.
        lock_file = self.state / 'primary_cloak.lock'
        state_file = self.state / 'primary_cloak.json'
        script = self._PROCESS_ACCESS_PS
        with cfg.single_instance_lock(lock_file, exclusive=True):
            r = json.loads(self._run_ps_reflection(script, env={'LOCK_STATE_PATH': str(state_file)}))
        self.assertIs(r['access_ok'], True)
        self.assertEqual(r['access_denied'], {'ok': False, 'error': 'process_access_denied'})
        self.assertIs(r['access_other_ok'], True)
        self.assertIs(r['match_exact'], True)
        self.assertIs(r['match_bad_pid'], False)
        self.assertIs(r['match_bad_tok'], False)
        self.assertIs(r['match_empty_tok'], True)
        self.assertEqual(r['wd_missing'], 'cleared_or_replaced')
        self.assertIs(r['wd_ok_null'], True)
        self.assertEqual(r['wd_ok_hwnd'], 123)
        self.assertEqual(r['wd_replaced'], 'cleared_or_replaced')
        self.assertEqual(r['wd_invalid'], 'invalid_cloak_state')
        self.assertEqual(r['clean_input'], 'hi\nthere')
        self.assertEqual(r['zh_models'], ['auto', 'auto', 'auto', '', '', '', ''])
        self.assertEqual([(u['acct'], u['login']) for u in r['login_urls']], [
            (True, True), (True, True), (False, False), (False, False), (False, False), (False, True),
        ])
        self.assertEqual(r['mini_urls'], [True, True, False, False])
        self.assertGreater(r['key_up'], 0)
        self.assertEqual(r['key_up'] >> 32, 0)
        self.assertTrue(r['key_up'] & 0xC0000000)
        self.assertIs(r['tok_ok'], True)
        self.assertTrue(str(r['tok_val']).startswith('filetime:'))
        self.assertIs(r['owner_alive_match'], True)
        self.assertIs(r['owner_alive_reused'], False)
        self.assertIs(r['live_self'], True)
        self.assertIs(r['live_zero'], False)
        self.assertIs(r['ex_zero'], False)
        self.assertEqual((r['alpha_ok'], r['alpha'], r['alpha_error']), (False, -1, 1400))
        self.assertIs(r['lock_while_py_held'], False)

    def test_process_token_rejects_exited_child_with_still_active_code(self):
        script = r"""
$flags = [Reflection.BindingFlags]'Static,NonPublic'
$values = [object[]]@([uint32]$env:CHILD_PID, $null)
$alive = $__type.GetMethod('TryGetProcessToken', $flags).Invoke($null, $values)
ConvertTo-Json -InputObject @($alive, $values[1]) -Compress
"""
        with subprocess.Popen([sys.executable, '-I', '-B', '-X', 'utf8', '-c', 'raise SystemExit(259)'],
                              cwd=self.tmp, creationflags=subprocess.CREATE_NO_WINDOW) as child:
            self.assertEqual(child.wait(timeout=10), 259)
            # Keep the exited process object addressable by PID during the reflection call.
            handle = _open_process_query_handle(child.pid)
            self.assertTrue(handle)
            try:
                result = self._run_ps_reflection(script, env={'CHILD_PID': str(child.pid)})
                self.assertEqual(json.loads(result), [False, ''])
            finally:
                _close_win32_handle(handle)

    def _watchdog_owner_clear(self, directory):
        # Branch 1 (R3-07, A6-04): Wait past CLR startup & first 1s Ok poll tick before deleting path1
        # so this genuinely exercises the mid-poll Ok -> NotFound transition; object-level try/finally cleanup.
        owner_pid = os.getpid()
        path1 = directory / 'primary_cloak.json'
        cfg.atomic_write(path1, {
            'owner_pid': owner_pid, 'owner_token': cfg._process_token_win32(owner_pid) or '',
            'token': 'tok1', 'state': 'active', 'hwnd': 0, 'pids': [],
        })
        wd1 = subprocess.Popen(
            [str(self._shared_helper_exe), 'primary_cloak', 'watchdog', str(owner_pid), str(path1), '10', 'tok1'],
            cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace', creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            wait_until = time.monotonic() + 1.35
            while time.monotonic() < wait_until:
                self.assertIsNone(wd1.poll(), 'watchdog exited before owner cleared state file')
                time.sleep(0.05)
            path1.unlink(missing_ok=True)
            out1, err1 = wd1.communicate(timeout=8)
            self.assertEqual(wd1.returncode, 0, (out1, err1))
            res1 = json.loads(out1)
            self.assertEqual((res1['ok'], res1['recovered'], res1['reason']), (True, False, 'cleared_by_owner'))
        finally:
            if wd1.poll() is None:
                with suppress(Exception):
                    wd1.kill()
                with suppress(Exception):
                    wd1.wait(timeout=3)
            for stream in (wd1.stdout, wd1.stderr):
                with suppress(OSError):
                    if stream:
                        stream.close()

    def _watchdog_corrupt_state(self, directory):
        # Branch 4 (R3-07, A6-06): corrupt JSON retry x3 while owner alive -> verify kernel process lifetime >= 3.0s
        path4 = directory / 'primary_cloak.json'
        path4.write_bytes(b'{corrupt-json')
        started = time.monotonic()
        proc4 = subprocess.Popen(
            [str(self._shared_helper_exe), 'primary_cloak', 'watchdog',
             str(os.getpid()), str(path4), '10', 'tok4'],
            cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace', creationflags=subprocess.CREATE_NO_WINDOW,
        )
        h_proc = _open_process_query_handle(proc4.pid)
        try:
            out4, err4 = proc4.communicate(timeout=15.0)
            wall_elapsed = time.monotonic() - started
            self.assertEqual(proc4.returncode, 0, (out4, err4))
            self.assertGreater(h_proc, 0)
            kernel_lifetime = _process_lifetime_seconds(h_proc)
        finally:
            _close_win32_handle(h_proc)
            if proc4.poll() is None:
                with suppress(Exception):
                    proc4.kill()
                with suppress(Exception):
                    proc4.wait(timeout=3)
            for stream in (proc4.stdout, proc4.stderr):
                with suppress(OSError):
                    if stream:
                        stream.close()
        res4 = json.loads(out4)
        self.assertGreaterEqual(kernel_lifetime, 3.0, f'Expected >=3.0s process lifetime, got {kernel_lifetime:.2f}s')
        self.assertGreaterEqual(wall_elapsed, 3.0, f'Expected >=3.0s wall wait, got {wall_elapsed:.2f}s')
        self.assertEqual((res4['ok'], res4['recovered'], res4['error']), (False, False, 'invalid_cloak_state'))
        self.assertTrue(path4.exists())

    def test_watchdog_non_gui_abnormal_branches(self):
        # F-14, A5-01, A5-07, A6-02, A6-03, A6-05, A6-06: Pure non-GUI watchdog branches run without requiring
        # an interactive desktop, never touch live host Gemini.exe, pin exited Popen handles against PID reuse,
        # and verify Branch 4 via GetProcessTimes plus owner_token mismatch fast-exit E2E.
        pinned_exited: list[subprocess.Popen] = []

        def _release_pinned() -> None:
            pinned_exited.clear()

        self.addCleanup(_release_pinned)

        def dead_pid() -> int:
            p = subprocess.Popen([sys.executable, '-I', '-B', '-c', 'pass'], cwd=self.tmp,
                                 stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            p.wait(timeout=5)
            # Keep exited Popen handle alive until test cleanup so Windows cannot recycle p.pid across threads.
            pinned_exited.append(p)
            return p.pid

        exited_35 = dead_pid()
        exited_6 = dead_pid()
        exited_tok = dead_pid()

        def run_watchdog(owner_pid: int, state_path: Path, lease_sec: int, token: str, timeout: float = 15.0) -> dict:
            proc = subprocess.run(
                [str(self._shared_helper_exe), 'primary_cloak', 'watchdog',
                 str(owner_pid), str(state_path), str(lease_sec), token],
                cwd=state_path.parent, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=timeout,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
            return json.loads(proc.stdout)

        b_dirs = {}
        for i in (1, 3, 4, 5, 6, 7):
            d = self.state / f'wd_b{i}'
            d.mkdir(parents=True, exist_ok=True)
            b_dirs[i] = d

        def run_branches_3_5_6():
            exited = exited_35
            # Branch 3: token replacement -> cleared_or_replaced without deleting newer lease
            path3 = b_dirs[3] / 'primary_cloak.json'
            cfg.atomic_write(path3, {'owner_pid': exited, 'token': 'newer_tok', 'state': 'active', 'hwnd': 0, 'pids': []})
            res3 = run_watchdog(exited, path3, 5, 'old_tok')
            self.assertEqual((res3['ok'], res3['recovered'], res3['reason']), (True, False, 'cleared_or_replaced'))
            self.assertTrue(path3.exists())

            # Branch 5: reparse point rejection (NTFS junction at cloak path + ordinary dir + reparse ancestor A5-07)
            junc_target = self.tmp / 'wd_junc_target'
            junc_target.mkdir()
            junc_path = b_dirs[5] / 'wd_b5_junction'
            self._mk_junction(junc_path, junc_target)
            res5 = run_watchdog(exited, junc_path, 5, 'tok5')
            self.assertEqual((res5['ok'], res5['recovered'], res5['error']), (False, False, 'invalid_cloak_state'))
            self.assertTrue(os.path.lexists(junc_path))

            # Ordinary (non-reparse) directory at cloak state path -> Invalid (A5-07), never deleted
            plain_dir_state = b_dirs[5] / 'plain_dir_state'
            plain_dir_state.mkdir()
            res5_dir = run_watchdog(exited, plain_dir_state, 5, 'tok5d')
            self.assertEqual((res5_dir['ok'], res5_dir['recovered'], res5_dir['error']),
                             (False, False, 'invalid_cloak_state'))
            self.assertTrue(plain_dir_state.is_dir())

            # File under NTFS junction ancestor -> Invalid (A5-07), never deleted
            nested_state = junc_target / 'nested' / 'primary_cloak.json'
            nested_state.parent.mkdir()
            cfg.atomic_write(nested_state, {'owner_pid': exited, 'token': 'tok5a', 'state': 'active', 'hwnd': 0, 'pids': [exited]})
            via_junc_ancestor = junc_path / 'nested' / 'primary_cloak.json'
            res5_anc = run_watchdog(exited, via_junc_ancestor, 5, 'tok5a')
            self.assertEqual((res5_anc['ok'], res5_anc['recovered'], res5_anc['error']),
                             (False, False, 'invalid_cloak_state'))
            self.assertTrue(nested_state.exists())

            # Branch 6 (A6-02 + A6-03 + A5-01): dead saved PID + mismatched owner_token intersects primary["pids"] to empty
            # -> NEVER calls CmdPrimaryCloak("end") on any host Gemini.exe; cleans lease with reason='gemini_not_running'.
            exited6 = exited_6
            path6 = b_dirs[6] / 'primary_cloak.json'
            cfg.atomic_write(path6, {
                'owner_pid': exited6, 'owner_token': 'filetime:0000000000000001',
                'token': 'tok6', 'state': 'active', 'hwnd': 0, 'pids': [exited6],
            })
            res6 = run_watchdog(exited6, path6, 5, 'tok6')
            self.assertEqual((res6['ok'], res6['recovered'], res6.get('reason')), (True, False, 'gemini_not_running'))
            self.assertFalse(path6.exists())

            # Branch 7 (A6-05): live owner_pid (current process) + long 20s lease + mismatched owner_token ->
            # watchdog immediately detects PID reuse via FILETIME mismatch and exits well under lease duration.
            path7 = b_dirs[7] / 'primary_cloak.json'
            cfg.atomic_write(path7, {
                'owner_pid': os.getpid(), 'owner_token': 'filetime:0000000000000001',
                'token': 'tok7', 'state': 'active', 'hwnd': 0, 'pids': [exited_tok],
            })
            # Bound the subprocess below the lease, allowing for CLR startup and WMI discovery.
            res7 = run_watchdog(os.getpid(), path7, 20, 'tok7', timeout=15)
            self.assertEqual((res7['ok'], res7['recovered'], res7.get('reason')), (True, False, 'gemini_not_running'))
            self.assertFalse(path7.exists())

        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [
                pool.submit(self._watchdog_corrupt_state, b_dirs[4]),
                pool.submit(self._watchdog_owner_clear, b_dirs[1]),
                pool.submit(run_branches_3_5_6),
            ]
            for fut in futs:
                fut.result(timeout=60)

    def test_watchdog_lease_expiry_and_lock_contention(self):
        owner_pid = os.getpid()
        path = self.state / 'primary_cloak.json'
        lock = self.state / 'primary_cloak.lock'
        # Pin an exited PID so discovery cannot select a live Gemini window, even on WMI failure.
        with subprocess.Popen(
            [sys.executable, '-I', '-B', '-X', 'utf8', '-c', 'pass'], cwd=self.tmp,
            stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
        ) as child, ThreadPoolExecutor(max_workers=1) as pool:
            self.assertEqual(child.wait(timeout=5), 0)
            state = dict(owner_pid=owner_pid, owner_token=cfg._process_token_win32(owner_pid),
                         token='lease_exp', state='active', hwnd=0, pids=[child.pid])
            # First check the live owner's 1s lease independently, so lock delay cannot mask early expiry.
            for contended in (False, True):
                with self.subTest(contended=contended):
                    cfg.atomic_write(path, state)
                    with cfg.single_instance_lock(lock, exclusive=True) if contended else nullcontext():
                        started = time.monotonic()
                        watchdog = pool.submit(self._helper_command, 'primary_cloak', 'watchdog',
                                               owner_pid, path, 1, state['token'])
                        if contended:
                            # Hold the Python lock past expiry but inside the helper's 5s LockFileEx timeout.
                            with self.assertRaises(TimeoutError):
                                watchdog.result(timeout=2)
                            self.assertEqual(cfg.load_json(path), state)
                    result = watchdog.result(timeout=15)
                    self.assertGreaterEqual(time.monotonic() - started, 1.0)
                    self.assertEqual((result['recovered'], result['reason']), (False, 'gemini_not_running'))
                    self.assertFalse(path.exists())

    def test_watchdog_restores_cloaked_window_on_lease_expiry_gui(self):
        if not has_interactive_desktop():
            self.skipTest('No interactive input desktop')
        owner_pid = os.getpid()
        path = self.state / 'primary_cloak.json'
        with self._dummy_window(shared_dummy_gemini_exe()) as (child, query):
            before = query()
            begin = self._helper_command('primary_cloak', 'begin', child.pid)
            try:
                self.assertEqual(begin['hwnd'], before['hwnd'])
                self.assertEqual(query()['alpha'], 0)
                cfg.atomic_write(path, dict(
                    begin, owner_pid=owner_pid, owner_token=cfg._process_token_win32(owner_pid) or '',
                    token='lease_exp', state='active', pids=[child.pid],
                ))
                result = self._helper_command('primary_cloak', 'watchdog', owner_pid, path, 1, 'lease_exp')
                self.assertTrue(result['restored'] and result['watchdog'], result)
                self.assertFalse(path.exists())
                after = query()
                self.assertEqual((after['alpha'], after['ex_style']), (255, before['ex_style']))
            finally:
                if query()['alpha'] != 255:
                    with suppress(Exception):
                        self._helper_command('primary_cloak', 'end', before['ex_style'], 0,
                                             f"--hwnd={before['hwnd']}", child.pid)

    def test_compiled_diagnose_uia_no_window_and_redaction_reflection(self):
        # Stage 2, A5-10, A6-05: Pure non-GUI diagnose_uia no_window schema + PS5 redaction reflection.
        expected_landmarks = {
            'input_edit', 'send_button', 'stop_button', 'mode_picker',
            'ui_mode_buttons', 'folder_chip', 'approval_buttons', 'sidebar_toggle', 'response_groups',
        }
        script = r"""
$type = $__type
$flags = [Reflection.BindingFlags]'Static,NonPublic,Public'
function Invoke-Helper($name, [object[]]$values) {
    $type.GetMethod($name, $flags).Invoke($null, $values)
}
$out = @{}
$out.no_doc = (Invoke-Helper InspectDoc @($null, [IntPtr]::Zero))['has_folder_selection']
$out.redacted_https = Invoke-Helper RedactUrl @('https://user:pass@gemini.google.com/u/0/app/abc?secret=1#frag')
$out.redacted_data = Invoke-Helper RedactUrl @('data:text/html,secret')
$out.redacted_bad_host = Invoke-Helper RedactUrl @('https://user:pass@bad host/p')
$out.redacted_bad_port = Invoke-Helper RedactUrl @('https://user:pass@127.0.0.1:99999/p')
$out.redacted_non_uri = Invoke-Helper RedactUrl @('not a uri at all?secret=1')
$out.classes = foreach ($u in @(
    'https://gemini.google.com/app',
    'https://gemini.google.com/u/0/app/abc123',
    'https://gemini.google.com/mini',
    'https://accounts.google.com/v3/signin/identifier',
    'https://accounts.google.com/RotateCookiesPage'
)) {
    Invoke-Helper ClassifyDocUrl @([string]$u)
}
$out.preview_redacted = Invoke-Helper RedactNamePreview @('secret user prompt content', $true)
$out.preview_long = Invoke-Helper RedactNamePreview @(('A' * 60), $false)
$out.preview_clean = Invoke-Helper RedactNamePreview @("  Send`r`n`tButton  ", $false)
ConvertTo-Json -InputObject $out -Depth 4 -Compress
"""
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_no_win = pool.submit(self._helper_command, 'diagnose_uia', '999999', '--timeout-ms=5000', error='no_window')
            f_reflect = pool.submit(self._run_ps_reflection, script)
            no_win = f_no_win.result(timeout=20)
            r = json.loads(f_reflect.result(timeout=20))

        self.assertFalse(no_win['has_doc'])
        self.assertEqual(no_win['doc_candidates'], [])
        self.assertEqual(set(no_win['landmarks']), expected_landmarks)
        for key, entry in no_win['landmarks'].items():
            self.assertEqual((entry['found'], entry['count'], entry['top_candidates']), (False, 0, []), key)
        for forbidden in ('last_reply', 'input_draft', 'input_draft_len'):
            self.assertNotIn(forbidden, no_win)

        self.assertIs(r['no_doc'], False)
        self.assertEqual(r['redacted_https'], 'https://gemini.google.com/u/0/app/abc')
        self.assertEqual(r['redacted_data'], 'data://<redacted>')
        self.assertEqual(r['redacted_bad_host'], 'https://<redacted>')
        self.assertEqual(r['redacted_bad_port'], 'https://<redacted>')
        self.assertEqual(r['redacted_non_uri'], '<invalid-url>')
        self.assertEqual(r['classes'], [
            'gemini_app_bare', 'gemini_app', 'mini', 'accounts_login', 'accounts_other',
        ])
        self.assertEqual(r['preview_redacted'], '[redacted]')
        self.assertEqual(len(r['preview_long']), 40)
        self.assertTrue(r['preview_long'].endswith('...'))
        self.assertEqual(r['preview_clean'], 'Send Button')

    def test_visible_gemini_and_login_documents_outrank_offscreen_app(self):
        script = r"""
$flags = [Reflection.BindingFlags]'Static,NonPublic,Public'
$type = $__type.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic')
$docs = [Activator]::CreateInstance([Collections.Generic.List`1].MakeGenericType($type))
function Add-Doc($name, $handle, $score, $offscreen, $bounds) {
    $doc = [Activator]::CreateInstance($type)
    $doc.Url = $name
    $doc.Hwnd = [IntPtr][long]$handle
    $doc.Score = $score
    $doc.Offscreen = $offscreen
    $doc.HasValidBounds = $bounds
    $docs.Add($doc)
}
function Get-SelectedDoc {
    $__type.GetMethod('SelectMainDoc', $flags).Invoke($null, (, $docs)).Url
}
$names = @(
    Add-Doc 'helper' $env:VISIBLE_HWND 60 $false $true
    Add-Doc 'minimized' $env:ICONIC_HWND 100 $false $true
    Get-SelectedDoc
    Add-Doc 'login' $env:VISIBLE_HWND 90 $false $true
    Get-SelectedDoc
    Add-Doc 'offscreen' $env:VISIBLE_HWND 105 $true $true
    Add-Doc 'zero-size' $env:VISIBLE_HWND 102 $false $false
    Get-SelectedDoc
    Add-Doc 'usage' $env:VISIBLE_HWND 100 $false $true
    Get-SelectedDoc
    Add-Doc 'app' $env:VISIBLE_HWND 120 $false $true
    Get-SelectedDoc
)
ConvertTo-Json -InputObject $names -Compress
"""
        with self._dummy_windows(sys.executable, sys.executable) as windows:
            env = {'VISIBLE_HWND': str(windows[0][1]()['hwnd']), 'ICONIC_HWND': str(windows[1][1]('iconic')['hwnd'])}
            selected = json.loads(self._run_ps_reflection(script, env=env))
        self.assertEqual(selected, ['minimized', 'login', 'login', 'usage', 'app'])

    def test_compiled_diagnose_uia_real_dummy_window_readonly(self):
        # Stage 2 & A6-05: Real dummy window probe kept isolated under interactive desktop guard.
        expected_landmarks = {
            'input_edit', 'send_button', 'stop_button', 'mode_picker',
            'ui_mode_buttons', 'folder_chip', 'approval_buttons', 'sidebar_toggle', 'response_groups',
        }
        with self._dummy_window() as (child, query):
            before = query()
            diag = self._helper_command('diagnose_uia', child.pid, '--timeout-ms=5000')
            after = query()
        self.assertTrue(diag['ok'], diag)
        self.assertFalse(diag['has_doc'])
        self.assertNotIn('hwnd', diag)
        self.assertTrue(diag['window_visible'])
        self.assertFalse(diag['iconic'])
        self.assertIsInstance(diag['doc_candidates'], list)
        self.assertEqual(set(diag['landmarks']), expected_landmarks)
        for forbidden in ('last_reply', 'input_draft', 'input_draft_len'):
            self.assertNotIn(forbidden, diag)
        self.assertEqual(
            (after['visible'], after['iconic'], after['foreground'], after['alpha'], after['ex_style']),
            (before['visible'], before['iconic'], before['foreground'], before['alpha'], before['ex_style']),
        )

    _SELECTOR_PS = r"""
$type = $__type
$flags = [Reflection.BindingFlags]'Static,NonPublic,Public'
function Invoke-Helper($name, [object[]]$values) {
    $type.GetMethod($name, $flags).Invoke($null, $values)
}
$out = @{}

# 1. IsAccountControl (A6-10)
$out.acct = @(
    (Invoke-Helper IsAccountControl @('', '', '', 'https://accounts.google.com/SignOutOptions?hl=en')),
    (Invoke-Helper IsAccountControl @('Google 账号: test', '', '', '')),
    (Invoke-Helper IsAccountControl @('Google Account: test', '', '', '')),
    (Invoke-Helper IsAccountControl @('', 'gb_account_btn', '', '')),
    (Invoke-Helper IsAccountControl @('Settings', 'btn', 'settings-id', 'https://gemini.google.com/app'))
)

# 2. IsNewChatControl (A6-10)
$out.new_chat = @(
    (Invoke-Helper IsNewChatControl @('New chat', '', '', '', $false)),
    (Invoke-Helper IsNewChatControl @('新对话', '', '', '', $false)),
    (Invoke-Helper IsNewChatControl @('', '', '', 'https://gemini.google.com/app', $true)),
    (Invoke-Helper IsNewChatControl @('', '', '', 'https://gemini.google.com/app', $false)),
    (Invoke-Helper IsNewChatControl @('', 'new-chat-button', '', '', $false)),
    (Invoke-Helper IsNewChatControl @('Help', 'btn', 'help', 'https://gemini.google.com/app/abc123', $true))
)

# 3. IsResponseActionButton (A6-10)
$out.resp_act = @(
    (Invoke-Helper IsResponseActionButton @('Good response', '', '')),
    (Invoke-Helper IsResponseActionButton @('答得好', '', '')),
    (Invoke-Helper IsResponseActionButton @('', 'thumb-up-button', '')),
    (Invoke-Helper IsResponseActionButton @('', 'thumb-copy-button', '')),
    (Invoke-Helper IsResponseActionButton @('', 'response-action', 'copy-id')),
    (Invoke-Helper IsResponseActionButton @('Submit', 'btn', 'submit-id'))
)

# 4. IsSidebarToggleControl (A6-10)
$c1 = [object[]]@('收起边栏', '', '', $false)
$r1 = Invoke-Helper IsSidebarToggleControl $c1
$c2 = [object[]]@('展开边栏', '', '', $false)
$r2 = Invoke-Helper IsSidebarToggleControl $c2
$c3 = [object[]]@('Main menu', '', '', $false)
$r3 = Invoke-Helper IsSidebarToggleControl $c3
$c4 = [object[]]@('', 'side-nav-menu-button', '', $false)
$r4 = Invoke-Helper IsSidebarToggleControl $c4
$c5 = [object[]]@('Other', 'btn', 'other', $false)
$r5 = Invoke-Helper IsSidebarToggleControl $c5
$out.sidebar = @(@($r1, $c1[3]), @($r2, $c2[3]), @($r3, $c3[3]), @($r4, $c4[3]), @($r5, $c5[3]))

# 5. ParseUiModeFromControl (A6-10)
$seg = 'gem-segmented-button-action'
$out.ui_mode = @(
    (Invoke-Helper ParseUiModeFromControl @('Task', '', '')),
    (Invoke-Helper ParseUiModeFromControl @('对话', '', '')),
    (Invoke-Helper ParseUiModeFromControl @('Switch to Task mode', $seg, '')),
    (Invoke-Helper ParseUiModeFromControl @('', $seg, 'mode-task-btn')),
    (Invoke-Helper ParseUiModeFromControl @('', $seg, 'chat-mode-btn')),
    (Invoke-Helper ParseUiModeFromControl @('', 'plain-btn', 'mode-task-btn'))
)

# 6. A5-07: HasReparseAncestor, ordinary directory -> Invalid, CloakFileLock under junction ancestor
$out.anc_real = Invoke-Helper HasReparseAncestor @($env:REAL_FILE)
$out.anc_junc = Invoke-Helper HasReparseAncestor @($env:VIA_JUNC)
$out.dir_status = (Invoke-Helper TryReadCloakStateStatus @($env:PLAIN_DIR, $null)).ToString()
$out.junc_status = (Invoke-Helper TryReadCloakStateStatus @($env:VIA_JUNC, $null)).ToString()
$lockType = $type.GetNestedType('CloakFileLock', [Reflection.BindingFlags]'NonPublic')
$tryAcq = $lockType.GetMethod('TryAcquire', [Reflection.BindingFlags]'Static,Public')
$acqArgs = [object[]]@([string]$env:VIA_JUNC, [int]100, $null)
$out.lock_via_junc = $tryAcq.Invoke($null, $acqArgs)
if ($null -ne $acqArgs[2]) { $acqArgs[2].Dispose() }

# 7. A5-08: Non-EN/ZH language-independent stop & approval/deny markers
$out.stop_css_stop = Invoke-Helper IsStopButton @('Arrêter', 'send-button stop')
$out.stop_css_send = Invoke-Helper IsStopButton @('Envoyer', 'send-button')
$out.send_blocked_by_stop = Invoke-Helper IsSendButton @('Arrêter', 'send-button stop')
$out.stop_ctrl_aid = Invoke-Helper IsStopControl @('Arrêter', '', 'stop-generating-btn')
$appArgs = [object[]]@('Autoriser', 'tool-approve-btn', '', $false)
$out.app_marker = Invoke-Helper IsApprovalButton $appArgs
$out.app_high_conf = $appArgs[3]
$denyArgs = [object[]]@('Refuser', '', 'tool-deny-btn', $false)
$out.deny_marker = Invoke-Helper IsDenyButton $denyArgs
$out.deny_strong = $denyArgs[3]

# 8. A5-11: Dead methods removed
$out.set_ex_style_exists = ($null -ne $type.GetMethod('SetExStyle', $flags))
$out.clear_cloak_state_exists = ($null -ne $type.GetMethod('ClearCloakState', $flags))

# 9. P-06: Structural IsLoginControl and IsModePickerControl predicates
$out.login_ctrl = @(
    (Invoke-Helper IsLoginControl @('', '', '', 'https://accounts.google.com/v3/signin/identifier')),
    (Invoke-Helper IsLoginControl @('', '', '', 'https://gemini.google.com/u/0/signin')),
    (Invoke-Helper IsLoginControl @('', '', '', 'https://accounts.google.com/RotateCookiesPage')),
    (Invoke-Helper IsLoginControl @('Sign in', '', '', '')),
    (Invoke-Helper IsLoginControl @('登录', '', '', '')),
    (Invoke-Helper IsLoginControl @('Se connecter', 'google-sign-in-btn', '', '')),
    (Invoke-Helper IsLoginControl @('Anmelden', '', 'login-button-primary', '')),
    (Invoke-Helper IsLoginControl @('Send', 'send-button', 'send-id', 'https://gemini.google.com/app'))
)
$out.mode_picker_ctrl = @(
    (Invoke-Helper IsModePickerControl @('Modèle', 'input-area-switch', '')),
    (Invoke-Helper IsModePickerControl @('Modèle', '', 'model-selector-btn')),
    (Invoke-Helper IsModePickerControl @('模式选择器', '', '')),
    (Invoke-Helper IsModePickerControl @('Stop', 'model-picker', '')),
    (Invoke-Helper IsModePickerControl @('Modèle', 'model-picker', 'stop-generating')),
    (Invoke-Helper IsModePickerControl @('Send', 'model-picker', '')),
    (Invoke-Helper IsModePickerControl @('Settings', 'btn', 'settings-id'))
)

# 10. Audit-3 C# hardening (R3-05/A5-02, A5-07, A5-09, A5-10)
$out.struct_stop = @(
    (Invoke-Helper HasStructuralStopMarker @('stop-button', '')),
    (Invoke-Helper HasStructuralStopMarker @('send-button stop', '')),
    (Invoke-Helper HasStructuralStopMarker @('', 'stop-generating-btn')),
    (Invoke-Helper HasStructuralStopMarker @('send-button', 'plain'))
)
$out.exact_stop = @(
    (Invoke-Helper IsExactStopName @('Stop')),
    (Invoke-Helper IsExactStopName @('停止')),
    (Invoke-Helper IsExactStopName @('Stop generating')),
    (Invoke-Helper IsExactStopName @('How to stop generating hallucinations'))
)
$out.app_redact = @(
    (Invoke-Helper RedactUrl @('app:secret_token/path?x=1')),
    (Invoke-Helper RedactUrl @('app:///C:/secret.txt')),
    (Invoke-Helper RedactUrl @('app://')),
    (Invoke-Helper RedactUrl @("app://bundle/a`nb")),
    (Invoke-Helper RedactUrl @('app://bundle/index.html?token=1'))
)
$out.picker_scores = @(
    (Invoke-Helper ScoreModePickerButton @('Neon', 'input-area-switch', $true, $false)),
    (Invoke-Helper ScoreModePickerButton @('Neon', 'input-area-switch', $false, $true))
)
$out.mini_titles = @(
    (Invoke-Helper IsPrimaryMainWindowMeta @('Chrome_WidgetWin_1', 'Gemini - Minimalist', 820, 620, [long]0)),
    (Invoke-Helper IsPrimaryMainWindowMeta @('Chrome_WidgetWin_1', 'Minikube - Gemini', 820, 620, [long]0)),
    (Invoke-Helper IsPrimaryMainWindowMeta @('Chrome_WidgetWin_1', 'Minimum', 820, 620, [long]0)),
    (Invoke-Helper IsPrimaryMainWindowMeta @('Chrome_WidgetWin_1', 'Gemini Mini', 820, 620, [long]0)),
    (Invoke-Helper IsPrimaryMainWindowMeta @('Chrome_WidgetWin_1', 'Google Gemini Minibar', 820, 620, [long]0)),
    (Invoke-Helper IsPrimaryMainWindowMeta @('Chrome_WidgetWin_1', 'Mini - Quick', 820, 620, [long]0))
)

ConvertTo-Json -InputObject $out -Depth 5 -Compress
"""

    def test_compiled_selector_predicates_and_audit_hardening(self):
        # A6-10 (5 selector predicates), A5-07 (HasReparseAncestor + dir -> Invalid),
        # A5-08 (non-EN/ZH stop/approval markers), A5-11 (dead SetExStyle/ClearCloakState removed).
        real_sub = self.tmp / 'anc_real' / 'nested'
        real_sub.mkdir(parents=True)
        real_file = real_sub / 'primary_cloak.json'
        real_file.write_text('{}', encoding='utf-8')
        junc_anc = self.tmp / 'anc_junc'
        self._mk_junction(junc_anc, self.tmp / 'anc_real')
        via_junc = junc_anc / 'nested' / 'primary_cloak.json'
        plain_dir = self.tmp / 'plain_dir_not_file'
        plain_dir.mkdir()
        script = self._SELECTOR_PS
        r = json.loads(self._run_ps_reflection(script, env={
            'REAL_FILE': str(real_file), 'VIA_JUNC': str(via_junc), 'PLAIN_DIR': str(plain_dir),
        }))
        self.assertEqual(r['acct'], [True, True, True, True, False])
        self.assertEqual(r['new_chat'], [True, True, True, False, True, False])
        self.assertEqual(r['resp_act'], [True, True, True, False, False, False])
        self.assertEqual(r['sidebar'], [[True, True], [True, False], [True, False], [True, False], [False, False]])
        self.assertEqual(r['ui_mode'], ['task', 'chat', 'task', 'task', 'chat', ''])
        self.assertIs(r['anc_real'], False)
        self.assertIs(r['anc_junc'], True)
        self.assertEqual(r['dir_status'], 'Invalid')
        self.assertEqual(r['junc_status'], 'Invalid')
        self.assertIs(r['lock_via_junc'], False)
        self.assertIs(r['stop_css_stop'], True)
        self.assertIs(r['stop_css_send'], False)
        self.assertIs(r['send_blocked_by_stop'], False)
        self.assertIs(r['stop_ctrl_aid'], True)
        self.assertIs(r['app_marker'], True)
        self.assertIs(r['app_high_conf'], True)
        self.assertIs(r['deny_marker'], True)
        self.assertIs(r['deny_strong'], True)
        self.assertIs(r['set_ex_style_exists'], False)
        self.assertIs(r['clear_cloak_state_exists'], False)
        self.assertEqual(r['login_ctrl'], [True, True, False, True, True, True, True, False])
        self.assertEqual(r['mode_picker_ctrl'], [True, True, True, False, False, False, False])
        self.assertEqual(r['struct_stop'], [True, True, True, False])
        self.assertEqual(r['exact_stop'], [True, True, True, False])
        self.assertEqual(r['app_redact'], [
            'app://<redacted>', 'app://<redacted>', 'app://<redacted>', 'app://<redacted>', 'app://bundle/index.html',
        ])
        self.assertGreater(r['picker_scores'][0], r['picker_scores'][1])
        self.assertEqual(r['mini_titles'], [True, True, True, False, False, False])

    _WPF_WINDOW_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase
[System.Windows.Media.RenderOptions]::ProcessRenderMode = [System.Windows.Interop.RenderMode]::SoftwareOnly

$win = [System.Windows.Window]::new()
$win.Title = 'Gemini UIA Probe'
$win.ShowActivated = $false
$win.ShowInTaskbar = $false
$win.WindowStyle = [System.Windows.WindowStyle]::ToolWindow
$win.WindowStartupLocation = [System.Windows.WindowStartupLocation]::Manual
$win.Left = -20000
$win.Top = -20000
$win.Width = 420
$win.Height = 280

$panel = [System.Windows.Controls.StackPanel]::new()

"""
    _WPF_SHOW_PS = r"""
$win.Content = $panel

$timer = [System.Windows.Threading.DispatcherTimer]::new()
$timer.Interval = [TimeSpan]::FromMilliseconds(40)
$timer.Add_Tick({
    if ([System.IO.File]::Exists($env:STOP_FILE)) {
        $timer.Stop()
        $win.Close()
    }
})
$win.Add_Loaded({
    $timer.Start()
    $h = ([System.Windows.Interop.WindowInteropHelper]::new($win)).Handle.ToInt64()
    [Console]::Out.WriteLine("{`"hwnd`":$h}")
    [Console]::Out.Flush()
})
$null = $win.ShowDialog()
"""
    _WPF_CLIENT_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName WindowsBase
$asm = [Reflection.Assembly]::LoadFile($env:HELPER)
$t = $asm.GetType('GeminiDockUiaHelper')
$flags = [Reflection.BindingFlags]'Static,NonPublic,Public'
function Invoke-H($name, [object[]]$vals) {
    $method = $t.GetMember($name, $flags) | Where-Object { $_.GetParameters().Count -eq $vals.Count }
    $method.Invoke($null, $vals)
}

$hwnd = [IntPtr][Int64]$env:TARGET_HWND
$out = @{}

"""

    def _run_wpf_probe(self, content, probe):
        if not has_interactive_desktop():
            self.skipTest('No interactive input desktop')
        target_ps = self._WPF_WINDOW_PS + content + self._WPF_SHOW_PS
        inspect_ps = self._WPF_CLIENT_PS + probe
        stop_file = self.tmp / 'wpf_stop.flag'
        encoded = base64.b64encode(target_ps.encode('utf-16le')).decode('ascii')
        target = subprocess.Popen(
            [PS5, '-STA', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
            cwd=self.tmp, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, 'STOP_FILE': str(stop_file)},
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            try:
                ready = read_json_line(target.stdout, timeout=15.0)
            except BaseException as exc:
                with suppress(OSError):
                    target.kill()
                err_txt = ''
                if target.stderr is not None:
                    with suppress(OSError):
                        err_txt = target.stderr.read().decode('utf-8', errors='replace')
                raise AssertionError(f'WPF UIA target failed to start: {exc}; stderr={err_txt!r}') from exc
            hwnd = int(ready['hwnd'])
            self.assertGreater(hwnd, 0)
            # Run UIA client in an isolated PS5 process so UIAutomationCore does not mutate
            # process-wide DPI awareness on the shared reflection worker.
            insp_enc = base64.b64encode(inspect_ps.encode('utf-16le')).decode('ascii')
            insp = subprocess.run(
                [PS5, '-NoProfile', '-NonInteractive', '-EncodedCommand', insp_enc],
                cwd=self.tmp, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=25,
                env={**os.environ, 'HELPER': str(self._shared_helper_exe), 'TARGET_HWND': str(hwnd)},
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(insp.returncode, 0, (insp.stdout, insp.stderr))
            raw = insp.stdout
        finally:
            with suppress(OSError):
                stop_file.write_text('1', encoding='ascii')
            try:
                target.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    target.kill()
                with suppress(OSError, subprocess.TimeoutExpired):
                    target.wait(timeout=3.0)
            for pipe in (target.stdout, target.stderr):
                if pipe is not None:
                    with suppress(OSError):
                        pipe.close()
        return json.loads(raw.strip())

    _WPF_CONTROLS_PS = r"""
$edit = [System.Windows.Controls.TextBox]::new()
$edit.Text = 'initial draft'
[System.Windows.Automation.AutomationProperties]::SetAutomationId($edit, 'prompt-input')
[System.Windows.Automation.AutomationProperties]::SetName($edit, 'Enter a prompt for Gemini')

$lbl = [System.Windows.Controls.TextBlock]::new()
$lbl.Text = 'Hello from local UIA'
[System.Windows.Automation.AutomationProperties]::SetAutomationId($lbl, 'resp-label')

$btn = [System.Windows.Controls.Button]::new()
$btn.Content = 'Send'
[System.Windows.Automation.AutomationProperties]::SetAutomationId($btn, 'send-btn')
$btn.Add_Click({ $lbl.Text = 'Hello from local UIA [clicked]' })

$chk = [System.Windows.Controls.CheckBox]::new()
$chk.Content = 'Task'
$chk.IsChecked = $true
[System.Windows.Automation.AutomationProperties]::SetAutomationId($chk, 'mode-task')

$null = $panel.Children.Add($edit)
$null = $panel.Children.Add($btn)
$null = $panel.Children.Add($chk)
$null = $panel.Children.Add($lbl)
"""
    _WPF_CACHE_PS = r"""
# 1. MakeWalkDocCache + WalkForDocs traverses real cross-process UIA child tree
$docCache = Invoke-H MakeWalkDocCache @()
$docScope = $docCache.Activate()
try {
    $walkRoot = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
    $docCandType = $t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic')
    $listType = [Collections.Generic.List`1].MakeGenericType($docCandType)
    $cands = [Activator]::CreateInstance($listType)
    $walkArgs = [object[]]@($walkRoot, [int]0, [int]8, $hwnd, $true, $cands, [int]500, $false, $docCache, $true)
    $null = Invoke-H WalkForDocs $walkArgs
    $out.walk_seen = 500 - [int]$walkArgs[6]
} finally {
    $docScope.Dispose()
}

$root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)

# 2. MakeCtrlCache + CachedValue / TryReadValue / ValuePattern / TryReadText / ScoreInputEdit / InvokeEl / Toggle
$ctrlCache = Invoke-H MakeCtrlCache @()
$scope1 = $ctrlCache.Activate()
try {
    $all = $root.FindAll([System.Windows.Automation.TreeScope]::Subtree, [System.Windows.Automation.Condition]::TrueCondition)
    $editEl = $null
    $btnEl = $null
    $chkEl = $null
    foreach ($el in $all) {
        $ct = $el.Cached.ControlType
        $aid = $el.Cached.AutomationId
        $null = $el.Cached.Name
        $null = $el.Cached.ClassName
        $null = $el.Cached.IsEnabled
        $null = $el.Cached.IsOffscreen
        if ($aid -eq 'prompt-input' -and $ct -eq [System.Windows.Automation.ControlType]::Edit) { $editEl = $el }
        if ($aid -eq 'send-btn' -and $ct -eq [System.Windows.Automation.ControlType]::Button) { $btnEl = $el }
        if ($aid -eq 'mode-task' -and $ct -eq [System.Windows.Automation.ControlType]::CheckBox) { $chkEl = $el }
    }
    if ($null -eq $editEl -or $null -eq $btnEl -or $null -eq $chkEl) {
        $seen = @($all | ForEach-Object { "$($_.Cached.ControlType.ProgrammaticName)|$($_.Cached.AutomationId)|$($_.Cached.Name)" }) -join '; '
        throw "Missing WPF controls: $seen"
    }
    $out.found_controls = $true
    $out.cached_val_before = Invoke-H CachedValue @($editEl)
    $rvBefore = [object[]]@($editEl, $null)
    $out.read_val_before_ok = Invoke-H TryReadValue $rvBefore
    $out.val_before = [string]$rvBefore[1]
    $vp = $editEl.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
    $vp.SetValue('updated via uia')
    $rvAfter = [object[]]@($editEl, $null)
    $out.read_val_after_ok = Invoke-H TryReadValue $rvAfter
    $out.val_after = [string]$rvAfter[1]
    $rtArgs = [object[]]@($editEl, [int]256, $null, $null)
    $out.try_read_ok = Invoke-H TryReadText $rtArgs
    $out.text_after = ([string]$rtArgs[2]).Trim()
    $out.try_read_err = [string]$rtArgs[3]
    $scoreArgs = [object[]]@($editEl, $root, $false)
    $out.input_score = Invoke-H ScoreInputEdit $scoreArgs
    $out.invoked = Invoke-H InvokeEl @($btnEl)
    $out.toggled_before = Invoke-H IsButtonToggledOn @($chkEl)
    $null = Invoke-H ActivateUiMode @($chkEl)
    $out.toggled_after = Invoke-H IsButtonToggledOn @($chkEl)
} finally {
    $scope1.Dispose()
}

$btnCache = Invoke-H MakeButtonCache @($false)
$scope2 = $btnCache.Activate()
try {
    $btns = $root.FindAll([System.Windows.Automation.TreeScope]::Subtree,
        [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
            [System.Windows.Automation.ControlType]::Button))
    $out.btn_count = $btns.Count
} finally {
    $scope2.Dispose()
}

# 3. Observe button click side-effect on TextBlock via UIA
$sw = [Diagnostics.Stopwatch]::StartNew()
$collected = ''
do {
    $txtEl = $root.FindFirst([System.Windows.Automation.TreeScope]::Subtree,
        [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'resp-label'))
    $collected = if ($txtEl -ne $null) { [string]$txtEl.Current.Name } else { '' }
    if ($collected.Contains('[clicked]')) { break }
    [Threading.Thread]::Sleep(25)
} while ($sw.ElapsedMilliseconds -lt 1500)
$out.collected_text = $collected
ConvertTo-Json -InputObject $out -Compress
"""

    def test_compiled_real_wpf_uia_cache_walk_value_and_invoke(self):
        # A6-07: Exercise real compiled GeminiDockUiaHelper UIA primitives (MakeWalkDocCache, WalkForDocs,
        # MakeCtrlCache, MakeButtonCache, CachedValue, TryReadValue, TryReadText, ValuePattern, InvokeEl,
        # IsButtonToggledOn, ActivateUiMode, ScoreInputEdit) cross-process against
        # a real off-screen local WPF UIA tree (native UIA providers, zero focus steal).
        r = self._run_wpf_probe(self._WPF_CONTROLS_PS, self._WPF_CACHE_PS)
        self.assertGreaterEqual(r['walk_seen'], 4)
        self.assertIs(r['found_controls'], True)
        self.assertEqual(r['cached_val_before'], 'initial draft')
        self.assertIs(r['read_val_before_ok'], True)
        self.assertEqual(r['val_before'], 'initial draft')
        self.assertIs(r['read_val_after_ok'], True)
        self.assertEqual(r['val_after'], 'updated via uia')
        self.assertIs(r['try_read_ok'], True)
        self.assertEqual(r['text_after'], 'updated via uia')
        self.assertEqual(r['try_read_err'], '')
        self.assertGreater(r['input_score'], 0)
        self.assertIs(r['invoked'], True)
        self.assertIs(r['toggled_before'], True)
        self.assertIs(r['toggled_after'], False)
        self.assertGreaterEqual(r['btn_count'], 1)
        self.assertIn('Hello from local UIA [clicked]', r['collected_text'])

    def test_compiled_inspect_counts_response_groups_for_bare_and_followup_routes(self):
        content = r"""
$user = [Windows.Controls.GroupBox]::new()
[Windows.Automation.AutomationProperties]::SetAutomationId($user, 'user-query-content-0')
$null = $panel.Children.Add($user)
foreach ($idx in @(1, 2)) {
    $group = [Windows.Controls.GroupBox]::new()
    [Windows.Automation.AutomationProperties]::SetAutomationId($group, "model-response-message-content-$idx")
    $null = $panel.Children.Add($group)
}
"""
        probe = r"""
$root = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Doc = $root
$cand.Hwnd = $hwnd
$cand.Score = 100
$cand.Url = 'https://gemini.google.com/app'
$bare = Invoke-H InspectDoc @($cand, $hwnd)
$cand.Url = 'https://gemini.google.com/app/abc123'
$follow = Invoke-H InspectDoc @($cand, $hwnd)
$out.bare_count = $bare['resp_count']
$out.follow_count = $follow['resp_count']
$out.bare_has_reply = $bare.ContainsKey('last_reply')
$out.follow_has_reply = $follow.ContainsKey('last_reply')
$out.direct_count = Invoke-H CountResponseGroups @($root)
ConvertTo-Json -InputObject $out -Compress
"""
        r = self._run_wpf_probe(content, probe)
        self.assertEqual(r['direct_count'], 2)
        self.assertEqual(r['bare_count'], 2)
        self.assertEqual(r['follow_count'], 2)
        self.assertFalse(r['bare_has_reply'])
        self.assertFalse(r['follow_has_reply'])

    def test_compiled_navigation_when_invoke_throws_after_dispatch(self):
        content = r"""
Add-Type -AssemblyName UIAutomationProvider, UIAutomationTypes
Add-Type -ReferencedAssemblies @(
    [Windows.Window].Assembly.Location, [Windows.UIElement].Assembly.Location,
    [Windows.Point].Assembly.Location, [Windows.Automation.Provider.IInvokeProvider].Assembly.Location,
    [Windows.Automation.ElementNotAvailableException].Assembly.Location, 'System.Xaml.dll'
) -TypeDefinition @'
using System.Windows.Automation.Peers;
using System.Windows.Automation.Provider;
using System.Windows.Controls;
public class Route : GroupBox {
    public string Url;
    protected override AutomationPeer OnCreateAutomationPeer() { return new Peer(this); }
    class Peer : GroupBoxAutomationPeer, IInvokeProvider, IValueProvider {
        readonly Route route;
        public Peer(Route owner) : base(owner) { route = owner; }
        protected override bool IsOffscreenCore() { return false; }
        protected override AutomationControlType GetAutomationControlTypeCore() {
            if (route.Tag != null) return AutomationControlType.Button;
            return route.Parent is Route ? AutomationControlType.Hyperlink : AutomationControlType.Document;
        }
        public override object GetPattern(PatternInterface pattern) {
            return pattern == PatternInterface.Invoke || pattern == PatternInterface.Value ? this : base.GetPattern(pattern);
        }
        public bool IsReadOnly { get { return true; } }
        public string Value { get { return route.Url; } }
        public void SetValue(string value) { throw new System.NotSupportedException(); }
        public void Invoke() {
            ((Route)route.Parent).Url = route.Url;
            throw new System.Windows.Automation.ElementNotAvailableException();
        }
    }
}
'@
$doc = [Route]::new()
$doc.Url = 'https://gemini.google.com/app/origin01'
$link = [Route]::new()
$link.Url = 'https://gemini.google.com/app/target01'
[Windows.Automation.AutomationProperties]::SetName($link, 'New chat')
$doc.Content = $link
$null = $panel.Children.Add($doc)
$stopDoc = [Route]::new()
$stopDoc.Url = $doc.Url
[Windows.Automation.AutomationProperties]::SetAutomationId($stopDoc, 'stop-doc')
$stop = [Route]::new()
$stop.Tag = 'button'
$stop.Url = $stopDoc.Url
[Windows.Automation.AutomationProperties]::SetName($stop, 'Stop')
$stopDoc.Content = $stop
$null = $panel.Children.Add($stopDoc)
"""
        probe = r"""
$root = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Score = 100
$cand.Doc = $root.FindFirst([Windows.Automation.TreeScope]::Descendants,
    [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ControlTypeProperty,
        [Windows.Automation.ControlType]::Document))
$out.open = Invoke-H CmdOpenConv @($cand, 'target01')
$out.new = Invoke-H CmdNewChat @($cand)
$t.GetField('_cmdBudgetMs', $flags).SetValue($null, [long]1200)
$t.GetField('_cmdSw', $flags).SetValue($null, [Diagnostics.Stopwatch]::StartNew())
$out.timeout = Invoke-H CmdNewChat @($cand)
$t.GetField('_cmdBudgetMs', $flags).SetValue($null, [long]0)
$cand.Doc = $root.FindFirst([Windows.Automation.TreeScope]::Descendants,
    [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, 'stop-doc'))
$out.stop = Invoke-H CmdStopGen @($cand, 'origin01')
ConvertTo-Json -InputObject $out -Depth 4 -Compress
"""
        result = self._run_wpf_probe(content, probe)
        self.assertTrue(result['open']['ok'], result)
        self.assertEqual(result['open']['conversation_id'], 'target01')
        self.assertEqual(result['new']['error'], 'new_chat_not_navigated')
        self.assertTrue(result['new']['clicked'])
        self.assertEqual(result['timeout']['error'], 'uia_timeout')
        self.assertTrue(result['timeout']['clicked'])
        self.assertFalse(result['stop']['stopped'])
        self.assertEqual(result['stop']['error'], 'stop_not_confirmed', result)

    def test_compiled_offscreen_approval_cards_and_unpaired_labels(self):
        content = r"""
foreach ($id in @('pair', 'edge', 'marker', 'deny-marker', 'unpaired')) {
    $doc = [Windows.Controls.GroupBox]::new()
    [Windows.Automation.AutomationProperties]::SetAutomationId($doc, $id)
    $card = [Windows.Controls.GroupBox]::new()
    $card.Content = [Windows.Controls.StackPanel]::new()
    $doc.Content = $card
    $null = $panel.Children.Add($doc)
    $allow = [Windows.Controls.Button]::new()
    $allow.Content = '允许'
    [Windows.Automation.AutomationProperties]::SetIsOffscreenBehavior($allow, 'Offscreen')
    $null = $card.Content.Children.Add($allow)
    if ($id -eq 'marker') {
        [Windows.Automation.AutomationProperties]::SetAutomationId($allow, 'permission-allow')
        continue
    }
    $deny = [Windows.Controls.Button]::new()
    $deny.Content = 'Cancel'
    [Windows.Automation.AutomationProperties]::SetIsOffscreenBehavior($deny, 'Offscreen')
    if ($id -eq 'pair') { $deny.Content = '跳过' }
    if ($id -eq 'edge') { $deny.Content = '拒绝' }
    if ($id -in @('edge', 'unpaired')) {
        [Windows.Automation.AutomationProperties]::SetIsOffscreenBehavior($allow, 'Onscreen')
    }
    if ($id -eq 'deny-marker') { [Windows.Automation.AutomationProperties]::SetAutomationId($deny, 'tool-deny') }
    $null = $card.Content.Children.Add($deny)
}
"""
        probe = r"""
$root = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Score = 100
$cand.Url = 'https://gemini.google.com/app/abc123'
foreach ($id in @('pair', 'edge', 'marker', 'deny-marker', 'unpaired')) {
    $cand.Doc = $root.FindFirst([Windows.Automation.TreeScope]::Descendants,
        [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, $id))
    $inspect = Invoke-H InspectDoc @($cand, $hwnd)
    $diag = Invoke-H CmdDiagnoseUia @($cand, $null, $hwnd)
    $out[$id] = @($inspect['needs_approval'], $diag['needs_approval'], $inspect['approval_buttons'])
}
ConvertTo-Json -InputObject $out -Depth 4 -Compress
"""
        result = self._run_wpf_probe(content, probe)
        for card in ('pair', 'edge', 'marker', 'deny-marker'):
            self.assertEqual(result[card], [True, True, ['允许']], card)
        self.assertEqual(result['unpaired'], [False, False, []])

    _WPF_DRAFT_PEERS_PS = r"""
Add-Type -AssemblyName UIAutomationProvider, UIAutomationTypes
Add-Type -ReferencedAssemblies @(
    [Windows.Window].Assembly.Location, [Windows.UIElement].Assembly.Location,
    [Windows.Point].Assembly.Location, [Windows.Automation.Provider.IInvokeProvider].Assembly.Location,
    [Windows.Automation.ElementNotAvailableException].Assembly.Location, 'System.Xaml.dll'
) -TypeDefinition @'
using System.Windows.Automation.Peers;
using System.Windows.Automation.Provider;
using System.Windows.Controls;
public class Draft : TextBox {
    protected override AutomationPeer OnCreateAutomationPeer() { return new Peer(this); }
    class Peer : TextBoxAutomationPeer, IValueProvider {
        public Peer(Draft edit) : base(edit) {}
        protected override string GetClassNameCore() { return "ql-editor"; }
        bool IValueProvider.IsReadOnly { get { return false; } }
        void IValueProvider.SetValue(string text) {
            var edit = (Draft)Owner;
            if (text == "" && edit.Tag != null) { edit.Tag = null; return; }
            edit.Text = text;
        }
        string IValueProvider.Value { get { return ""; } }
    }
}
public class ActionButton : Button {
    protected override AutomationPeer OnCreateAutomationPeer() { return new Peer(this); }
    class Peer : ButtonAutomationPeer {
        public Peer(ActionButton button) : base(button) {}
        protected override bool IsOffscreenCore() { return false; }
        protected override string GetClassNameCore() { return (string)((ActionButton)Owner).Tag; }
        protected override AutomationControlType GetAutomationControlTypeCore() {
            return GetClassNameCore() == "link" ? AutomationControlType.Hyperlink : AutomationControlType.Button;
        }
    }
}
public class Composer : GroupBox {
    protected override AutomationPeer OnCreateAutomationPeer() { return new Peer(this); }
    class Peer : GroupBoxAutomationPeer, IValueProvider {
        public Peer(Composer doc) : base(doc) {}
        public override object GetPattern(PatternInterface pattern) {
            return pattern == PatternInterface.Value ? this : base.GetPattern(pattern);
        }
        public bool IsReadOnly { get { return true; } }
        public string Value { get { return "https://gemini.google.com/app/abc123"; } }
        public void SetValue(string value) { throw new System.NotSupportedException(); }
    }
}
'@
"""

    def test_compiled_send_retries_dropped_invoke_with_long_quill_text(self):
        content = self._WPF_DRAFT_PEERS_PS + r"""
$doc = [Composer]::new()
$doc.Content = [Windows.Controls.StackPanel]::new()
$edit = [Draft]::new()
$send = [ActionButton]::new()
$send.Tag = 'send-button'
$send.Content = 'Send'
$send.Add_Click({
    $lengths = [Windows.Automation.AutomationProperties]::GetHelpText($edit)
    [Windows.Automation.AutomationProperties]::SetHelpText($edit, ($lengths + $edit.Text.Length + ','))
    if ($lengths) { $edit.Clear() }
})
$null = $doc.Content.Children.Add($edit)
$null = $doc.Content.Children.Add($send)
$null = $panel.Children.Add($doc)
"""
        probe = r"""
$root = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Doc = $root.FindFirst([Windows.Automation.TreeScope]::Descendants,
    [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ControlTypeProperty,
        [Windows.Automation.ControlType]::Group))
$cand.Score = 100
$cand.Hwnd = $hwnd
$sw = [Diagnostics.Stopwatch]::StartNew()
$out.send = Invoke-H CmdSend @($cand, ('test draft' * 40), 'abc123')
$out.elapsed = $sw.ElapsedMilliseconds
$edit = Invoke-H FindInputEdit @($cand.Doc)
$out.lengths = $edit.Current.HelpText
$out.value = Invoke-H TryValue @($edit)
ConvertTo-Json -InputObject $out -Compress
"""
        result = self._run_wpf_probe(content, probe)
        self.assertTrue(result['send']['ok'], result)
        self.assertTrue(result['send']['invoked'])
        self.assertEqual(result['send']['conversation_id'], 'abc123')
        self.assertEqual(result['value'], '')
        self.assertEqual(result['lengths'], '400,400,')
        self.assertGreaterEqual(result['elapsed'], 1200)

    def test_stop_confirm_modal_and_blocking_dialogs(self):
        content = self._WPF_DRAFT_PEERS_PS + r"""
function New-Action($name) {
    $b = [ActionButton]::new()
    $b.Tag = 'button'
    $b.Content = $name
    return $b
}
foreach ($id in @('after', 'open', 'disabled', 'missing', 'stuck', 'other', 'pair', 'approval', 'blank', 'prose')) {
    $doc = [Composer]::new()
    [Windows.Automation.AutomationProperties]::SetAutomationId($doc, $id)
    $null = $panel.Children.Add($doc)
    if ($id -eq 'blank') { continue }
    $box = [Windows.Controls.GroupBox]::new()
    $box.Content = [Windows.Controls.StackPanel]::new()
    [Windows.Automation.AutomationProperties]::SetIsOffscreenBehavior($box, 'Onscreen')
    $marker = switch ($id) {
        'pair' { 'actions' }
        'prose' { 'user-query' }
        'approval' { 'tool-approval' }
        default { 'mat-mdc-dialog-container' }
    }
    [Windows.Automation.AutomationProperties]::SetAutomationId($box, $marker)
    $name = switch ($id) {
        'other' { 'Learn more' }
        'approval' { 'Allow once' }
        'open' { '取消生成' }
        default { 'Stop task' }
    }
    if ($id -eq 'missing') {
        [Windows.Automation.AutomationProperties]::SetName($box, '取消生成？')
    } else {
        $confirm = New-Action $name
        $confirm.IsEnabled = $id -ne 'disabled'
        $confirm.Add_Click({
            [Windows.Automation.AutomationProperties]::SetHelpText($doc, 'clicked')
            if ($id -ne 'stuck') { $doc.Content = $null }
        }.GetNewClosure())
        $null = $box.Content.Children.Add($confirm)
    }
    $null = $box.Content.Children.Add((New-Action 'Cancel'))
    if ($id -eq 'after') {
        $stop = New-Action 'Stop generating'
        $stop.Add_Click({ $doc.Content = $box }.GetNewClosure())
        $doc.Content = $stop
    } else { $doc.Content = $box }
}
"""
        probe = r"""
$root = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Score = 100
foreach ($id in @('after', 'open', 'disabled', 'missing', 'stuck', 'other', 'pair', 'approval', 'blank', 'prose')) {
    $cand.Doc = $root.FindFirst([Windows.Automation.TreeScope]::Descendants,
        [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, $id))
    $inspect = Invoke-H InspectDoc @($cand, [IntPtr]::Zero)
    $diag = Invoke-H CmdDiagnoseUia @($cand, $null, [IntPtr]::Zero)
    $stop = Invoke-H CmdStopGen @($cand, 'abc123')
    $out[$id] = @{ stop = $stop; clicked = $cand.Doc.Current.HelpText; buttons = $diag.modal_buttons
        blocked = @($inspect.modal_blocked, $inspect.controls_summary.modal_blocked, $diag.modal_blocked) }
}
ConvertTo-Json -InputObject $out -Depth 6 -Compress
"""
        r = self._run_wpf_probe(content, probe)
        for key, row in r.items():
            with self.subTest(key=key):
                blocked = key not in ('blank', 'prose', 'approval', 'after')
                self.assertEqual(row['blocked'], [blocked] * 3, row)
                self.assertEqual(row['clicked'], 'clicked' if key in ('after', 'open', 'pair', 'stuck') else '', row)
                stop = row['stop']
                self.assertIs(stop['stopped'], key in ('after', 'open', 'pair'), row)
                if key in ('disabled', 'missing', 'stuck', 'other'):
                    self.assertFalse(stop['ok'], row)
                    self.assertTrue(stop['modal_blocked'], row)
                    self.assertEqual(stop['error'], 'modal_blocked' if key == 'other' else 'cancel_confirm_pending')
                    self.assertEqual(stop['modal_buttons'], row['buttons'])
                else:
                    self.assertTrue(stop['ok'], row)
        self.assertEqual(r['open']['buttons'], ['取消生成', 'Cancel'])

    def test_compiled_sidebar_expansion_restores_only_once(self):
        content = self._WPF_DRAFT_PEERS_PS + r"""
$doc = [Composer]::new()
$button = [ActionButton]::new()
$button.Tag = 'sidenav-toggle'
$button.Content = 'Open sidebar'
$button.Add_Click({
    if ($button.Content -eq 'Open sidebar') { $button.Content = 'Close sidebar' }
    else { $button.Content = 'Open sidebar' }
})
$doc.Content = $button
$null = $panel.Children.Add($doc)
"""
        probe = r"""
$root = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Doc = $root.FindFirst([Windows.Automation.TreeScope]::Descendants,
    [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ControlTypeProperty,
        [Windows.Automation.ControlType]::Group))
$cand.Score = 100
$btnCond = [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ControlTypeProperty,
    [Windows.Automation.ControlType]::Button)
$out.open = Invoke-H CmdOpenConv @($cand, 'missing01')
$out.after_open = [string]$cand.Doc.FindFirst([Windows.Automation.TreeScope]::Descendants, $btnCond).Current.Name
$out.close = Invoke-H CmdCollapseSidebar @($cand)
Start-Sleep -Milliseconds 150
$out.after_close = [string]$cand.Doc.FindFirst([Windows.Automation.TreeScope]::Descendants, $btnCond).Current.Name
$out.again = Invoke-H CmdCollapseSidebar @($cand)
Start-Sleep -Milliseconds 150
$out.after_again = [string]$cand.Doc.FindFirst([Windows.Automation.TreeScope]::Descendants, $btnCond).Current.Name
ConvertTo-Json -InputObject $out -Compress
"""
        r = self._run_wpf_probe(content, probe)
        self.assertEqual(r['open']['error'], 'conversation_not_found', r)
        self.assertTrue(r['open']['sidebar_expanded'])
        self.assertEqual(r['after_open'], 'Close sidebar')
        self.assertTrue(r['close']['ok'])
        self.assertNotIn('collapsed', r['close'])
        self.assertEqual(r['after_close'], 'Open sidebar')
        self.assertTrue(r['again']['ok'])
        self.assertEqual(r['after_again'], 'Open sidebar')

    def test_compiled_send_preserves_concurrent_text_and_guarded_cleanup(self):
        content = self._WPF_DRAFT_PEERS_PS + r"""
$doc = [Composer]::new()
$edit = [Draft]::new()
$edit.Add_TextChanged({
    if ($edit.Text -eq 'prompt') { $edit.Text = 'user draft' }
})
$doc.Content = $edit
$null = $panel.Children.Add($doc)
"""
        probe = r"""
$root = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Doc = $root.FindFirst([Windows.Automation.TreeScope]::Descendants,
    [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::ControlTypeProperty,
        [Windows.Automation.ControlType]::Group))
$cand.Score = 100
$out.send = Invoke-H CmdSend @($cand, 'prompt', 'abc123')
$edit = Invoke-H FindInputEdit @($cand.Doc)
$null = Invoke-H NudgeInput @([IntPtr]::Zero, $cand.Doc, $edit, 'prompt', $true)
$out.cleared = Invoke-H ClearUnsentPrompt @($cand.Doc, $edit, 'prompt', $true)
$argsRead = [object[]]@($edit, 256, $null)
$null = Invoke-H TryReadInputText $argsRead
$out.draft = $argsRead[2].Trim()
ConvertTo-Json -InputObject $out -Compress
"""
        r = self._run_wpf_probe(content, probe)
        self.assertEqual(r['send']['error'], 'user_draft_present', r)
        self.assertTrue(r['send']['concurrent_user_input'])
        self.assertEqual(r['send']['input_draft_len'], len('user draft'))
        self.assertFalse(r['cleared'])
        self.assertEqual(r['draft'], 'user draft')

    def test_disabled_mode_and_model_never_report_clicks(self):
        content = self._WPF_DRAFT_PEERS_PS + r"""
foreach ($name in @('Task', 'Neon')) {
    $button = [ActionButton]::new()
    $button.Tag = if ($name -eq 'Task') { 'gem-segmented-button-action' } else { 'model-picker' }
    $button.Content = $name
    $button.IsEnabled = $false
    $null = $panel.Children.Add($button)
}
"""
        probe = r"""
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Doc = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cand.Url = 'https://gemini.google.com/app/abc123'
$cand.Score = 100
$out.mode = Invoke-H CmdSetMode @($cand, 'task')
$out.model = Invoke-H CmdSetModel @($cand, 'carbon')
ConvertTo-Json -InputObject $out -Compress
"""
        r = self._run_wpf_probe(content, probe)
        for key in ('mode', 'model'):
            self.assertEqual(r[key]['error'], key + '_select_failed', r)
            self.assertIs(r[key]['clicked'], False, r)
            self.assertFalse(uia._selection_may_have_changed(r[key]))

    def test_compiled_mode_and_model_timeouts_only_report_dispatched_clicks(self):
        content = self._WPF_DRAFT_PEERS_PS + r"""
# Both actions are available, but neither updates the displayed selection.
$mode = [ActionButton]::new()
$mode.Tag = 'gem-segmented-button-action'
$mode.Content = 'Task'
$picker = [ActionButton]::new()
$picker.Tag = 'model-picker'
$picker.Content = 'Neon'
$list = [Windows.Controls.ListBox]::new()
[Windows.Automation.AutomationProperties]::SetAutomationId($list, 'gds-mode-switch-menu')
$option = [Windows.Controls.ListBoxItem]::new()
$option.Content = 'Carbon'
foreach ($el in @($list, $option)) {
    [Windows.Automation.AutomationProperties]::SetIsOffscreenBehavior($el, 'Onscreen')
}
$null = $list.Items.Add($option)
$null = $panel.Children.Add($mode)
$null = $panel.Children.Add($picker)
$null = $panel.Children.Add($list)
"""
        probe = r"""
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Doc = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cand.Url = 'https://gemini.google.com/app/abc123'
$cand.Score = 100
$clock = [Diagnostics.Stopwatch]::StartNew()
$t.GetField('_cmdSw', $flags).SetValue($null, $clock)
$budget = $t.GetField('_cmdBudgetMs', $flags)
$budget.SetValue($null, [long]1)
[Threading.Thread]::Sleep(10)
$out.beforeMode = Invoke-H CmdSetMode @($cand, 'task')
$out.beforeModel = Invoke-H CmdSetModel @($cand, 'carbon')
$budget.SetValue($null, [long]1800)
$clock.Restart()
$out.afterMode = Invoke-H CmdSetMode @($cand, 'task')
$clock.Restart()
$out.afterModel = Invoke-H CmdSetModel @($cand, 'carbon')
ConvertTo-Json -InputObject $out -Compress
"""
        r = self._run_wpf_probe(content, probe)
        for name in ('Mode', 'Model'):
            with self.subTest(name=name):
                self.assertEqual(r['before' + name]['error'], 'uia_timeout', r)
                self.assertIs(r['before' + name].get('clicked'), False, r)
                self.assertEqual(r['after' + name]['error'], 'uia_timeout', r)
                self.assertIs(r['after' + name].get('clicked'), True, r)

    def test_compiled_shell_login_and_send_confirmation_with_text_only_draft(self):
        content = self._WPF_DRAFT_PEERS_PS + r"""
foreach ($tag in @('button', 'link', 'account', 'login', 'send-button')) {
    $group = [Windows.Controls.GroupBox]::new()
    [Windows.Automation.AutomationProperties]::SetAutomationId($group, $tag)
    $group.Content = [Windows.Controls.StackPanel]::new()
    $null = $panel.Children.Add($group)
    $button = [ActionButton]::new()
    $button.Tag = $tag
    $button.Content = 'New chat'
    if ($tag -eq 'account') { $button.Content = 'Google Account' }
    if ($tag -eq 'login') { $button.Content = 'Sign in' }
    if ($tag -eq 'send-button') {
        $edit = [Draft]::new()
        $null = $group.Content.Children.Add($edit)
        $button.Content = 'Send'
        $button.Add_Click({ $edit.Tag = 'ignore first clear'; $edit.Text = 'still pending' })
    }
    $null = $group.Content.Children.Add($button)
}
"""
        probe = r"""
$root = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Hwnd = $hwnd
$cand.Score = 100
function Get-Group($tag) {
    $root.FindFirst([Windows.Automation.TreeScope]::Descendants,
        [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, $tag))
}
foreach ($tag in @('button', 'link', 'account', 'signin', 'external', 'login')) {
    $cand.Url = 'https://gemini.google.com/u/1/usage'
    $cand.Doc = Get-Group 'button'
    if ($tag -eq 'signin') { $cand.Url = 'https://accounts.google.com/v3/signin/identifier' }
    elseif ($tag -eq 'external') { $cand.Url = 'https://example.test/usage' }
    elseif ($tag -eq 'login') { $cand.Doc = $root }
    else { $cand.Doc = Get-Group $tag }
    $inspect = Invoke-H InspectDoc @($cand, $hwnd)
    $diag = Invoke-H CmdDiagnoseUia @($cand, $null, $hwnd)
    $out[$tag] = @($inspect['logged_in'], $diag['logged_in'], $inspect['needs_login'], $diag['needs_login'])
}
$cand.Doc = Get-Group 'send-button'
$cand.Url = 'https://gemini.google.com/app/abc123'
$out.send = Invoke-H CmdSend @($cand, ('test draft' * 40), 'abc123')
$out.value = Invoke-H TryValue @((Invoke-H FindInputEdit @($cand.Doc)))
$out.draft = (Invoke-H InspectDoc @($cand, $hwnd))['input_has_draft']
$out.uncleared = Invoke-H ClearUnsentPrompt @($cand.Doc, $null, $null, $false)
# With no usable old edit, only a fresh search after the soft timeout can clear this draft.
$budget = $t.GetField('_cmdBudgetMs', $flags)
$budget.SetValue($null, [long]1)
# Freeze elapsed time at the expired deadline. WPF SetValue can itself block for seconds.
$expired = [Diagnostics.Stopwatch]::StartNew()
Start-Sleep -Milliseconds 10
$expired.Stop()
$t.GetField('_cmdSw', $flags).SetValue($null, $expired)
$out.cleared = Invoke-H ClearUnsentPrompt @($cand.Doc, $null, $null, $false)
$out.budget = $budget.GetValue($null)
$budget.SetValue($null, [long]0)
$out.afterClear = (Invoke-H InspectDoc @($cand, $hwnd))['input_has_draft']
ConvertTo-Json -InputObject $out -Depth 4 -Compress
"""
        result = self._run_wpf_probe(content, probe)
        for tag in ('button', 'link', 'account'):
            self.assertEqual(result[tag], [True, True, False, False], result)
        for tag in ('signin', 'login'):
            self.assertEqual(result[tag], [False, False, True, True], result)
        self.assertEqual(result['external'], [False] * 4)
        self.assertEqual(result['value'], '')
        self.assertTrue(result['draft'], result)
        self.assertTrue(result['send']['invoked'])
        self.assertEqual(result['send']['error'], 'send_not_confirmed')
        self.assertIs(result['uncleared'], False)
        self.assertIs(result['cleared'], True)
        self.assertEqual(result['budget'], 1)
        self.assertIs(result['afterClear'], False)

    # Real WPF peers supply Chromium's UIA class names. The popup lives outside the document.
    _WPF_FOLDER_PS = r"""
Add-Type -AssemblyName UIAutomationProvider, UIAutomationTypes
Add-Type -ReferencedAssemblies @(
    [Windows.Window].Assembly.Location, [Windows.UIElement].Assembly.Location,
    [Windows.Point].Assembly.Location, [Windows.Automation.Provider.IInvokeProvider].Assembly.Location,
    [Windows.Automation.ElementNotAvailableException].Assembly.Location, 'System.Xaml.dll'
) -TypeDefinition @'
using System.Windows.Automation.Peers;
using System.Windows.Automation.Provider;
using System.Windows.Controls;

public class Prompt : TextBox {
    protected override AutomationPeer OnCreateAutomationPeer() { return new Peer(this); }
    class Peer : TextBoxAutomationPeer {
        public Peer(Prompt edit) : base(edit) {}
        protected override string GetClassNameCore() { return "ql-editor ql-blank"; }
    }
}

public class Chip : Button {
    protected override AutomationPeer OnCreateAutomationPeer() { return new Peer(this); }
    class Peer : ButtonAutomationPeer {
        public Peer(Chip button) : base(button) {}
        protected override string GetClassNameCore() { return (string)((Chip)Owner).Tag; }
    }
}

public class FolderList : ListBox {
    protected override AutomationPeer OnCreateAutomationPeer() { return new Peer(this); }
    class Peer : ListBoxAutomationPeer {
        public Peer(FolderList list) : base(list) {}
        protected override string GetClassNameCore() { return "connect-folder-list"; }
        protected override bool IsOffscreenCore() { return !Owner.IsVisible; }
        protected override ItemAutomationPeer CreateItemAutomationPeer(object item) {
            return new Option(item, this);
        }
    }
    // Invoke re-renders the option without selecting or closing the list.
    class Option : ListBoxItemAutomationPeer, IInvokeProvider {
        readonly FolderList list;
        public Option(object item, Peer parent) : base(item, parent) { list = (FolderList)parent.Owner; }
        public override object GetPattern(PatternInterface pattern) {
            return pattern == PatternInterface.Invoke ? this : base.GetPattern(pattern);
        }
        public void Invoke() { list.Items[0] = Item.ToString() + @"\"; }
    }
}
'@

function Add-Group($parent, $id) {
    $group = [Windows.Controls.GroupBox]::new()
    [Windows.Automation.AutomationProperties]::SetAutomationId($group, $id)
    $group.Content = [Windows.Controls.StackPanel]::new()
    $null = $parent.Children.Add($group)
    return $group.Content
}
$composer = Add-Group $panel 'composer'
$edit = [Prompt]::new()
$edit.Text = 'placeholder text'
$null = $composer.Children.Add($edit)
$chip = [Chip]::new()
$chip.Tag = 'folder-chip'
$chip.Content = 'Connect'
$null = $composer.Children.Add($chip)
$disabled = [Chip]::new()
$disabled.Tag = 'folder-chip has-selection'
$disabled.IsEnabled = $false
$null = $composer.Children.Add($disabled)
foreach ($id in @('model-response-message-content-1', 'bard-sidenav')) {
    $ignored = Add-Group $composer $id
    $decoy = [Chip]::new()
    $decoy.Tag = 'folder-chip has-selection'
    $null = $ignored.Children.Add($decoy)
    $null = $ignored.Children.Add([FolderList]::new())
}
$list = [FolderList]::new()
$null = $list.Items.Add('Repo E:\Work\Repo')
$list.Visibility = 'Collapsed'
$null = $panel.Children.Add($list)
$chip.Add_Click({
    if ($list.IsVisible) { $list.Visibility = 'Collapsed' } else { $list.Visibility = 'Visible' }
})
$list.Add_SelectionChanged({
    if ($list.SelectedIndex -eq 0) {
        $chip.Tag = 'folder-chip has-selection'
        $chip.Content = 'Repo'
        $list.Visibility = 'Collapsed'
    }
})
$prose = Add-Group $panel 'model-response-message-content-2'
$card = Add-Group $prose 'action-card'
foreach ($parent in @($prose, $card)) {
    $allow = [Windows.Controls.Button]::new()
    $allow.Content = 'Allow once'
    $null = $parent.Children.Add($allow)
}
"""

    _WPF_FOLDER_PROBE_PS = r"""
$root = [Windows.Automation.AutomationElement]::FromHandle($hwnd)
$doc = $root.FindFirst([Windows.Automation.TreeScope]::Descendants,
    [Windows.Automation.PropertyCondition]::new([Windows.Automation.AutomationElement]::AutomationIdProperty, 'composer'))
$cand = [Activator]::CreateInstance($t.GetNestedType('DocCandidate', [Reflection.BindingFlags]'NonPublic'))
$cand.Doc = $doc
$cand.Hwnd = $hwnd
$cand.Score = 100
$cand.Url = 'https://gemini.google.com/app/abc123'
$before = Invoke-H InspectDoc @($cand, $hwnd)
$out.blank = @($before['has_quill'], $before['input_has_draft'], $before['input_draft_len'])
$out.before = $before['has_folder_selection']
$chipArgs = [object[]]@($doc, $null, $null)
$chip = Invoke-H FindFolderChipButton $chipArgs
# Cache-only elements throw InvalidOperationException when asked for a current pattern.
$stale = $chip.GetUpdatedCache((Invoke-H MakeButtonCache @($true)))
$patternArgs = [object[]]@($doc, $stale)
$null = Invoke-H FolderChipPattern $patternArgs
$out.refreshed_chip = $patternArgs[1].Current.Name
function Wait-List([bool]$expected) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    do {
        $visible = Invoke-H HasVisibleFolderList @($root)
        if ($visible -eq $expected) { return $visible }
        [Threading.Thread]::Sleep(25)
    } while ($sw.ElapsedMilliseconds -lt 3000)
    return $visible
}
$out.closed = Invoke-H HasVisibleFolderList @($root)
$out.opened = Invoke-H InvokeEl @($chip)
$out.visible = Wait-List $true
$t.GetField('_cmdBudgetMs', $flags).SetValue($null, [long]1)
$timer = [Diagnostics.Stopwatch]::StartNew()
$t.GetField('_cmdSw', $flags).SetValue($null, $timer)
[Threading.Thread]::Sleep(10)
$out.expired_list = Invoke-H HasVisibleFolderList @($root)
$null = Invoke-H CollapseExistingControl @($chip)
$t.GetField('_cmdBudgetMs', $flags).SetValue($null, [long]0)
$out.doc_only = Invoke-H HasVisibleFolderList @($doc)
$out.expanded = Invoke-H IsFolderChipExpanded @($doc, $chip, $root)
$out.collapse = Invoke-H TryCollapseFolderChip @($doc, $chip, $root)
$out.after_collapse = Wait-List $false
$out.closed_again = Invoke-H TryCollapseFolderChip @($doc, $chip, $root)
$out.unmounted = Invoke-H CmdSetFolder @($cand, 'E:\Other')
$out.after_miss = Wait-List $false
$out.bind = Invoke-H CmdSetFolder @($cand, 'E:\Work\Repo\child')
$out.after = (Invoke-H InspectDoc @($cand, $hwnd))['has_folder_selection']
$out.rebind = Invoke-H CmdSetFolder @($cand, 'E:\Work\Repo')
$out.after_rebind = Wait-List $false
$cand.Doc = $root
$all = Invoke-H InspectDoc @($cand, $hwnd)
$out.approval = @($all['needs_approval'], $all['approval_buttons'].Count)
$diag = Invoke-H CmdDiagnoseUia @($cand, $null, $hwnd)
$out.chips = $diag['landmarks']['folder_chip']
ConvertTo-Json -InputObject $out -Depth 6 -Compress
"""

    def test_compiled_wpf_blank_action_card_and_folder_chip(self):
        r = self._run_wpf_probe(self._WPF_FOLDER_PS, self._WPF_FOLDER_PROBE_PS)
        self.assertEqual(r['blank'], [True, False, 0], r)
        self.assertEqual(r['refreshed_chip'], 'Connect')
        self.assertEqual(r['approval'], [True, 1], r)
        self.assertIs(r['before'], False, r)
        for key in ('closed', 'expired_list', 'doc_only', 'after_collapse', 'closed_again', 'after_miss', 'after_rebind'):
            self.assertIs(r[key], False, (key, r))
        for key in ('opened', 'visible', 'expanded', 'collapse', 'after'):
            self.assertIs(r[key], True, (key, r))
        self.assertEqual(r['unmounted']['reason'], 'folder_not_mounted')
        self.assertTrue(r['bind']['bound'], r)
        self.assertNotIn('method', r['bind'])
        self.assertNotIn('option_name', r['bind'])
        self.assertTrue(r['rebind']['already_selected'], r)
        self.assertEqual(r['chips']['count'], 2)
        top = r['chips']['top_candidates'][0]
        self.assertEqual((top['class_name'], top['name_preview']), ('folder-chip has-selection', '[redacted]'))

    _AUDIT4_PS = r"""
$t = $__type
$bf = [Reflection.BindingFlags]'Static,NonPublic,Public'
function Invoke-H($name, [object[]]$vals) { $t.GetMethod($name, $bf).Invoke($null, $vals) }

$out = @{}
# A6-06: isolated env vars forwarded into persistent PS5 reflection worker
$out.env = @{
    APPDATA = $env:APPDATA
    LOCALAPPDATA = $env:LOCALAPPDATA
    USERPROFILE = $env:USERPROFILE
    GEMINI_BUS_STATE_DIR = $env:GEMINI_BUS_STATE_DIR
    GEMINI_BUS_CENTRAL_DIR = $env:GEMINI_BUS_CENTRAL_DIR
}

# A5-02: exact RESERVED_CONV_SEGMENTS + ExtractConvId on newly added reserved segments
$resSet = $t.GetField('RESERVED_CONV_SEGMENTS', $bf).GetValue($null)
$out.reserved_segments = @($resSet)
$out.conv_ids = @(
    (Invoke-H ExtractConvId @('https://gemini.google.com/app/new')),
    (Invoke-H ExtractConvId @('https://gemini.google.com/app/saved-info')),
    (Invoke-H ExtractConvId @('https://gemini.google.com/app/search')),
    (Invoke-H ExtractConvId @('https://gemini.google.com/app/accounts')),
    (Invoke-H ExtractConvId @('https://gemini.google.com/app/abc123def'))
)

# R4-03: InvokeElDetailed + preserved 1-arg InvokeEl
$invArgs = [object[]]@($null, $false)
$out.invoke_detailed = @((Invoke-H InvokeElDetailed $invArgs), [bool]$invArgs[1])
$out.invoke_1arg = [bool](Invoke-H InvokeEl @($null))

# A5-03: FindInputEditWithError + preserved 1-arg FindInputEdit + RefuseNavigationWithDraft timeout fail-closed
$findArgs = [object[]]@($null, '')
$foundNull = Invoke-H FindInputEditWithError $findArgs
$out.find_with_err = @(($null -eq $foundNull), [string]$findArgs[1])
$out.find_1arg_null = ($null -eq (Invoke-H FindInputEdit @($null)))

$fBudget = $t.GetField('_cmdBudgetMs', $bf)
$fSw = $t.GetField('_cmdSw', $bf)
$oldBudget = $fBudget.GetValue($null)
$oldSw = $fSw.GetValue($null)
try {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    [Threading.Thread]::Sleep(10)
    $fBudget.SetValue($null, [long]1)
    $fSw.SetValue($null, $sw)
    $navRes = [Collections.Generic.Dictionary[string, object]]::new()
    $refused = [bool](Invoke-H RefuseNavigationWithDraft @($null, $navRes))
    $out.refuse_on_timeout = @($refused, [string]$navRes['error'])
    # A5-06: PokeAccessibility returns immediately when already timed out
    $null = Invoke-H PokeAccessibility @([IntPtr]::Zero)
    $out.poke_timed_out_ok = $true
} finally {
    $fBudget.SetValue($null, $oldBudget)
    $fSw.SetValue($null, $oldSw)
}

# A5-04: CheckReparseOrDirectory + TryGetFileIdStatus distinguish Safe/Missing/Unsafe/TransientError
$out.path_checks = @(
    [string](Invoke-H CheckReparseOrDirectory @($env:REAL_FILE)),
    [string](Invoke-H CheckReparseOrDirectory @($env:MISSING_FILE)),
    [string](Invoke-H CheckReparseOrDirectory @($env:PLAIN_DIR)),
    [string](Invoke-H CheckReparseOrDirectory @($env:JUNC_PATH))
)
$fidReal = [object[]]@($env:REAL_FILE, $null)
$fidMiss = [object[]]@($env:MISSING_FILE, $null)
$out.fid_real = [string](Invoke-H TryGetFileIdStatus $fidReal)
$out.fid_miss = [string](Invoke-H TryGetFileIdStatus $fidMiss)
$excl = [IO.FileStream]::new($env:REAL_FILE, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
try {
    $fidLocked = [object[]]@($env:REAL_FILE, $null)
    $out.fid_locked = [string](Invoke-H TryGetFileIdStatus $fidLocked)
} finally {
    $excl.Dispose()
}

# Polish: trimmed Mini title in IsPrimaryMainWindowMeta + IsNonGeminiPid
$out.trimmed_titles = @(
    [bool](Invoke-H IsPrimaryMainWindowMeta @('Chrome_WidgetWin_1', '  Gemini Mini  ', [int]900, [int]700, [long]0)),
    [bool](Invoke-H IsPrimaryMainWindowMeta @('Chrome_WidgetWin_1', '  Gemini - Minimalist  ', [int]900, [int]700, [long]0))
)
$prim = [Collections.Generic.Dictionary[string, object]]::new()
$prim['ok'] = $true
$plist = [Collections.Generic.List[int]]::new()
$plist.Add(42)
$prim['pids'] = $plist
$out.non_gemini = @(
    [bool](Invoke-H IsNonGeminiPid @([uint32]0, $null)),
    [bool](Invoke-H IsNonGeminiPid @([uint32][int]$env:PY_PID, $null)),
    [bool](Invoke-H IsNonGeminiPid @([uint32]42, $prim))
)
$out.sidebar_false = @(
    [bool](Invoke-H IsSidebarClassOrId @('ssr-nav-open chat-app-side-nav-open sidenav-mavatar-migration-enabled theme-host', '')),
    [bool](Invoke-H IsSidebarClassOrId @('sidenav-mavatar-migration-enabled', '')),
    [bool](Invoke-H IsSidebarClassOrId @('chat-app-side-nav-open', '')),
    [bool](Invoke-H IsSidebarClassOrId @('mat-drawer-container mat-drawer-content', '')),
    [bool](Invoke-H IsSidebarClassOrId @('bard-sidenav-container bard-sidenav-content', '')),
    [bool](Invoke-H IsSidebarClassOrId @('chat-app', '')),
    [bool](Invoke-H IsSidebarClassOrId @('main-content', '')),
    [bool](Invoke-H IsSidebarClassOrId @('sidenav-open', 'app-root'))
)
$out.sidebar_true = @(
    [bool](Invoke-H IsSidebarClassOrId @('mat-mdc-nav-list gds-sidenav-list', '')),
    [bool](Invoke-H IsSidebarClassOrId @('sidenav-with-history-container expanded side-nav-mystuff-update', '')),
    [bool](Invoke-H IsSidebarClassOrId @('mystuff-side-nav-update hide-on-print sidenav-open', '')),
    [bool](Invoke-H IsSidebarClassOrId @('conversations-list', '')),
    [bool](Invoke-H IsSidebarClassOrId @('mat-drawer', '')),
    [bool](Invoke-H IsSidebarClassOrId @('', 'bard-sidenav'))
)
$out.quill_blank = @(
    [bool](Invoke-H IsQuillBlankClass @('ql-editor ql-blank textarea new-input-ui')),
    [bool](Invoke-H IsQuillBlankClass @('ql-editor textarea new-input-ui')),
    [bool](Invoke-H IsQuillBlankClass @('ql-blank textarea'))
)
function Test-ApprovalChain([string[]]$classes, [string[]]$ids) {
    $inApp = $false
    for ($i = 0; $i -lt $classes.Length; $i++) {
        $cArgs = [object[]]@($classes[$i], $ids[$i], $inApp)
        $excluded = [bool](Invoke-H CheckApprovalAncestorExcluded $cArgs)
        $inApp = [bool]$cArgs[2]
        if ($excluded) { return $true }
    }
    return $false
}
$out.approval_chain = @(
    # Real Gemini action-card inside model-response-message-content must NOT be excluded
    (Test-ApprovalChain @(
        'mdc-button', 'primary-button', 'gem-banner-container', 'attachment-container action-card md-has-block-component', 'markdown markdown-main-panel', 'ng-star-inserted'
    ) @('', '', '', '', 'model-response-message-contentr_abc', 'message-content-id-r_abc')),
    # Stray button inside plain markdown prose without an approval container MUST be excluded
    (Test-ApprovalChain @('mdc-button', 'markdown markdown-main-panel') @('', 'model-response-message-contentr_abc')),
    # Button inside user query MUST be excluded even if wrapped in action-card
    (Test-ApprovalChain @('mdc-button', 'action-card', 'query-content') @('', '', 'user-query-content-0')),
    # Button inside sidebar MUST be excluded even if wrapped in action-card
    (Test-ApprovalChain @('mdc-button', 'action-card', 'bard-sidenav') @('', '', ''))
)
$out.folder_parse = @(
    foreach ($raw in @(
        '示例项目 E:\示例项目', 'My Project E:\Work\My Project', 'Share \\server\share\dir',
        'E:\ E:\', '\\server\share \\server\share', '添加新文件夹'
    )) {
        $pArgs = [object[]]@($raw, $null, $null)
        $ok = [bool](Invoke-H TryParseFolderOption $pArgs)
        ,@($ok, [string]$pArgs[1], [string]$pArgs[2])
    }
)
$out.folder_match = @(
    [bool](Invoke-H IsMountedPathMatch @('e:\示例项目', 'e:\示例项目')),
    [bool](Invoke-H IsMountedPathMatch @('e:\示例项目\sub', 'e:\示例项目')),
    [bool](Invoke-H IsMountedPathMatch @('e:\示例项目', 'e:\示例项目\.gemini-bus\dock\dock_1')),
    [bool](Invoke-H IsMountedPathMatch @('e:\示例项目2', 'e:\示例项目')),
    [bool](Invoke-H IsFolderChipClass @('folder-chip has-selection')),
    [bool](Invoke-H HasFolderChipSelection @('folder-chip has-selection')),
    [bool](Invoke-H HasFolderChipSelection @('folder-chip'))
)

ConvertTo-Json -InputObject $out -Depth 5 -Compress
"""

    def test_audit4_csharp_reflection_r4_03_a5_02_to_a5_06_and_a6_06_env_isolation(self):
        # Verify Audit-4 C# helper primitives (R4-03, A5-02..A5-06, Mini title trim, IsNonGeminiPid)
        # AND A6-06 isolated env forwarding in _run_ps_reflection + shared temp registration.
        real_file = self.tmp / 'a5_04_real.txt'
        real_file.write_text('ok', encoding='utf-8')
        missing_file = self.tmp / 'a5_04_missing.txt'
        plain_dir = self.tmp / 'a5_04_dir'
        plain_dir.mkdir()
        junc_target = self.tmp / 'a5_04_jtarget'
        junc_target.mkdir()
        junc_path = self.tmp / 'a5_04_junc'
        self._mk_junction(junc_path, junc_target)

        script = self._AUDIT4_PS
        r = json.loads(self._run_ps_reflection(script, env={
            'REAL_FILE': str(real_file), 'MISSING_FILE': str(missing_file),
            'PLAIN_DIR': str(plain_dir), 'JUNC_PATH': str(junc_path), 'PY_PID': str(os.getpid()),
        }))
        # A6-06: Verify all 5 isolated env vars match test isolation (never host dirs)
        for key in ('APPDATA', 'LOCALAPPDATA', 'USERPROFILE', 'GEMINI_BUS_STATE_DIR', 'GEMINI_BUS_CENTRAL_DIR'):
            self.assertEqual(r['env'][key], os.environ[key], key)
        # A5-02: Strict 1:1 parity between C# RESERVED_CONV_SEGMENTS and Python _RESERVED_APP_SEGMENTS
        cs_reserved = {s.casefold() for s in r['reserved_segments']}
        py_reserved = {s.casefold() for s in cfg._RESERVED_APP_SEGMENTS}
        self.assertEqual(cs_reserved, py_reserved)
        self.assertEqual(r['conv_ids'], ['', '', '', '', 'abc123def'])
        # R4-03
        self.assertEqual(r['invoke_detailed'], [False, False])
        self.assertIs(r['invoke_1arg'], False)
        # A5-03 & A5-06
        self.assertEqual(r['find_with_err'], [True, ''])
        self.assertIs(r['find_1arg_null'], True)
        self.assertEqual(r['refuse_on_timeout'], [True, 'uia_timeout'])
        self.assertIs(r['poke_timed_out_ok'], True)
        # A5-04
        self.assertEqual(r['path_checks'], ['Safe', 'Missing', 'Unsafe', 'Unsafe'])
        self.assertEqual(r['fid_real'], 'Safe')
        self.assertEqual(r['fid_miss'], 'Missing')
        self.assertEqual(r['fid_locked'], 'TransientError')
        # Polish
        self.assertEqual(r['trimmed_titles'], [False, True])
        self.assertEqual(r['non_gemini'], [True, True, False])
        self.assertEqual(r['sidebar_false'], [False] * 8)
        self.assertEqual(r['sidebar_true'], [True] * 6)
        self.assertEqual(r['quill_blank'], [True, False, False])
        self.assertEqual(r['approval_chain'], [False, True, True, True])
        self.assertEqual(r['folder_parse'], [
            [True, '示例项目', 'e:\\示例项目'],
            [True, 'My Project', 'e:\\work\\my project'],
            [True, 'Share', '\\\\server\\share\\dir'],
            [True, 'E:\\', 'e:\\'],
            [True, r'\\server\share', r'\\server\share'],
            [False, '', ''],
        ])
        self.assertEqual(r['folder_match'], [True, True, False, False, True, True, False])
        # A6-06: shared temp helpers register in _SHARED_CLEANUP_DIRS
        import tests._helpers as helpers_mod
        seed_bus_db(self.tmp / 'seed_check.db')
        shared_dummy_gemini_exe()
        self.assertTrue(any(p.name.startswith('dbtmpl_') for p in helpers_mod._SHARED_CLEANUP_DIRS))
        self.assertTrue(any(p.name.startswith('gemrt_') for p in helpers_mod._SHARED_CLEANUP_DIRS))


class TestRecovery(IsolatedBusTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(os, 'fsync', lambda _fd: None))
        self.drv = uia.GeminiDockDriver()
        self.path = self.state / 'primary_cloak.json'
        self.lease = dict(token='lease', owner_pid=0, state='active', hwnd=1234, pids=[101], orig_ex_style=42)

    def test_spawn_detached_job_breakaway(self):
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        first = flags | subprocess.CREATE_BREAKAWAY_FROM_JOB
        for errors, expected_flags in (
            ([0], [first]),
            ([5, 0], [first, flags]),
            ([2], [first]),
            ([5, 5], [first, flags]),
        ):
            with self.subTest(errors=errors), mock.patch.object(win, '_win_dll') as dll:
                kernel = dll.return_value
                kernel.CreateProcessW.side_effect = [err == 0 for err in errors]
                with mock.patch.object(ctypes, 'get_last_error', side_effect=[err for err in errors if err]):
                    if errors[-1]:
                        with self.assertRaises(OSError) as raised:
                            win._spawn_detached_win32([sys.executable], self.tmp, show_window=0, create_no_window=True)
                        self.assertEqual(raised.exception.winerror, errors[-1])
                    else:
                        win._spawn_detached_win32([sys.executable], self.tmp, show_window=0, create_no_window=True)
                self.assertEqual([call.args[5] for call in kernel.CreateProcessW.call_args_list], expected_flags)

    def test_spawn_detached_real_pid_and_handle_count(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)

        # Track just this spawn's native handles. Process-wide counts also
        # include Python's lazy module loading and unrelated worker threads.
        real_k32 = cfg._win_dll('kernel32')
        create, close = kernel.CreateProcessW, kernel.CloseHandle
        create.argtypes = real_k32.CreateProcessW.argtypes
        create.restype = real_k32.CreateProcessW.restype
        close.argtypes = real_k32.CloseHandle.argtypes
        close.restype = real_k32.CloseHandle.restype
        opened = []
        closed = []

        def launch(*args):
            ok = create(*args)
            if ok:
                info = args[-1]._obj
                opened.extend([info.hThread, info.hProcess])
            return ok

        def release(handle):
            ok = close(handle)
            if ok:
                closed.append(handle)
            return ok

        kernel.CreateProcessW = mock.Mock(side_effect=launch)
        kernel.CloseHandle = mock.Mock(side_effect=release)
        marker = self.tmp / 'done'
        code = 'import os; open("done","w").write(str(os.getpid()))'
        with mock.patch.object(win, '_win_dll', return_value=kernel):
            pid = win._spawn_detached_win32([sys.executable, '-I', '-B', '-c', code], self.tmp,
                                            show_window=0, create_no_window=True)
        self.assertGreater(pid, 0)
        self._wait_until(lambda: not uia._is_pid_alive_win32(pid), 'child still running')
        self.assertEqual(int(marker.read_text()), pid)
        self.assertEqual(len(opened), 2)
        self.assertCountEqual(closed, opened)

    def test_live_lease_blocks_second_owner_until_expiry(self):
        self.lease.update(owner_pid=201, owner_token='birth', created_at=cfg.utc_now())
        cfg.atomic_write(self.path, self.lease)
        with (
            mock.patch.object(uia, '_is_pid_alive_win32', return_value=True),
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(101, [101])),
            mock.patch.object(self.drv, '_run_helper', return_value={'ok': True, 'restored': True}) as run,
        ):
            with self.drv.temporary_primary_cloak() as result:
                self.assertEqual(result['error'], 'cloak_recovery_pending')
            run.assert_not_called()
            with mock.patch.object(uia, 'time', wraps=time) as clock:
                clock.time.return_value = time.time() + self.drv._PRIMARY_CLOAK_STALE_SEC + 1
                self.assertTrue(self.drv.emergency_uncloak_primary()['recovered'])
            self.assertFalse(self.path.exists())
        self.path.write_bytes(b'{')
        self.assertEqual(self.drv.emergency_uncloak_primary()['error'], 'invalid_cloak_state')
        self.assertEqual(self.drv.emergency_uncloak_primary(force=True)['reason'], 'invalid_state_removed')

    def test_reused_pid_lazy_service_and_transient_delete(self):
        self.lease.update(owner_pid=201, owner_token='filetime:0000000000000001', created_at=cfg.utc_now())
        cfg.atomic_write(self.path, self.lease)
        service = dock.GeminiDockService(db=self.enterContext(db.BusDB(cfg.DB_FILE)), cfg={})
        self.assertIsNone(service._driver)
        error = PermissionError('sharing violation')
        error.winerror = 32
        unlink = self.path.unlink
        attempts = []

        def remove(**kwargs):
            attempts.append(kwargs)
            if len(attempts) == 1:
                raise error
            unlink(**kwargs)

        with (
            mock.patch.object(cfg, '_process_token_win32', return_value='filetime:0000000000000002'),
            mock.patch.object(uia.GeminiDockDriver, '_run_helper', side_effect=[
                {'ok': True, 'pids': [101]}, {'ok': True, 'restored': True},
            ]),
            mock.patch.object(Path, 'unlink', side_effect=remove),
        ):
            self.assertTrue(service.emergency_uncloak()['recovered'])
        self.assertEqual(len(attempts), 2)
        self.assertFalse(self.path.exists())

    def test_breaker_and_failed_lookup_use_only_persisted_live_pids(self):
        self.enterContext(mock.patch.object(uia.GeminiDockDriver, '_run_helper', self.real_run_helper))
        for breaker in (False, True):
            cfg.atomic_write(self.path, dict(self.lease, pids=[101, 102]))
            if breaker:
                self.drv._helper_failure('uia_compile_failed', RuntimeError('blocked'))
            with (
                self.subTest(breaker=breaker),
                mock.patch.object(self.drv, '_helper', side_effect=OSError('missing')) as helper,
                mock.patch.object(uia, '_is_pid_alive_win32', side_effect=lambda pid, token='': pid == 101),
                mock.patch.object(uia, '_uncloak_hwnd_win32_fallback',
                                  return_value={'ok': True, 'restored': True}) as restore,
            ):
                self.assertTrue(self.drv.emergency_uncloak_primary()['recovered'])
                self.assertEqual(helper.call_count, 0 if breaker else 1)
                self.assertEqual(restore.call_args.args, (1234, 42, False, True, {101}))
            self.assertFalse(self.path.exists())
        cfg.atomic_write(self.path, self.lease)
        with mock.patch.object(uia, '_is_pid_alive_win32', return_value=False), mock.patch.object(
            uia, '_is_window_win32', return_value=False
        ):
            self.assertEqual(self.drv.emergency_uncloak_primary()['reason'], 'gemini_not_running')
        self.assertFalse(self.path.exists())

    def test_emergency_uncloak_short_budget_skips_helper_and_rechecks_live_pids(self):
        for remaining in (-0.1, 0.1):
            cfg.atomic_write(self.path, dict(self.lease, pids=[101, 102]))
            with (
                self.subTest(remaining=remaining),
                mock.patch.object(uia, 'time') as clock,
                mock.patch.object(uia, '_is_pid_alive_win32', side_effect=lambda pid, token='': pid == 101),
                mock.patch.object(self.drv, '_find_primary_pids') as lookup,
                mock.patch.object(self.drv, '_run_helper') as run,
                mock.patch.object(uia, '_uncloak_hwnd_win32_fallback', return_value={'ok': True}) as restore,
            ):
                clock.monotonic.return_value = 100.0
                result = self.drv.emergency_uncloak_primary(deadline=100.0 + remaining)
            self.assertTrue(result['recovered'], result)
            lookup.assert_not_called()
            run.assert_not_called()
            clock.sleep.assert_not_called()
            self.assertEqual(restore.call_args.args, (1234, 42, False, True, {101}))
            self.assertFalse(self.path.exists())

    def test_emergency_uncloak_bounds_retries_and_falls_back_after_pid_lookup(self):
        for slow_lookup in (True, False):
            cfg.atomic_write(self.path, self.lease)
            with (
                self.subTest(slow_lookup=slow_lookup),
                mock.patch.object(uia, 'time') as clock,
                mock.patch.object(self.drv, '_find_primary_pids') as lookup,
                mock.patch.object(self.drv, '_run_helper', return_value={'ok': False, 'error': 'uia_timeout'}) as run,
                mock.patch.object(uia, '_uncloak_hwnd_win32_fallback', return_value={'ok': True}) as restore,
            ):
                clock.monotonic.return_value = 100.0

                def lookup_pids(**kwargs):
                    clock.monotonic.return_value += 2.0 if slow_lookup else 0.5
                    return 101, [101, 102]

                lookup.side_effect = lookup_pids
                result = self.drv.emergency_uncloak_primary(deadline=102.0)
            self.assertTrue(result['confirmed'], result)
            self.assertEqual(restore.call_args.args, (1234, 42, False, True, {101}))
            if slow_lookup:
                lookup.assert_called_once_with(fresh=True, timeout=2.0)
                run.assert_not_called()
                clock.sleep.assert_not_called()
            else:
                self.assertEqual(lookup.call_args_list, [
                    mock.call(fresh=True, timeout=2.0), mock.call(fresh=True, timeout=1.5),
                ])
                self.assertEqual([c.kwargs for c in run.call_args_list], [
                    {'timeout': 1.5, 'deadline': 102.0}, {'timeout': 1.0, 'deadline': 102.0},
                ])
                self.assertTrue(all(c.args[:2] == ('primary_cloak', 'end') for c in run.call_args_list))

    def test_emergency_uncloak_no_extra_grace_after_helper_lock_consumes_deadline(self):
        cfg.atomic_write(self.path, self.lease)
        with (
            mock.patch.object(uia.GeminiDockDriver, '_run_helper', self.real_run_helper),
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(101, [101])),
            mock.patch.object(uia, 'time') as clock,
            mock.patch.object(self.drv, '_helper') as prepare,
            mock.patch.object(subprocess, 'run') as run,
            mock.patch.object(uia, '_uncloak_hwnd_win32_fallback', return_value={'ok': True}) as restore,
        ):
            clock.monotonic.return_value = 100.0

            def prepare_helper(*, lock_timeout):
                clock.monotonic.return_value += lock_timeout
                return self.state / 'helper.exe'

            prepare.side_effect = prepare_helper
            result = self.drv.emergency_uncloak_primary(deadline=101.0)
        self.assertTrue(result['confirmed'], result)
        prepare.assert_called_once_with(lock_timeout=1.0)
        run.assert_not_called()
        clock.sleep.assert_not_called()
        restore.assert_called_once()

    def test_cloak_yield_does_not_block_inspection_or_force_recovery(self):
        entered, release = threading.Event(), threading.Event()

        def hold():
            with self.drv.temporary_primary_cloak():
                entered.set()
                release.wait(6)

        def helper(command, *args, **kwargs):
            if command == 'find_primary_pids':
                return dict(ok=True, pids=[101])
            return dict(ok=True, has_doc=True, cloaked=True, restored=True)

        with mock.patch.object(self.drv, '_run_helper', helper), ThreadPoolExecutor(2) as pool:
            owner = pool.submit(hold)
            try:
                self.assertTrue(entered.wait(2))
                inspected = pool.submit(self.drv.inspect_state).result(1)
                self.assertTrue(inspected['has_doc'])
                recovered = pool.submit(self.drv.emergency_uncloak_primary, force=True).result(1)
                self.assertTrue(recovered['recovered'])
                self.assertFalse(owner.done())
            finally:
                release.set()
                owner.result(3)

    def test_breaker_read_waits_for_consistent_error_and_message(self):
        entered = threading.Event()
        lock = self.drv._helper_lock

        class ObservedLock:
            def __enter__(self):
                entered.set()
                lock.acquire()

            def __exit__(self, *exc):
                lock.release()

        self.drv._helper_failure('uia_compile_failed', RuntimeError('old'))
        with (
            mock.patch.object(uia.GeminiDockDriver, '_run_helper', self.real_run_helper),
            mock.patch.object(self.drv, '_helper_lock', ObservedLock()),
            ThreadPoolExecutor(1) as pool,
        ):
            with lock:
                self.drv._helper_fail_error = 'uia_exec_failed'
                pending = pool.submit(self.drv._run_helper, 'inspect')
                self.assertTrue(entered.wait(2))
                self.assertFalse(pending.done())
                self.drv._helper_fail_message = 'new'
            self.assertEqual(pending.result(2), dict(ok=False, error='uia_exec_failed', message='new'))


class TestDockIntegration(IsolatedBusTestCase):
    """Only process launch and the UIA executable are replaced at the desktop boundary."""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(os, 'fsync', lambda _fd: None))
        self.project = self.tmp / 'project'
        init_git_dir(self.project)
        seed_bus_db(cfg.DB_FILE)
        self.database = self.enterContext(db.BusDB(cfg.DB_FILE))
        self.database._conn.execute('PRAGMA synchronous = OFF')
        self.driver = uia.GeminiDockDriver()
        self.enterContext(mock.patch.object(uia.GeminiDockDriver, 'is_folder_mounted', self.real_is_folder_mounted))
        self.service = dock.GeminiDockService(db=self.database, driver=self.driver, cfg={})
        self.spawn = self.enterContext(mock.patch.object(uia, '_spawn_detached_win32', return_value=101))
        self.helper = self.enterContext(mock.patch.object(self.driver, '_run_helper', side_effect=self.desktop))
        self.enterContext(mock.patch.object(self.driver, '_spawn_cloak_watchdog', return_value=True))
        self.running = True
        self.current = ''
        self.sent = False
        self.on_send = None
        self.on_inspect = None
        self.reply = ''
        self.stops = []
        self.cloak = []

    def doc(self, **fields):
        url = 'https://gemini.google.com/app' + (f'/{self.current}' if self.current else '')
        return {
            'ok': True, 'logged_in': True, 'has_doc': True, 'has_quill': True, 'url': url,
            'conversation_id': self.current, 'ui_mode': 'task', 'current_model': 'neon',
            'controls_summary': {'has_new_chat': True}, 'resp_count': 0, **fields,
        }

    def desktop(self, command, *args, **kwargs):
        if command == 'find_primary_pids':
            return dict(ok=True, pids=[101] if self.running or self.spawn.called else [])
        if command == 'primary_cloak':
            self.cloak.append(args[0])
            return dict(ok=True, cloaked=args[0] == 'begin', restored=args[0] == 'end', hwnd=123)
        if command == 'inspect':
            if self.on_inspect:
                return self.on_inspect()
            return self.doc(busy=self.sent, response_action_count=1) if self.sent else self.doc()
        if command == 'new_chat':
            self.current = ''
            return self.doc()
        if command == 'open_conv':
            self.current = base64.b64decode(args[0]).decode()
            return self.doc()
        if command == 'send':
            self.sent = True
            self.current = self.current or 'newchat01'
            if self.on_send:
                return self.on_send()
            row, = self.database.list_active_dock_tasks()
            Path(row['result_path']).write_bytes(b'file answer\nDONE\n')
            return self.doc()
        if command == 'stop_gen':
            self.stops.append((args[0], self.current))
            return dict(ok=True, stopped=True, conversation_id=self.current)
        raise AssertionError(command)

    def submit(self, **kwargs):
        return self.service.run_task('test', cwd=str(self.project), timeout=5, **kwargs)

    def test_cold_start_single_cloak(self):
        self.running = False
        exe = Path(os.environ['LOCALAPPDATA']) / 'Google/Gemini/Gemini.exe'
        exe.parent.mkdir(parents=True)
        exe.touch()
        result = self.submit()
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.spawn.call_args.args[0][0], str(exe))
        self.assertEqual(self.cloak, ['begin', 'end'])

    def test_minimized_readiness_and_submit_share_one_cloak(self):
        self.on_inspect = lambda: self.doc(iconic=True)
        result = self.submit()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['reply_text'], 'file answer\nDONE')
        self.assertEqual(self.cloak, ['begin', 'end'])
        self.assertFalse(self.driver.is_primary_cloaked)

    def test_cancel_after_send_learns_new_route_and_stops_after_unlock(self):
        cancel = threading.Event()

        def cancel_send():
            cancel.set()
            return {'ok': True}

        self.on_send = cancel_send
        result = self.submit(cancel_event=cancel)
        self.assertEqual(result['status'], 'cancelled', result)
        self.assertEqual(result['conversation_id'], 'newchat01')
        self.assertEqual(self.stops, [('--conversation=newchat01', 'newchat01')])
        self.assertEqual(self.cloak, ['begin', 'end', 'begin', 'end'])
        self.assertFalse(self.service._dispatch_lock.locked())
        commands = [call.args[0] for call in self.helper.call_args_list]
        send_idx = commands.index('send')
        stop_idx = commands.index('stop_gen')
        self.assertIn('inspect', commands[send_idx + 1:stop_idx])

    def test_approval_before_send_preserves_followup_identity(self):
        self.database.create_dock_session(dict(session_id='s', conversation_id='original1', cwd=str(self.project)))
        states = iter([self.doc(), self.doc(needs_approval=True, approval_buttons=['允许一次'])])
        self.on_inspect = lambda: next(states)
        result = self.service.followup('s', 'followup', timeout=5)
        self.assertEqual(result['error_code'], 'window_blocked_by_approval', result)
        self.assertEqual(result['blocked_url'], 'https://gemini.google.com/app')
        self.assertEqual(self.database.get_dock_session('s')['conversation_id'], 'original1')
        self.assertFalse(self.sent)

    def test_running_and_queued_cancel_all_before_submit(self):
        inside, release, queued = threading.Event(), threading.Event(), threading.Event()

        def hold():
            inside.set()
            release.wait(6)
            return self.doc()

        self.on_inspect = hold
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.submit)
            try:
                self.assertTrue(inside.wait(3))
                second = pool.submit(self.submit, on_task_created=lambda _: queued.set())
                self.assertTrue(queued.wait(3))
                active = self.service._active_tasks.copy()
                self.assertCountEqual([v['status'] for v in active.values()], ['queued', 'running'])
                cancelled = self.service.cancel_task('')
                self.assertTrue(cancelled['stop_confirmed'], cancelled)
                self.assertCountEqual(cancelled['task_ids'], active)
            finally:
                release.set()
            for task in (first, second):
                self.assertEqual(task.result(3)['status'], 'cancelled')
        self.assertFalse(self.sent)
        self.assertFalse(self.stops)
        self.assertFalse(self.service._active_tasks)

    def test_cross_process_database_cancellation(self):
        code = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from gemini_bus.db import BusDB
from gemini_bus.dock import GeminiDockService
with BusDB(Path(sys.argv[2])) as database:
    result = GeminiDockService(db=database, cfg={}).cancel_task(sys.argv[3])
    assert result['stop_confirmed'], result
"""
        created = threading.Event()
        with ThreadPoolExecutor(1) as pool:
            with self.service._dispatch_lock:
                task = pool.submit(self.submit, on_task_created=lambda _: created.set())
                self.assertTrue(created.wait(3))
                tid, = self.service._active_tasks
                proc = subprocess.run([sys.executable, '-I', '-B', '-c', code, str(REPO_ROOT), str(cfg.DB_FILE), tid],
                                      cwd=self.tmp, capture_output=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(task.result(3)['status'], 'cancelled')
        self.assertFalse(self.sent)
        self.assertTrue(self.database.get_dock_task(tid)['finished_at'])

    def test_missing_followup_baseline_does_not_trust_result_file_text(self):
        clock = PollClock(self)
        uia_clock = self.enterContext(mock.patch.object(uia, 'time', wraps=time))
        uia_clock.monotonic.side_effect = lambda: clock.now
        self.enterContext(mock.patch.object(self.driver, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})))
        first = self.submit(cancel_event=threading.Event())
        self.assertTrue(first['ok'], first)
        self.sent = False
        self.on_send = self.doc
        original = self.desktop
        polls = []

        def desktop_stale(command, *args, **kwargs):
            if command == 'inspect' and self.sent:
                polls.append(self.current)
                return self.doc(busy=len(polls) == 1, has_response_actions=True, response_action_count=1,
                                resp_count=0)
            return original(command, *args, **kwargs)

        self.helper.side_effect = desktop_stale
        # Unchanged resp_count and response_action_count without result_file DONE must time out.
        self.service._UNMOUNTED_APPROVAL_CHECK_AFTER = 0
        self.service._UNMOUNTED_APPROVAL_RECHECK_INTERVAL = 0.05
        self.service._DISK_POLL_INTERVAL = 0.05
        with (
            mock.patch.object(uia, '_wait_or_cancel', side_effect=lambda _s, cancel_event=None: bool(cancel_event and cancel_event.is_set())),
            mock.patch.object(self.service, '_stop_once') as stop,
        ):
            stale_res = self.service.followup(first['session_id'], 'followup', timeout=0.1, cancel_event=threading.Event())
        self.assertEqual(stale_res['status'], 'timed_out', stale_res)
        stop.assert_called()

        # Writing result.md + DONE during follow-up completes cleanly via result_file.
        self.sent = False
        polls.clear()
        created_follow: list[str] = []

        def desktop_writes_file(command, *args, **kwargs):
            if command == 'inspect' and self.sent and created_follow:
                polls.append(self.current)
                row = self.database.get_dock_task(created_follow[0])
                if row and row.get('result_path'):
                    Path(row['result_path']).write_text('fresh answer\nDONE\n', encoding='utf-8')
                return self.doc(busy=False, has_response_actions=True, response_action_count=2,
                                resp_count=1)
            return original(command, *args, **kwargs)

        self.helper.side_effect = desktop_writes_file
        with mock.patch.object(uia, '_wait_or_cancel', side_effect=lambda _s, cancel_event=None: bool(cancel_event and cancel_event.is_set())):
            result = self.service.followup(
                first['session_id'], 'followup', timeout=5, cancel_event=threading.Event(),
                on_task_created=created_follow.append,
            )
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(result['reply_text'], 'fresh answer\nDONE')
        self.assertFalse(self.stops)

    def test_inspection_errors_fail_closed_before_navigation_or_send(self):
        self.on_inspect = lambda: self.doc(uia_error='unreadable')
        with mock.patch.object(uia, 'time', wraps=time) as clock:
            clock.sleep.return_value = None
            for result in (self.driver.inspect_state(), uia._composer_error(self.on_inspect()),
                           self.driver.fast_submit_task('hello'), self.driver.inspect_conversation('target01')):
                self.assertFalse(result['ok'], result)
                self.assertEqual(result['error'], 'uia_inspect_failed')
        self.assertFalse(self.sent)
        self.assertFalse(self.current)

    def test_deadlines_and_fast_approval(self):
        expired = time.monotonic() - 1
        for res in (self.driver.ensure_running(deadline=expired), self.driver.fast_submit_task('x', deadline=expired)):
            self.assertEqual(res['error'], 'timed_out')
        self.helper.assert_not_called()
        self.on_inspect = lambda: self.doc(needs_approval=True, iconic=True)
        with mock.patch.object(uia, '_wait_or_cancel', side_effect=AssertionError('unnecessary retry')):
            self.assertTrue(self.driver.ensure_running()['needs_approval'])
        self.assertFalse(self.cloak)

    def test_cancel_during_open_restores_original_and_limits_approval_retry(self):
        self.current = 'original1'
        cancel = threading.Event()
        original = self.desktop

        def switch(command, *args, **kwargs):
            result = original(command, *args, **kwargs)
            if command == 'open_conv':
                cancel.set()
            return result

        self.helper.side_effect = switch
        result = self.driver.inspect_conversation('target01', cancel_event=cancel)
        self.assertTrue(result['cancelled'])
        self.assertEqual(self.current, 'original1')
        self.helper.reset_mock()
        self.helper.side_effect = None
        self.helper.return_value = dict(ok=False, error='conversation_not_found')
        self.driver._restore_after_borrow(['101'], 'original1', '', observed_needs_approval=True)
        self.helper.assert_called_once_with('open_conv', uia._b64('original1'), '101', timeout=3.0)


class TestDockBoundaries(IsolatedBusTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(os, 'fsync', lambda _fd: None))
        self.project = self.tmp / 'project'
        init_git_dir(self.project)
        seed_bus_db(cfg.DB_FILE)
        self.db = self.enterContext(db.BusDB(cfg.DB_FILE))
        self.db._conn.execute('PRAGMA synchronous = OFF')
        self.driver = FakeFastSubmitDriver()
        self.service = dock.GeminiDockService(db=self.db, driver=self.driver, cfg={'max_timeout': 120})
        self.service._DISK_POLL_INTERVAL = 1

    def test_bare_google_app_routes(self):
        for path in ('/u/0/app', '/u/1/app/', '/app'):
            self.assertTrue(uia._is_bare_app_url('https://gemini.google.com' + path))
        for url in ('https://evil.com/app', 'http://gemini.google.com/app', 'https://gemini.google.com/app/id'):
            self.assertFalse(uia._is_bare_app_url(url))

    def test_borrow_in_progress_and_timeout_cap(self):
        self.service._BORROW_PROBE_TIMEOUT = 0.02
        with self.service._dispatch_lock:
            result = self.service.dock_info()
        self.assertTrue(result['borrow_in_progress'])
        self.assertEqual(result['default_task_timeout'], 120)
        self.assertFalse(self.driver.calls)

    def test_cancel_after_send_without_conversation_id_remains_unconfirmed(self):
        # A3-03: run_task exiting submission permanently without conversation_id finalizes cleanly
        # instead of leaving an un-cancellable 900s zombie task.
        self.driver.next_fast_submit_result = {
            'ok': False, 'cancelled': True, 'submitted': True, 'conversation_id': '',
        }
        result = self.service.run_task('new chat', cwd=str(self.project), new_chat=True)
        tid = result['task_id']
        row = self.db.get_dock_task(tid)
        self.assertEqual(row['status'], 'cancelled')
        self.assertTrue(row['finished_at'], row)
        self.assertIn('对话 ID', row['error_message'])

        # Cross-process cancel_task on a pre-existing unconfirmed DB row lacking conversation_id still
        # reports cancel_unconfirmed / missing_conversation_id without calling stop_conversation.
        self.db.create_dock_session(dict(session_id='s_no_conv', cwd=str(self.project), conversation_id=''))
        self.db.create_dock_task(dict(
            task_id='t_no_conv', session_id='s_no_conv', status='cancelled', finished_at='', owner_pid=os.getpid(),
        ))
        cancelled = self.service.cancel_task('t_no_conv')
        self.assertEqual(cancelled['status'], 'cancel_unconfirmed')
        self.assertIs(cancelled['stop_confirmed'], False)
        self.assertEqual(cancelled['error_code'], 'missing_conversation_id')
        self.assertEqual(self.db.get_dock_task('t_no_conv')['finished_at'], '')
        self.assertFalse(self.driver.stop_conv_calls)

    def test_unfinished_cancel_blocks_session_until_finalized(self):
        self.db.create_dock_session(dict(session_id='s', cwd=str(self.project), conversation_id='conv123'))
        self.db.create_dock_task(dict(task_id='t', session_id='s', status='cancelled', owner_pid=os.getpid()))
        self.assertEqual(self.service._find_busy_session_task('s'), 't')
        self.assertEqual(self.service.followup('s', 'question')['error_code'], 'session_busy')
        self.db.update_dock_task('t', finished_at=cfg.utc_now())
        self.assertFalse(self.service._find_busy_session_task('s'))

    def test_mounted_approval_omits_directory(self):
        self.driver.next_fast_submit_result = dict(ok=False, needs_approval=True, error='needs_approval',
                                                   conversation_id='abc123', url='https://gemini.google.com/app/abc123')
        result = self.service.run_task('task', cwd=str(self.project))
        self.assertEqual(result['error_code'], 'needs_approval')
        self.assertNotIn(str(self.project), result['error_message'])
        self.assertIn('abc123', result['error_message'])

    def test_virtualized_actions_without_result_file_never_complete_from_chat(self):
        PollClock(self)
        self.service._DISK_POLL_INTERVAL = 10
        self.driver.on_fast_submit = lambda rec: rec['result_path'].write_bytes(b'old\nDONE\n')
        first = self.service.run_task('task', cwd=str(self.project), cancel_event=threading.Event())
        self.driver.on_fast_submit = None
        conv = first['conversation_id']
        count = len(self.driver.conversations[conv])
        # Without result.md + DONE, short timeout returns timed_out (never UIA completed).
        self.driver.next_inspect_conv[conv] = dict(
            ok=True, busy=False, resp_count=count, has_response_actions=True,
            response_action_count=count,
        )
        single_poll = self.service.followup(first['session_id'], 'follow up', timeout=3, cancel_event=threading.Event())
        self.assertEqual(single_poll['status'], 'timed_out', single_poll)

        # Across long idle window: no actions -> timed_out; actions present -> 2 nudges -> missing_done_marker.
        self.service._MOUNTED_HEALTH_CHECK_AFTER = 20.0
        self.service._MOUNTED_HEALTH_RECHECK_INTERVAL = 20.0
        for actions, expected in [(False, 'timed_out'), (True, 'failed')]:
            count = len(self.driver.conversations[conv])
            self.driver.next_inspect_conv[conv] = dict(
                ok=True, busy=False, resp_count=count, has_response_actions=actions,
                response_action_count=count if actions else 0,
            )
            result = self.service.followup(first['session_id'], 'follow up', timeout=120, cancel_event=threading.Event())
            self.assertEqual(result['status'], expected, result)
            if expected == 'failed':
                self.assertEqual(result['error_code'], 'missing_done_marker')

    def test_exception_after_submit_stops_once(self):
        with mock.patch.object(self.service, '_wait_for_result', side_effect=RuntimeError('failed to poll')):
            result = self.service.run_task('task', cwd=str(self.project))
        self.assertEqual(result['error_code'], 'driver_exception')
        self.assertEqual(self.driver.stop_conv_calls, [result['conversation_id']])

    def test_result_signature_changed_after_read(self):
        path = self.project / 'result.md'
        path.write_bytes(b'done')
        actual = os.fstat

        for field in ('st_size', 'st_mtime_ns'):
            calls = []

            def change(fd):
                st = actual(fd)
                calls.append(st)
                if len(calls) == 2:
                    return mock.Mock(wraps=st, st_mode=st.st_mode, st_file_attributes=st.st_file_attributes,
                                     st_size=st.st_size + int(field == 'st_size'),
                                     st_mtime_ns=st.st_mtime_ns + int(field == 'st_mtime_ns'))
                return st

            with mock.patch.object(os, 'fstat', change):
                result = dock._read_result_file_checked(path, root_dir=self.project)
            self.assertEqual(len(calls), 2)
            self.assertEqual(result, ('', '', '', False))
        self.assertEqual(dock._read_result_file_checked(path, root_dir=self.project), ('done', '', '', True))


class TestUiaBridgeAndWin32Regressions(IsolatedBusTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(os, 'fsync', lambda _fd: None))
        self.drv = uia.GeminiDockDriver(state_dir=self.state, recover_on_init=False)

    @staticmethod
    def _doc(conv_id='', **fields):
        url = 'https://gemini.google.com/app' + (f'/{conv_id}' if conv_id else '')
        return {
            'ok': True, 'has_doc': True, 'has_quill': True, 'url': url, 'conversation_id': conv_id,
            'ui_mode': 'task', 'current_model': 'neon', 'resp_count': 0, **fields,
        }

    def test_inspect_error_contract_and_post_send_new_chat_transient_recovery(self):
        # F-06: Normal InspectDoc no-doc snapshot is NOT an inspect error.
        self.assertEqual(uia._inspect_error({'ok': False, 'has_doc': False, 'iconic': True}), {})
        self.assertEqual(uia._inspect_error({'ok': False, 'has_doc': False, 'iconic': False}), {})
        self.assertEqual(uia._inspect_error({'ok': False, 'has_doc': False, 'error': 'uia_timeout'})['error'], 'uia_timeout')
        self.assertEqual(uia._inspect_error({'ok': False, 'uia_error': 'vanished'})['error'], 'uia_inspect_failed')
        self.assertEqual(uia._inspect_error({'ok': False})['error'], 'uia_inspect_failed')

        # Post-send 25s poll recovers from transient no-doc, bounded uia_inspect_failed, and uia_timeout.
        bare = self._doc()
        sent_ok = {'ok': True, 'url': 'https://gemini.google.com/app', 'conversation_id': ''}
        no_doc = {'ok': False, 'has_doc': False, 'iconic': False}
        inspect_err = {'ok': False, 'error': 'uia_inspect_failed', 'uia_error': 'element gone'}
        timeout_err = {'ok': False, 'error': 'uia_timeout', 'message': 'slow'}
        ready_new = self._doc('newconv99', busy=True)
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                bare, sent_ok, no_doc, inspect_err, timeout_err, ready_new, bare,
            ]),
            mock.patch.object(uia, '_wait_or_cancel', return_value=False),
        ):
            res = self.drv.fast_submit_task('hello', new_conversation=True)
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['conversation_id'], 'newconv99')

        # Exceeding bounded consecutive uia_inspect_failed retries fails closed with submitted=True.
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                bare, sent_ok, inspect_err, inspect_err, inspect_err, inspect_err, bare,
            ]),
            mock.patch.object(uia, '_wait_or_cancel', return_value=False),
        ):
            failed = self.drv.fast_submit_task('hello', new_conversation=True)
        self.assertFalse(failed['ok'])
        self.assertTrue(failed['submitted'])
        self.assertEqual(failed['error'], 'uia_inspect_failed')

        # Follow-up post-send poll also recovers from transient no-doc.
        target = self._doc('conv77', resp_count=1)
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                target, target, target, no_doc, dict(target, busy=True),
            ]),
            mock.patch.object(uia, '_wait_or_cancel', return_value=False),
        ):
            follow = self.drv.fast_submit_task('follow', new_conversation=False, conversation_id='conv77')
        self.assertTrue(follow['ok'], follow)

        # _new_chat readiness poll recovers from transient no-doc, uia_inspect_failed, and uia_timeout.
        with (
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                self._doc('oldconv'), no_doc, inspect_err, timeout_err, bare,
            ]),
            mock.patch.object(uia, '_wait_or_cancel', return_value=False),
        ):
            opened = self.drv._new_chat(['42'])
        self.assertTrue(opened['ok'], opened)

        # _new_chat bounded uia_inspect_failed fails on 3rd consecutive failure.
        with (
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                self._doc('oldconv'), inspect_err, inspect_err, inspect_err,
            ]),
            mock.patch.object(uia, '_wait_or_cancel', return_value=False),
        ):
            bad_new = self.drv._new_chat(['42'])
        self.assertFalse(bad_new['ok'])
        self.assertEqual(bad_new['error'], 'uia_inspect_failed')

    def test_already_foreground_does_not_increment_cloak_depth_and_allows_inner_cloak(self):
        # F-34: already_foreground (ok=True, cloaked=False) keeps depth 0 so inner cloak can engage.
        calls: list[tuple] = []
        responses = iter([
            {'ok': True, 'cloaked': False, 'already_foreground': True},
            {'ok': True, 'cloaked': True, 'hwnd': 123, 'orig_ex_style': 0x100, 'prev_fg': 99},
            {'ok': True, 'restored': True},
        ])

        def fake_helper(*args, **kwargs):
            calls.append(args)
            return next(responses)

        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, '_spawn_cloak_watchdog', return_value=True),
            mock.patch.object(self.drv, '_run_helper', side_effect=fake_helper),
        ):
            with self.drv.temporary_primary_cloak() as outer:
                self.assertTrue(outer['ok'])
                self.assertFalse(outer['cloaked'])
                self.assertFalse(self.drv.is_primary_cloaked)
                self.assertEqual(self.drv._primary_cloak_depth, 0)
                with self.drv.temporary_primary_cloak() as inner:
                    self.assertTrue(inner['cloaked'])
                    self.assertTrue(self.drv.is_primary_cloaked)
                    self.assertEqual(self.drv._primary_cloak_depth, 1)
                self.assertFalse(self.drv.is_primary_cloaked)
                self.assertEqual(self.drv._primary_cloak_depth, 0)
        self.assertEqual([c[:2] for c in calls], [
            ('primary_cloak', 'begin'),
            ('primary_cloak', 'begin'),
            ('primary_cloak', 'end'),
        ])

    def test_ensure_running_refreshes_pids_fresh_inside_cloak_reuse_scope(self):
        # F-35: Inside _reuse_primary_pids, ensure_running must refresh PIDs with fresh=True.
        not_ready = {'ok': True, 'has_doc': True, 'has_quill': False, 'logged_in': False, 'iconic': False, 'window_visible': True}
        ready = self._doc(logged_in=True, controls_summary={'has_new_chat': True})

        # Case 1: Process exits mid-wait -> fresh lookup sees empty PIDs -> immediate process_exited.
        with (
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                not_ready, {'ok': True, 'pids': []}, {'ok': True, 'pids': []},
            ]) as helper,
            mock.patch.object(uia, '_wait_or_cancel', return_value=False),
            self.drv._reuse_primary_pids(101, [101]),
        ):
            res = self.drv.ensure_running()
        self.assertEqual(res['error'], 'process_exited')
        self.assertIn('find_primary_pids', [c.args[0] for c in helper.call_args_list])

        # Case 2: Process restarts with new PID 202 -> fresh lookup switches to 202 and updates cache.
        with (
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                not_ready, {'ok': True, 'root_pid': 202, 'pids': [202]}, ready,
            ]) as helper,
            mock.patch.object(uia, '_wait_or_cancel', return_value=False),
            self.drv._reuse_primary_pids(101, [101]),
        ):
            res = self.drv.ensure_running()
            self.assertTrue(res['ok'], res)
            self.assertEqual(res['pid'], 202)
            self.assertEqual(self.drv._find_primary_pids(), (202, [202]))
        self.assertEqual(helper.call_args_list[2].args, ('inspect', '202'))

    def test_helper_lock_create_if_missing_busbusy_and_no_redundant_post_verify(self):
        # F-36: verify_helper_integrity_locked creates missing lockfile; BusBusy does not trip breaker or cascade.
        exe = self.state / 'dock_uia_helper_000000000000.exe'
        sha = exe.with_suffix('.sha256')
        exe.write_bytes(b'MZ-fake-helper')
        digest = hashlib.sha256(exe.read_bytes()).hexdigest()
        sha.write_text(digest + '\n', encoding='ascii')
        lock_file = self.state / 'helper_compile.lock'
        self.assertFalse(lock_file.exists())

        ok, actual = win.verify_helper_integrity_locked(exe, sha, retry_timeout=0.05)
        self.assertTrue(ok)
        self.assertEqual(actual, digest)
        self.assertTrue(lock_file.is_file())

        with cfg.single_instance_lock(lock_file, exclusive=True):
            with self.assertRaises(cfg.BusBusy):
                win.verify_helper_integrity_locked(exe, sha, retry_timeout=0.0, raise_on_busy=True)
            self.drv._helper_exe = exe
            self.drv._helper_sha256 = digest
            # Simulate cached exe matching current helper sources digest while exclusive lock is held.
            cur_digest = uia._current_helper_digest()
            cur_exe = self.state / f'dock_uia_helper_{cur_digest}.exe'
            cur_sha = cur_exe.with_suffix('.sha256')
            cur_exe.write_bytes(b'MZ-cur')
            cur_hash = hashlib.sha256(cur_exe.read_bytes()).hexdigest()
            cur_sha.write_text(cur_hash + '\n', encoding='ascii')
            self.drv._helper_exe = cur_exe
            self.drv._helper_sha256 = cur_hash
            with (
                mock.patch.object(uia.GeminiDockDriver, '_run_helper', self.real_run_helper),
                mock.patch.object(uia, 'verify_helper_integrity_locked', wraps=win.verify_helper_integrity_locked) as ver,
            ):
                busy_res = self.drv._run_helper('inspect', timeout=0.05)
            self.assertEqual(busy_res['error'], 'uia_timeout')
            # Must NOT cascade into second verify or trip the 30s compile circuit breaker.
            self.assertEqual(ver.call_count, 1)
            self.assertEqual(self.drv._helper_fail_error, '')

        # After _ensure_compiled_helper returns (exe, sha), _helper() must NOT run a post-lock verify.
        fresh_drv = uia.GeminiDockDriver(state_dir=self.state, recover_on_init=False)
        with (
            mock.patch.object(uia, '_ensure_compiled_helper', return_value=(exe, digest)) as build,
            mock.patch.object(uia, 'verify_helper_integrity_locked',
                              side_effect=AssertionError('redundant post-lock verify')) as post_ver,
        ):
            self.assertEqual(fresh_drv._helper(), exe)
            self.assertEqual(fresh_drv._helper_sha256, digest)
            build.assert_called_once()
            post_ver.assert_not_called()

    def test_run_helper_deducts_prepare_time_passes_timeout_ms_and_fault_paths(self):
        # F-37 & F-50: elapsed _helper() time subtracted from timeout; recovery bypasses budget exhaustion;
        # --timeout-ms appended; AV OSError trips breaker and clears cache; TimeoutExpired does not trip breaker.
        self.enterContext(mock.patch.object(uia.GeminiDockDriver, '_run_helper', self.real_run_helper))
        fake_exe = self.state / 'fake_helper.exe'
        fake_exe.write_bytes(b'MZ')

        # 1. Budget exhausted during _helper() -> uia_timeout without spawning subprocess.run
        ticks = iter([100.0, 106.0])
        with (
            mock.patch.object(self.drv, '_helper', return_value=fake_exe),
            mock.patch.object(uia, 'time', wraps=time) as clock,
            mock.patch.object(subprocess, 'run', side_effect=AssertionError('must not spawn')) as run,
        ):
            clock.monotonic.side_effect = lambda: next(ticks)
            res = self.drv._run_helper('inspect', '42', timeout=5.0)
        self.assertEqual(res['error'], 'uia_timeout')
        run.assert_not_called()

        # 2. primary_cloak end still runs even if _helper() exceeded timeout
        ticks = iter([200.0, 210.0])
        with (
            mock.patch.object(self.drv, '_helper', return_value=fake_exe),
            mock.patch.object(uia, 'time', wraps=time) as clock,
            mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{"ok":true}')) as run,
        ):
            clock.monotonic.side_effect = lambda: next(ticks)
            res = self.drv._run_helper('primary_cloak', 'end', '0', '0', '42', timeout=5.0)
        self.assertTrue(res['ok'], res)
        self.assertGreater(run.call_args.kwargs['timeout'], 0)

        # 3. Partial prepare elapsed time deducted & --timeout-ms strictly < remaining timeout
        ticks = iter([300.0, 303.0])
        with (
            mock.patch.object(self.drv, '_helper', return_value=fake_exe),
            mock.patch.object(uia, 'time', wraps=time) as clock,
            mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{"ok":true}')) as run,
        ):
            clock.monotonic.side_effect = lambda: next(ticks)
            res = self.drv._run_helper('inspect', '42', timeout=15.0)
        self.assertTrue(res['ok'], res)
        self.assertAlmostEqual(run.call_args.kwargs['timeout'], 12.0, places=3)
        argv = run.call_args.args[0]
        timeout_flags = [a for a in argv if a.startswith('--timeout-ms=')]
        self.assertEqual(len(timeout_flags), 1, argv)
        soft_ms = int(timeout_flags[0].split('=', 1)[1])
        self.assertGreater(soft_ms, 0)
        self.assertLess(soft_ms, 12000)

        # 4. TimeoutExpired -> uia_timeout without tripping breaker
        with (
            mock.patch.object(self.drv, '_helper', return_value=fake_exe),
            mock.patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired(['x'], 5)),
        ):
            res = self.drv._run_helper('inspect', '42', timeout=5.0)
        self.assertEqual(res['error'], 'uia_timeout')
        self.assertEqual(self.drv._helper_fail_error, '')

        # 5. Empty output & invalid JSON
        for stdout, expected in [('', 'uia_empty_output'), ('{not-json', 'uia_invalid_json'), ('[1,2]', 'uia_invalid_json')]:
            with (
                self.subTest(expected=expected, stdout=stdout),
                mock.patch.object(self.drv, '_helper', return_value=fake_exe),
                mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stdout, '')),
            ):
                self.assertEqual(self.drv._run_helper('inspect', '42')['error'], expected)

        # 6. AV OSError (winerror 225) trips breaker, clears _helper_exe; primary_cloak end bypasses breaker
        av_err = OSError('Operation did not complete successfully because the file contains a virus')
        av_err.winerror = 225
        self.drv._helper_exe = fake_exe
        with (
            mock.patch.object(self.drv, '_helper', return_value=fake_exe),
            mock.patch.object(subprocess, 'run', side_effect=av_err),
        ):
            res = self.drv._run_helper('inspect', '42')
        self.assertEqual(res['error'], 'uia_exec_failed')
        self.assertIsNone(self.drv._helper_exe)
        # Subsequent normal call hits breaker without invoking _helper
        with mock.patch.object(self.drv, '_helper', side_effect=AssertionError('breaker should short-circuit')):
            cached = self.drv._run_helper('inspect', '42')
        self.assertEqual(cached['error'], 'uia_exec_failed')
        # primary_cloak end bypasses uia_exec_failed breaker
        with (
            mock.patch.object(self.drv, '_helper', return_value=fake_exe),
            mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{"ok":true}')) as run,
        ):
            recovered = self.drv._run_helper('primary_cloak', 'end', '0', '0', '42')
        self.assertTrue(recovered['ok'])
        run.assert_called_once()

    def test_temporary_primary_cloak_second_write_failure_rolls_back_with_end_cloak(self):
        # F-50: If writing state='active' fails after begin cloaked=True, end_cloak() must run.
        for exc_cls in (FileExistsError, cfg.BusBusy):
            with self.subTest(exc=exc_cls.__name__):
                writes = []

                def flaky_write(state):
                    writes.append(state['state'])
                    if state['state'] == 'active':
                        raise exc_cls('lock lost')
                    return self.state / 'primary_cloak.json'

                begin = {'ok': True, 'cloaked': True, 'hwnd': 123, 'orig_ex_style': 0x100, 'prev_fg': 99}
                with (
                    mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
                    mock.patch.object(self.drv, '_write_cloak_state', side_effect=flaky_write),
                    mock.patch.object(self.drv, '_run_helper', side_effect=[begin, {'ok': True, 'restored': True}]) as run,
                    mock.patch.object(self.drv, '_clear_cloak_state_locked') as clear,
                ):
                    with self.drv.temporary_primary_cloak() as cloak:
                        self.assertFalse(cloak['ok'])
                        self.assertEqual(cloak['error'], 'cloak_recovery_pending')
                        self.assertFalse(self.drv.is_primary_cloaked)
                self.assertEqual(writes, ['pending', 'active'])
                self.assertEqual([c.args[:2] for c in run.call_args_list], [
                    ('primary_cloak', 'begin'),
                    ('primary_cloak', 'end'),
                ])
                clear.assert_called_once()
                self.assertEqual(self.drv._primary_cloak_depth, 0)

    def test_restore_after_borrow_propagates_cancel_event_and_visit_deadline_bare_app(self):
        # F-38: _restore_after_borrow propagates cancel_event to all 4 sub-operations.
        ev = threading.Event()
        with (
            mock.patch.object(self.drv, '_open_conversation', return_value=self._doc('orig1')) as open_c,
            mock.patch.object(self.drv, '_select_mode', side_effect=lambda *a, **kw: (ev.set(), self._doc('orig1', ui_mode='chat'))[1]) as sel_mode,
            mock.patch.object(self.drv, '_select_model', side_effect=AssertionError('cancelled before model')) as sel_model,
        ):
            self.drv._restore_after_borrow(['42'], 'orig1', 'chat', orig_model='auto', cancel_event=ev)
        self.assertIs(open_c.call_args.kwargs['cancel_event'], ev)
        self.assertIs(sel_mode.call_args.kwargs['cancel_event'], ev)
        sel_model.assert_not_called()

        ev2 = threading.Event()
        with (
            mock.patch.object(self.drv, '_new_chat', return_value=self._doc()) as new_c,
            mock.patch.object(self.drv, '_select_mode', return_value=self._doc(ui_mode='chat')) as sel_mode,
            mock.patch.object(self.drv, '_select_model', return_value=self._doc(current_model='auto')) as sel_model,
        ):
            self.drv._restore_after_borrow(['42'], '', 'chat', orig_model='auto', cancel_event=ev2)
        self.assertIs(new_c.call_args.kwargs['cancel_event'], ev2)
        self.assertIs(sel_mode.call_args.kwargs['cancel_event'], ev2)
        self.assertIs(sel_model.call_args.kwargs['cancel_event'], ev2)

        # F-37: inspect_conversation & stop_conversation honor deadline.
        expired = time.monotonic() - 1.0
        with mock.patch.object(self.drv, '_run_helper', side_effect=AssertionError('expired deadline')):
            self.assertEqual(self.drv.inspect_conversation('target1', deadline=expired)['error'], 'timed_out')
            self.assertEqual(self.drv.stop_conversation('target1', deadline=expired)['error'], 'timed_out')

        # F-61: _visit_conversation starting on bare /app does not call _restore_after_borrow when open_conv fails on /app.
        bare = self._doc('')
        not_found_on_bare = {
            'ok': False, 'error': 'conversation_not_found',
            'url': 'https://gemini.google.com/app', 'conversation_id': '',
        }
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_inspect_before_borrow', return_value=bare),
            mock.patch.object(self.drv, '_open_conversation', return_value=not_found_on_bare),
            mock.patch.object(self.drv, '_restore_after_borrow') as restore,
        ):
            res = self.drv.inspect_conversation('missing123')
        self.assertFalse(res['ok'])
        self.assertEqual(res['error'], 'conversation_not_found')
        restore.assert_not_called()

    @staticmethod
    def _mock_window_attributes(u32, events, styles, alpha_map, layered_ok):
        get_ex = mock.MagicMock(side_effect=lambda h, idx: styles.get(h, 0))

        def set_ex(h, idx, val):
            events.append(('set_ex', h, val))
            styles[h] = val & 0xffffffff
            return 1

        if ctypes.sizeof(ctypes.c_void_p) == 8:
            u32.GetWindowLongPtrW = get_ex
            u32.SetWindowLongPtrW = mock.MagicMock(side_effect=set_ex)
        else:
            u32.GetWindowLongW = get_ex
            u32.SetWindowLongW = mock.MagicMock(side_effect=set_ex)

        def get_lwa(h, _key, alpha_ptr, flags_ptr):
            if not layered_ok:
                ctypes.set_last_error(5)  # ERROR_ACCESS_DENIED
                return 0
            alpha_ptr._obj.value = alpha_map.get(h, 255)
            flags_ptr._obj.value = 2  # LWA_ALPHA
            return 1

        def set_lwa(h, _key, a, _flags):
            events.append(('set_lwa', h, a))
            alpha_map[h] = a
            return 1

        u32.GetLayeredWindowAttributes.side_effect = get_lwa
        u32.SetLayeredWindowAttributes.side_effect = set_lwa

    def _make_win32_env(self, *, hwnd=100, pid=500, cls='Chrome_WidgetWin_1', title='Gemini',
                        ex_styles=None, alphas=None, fg_hwnd=100, prev_fg=200, prev_pid=600,
                        dwm_cloaked=None, enum_windows=None, foreground_results=(),
                        drop_topmost_on_anchor=False, layered_ok=True):
        WS_EX_TOPMOST, CLOAK_MASK = 0x8, 0x08080020
        events: list[tuple] = []
        styles = dict(ex_styles or {hwnd: CLOAK_MASK | WS_EX_TOPMOST})
        alpha_map = dict(alphas or {hwnd: 0})
        cloaked_set = set(dwm_cloaked or ())
        state = {'fg': fg_hwnd}
        outcomes = iter(foreground_results)

        u32 = mock.MagicMock()
        u32.IsWindow.side_effect = lambda h: bool(h and h in styles)
        u32.IsWindowVisible.side_effect = lambda h: bool(h and h in styles)
        u32.IsIconic.side_effect = lambda h: False
        u32.GetForegroundWindow.side_effect = lambda: state['fg']

        def get_pid(h, out_ptr):
            if h == hwnd:
                out_ptr._obj.value = pid
                return 1001
            if h == prev_fg:
                out_ptr._obj.value = prev_pid
                return 2002
            if h in styles:
                out_ptr._obj.value = 700 + (h % 100)
                return 3000 + (h % 100)
            return 0

        u32.GetWindowThreadProcessId.side_effect = get_pid

        def get_cls(h, buf, _n):
            buf.value = cls
            return len(cls)

        def get_title(h, buf, _n):
            buf.value = title
            return len(title)

        u32.GetClassNameW.side_effect = get_cls
        u32.GetWindowTextW.side_effect = get_title
        self._mock_window_attributes(u32, events, styles, alpha_map, layered_ok)

        def set_pos(h, anchor, *rest):
            events.append(('set_pos', h, anchor))
            if anchor == -1:  # HWND_TOPMOST
                styles[h] = styles.get(h, 0) | WS_EX_TOPMOST
            elif anchor == -2:  # HWND_NOTOPMOST
                styles[h] = styles.get(h, 0) & ~WS_EX_TOPMOST
            elif drop_topmost_on_anchor and anchor > 1:
                styles[h] = styles.get(h, 0) & ~WS_EX_TOPMOST
            return 1

        u32.SetWindowPos.side_effect = set_pos

        def show_win(h, cmd):
            events.append(('show_window', h, cmd))
            # Mimic Windows shifting foreground away on minimize/hide
            if state['fg'] == h and cmd in (0, 7):
                state['fg'] = 999
            return 1

        u32.ShowWindow.side_effect = show_win

        def get_rect(h, rect_ptr):
            rect_ptr._obj.left = 0
            rect_ptr._obj.top = 0
            rect_ptr._obj.right = 20 if h == 304 else 400
            rect_ptr._obj.bottom = 20 if h == 304 else 300
            return 1

        u32.GetWindowRect.side_effect = get_rect
        u32.AttachThreadInput.side_effect = lambda a, b, attach: (events.append(('attach', a, b, attach)), 1)[1]
        u32.LockSetForegroundWindow.side_effect = lambda f: (events.append(('lock_fg', f)), 1)[1]
        u32.AllowSetForegroundWindow.side_effect = lambda p: (events.append(('allow_fg', p)), 1)[1]

        def set_fg(h):
            events.append(('set_fg', h))
            if next(outcomes, True):
                state['fg'] = h
                return 1
            return 0

        u32.SetForegroundWindow.side_effect = set_fg

        def fake_enum(cb, lp):
            for cand in (enum_windows or []):
                if not cb(cand, lp):
                    break
            return 1

        u32.EnumWindows.side_effect = fake_enum

        k32 = mock.MagicMock()
        k32.GetCurrentThreadId.return_value = 9000

        dwm = mock.MagicMock()

        def dwm_attr(h, attr, ptr, _sz):
            val = 1 if h in cloaked_set else 0
            ctypes.cast(ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = val
            return 0

        dwm.DwmGetWindowAttribute.side_effect = dwm_attr

        def dll_factory(name, **kwargs):
            if name == 'user32':
                return u32
            if name == 'kernel32':
                return k32
            if name == 'dwmapi':
                return dwm
            raise AssertionError(name)

        return dll_factory, events

    def test_win32_fallback_foreground_order_enum_fallback_can_anchor_and_errors(self):
        # F-33 & F-49: Mock user32/kernel32/dwmapi to exercise restore_foreground BEFORE ShowWindow,
        # EnumWindows fallback, was_topmost re-check, can_anchor (normal vs DWM cloaked),
        # window_mismatch, already_uncloaked, and unknown_alpha.
        WS_EX_TOPMOST = 0x8
        WS_EX_TRANSPARENT = 0x20
        WS_EX_TOOLWINDOW = 0x80
        WS_EX_LAYERED = 0x80000
        WS_EX_NOACTIVATE = 0x08000000
        CLOAK_MASK = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE

        make_env = self._make_win32_env
        # 1. restore_foreground runs BEFORE ShowWindow(SW_SHOWMINNOACTIVE) and ShowWindow(SW_HIDE)
        for was_iconic, was_visible, expected_sw in [(True, True, 7), (False, False, 0)]:
            with self.subTest(was_iconic=was_iconic, was_visible=was_visible):
                factory, events = make_env(ex_styles={100: CLOAK_MASK | WS_EX_TOPMOST, 200: 0})
                with mock.patch.object(win, '_win_dll', side_effect=factory):
                    res = win._uncloak_hwnd_win32_fallback(
                        100, 0, was_iconic, was_visible, {500}, prev_fg=200,
                    )
                self.assertTrue(res['ok'] and res['restored'], res)
                fg_idx = events.index(('set_fg', 200))
                sw_idx = events.index(('show_window', 100, expected_sw))
                self.assertLess(fg_idx, sw_idx, events)
                # Verify AttachThreadInput detaches in reverse order
                attaches = [e for e in events if e[0] == 'attach']
                self.assertEqual(attaches, [
                    ('attach', 9000, 1001, True),
                    ('attach', 9000, 2002, True),
                    ('attach', 9000, 2002, False),
                    ('attach', 9000, 1001, False),
                ])

        # 2. prev_fg invalid -> EnumWindows skips DWM-cloaked, tool, transparent, tiny windows -> restores valid window
        factory, events = make_env(
            ex_styles={
                100: CLOAK_MASK | WS_EX_TOPMOST,
                301: 0,                    # DWM cloaked
                302: WS_EX_TOOLWINDOW,     # tool window
                303: WS_EX_TRANSPARENT,    # transparent
                304: 0,                    # tiny 20x20
                305: 0,                    # valid normal window
            },
            dwm_cloaked={301},
            enum_windows=[301, 302, 303, 304, 305],
            prev_fg=0,
        )
        with mock.patch.object(win, '_win_dll', side_effect=factory):
            res = win._uncloak_hwnd_win32_fallback(100, 0, False, True, {500}, prev_fg=0)
        self.assertTrue(res['ok'], res)
        self.assertIn(('set_fg', 305), events)
        for skipped in (301, 302, 303, 304):
            self.assertNotIn(('set_fg', skipped), events)

        # 3. prev_fg invalid and no EnumWindows candidate -> pushes non-topmost hwnd to HWND_BOTTOM (1)
        factory, events = make_env(ex_styles={100: CLOAK_MASK | WS_EX_TOPMOST}, enum_windows=[], prev_fg=0)
        with mock.patch.object(win, '_win_dll', side_effect=factory):
            res = win._uncloak_hwnd_win32_fallback(100, 0, False, True, {500}, prev_fg=0)
        self.assertTrue(res['ok'], res)
        self.assertIn(('set_pos', 100, 1), events)

        # 4. can_anchor: valid non-topmost anchor used; DWM-cloaked anchor rejected
        factory_ok, events_ok = make_env(
            ex_styles={100: CLOAK_MASK | WS_EX_TOPMOST, 400: 0}, fg_hwnd=0, prev_fg=0,
        )
        with mock.patch.object(win, '_win_dll', side_effect=factory_ok):
            res = win._uncloak_hwnd_win32_fallback(100, 0, False, True, {500}, orig_prev_hwnd=400)
        self.assertTrue(res['ok'], res)
        self.assertIn(('set_pos', 100, 400), events_ok)

        factory_cloaked, events_cloaked = make_env(
            ex_styles={100: CLOAK_MASK | WS_EX_TOPMOST, 400: 0}, dwm_cloaked={400}, fg_hwnd=0, prev_fg=0,
        )
        with mock.patch.object(win, '_win_dll', side_effect=factory_cloaked):
            res = win._uncloak_hwnd_win32_fallback(100, 0, False, True, {500}, orig_prev_hwnd=400)
        self.assertTrue(res['ok'], res)
        self.assertNotIn(('set_pos', 100, 400), events_cloaked)

        # 5. restore_z_order re-checks was_topmost after SetWindowPos(anchor)
        factory_top, events_top = make_env(
            ex_styles={100: CLOAK_MASK | WS_EX_TOPMOST, 401: WS_EX_TOPMOST},
            fg_hwnd=0, prev_fg=0, drop_topmost_on_anchor=True,
        )
        with mock.patch.object(win, '_win_dll', side_effect=factory_top):
            res = win._uncloak_hwnd_win32_fallback(
                100, WS_EX_TOPMOST, False, True, {500}, was_topmost=True, orig_prev_hwnd=401,
            )
        self.assertTrue(res['ok'] and res['restored'], res)
        anchor_idx = events_top.index(('set_pos', 100, 401))
        self.assertIn(('set_pos', 100, -1), events_top[anchor_idx + 1:])

        # 6. window_mismatch (class & Mini title), already_uncloaked, and unknown_alpha
        for bad_kwargs in (dict(cls='Notepad'), dict(title='Gemini Mini')):
            factory_bad, _ = make_env(**bad_kwargs)
            with mock.patch.object(win, '_win_dll', side_effect=factory_bad):
                self.assertEqual(win._uncloak_hwnd_win32_fallback(100, 0, False, True, {500})['error'], 'window_mismatch')

        factory_uncloaked, _ = make_env(ex_styles={100: 0}, alphas={100: 255})
        with mock.patch.object(win, '_win_dll', side_effect=factory_uncloaked):
            already = win._uncloak_hwnd_win32_fallback(100, 0, False, True, {500})
        self.assertTrue(already['ok'] and already['already_uncloaked'], already)

        factory_unknown, _ = make_env(ex_styles={100: WS_EX_LAYERED}, layered_ok=False)
        with mock.patch.object(win, '_win_dll', side_effect=factory_unknown):
            self.assertEqual(win._uncloak_hwnd_win32_fallback(100, 0, False, True, {500})['error'], 'unknown_alpha')

    def test_win32_fallback_retries_previous_foreground_before_enum(self):
        for topmost, retry_ok in ((False, True), (False, False), (True, True)):
            with self.subTest(topmost=topmost, retry_ok=retry_ok):
                factory, events = self._make_win32_env(
                    ex_styles={100: 0x08080020, 200: 0, 300: 0}, enum_windows=[300],
                    foreground_results=(False, retry_ok),
                )
                u32 = factory('user32')
                with mock.patch.object(win, '_win_dll', side_effect=factory):
                    res = win._uncloak_hwnd_win32_fallback(100, 0, False, True, {500}, was_topmost=topmost, prev_fg=200)
                self.assertTrue(res['restored'], res)
                self.assertEqual(u32.EnumWindows.call_count, 0 if retry_ok else 1)
                first = events.index(('set_fg', 200))
                retry = events.index(('set_fg', 200), first + 1)
                self.assertEqual(('set_pos', 100, 1) in events[first:retry], not topmost, events)
                if not retry_ok:
                    self.assertGreater(events.index(('set_fg', 300)), retry)

    def test_win32_fallback_requires_both_writes_even_when_readback_matches(self):
        set_style = 'SetWindowLongPtrW' if ctypes.sizeof(ctypes.c_void_p) == 8 else 'SetWindowLongW'
        for api, error in (('SetLayeredWindowAttributes', 5), (set_style, 87), (set_style, 0)):
            with self.subTest(api=api, error=error):
                factory, _ = self._make_win32_env(fg_hwnd=0)
                write = getattr(factory('user32'), api)
                update = write.side_effect

                def report_zero(*args):
                    update(*args)
                    ctypes.set_last_error(error)
                    return 0

                write.side_effect = report_zero
                with mock.patch.object(win, '_win_dll', side_effect=factory):
                    res = win._uncloak_hwnd_win32_fallback(100, 0, False, True, {500})
                self.assertEqual((res['ok'], res['restored']), (not error, not error), res)
                if error:
                    self.assertEqual((res['error'], res['winerror']), ('restore_failed', error))

    def test_has_interactive_desktop_binds_win32_signatures(self):
        # F-49: Verify has_interactive_desktop configures argtypes/restype before invoking Win32 APIs.
        k32 = mock.MagicMock()
        u32 = mock.MagicMock()

        def fake_pid_to_session(_pid, out_ptr):
            out_ptr._obj.value = 1
            return 1

        k32.ProcessIdToSessionId.side_effect = fake_pid_to_session
        u32.OpenInputDesktop.return_value = 0x1234
        u32.CloseDesktop.return_value = 1

        with mock.patch.object(ctypes, 'WinDLL', side_effect=lambda name, **kw: k32 if name == 'kernel32' else u32):
            self.assertTrue(has_interactive_desktop())
        self.assertEqual(len(k32.ProcessIdToSessionId.argtypes), 2)
        self.assertEqual(k32.ProcessIdToSessionId.restype, wintypes.BOOL)
        self.assertEqual(u32.OpenInputDesktop.argtypes, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD])
        self.assertEqual(u32.OpenInputDesktop.restype, wintypes.HANDLE)
        self.assertEqual(u32.CloseDesktop.argtypes, [wintypes.HANDLE])
        self.assertEqual(u32.CloseDesktop.restype, wintypes.BOOL)

    def test_read_lsp_message_enforces_timeout(self):
        # F-47: framing=='lsp' receive(timeout=...) must time out cleanly instead of hanging forever.
        from tests._helpers import read_lsp_message
        r_fd, w_fd = os.pipe()
        with os.fdopen(r_fd, 'rb', buffering=0) as reader, os.fdopen(w_fd, 'wb', buffering=0) as writer:
            with self.assertRaisesRegex(AssertionError, 'No LSP response within'):
                read_lsp_message(reader, timeout=0.05)
        r_fd2, w_fd2 = os.pipe()
        with os.fdopen(r_fd2, 'rb', buffering=0) as reader2, os.fdopen(w_fd2, 'wb', buffering=0) as writer2:
            body = b'{"jsonrpc":"2.0","id":1,"result":{}}'
            writer2.write(
                f'Content-Type: application/vscode-jsonrpc; charset=utf-8\r\nContent-Length: {len(body)}\r\n\r\n'.encode('ascii')
                + body
            )
            self.assertEqual(read_lsp_message(reader2, timeout=1.0), {'jsonrpc': '2.0', 'id': 1, 'result': {}})

    def test_helper_digest_and_exe_cache_recheck_inputs(self):
        src = self.tmp / 'source.cs'
        src.write_bytes(b'v1')
        with (mock.patch.object(uia, 'HELPER_CS_FILES', (src,)),
              mock.patch.object(win, 'load_helper_sources', wraps=win.load_helper_sources) as load):
            first = uia._current_helper_digest()
            self.assertEqual(first, uia._current_helper_digest())
            self.assertEqual(load.call_count, 1)
            with mock.patch.object(uia, '_assert_not_reparse_regular', side_effect=ValueError):
                with self.assertRaises(ValueError):
                    uia._current_helper_digest()
            src.write_bytes(b'changed')
            self.assertNotEqual(first, uia._current_helper_digest())
            self.assertEqual(load.call_count, 2)

        exe = self.state / 'cache.exe'
        exe.write_bytes(b'v1')
        sha = exe.with_suffix('.sha256')
        recorded = hashlib.sha256(b'v1').hexdigest()
        sha.write_text(recorded, encoding='ascii')
        with (mock.patch.object(win, '_sha256_regular_file', wraps=win._sha256_regular_file) as digest,
              mock.patch.object(win, '_helper_file_acl_ok', return_value=True) as acl):
            for _ in range(2):
                self.assertEqual(win.verify_helper_integrity_locked(exe, sha), (True, recorded))
            self.assertEqual(acl.call_count, 4)
            self.assertEqual(digest.call_count, 1)
            before = exe.stat()
            exe.write_bytes(b'v2')
            os.utime(exe, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertFalse(win.verify_helper_integrity_locked(exe, sha)[0])
            exe.write_bytes(b'v1')
            self.assertTrue(win.verify_helper_integrity_locked(exe, sha)[0])
            digest.reset_mock()
            self.assertFalse(win.verify_helper_integrity_locked(exe, sha, expected_sha='0' * 64)[0])
            self.assertEqual(digest.call_count, 1)
            sha.write_text('0' * 64, encoding='ascii')
            self.assertFalse(win.verify_helper_integrity_locked(exe, sha)[0])
            self.assertEqual(digest.call_count, 2)
            sha.write_text(recorded, encoding='ascii')
            exe.write_bytes(b'changed')
            self.assertFalse(win.verify_helper_integrity_locked(exe, sha)[0])

    def test_multifile_helper_hash_invalidation_and_reparse_rejection(self):
        # Stage 2: Multi-file C# partial compilation, combined (filename, content) SHA-256 invalidation,
        # and name-surrogate reparse rejection on source files and their parent directory.
        src_dir = self.tmp / 'cs_parts'
        src_dir.mkdir()
        f_main = src_dir / 'part_main.cs'
        f_sel = src_dir / 'part_sel.cs'
        f_win = src_dir / 'part_win32.cs'
        f_main.write_text(
            'using System;\npartial class MiniHelper {\n'
            '    static void Main() { Console.WriteLine(SelTag() + ":" + WinTag()); }\n}\n',
            encoding='utf-8', newline='\n',
        )
        f_sel.write_text('partial class MiniHelper { static string SelTag() { return "SEL1"; } }\n',
                         encoding='utf-8', newline='\n')
        f_win.write_text('partial class MiniHelper { static string WinTag() { return "WIN1"; } }\n',
                         encoding='utf-8', newline='\n')

        cache = self.tmp / 'multi_cache'
        csc_invocations: list[list[str]] = []
        orig_run = subprocess.run

        def spy_run(argv, **kwargs):
            if Path(argv[0]).name.lower() == 'csc.exe' and any(f'{cache}{os.sep}' in str(a) for a in argv):
                csc_invocations.append(list(argv))
            return orig_run(argv, **kwargs)

        def _compile_base():
            e1, s1 = win.ensure_compiled_helper(
                cache, helper_cs_files=(f_main, f_sel, f_win), find_csc=win._find_csc,
            )
            # Second call with unchanged files hits cache without recompiling.
            e1_again, s1_again = win.ensure_compiled_helper(
                cache, helper_cs_files=(f_main, f_sel, f_win), find_csc=win._find_csc,
            )
            o1 = orig_run([str(e1)], capture_output=True, text=True, timeout=10,
                          creationflags=subprocess.CREATE_NO_WINDOW)
            return e1, s1, e1_again, s1_again, o1

        # Editing ONLY part_sel.cs or ONLY part_win32.cs changes combined digest and recompiles automatically.
        def _compile_variant(tag: str, sel_val: str, win_val: str):
            v_src = self.tmp / f'cs_parts_{tag}'
            v_src.mkdir()
            v_main = v_src / 'part_main.cs'
            v_sel = v_src / 'part_sel.cs'
            v_win = v_src / 'part_win32.cs'
            shutil.copyfile(f_main, v_main)
            v_sel.write_text(f'partial class MiniHelper {{ static string SelTag() {{ return "{sel_val}"; }} }}\n',
                             encoding='utf-8', newline='\n')
            v_win.write_text(f'partial class MiniHelper {{ static string WinTag() {{ return "{win_val}"; }} }}\n',
                             encoding='utf-8', newline='\n')
            v_cache = self.tmp / f'multi_cache_{tag}'
            v_exe, v_sha = win.ensure_compiled_helper(
                v_cache, helper_cs_files=(v_main, v_sel, v_win), find_csc=win._find_csc,
            )
            v_out = orig_run([str(v_exe)], capture_output=True, text=True, timeout=10,
                             creationflags=subprocess.CREATE_NO_WINDOW)
            return v_exe, v_sha, v_out

        # Disjoint cache dirs own separate helper_compile.lock files; run all 3 real csc.exe compiles in parallel.
        with (
            mock.patch.object(win, 'ensure_private_dir_acl', return_value={'ok': True}),
            mock.patch.object(win, '_COMPILE_LOCK', threading.Lock()),
            mock.patch.object(subprocess, 'run', side_effect=spy_run),
            ThreadPoolExecutor(max_workers=3) as pool,
        ):
            f_base = pool.submit(_compile_base)
            f_sel_var = pool.submit(_compile_variant, 'sel', 'SEL2', 'WIN1')
            f_win_var = pool.submit(_compile_variant, 'win', 'SEL1', 'WIN2')
            exe1, sha1, exe1_again, sha1_again, out1 = f_base.result(timeout=20)
            exe2, sha2, out2 = f_sel_var.result(timeout=20)
            exe3, sha3, out3 = f_win_var.result(timeout=20)
        self.assertEqual((exe1, sha1), (exe1_again, sha1_again))
        self.assertEqual(len(csc_invocations), 1)
        cs_args = [a for a in csc_invocations[0] if a.endswith('.cs')]
        self.assertEqual(len(cs_args), 3, cs_args)
        self.assertFalse(list(cache.glob('.tmp_dock_uia_*')))
        self.assertEqual((out1.returncode, out1.stdout.strip()), (0, 'SEL1:WIN1'))
        self.assertNotEqual(exe2.name, exe1.name)
        self.assertNotEqual(sha2, sha1)
        self.assertEqual((out2.returncode, out2.stdout.strip()), (0, 'SEL2:WIN1'))
        self.assertNotEqual(exe3.name, exe1.name)
        self.assertNotEqual(exe3.name, exe2.name)
        self.assertNotEqual(sha3, sha1)
        self.assertNotEqual(sha3, sha2)
        self.assertEqual((out3.returncode, out3.stdout.strip()), (0, 'SEL1:WIN2'))

        # Reparse rejection: junction parent directory AND junction source path both rejected.
        junc_dir = self.tmp / 'cs_parts_link'
        self._mk_junction(junc_dir, src_dir)
        with self.assertRaises(ValueError):
            win.ensure_compiled_helper(
                cache, helper_cs_files=(junc_dir / 'part_main.cs', f_sel, f_win), find_csc=win._find_csc,
            )
        junc_file = src_dir / 'reparse_part.cs'
        self._mk_junction(junc_file, cache)
        with self.assertRaises(ValueError):
            win.load_helper_sources((f_main, junc_file))
        with (
            mock.patch.object(uia.GeminiDockDriver, '_run_helper', self.real_run_helper),
            mock.patch.object(uia, 'HELPER_CS_FILES', (f_main, junc_file)),
        ):
            unsafe_res = self.drv._run_helper('diagnose_uia', '42')
        self.assertIs(unsafe_res['ok'], False)
        self.assertEqual(unsafe_res['error'], 'uia_helper_unsafe')

    def test_diagnose_uia_driver_read_only_redaction_and_errors(self):
        # Stage 2: GeminiDockDriver.diagnose_uia is strictly read-only (no cloak/recover),
        # strips query/fragment from URL, whitelists only redacted fields, and returns clean errors.
        with (
            mock.patch.object(self.drv, 'temporary_primary_cloak', side_effect=AssertionError('must not cloak')),
            mock.patch.object(self.drv, '_recover_stale_cloak_if_present', side_effect=AssertionError('must not recover')),
        ):
            # 1. Gemini not running
            with mock.patch.object(self.drv, '_find_pids_before', return_value=(None, [])):
                stopped = self.drv.diagnose_uia()
            self.assertEqual((stopped['ok'], stopped['alive'], stopped['error']), (False, False, 'dock_not_running'))
            self.assertEqual((stopped['doc_candidates'], stopped['landmarks']), ([], {}))

            # 2. Helper error surfaces cleanly
            with (
                mock.patch.object(self.drv, '_find_pids_before', return_value=(42, [42])),
                mock.patch.object(self.drv, '_run_helper', return_value={'ok': False, 'error': 'uia_timeout', 'message': 'slow'}),
            ):
                timed = self.drv.diagnose_uia(timeout=5.0)
            self.assertEqual((timed['ok'], timed['alive'], timed['pid'], timed['error']), (False, True, 42, 'uia_timeout'))

            # 3. Minimized no-doc snapshot is NOT misclassified as uia_inspect_failed
            with (
                mock.patch.object(self.drv, '_find_pids_before', return_value=(42, [42])),
                mock.patch.object(self.drv, '_run_helper', return_value={
                    'ok': False, 'has_doc': False, 'iconic': True, 'window_visible': False,
                    'doc_candidates': [], 'landmarks': {},
                }),
            ):
                minimized = self.drv.diagnose_uia()
            self.assertEqual((minimized['ok'], minimized['alive'], minimized['has_doc'], minimized['iconic']),
                             (False, True, False, True))
            self.assertNotIn('error', minimized)

            # 4. Valid snapshot strips query/fragment, redacts doc_candidates[*]['url'], and drops sensitive keys
            with (
                mock.patch.object(self.drv, '_find_pids_before', return_value=(42, [42])) as find_pids,
                mock.patch.object(self.drv, '_run_helper', return_value={
                    'ok': True, 'has_doc': True,
                    'url': 'https://gemini.google.com/u/0/app/abc123?secret=1#frag',
                    'window_visible': True, 'iconic': False, 'logged_in': True,
                    'needs_login': False, 'needs_approval': False,
                    'ui_mode': 'task', 'model_label': 'Neon',
                    'doc_candidates': [{
                        'score': 110, 'offscreen': False, 'has_valid_bounds': True, 'url_kind': 'app',
                        'url': 'https://user:pw@gemini.google.com/u/0/app/abc123?tok=secret#f',
                        'selected': True, 'leaked_extra': 'MUST_NOT_PASS',
                    }],
                    'landmarks': {'send_button': {'found': True, 'count': 1, 'top_candidates': []}},
                    'last_reply': 'SECRET_BODY_MUST_NOT_PASS',
                    'input_draft': 'SECRET_DRAFT_MUST_NOT_PASS',
                }) as run,
            ):
                diag = self.drv.diagnose_uia(timeout=12.0)
            self.assertTrue(find_pids.call_args.kwargs.get('fresh'))
            self.assertEqual(run.call_args.args, ('diagnose_uia', '42'))
            self.assertTrue(diag['ok'])
            self.assertEqual(diag['url'], 'https://gemini.google.com/u/0/app/abc123')
            self.assertEqual(diag['model_label'], 'Neon')
            self.assertEqual(diag['ui_mode'], 'task')
            self.assertEqual(len(diag['doc_candidates']), 1)
            self.assertEqual(diag['doc_candidates'][0]['url'], 'https://gemini.google.com/u/0/app/abc123')
            self.assertNotIn('leaked_extra', diag['doc_candidates'][0])
            self.assertIn('send_button', diag['landmarks'])
            self.assertNotIn('last_reply', diag)
            self.assertNotIn('input_draft', diag)

        # 5. A3-05 / A4-08: inspect_state redacts url and strips sample_buttons from controls_summary.
        for raw_url, expected_conv in (
            ('https://gemini.google.com/app/conv999?oauth=secret#frag', 'conv999'),
            ('https://user:pw@gemini.google.com/app/conv999?oauth=secret#frag', ''),
        ):
            with (
                mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
                mock.patch.object(self.drv, '_run_helper', return_value={
                    'ok': True, 'has_doc': True,
                    'url': raw_url,
                    'controls_summary': {
                        'edits': 1, 'buttons': 12, 'hyperlinks': 3, 'has_quill': True, 'has_new_chat': True,
                        'sample_buttons': ['Google Account: Alice <alice@example.com>', 'Private Sidebar Chat'],
                        'extra_text': 'should be stripped',
                    },
                }),
            ):
                st = self.drv.inspect_state()
            self.assertEqual(st['url'], 'https://gemini.google.com/app/conv999')
            self.assertEqual(st['conversation_id'], expected_conv)
            self.assertEqual(st['controls_summary'], {
                'edits': 1, 'buttons': 12, 'hyperlinks': 3, 'has_quill': True, 'has_new_chat': True,
            })
            self.assertNotIn('sample_buttons', st['controls_summary'])

    def test_a4_02_emergency_uncloak_holds_lock_across_uncloak_and_uses_fresh_pids(self):
        path = self.state / 'primary_cloak.json'
        lock_path = self.state / 'primary_cloak.lock'
        cfg.atomic_write(path, {
            'owner_pid': os.getpid() + 99999, 'owner_token': 'dead', 'created_at': cfg.utc_now(),
            'token': 'tok_a402', 'state': 'active', 'hwnd': 777, 'orig_ex_style': 0, 'prev_fg': 0,
            'was_visible': True, 'was_iconic': False, 'pids': [101],
        })
        lock_held_during_uncloak: list[bool] = []

        def fake_uncloak(**kwargs):
            try:
                with cfg.single_instance_lock(lock_path, retry_timeout=0):
                    lock_held_during_uncloak.append(False)
            except cfg.BusBusy:
                lock_held_during_uncloak.append(True)
            return {'ok': True, 'restored': True, 'confirmed': True}

        with (
            mock.patch.object(uia, '_is_pid_alive_win32', return_value=False),
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(101, [101])) as find_pids,
            mock.patch.object(self.drv, '_uncloak_with_retry_and_fallback', side_effect=fake_uncloak),
        ):
            res = self.drv.emergency_uncloak_primary()
        self.assertTrue(res['ok'] and res['recovered'], res)
        find_pids.assert_called_once_with(fresh=True)
        self.assertEqual(lock_held_during_uncloak, [True])
        self.assertFalse(path.exists())
        # Lock must be released after emergency_uncloak_primary returns.
        with cfg.single_instance_lock(lock_path, retry_timeout=0):
            pass

    def test_a4_03_a6_10_watchdog_spawn_timeout_sha_failure_rollback_and_transient_reporting(self):
        exe = self.state / 'wd_helper.exe'
        exe.write_bytes(b'stub-helper')
        real_sha = hashlib.sha256(b'stub-helper').hexdigest()
        exe.with_suffix('.sha256').write_text(real_sha, encoding='ascii')
        self.drv._helper_exe = exe
        self.drv._helper_sha256 = '0' * 64

        # 1. _spawn_cloak_watchdog uses bounded retry_timeout=4.0, checks read-only dir ACL & refreshes _helper_sha256 on mismatch.
        with (
            mock.patch.object(uia, 'verify_helper_integrity_locked', return_value=(True, real_sha)) as verify,
            mock.patch.object(uia, 'check_dir_acl', return_value={'ok': True, 'warnings': []}) as acl,
            mock.patch.object(uia, '_spawn_detached_win32', return_value=5555) as spawn,
        ):
            started = self.drv._spawn_cloak_watchdog(
                owner_pid=os.getpid(), cloak_path=self.state / 'primary_cloak.json', max_lease_sec=10, token='t1',
            )
        self.assertIs(started, True)
        self.assertEqual(verify.call_args.kwargs['retry_timeout'], 4.0)
        self.assertIs(verify.call_args.kwargs['raise_on_busy'], True)
        acl.assert_called_once_with(exe.parent)
        self.assertEqual(self.drv._helper_sha256, real_sha)
        spawn.assert_called_once()

        # 2. SHA verification failure raises _UiaHelperUnsafeError -> temporary_primary_cloak rolls back via end_cloak.
        begin_ok = {'ok': True, 'cloaked': True, 'hwnd': 321, 'orig_ex_style': 0, 'prev_fg': 0, 'was_visible': True}
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, '_run_helper', side_effect=[begin_ok, {'ok': True, 'restored': True}]) as run,
            mock.patch.object(uia, 'verify_helper_integrity_locked', return_value=(False, '')),
            mock.patch.object(uia, '_spawn_detached_win32', side_effect=AssertionError('must not spawn')),
        ):
            with self.drv.temporary_primary_cloak() as res:
                self.assertIs(res['ok'], False)
                self.assertIs(res['cloaked'], False)
                self.assertEqual(res['error'], 'uia_helper_unsafe')
                self.assertIs(res['watchdog_started'], False)
                self.assertFalse(self.drv.is_primary_cloaked)
        self.assertEqual([c.args[:2] for c in run.call_args_list], [('primary_cloak', 'begin'), ('primary_cloak', 'end')])
        self.assertFalse((self.state / 'primary_cloak.json').exists())

        # 3. A failed watchdog must roll back before yielding to the caller.
        for label, setup_fn, expected_err in [
            ('bus_busy', lambda: mock.patch.object(uia, 'verify_helper_integrity_locked', side_effect=cfg.BusBusy('busy')), 'busy'),
            ('os_error', lambda: mock.patch.object(self.drv, '_spawn_cloak_watchdog', side_effect=OSError('av blocked')), 'av blocked'),
            ('no_exe', lambda: mock.patch.object(self.drv, '_helper_exe', None), 'helper_unavailable'),
        ]:
            with (
                self.subTest(case=label),
                mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
                mock.patch.object(self.drv, '_run_helper', side_effect=[begin_ok, {'ok': True, 'restored': True}]) as run,
                setup_fn(),
            ):
                with self.drv.temporary_primary_cloak() as res:
                    self.assertIs(res['ok'], False, res)
                    self.assertIs(res['cloaked'], False)
                    self.assertIs(res['watchdog_started'], False)
                    self.assertEqual(res['error'], 'watchdog_start_failed')
                    self.assertIn(expected_err, res['watchdog_error'])
                    self.assertEqual(run.call_args.args[:2], ('primary_cloak', 'end'))
                    self.assertFalse(self.drv.is_primary_cloaked)
                    self.assertFalse((self.state / 'primary_cloak.json').exists())

    def test_expired_watchdog_lock_rolls_back_before_yield(self):
        def busy(**kwargs):
            expired.return_value = True
            raise cfg.BusBusy('lock timeout')

        with (
            mock.patch.object(uia, '_deadline_expired', return_value=False) as expired,
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                dict(ok=True, cloaked=True, hwnd=321), dict(ok=True, restored=True),
            ]) as run,
            mock.patch.object(self.drv, '_spawn_cloak_watchdog', side_effect=busy),
            self.drv.temporary_primary_cloak(deadline=time.monotonic() + 5) as result,
        ):
            self.assertEqual(result, dict(ok=False, cloaked=False, error='timed_out',
                                          watchdog_started=False, watchdog_error='lock timeout'))
            self.assertEqual(run.call_args.args[:2], ('primary_cloak', 'end'))
            self.assertFalse(self.drv.is_primary_cloaked)
            self.assertFalse(self.drv._cloak_state_path().exists())

    def test_a4_04_win32_fallback_rejects_dwm_cloaked_prev_fg_alpha_neg_and_caches_dwmapi(self):
        # A4-04: DWM-cloaked prev_fg is rejected; rejected prev_tid is NOT attached; alpha < 0 fails can_anchor;
        # dwmapi WinDLL is loaded only once per fallback call even across multiple EnumWindows windows.
        calls: list[tuple] = []
        target_hwnd, prev_dwm_hwnd, prev_same_pid_hwnd, bad_alpha_anchor = 100, 200, 201, 300
        enum_windows = [bad_alpha_anchor, 400, 401]
        dwm_load_count = 0

        def make_fake_dlls(dwm_cloaked_hwnds: set[int]):
            nonlocal dwm_load_count
            dwm_load_count = 0
            u32 = mock.MagicMock()
            u32.IsWindow.side_effect = lambda h: h in {target_hwnd, prev_dwm_hwnd, prev_same_pid_hwnd, bad_alpha_anchor, 400, 401}
            u32.IsWindowVisible.side_effect = lambda h: True
            u32.IsIconic.side_effect = lambda h: False
            u32.GetClassNameW.side_effect = lambda h, buf, n: (setattr(buf, 'value', 'Chrome_WidgetWin_1'), 18)[1]
            u32.GetWindowTextW.side_effect = lambda h, buf, n: (setattr(buf, 'value', 'Gemini'), 6)[1]
            u32.GetForegroundWindow.return_value = target_hwnd
            styles = {target_hwnd: 0x08080020, bad_alpha_anchor: 0x00080000}
            u32.GetWindowLongPtrW.side_effect = lambda h, idx: styles.get(h, 0)

            def get_tid_pid(h, pid_ptr):
                pid_map = {target_hwnd: (1001, 42), prev_dwm_hwnd: (2001, 77), prev_same_pid_hwnd: (2002, 42),
                           bad_alpha_anchor: (3001, 88), 400: (4001, 89), 401: (4002, 90)}
                tid, pid = pid_map.get(h, (0, 0))
                if pid_ptr is not None:
                    ctypes.cast(pid_ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = pid
                return tid

            u32.GetWindowThreadProcessId.side_effect = get_tid_pid

            def get_lwa(h, _col, alpha_ptr, flags_ptr):
                if h == bad_alpha_anchor:
                    ctypes.set_last_error(5)  # ERROR_ACCESS_DENIED -> read_alpha returns -1
                    return 0
                if h == target_hwnd:
                    ctypes.cast(alpha_ptr, ctypes.POINTER(ctypes.c_ubyte)).contents.value = 0
                    ctypes.cast(flags_ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = 2
                    return 1
                ctypes.set_last_error(5)
                return 0

            u32.GetLayeredWindowAttributes.side_effect = get_lwa

            def get_rect(h, rect_ptr):
                r = ctypes.cast(rect_ptr, ctypes.POINTER(wintypes.RECT)).contents
                r.left, r.top, r.right, r.bottom = 0, 0, 800, 600
                return 1

            u32.GetWindowRect.side_effect = get_rect
            u32.SetLayeredWindowAttributes.return_value = 1

            def set_ex(h, _idx, val):
                prev = styles.get(h, 0)
                styles[h] = int(val)
                return prev

            u32.SetWindowLongPtrW.side_effect = set_ex
            u32.SetWindowPos.side_effect = lambda h, ins, *rest: (calls.append(('pos', h, ins)), 1)[1]
            u32.ShowWindow.return_value = 1
            u32.AttachThreadInput.side_effect = lambda a, b, attach: (calls.append(('attach', a, b, bool(attach))), 1)[1]
            u32.SetForegroundWindow.side_effect = lambda h: (calls.append(('fg', h)), 1)[1]
            u32.AllowSetForegroundWindow.return_value = 1

            def enum_win(cb, lp):
                for h in enum_windows:
                    if not cb(h, lp):
                        break
                return 1

            u32.EnumWindows.side_effect = enum_win

            k32 = mock.MagicMock()
            k32.GetCurrentThreadId.return_value = 9000

            dwm = mock.MagicMock()

            def dwm_attr(h, attr, out_ptr, size):
                val = 1 if h in dwm_cloaked_hwnds else 0
                ctypes.cast(out_ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = val
                return 0

            dwm.DwmGetWindowAttribute.side_effect = dwm_attr

            def win_dll(name, **kwargs):
                nonlocal dwm_load_count
                lname = str(name).lower()
                if lname == 'user32':
                    return u32
                if lname == 'kernel32':
                    return k32
                if lname == 'dwmapi':
                    dwm_load_count += 1
                    return dwm
                raise OSError(f'unexpected dll: {name}')

            return win_dll

        # Case 1: DWM-cloaked prev_fg must NOT be focused; alpha==-1 orig_prev_hwnd must NOT be used as anchor;
        # dwmapi loaded exactly ONCE across all checks + EnumWindows iterations.
        with mock.patch.object(win, '_win_dll', side_effect=make_fake_dlls({prev_dwm_hwnd, 400})):
            res = win._uncloak_hwnd_win32_fallback(
                target_hwnd, 0, False, True, {42}, prev_fg=prev_dwm_hwnd, orig_prev_hwnd=bad_alpha_anchor,
            )
        self.assertTrue(res['ok'] and res['restored'], res)
        self.assertEqual(dwm_load_count, 1)
        self.assertNotIn(('fg', prev_dwm_hwnd), calls)
        self.assertNotIn(('fg', bad_alpha_anchor), calls)
        self.assertNotIn(('fg', 400), calls)
        self.assertIn(('fg', 401), calls)
        self.assertNotIn(('pos', target_hwnd, bad_alpha_anchor), calls)

        # Case 2: prev_fg belonging to target_pids must be rejected AND must NOT call AttachThreadInput on prev_tid.
        calls.clear()
        with mock.patch.object(win, '_win_dll', side_effect=make_fake_dlls(set())):
            res2 = win._uncloak_hwnd_win32_fallback(
                target_hwnd, 0, False, True, {42}, prev_fg=prev_same_pid_hwnd,
            )
        self.assertTrue(res2['ok'] and res2['restored'], res2)
        self.assertNotIn(('attach', 9000, 2002, True), calls)
        self.assertNotIn(('fg', prev_same_pid_hwnd), calls)

    def test_a4_05_load_helper_sources_is_strictly_readonly_no_mkdir(self):
        missing_root = self.tmp / 'nonexistent_parent_a'
        missing_file = missing_root / 'nonexistent_parent_b' / 'helper.cs'
        with self.assertRaises(FileNotFoundError):
            win.load_helper_sources((missing_file,))
        self.assertFalse(missing_root.exists(), 'load_helper_sources must never create missing directories')

    def test_a4_06_new_chat_caps_sleep_and_inspect_timeout_by_nav_deadline(self):
        stale = {'ok': True, 'has_quill': True, 'url': 'https://gemini.google.com/app/old123'}
        waits: list[float] = []
        # nav_deadline = 100.0 + 6.0 = 106.0; outer deadline = 400.0 (far away).
        # Simulate new_chat returning at t=100.0, then clock at 105.85 before wait -> sleep capped to ~0.15s,
        # and post-sleep at 106.05 returns new_chat_not_navigated WITHOUT firing another inspect.
        now = [100.0]

        def fake_helper(cmd, *args, **kwargs):
            return dict(stale)

        def fake_wait(seconds, _cancel=None):
            waits.append(seconds)
            now[0] += seconds + 0.05
            return False

        calls = 0

        def fake_monotonic():
            nonlocal calls
            calls += 1
            # First 3 calls: deadline check, new_chat _remaining, nav_deadline = 100.0 + 6.0.
            # Next calls before sleep: t = 105.85 (only 0.15s left in nav_deadline).
            if calls == 4:
                now[0] = 105.85
            return now[0]

        with (
            mock.patch.object(self.drv, '_run_helper', side_effect=fake_helper) as helper,
            mock.patch.object(uia, 'time', wraps=time) as clock,
            mock.patch.object(uia, '_wait_or_cancel', side_effect=fake_wait),
        ):
            clock.monotonic.side_effect = fake_monotonic
            res = self.drv._new_chat(['42'], deadline=400.0)
        self.assertEqual(res['error'], 'new_chat_not_navigated')
        self.assertEqual([c.args[0] for c in helper.call_args_list], ['new_chat'])
        self.assertEqual(len(waits), 1)
        self.assertAlmostEqual(waits[0], 0.15, places=3)

        # When outer deadline expires before nav_deadline, returns timed_out (not new_chat_not_navigated).
        now2 = [100.0]

        def fake_wait2(seconds, _cancel=None):
            now2[0] = 102.5
            return False

        with (
            mock.patch.object(self.drv, '_run_helper', side_effect=[dict(stale)]),
            mock.patch.object(uia, 'time', wraps=time) as clock,
            mock.patch.object(uia, '_wait_or_cancel', side_effect=fake_wait2),
        ):
            clock.monotonic.side_effect = lambda: now2[0]
            res2 = self.drv._new_chat(['42'], deadline=102.0)
        self.assertEqual(res2['error'], 'timed_out')

    def test_a4_07_discover_gemini_exe_empty_or_relative_localappdata_and_diagnose_url_redaction(self):
        # 1. Empty or relative LOCALAPPDATA must never resolve CWD\Google\Gemini\Gemini.exe.
        cwd_dir = self.tmp / 'cwd_trap'
        cwd_exe = cwd_dir / 'Google' / 'Gemini' / 'Gemini.exe'
        cwd_exe.parent.mkdir(parents=True)
        cwd_exe.write_bytes(b'MZ')
        fake_home = self.tmp / 'clean_home'
        fake_home.mkdir()
        with chdir(cwd_dir), mock.patch.object(Path, 'home', return_value=fake_home):
            with mock.patch.dict(os.environ, {'LOCALAPPDATA': '', 'GEMINI_DESKTOP_EXE': ''}):
                self.assertIsNone(self.drv.discover_gemini_exe())
            with mock.patch.dict(os.environ, {'LOCALAPPDATA': 'Google', 'GEMINI_DESKTOP_EXE': ''}):
                self.assertIsNone(self.drv.discover_gemini_exe())
            with mock.patch.dict(os.environ, {'GEMINI_DESKTOP_EXE': r'Google\Gemini\Gemini.exe'}):
                self.assertIsNone(self.drv.discover_gemini_exe())
            # Junction parent directory for GEMINI_DESKTOP_EXE must also be rejected.
            junc = self.tmp / 'gem_junc'
            self._mk_junction(junc, cwd_exe.parent)
            with mock.patch.dict(os.environ, {'GEMINI_DESKTOP_EXE': str(junc / 'Gemini.exe')}):
                self.assertIsNone(self.drv.discover_gemini_exe())

        # 2. Python-side diagnose_uia defense-in-depth URL redaction (A4-07 & A5-10).
        cases = [
            ('https://user:secret@gemini.google.com/u/0/app/abc?q=1#f', 'https://gemini.google.com/u/0/app/abc'),
            ('https://user:secret@gemini.google.com:443/app', 'https://gemini.google.com/app'),
            ('https://user:secret@gemini.google.com:8443/app', 'https://gemini.google.com:8443/app'),
            ('https://user:pass@bad host/p', 'https://<redacted>'),
            ('https://user:pass@127.0.0.1:99999/p', 'https://<redacted>'),
            ('data:text/html,secret?x=1', 'data://<redacted>'),
            ('blob:https://gemini.google.com/uuid', 'blob://<redacted>'),
            ('not a url at all', '<invalid-url>'),
            ('https://<redacted>', 'https://<redacted>'),
            ('<invalid-url>', '<invalid-url>'),
        ]
        for raw_url, expected in cases:
            with (
                self.subTest(raw_url=raw_url),
                mock.patch.object(self.drv, '_find_pids_before', return_value=(42, [42])),
                mock.patch.object(self.drv, '_run_helper', return_value={'ok': True, 'has_doc': True, 'url': raw_url}),
            ):
                diag = self.drv.diagnose_uia()
                self.assertEqual(diag['url'], expected)

    def test_a5_02_visit_conversation_stop_verifies_returned_conversation_id(self):
        # A5-02 Python defense-in-depth: stop_conversation rejects mismatched conversation_id from stop_gen.
        orig = {'ok': True, 'has_doc': True, 'has_quill': True, 'url': 'https://gemini.google.com/app/target01',
                'conversation_id': 'target01', 'ui_mode': 'task', 'current_model': 'neon'}
        with (
            mock.patch.object(self.drv, '_find_pids_before', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_inspect_before_borrow', return_value=orig),
            mock.patch.object(self.drv, '_stop_generation', return_value={
                'ok': True, 'stopped': True, 'conversation_id': 'other999',
                'url': 'https://gemini.google.com/app/other999',
            }),
        ):
            res = self.drv.stop_conversation('target01')
        self.assertIs(res['ok'], False)
        self.assertEqual(res['error'], 'conversation_switch_mismatch')

    def test_a6_09_isolated_guard_blocks_safe_removal_and_read_json_line_catches_errors(self):
        # A6-09 & A6-08: IsolatedBusTestCase guards safe_remove_real_dir, safe_unlink_real_file, pin_dirs,
        # unmocked _run_helper, and clears cfg._py_version_cache.
        with self.assertRaises(AssertionError):
            cfg.safe_remove_real_dir(REAL_STATE_DIR)
        with self.assertRaises(AssertionError):
            cfg.safe_remove_real_dir(target_dir=REAL_STATE_DIR)
        with self.assertRaises(AssertionError):
            cfg.safe_unlink_real_file(REAL_STATE_DIR / 'worker.pid')
        with self.assertRaises(AssertionError):
            cfg.safe_unlink_real_file(self.tmp / 'x', expected_dir=REAL_STATE_DIR)
        with self.assertRaises(AssertionError):
            cfg.atomic_write_pinned(self.tmp / 'x.json', {'a': 1}, pin_dirs=(REAL_STATE_DIR,))
        with self.assertRaisesRegex(AssertionError, 'Unmocked GeminiDockDriver._run_helper'):
            self.drv._run_helper('inspect')

        class BrokenStream:
            def readline(self):
                raise RuntimeError('pipe broken')

        with self.assertRaisesRegex(RuntimeError, 'pipe broken'):
            read_json_line(BrokenStream(), timeout=2.0)

    def test_r3_03_end_cloak_locks_verifies_token_and_preserves_missing_rollback(self):
        # R3-03 (A4-01): end_cloak() holds primary_cloak.lock, aborts if token replaced or already cleared
        # on normal exit, and still rolls back if pending state disappeared during begin_cloak.
        path = self.state / 'primary_cloak.json'
        lock_path = self.state / 'primary_cloak.lock'
        begin_ok = {'ok': True, 'cloaked': True, 'hwnd': 555, 'orig_ex_style': 0, 'prev_fg': 0, 'was_visible': True}

        # 1. Normal exit with matching token holds primary_cloak.lock across uncloak and clears state.
        lock_held: list[bool] = []

        def check_lock(**kwargs):
            try:
                with cfg.single_instance_lock(lock_path, retry_timeout=0):
                    lock_held.append(False)
            except cfg.BusBusy:
                lock_held.append(True)
            return {'ok': True, 'restored': True, 'confirmed': True}

        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, '_run_helper', return_value=begin_ok),
            mock.patch.object(self.drv, '_spawn_cloak_watchdog', return_value=True),
            mock.patch.object(self.drv, '_uncloak_with_retry_and_fallback', side_effect=check_lock) as uncloak,
        ):
            with self.drv.temporary_primary_cloak():
                self.assertTrue(path.exists())
        self.assertEqual(lock_held, [True])
        uncloak.assert_called_once()
        self.assertFalse(path.exists())

        # 2. Normal exit when state file was replaced by newer token T2 -> MUST NOT uncloak or delete T2.
        t2_state = {'owner_pid': 99999, 'token': 'newer_t2', 'state': 'active', 'hwnd': 555}
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, '_run_helper', return_value=begin_ok),
            mock.patch.object(self.drv, '_spawn_cloak_watchdog', return_value=True),
            mock.patch.object(self.drv, '_uncloak_with_retry_and_fallback',
                              side_effect=AssertionError('must not uncloak newer T2')) as uncloak,
        ):
            with self.drv.temporary_primary_cloak():
                cfg.atomic_write(path, t2_state, replace=True)
        uncloak.assert_not_called()
        self.assertEqual(cfg.load_json(path)['token'], 'newer_t2')
        path.unlink(missing_ok=True)

        # 3. Normal exit when watchdog already cleared state file -> MUST NOT uncloak again.
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, '_run_helper', return_value=begin_ok),
            mock.patch.object(self.drv, '_spawn_cloak_watchdog', return_value=True),
            mock.patch.object(self.drv, '_uncloak_with_retry_and_fallback',
                              side_effect=AssertionError('must not double-uncloak')) as uncloak,
        ):
            with self.drv.temporary_primary_cloak():
                path.unlink(missing_ok=True)
        uncloak.assert_not_called()

        # 4. begin_cloak 2nd write fails with FileExistsError because pending disappeared -> MUST roll back.
        orig_write = self.drv._write_cloak_state

        def remove_before_active(state, **kwargs):
            if state['state'] == 'active':
                path.unlink(missing_ok=True)
            return orig_write(state, **kwargs)

        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, '_run_helper', return_value=begin_ok),
            mock.patch.object(self.drv, '_write_cloak_state', side_effect=remove_before_active),
            mock.patch.object(self.drv, '_uncloak_with_retry_and_fallback',
                              return_value={'ok': True, 'restored': True, 'confirmed': True}) as uncloak,
        ):
            with self.drv.temporary_primary_cloak() as res:
                self.assertEqual(res['error'], 'cloak_recovery_pending')
        uncloak.assert_called_once()

    def test_a4_02_emergency_uncloak_reloads_current_intersects_pids_and_transitioning_property(self):
        # A4-02: is_primary_cloaked covers _cloak_transitioning; second lock reloads pending->active fields
        # from current; persisted_pids intersection avoids touching unrelated live PIDs.
        self.assertFalse(self.drv.is_primary_cloaked)
        with self.drv._cloak_lock:
            self.drv._cloak_transitioning = True
        try:
            self.assertTrue(self.drv.is_primary_cloaked)
        finally:
            with self.drv._cloak_lock:
                self.drv._cloak_transitioning = False

        path = self.state / 'primary_cloak.json'
        pending_state = {
            'owner_pid': os.getpid() + 99999, 'owner_token': 'dead', 'created_at': cfg.utc_now(),
            'token': 'same_tok', 'state': 'pending', 'hwnd': 0, 'orig_ex_style': -1, 'prev_fg': 0,
            'was_visible': True, 'was_iconic': False, 'was_topmost': False, 'restore_maximized': False,
            'orig_prev_hwnd': 0, 'pids': [101],
        }
        active_state = {
            **pending_state, 'state': 'active', 'hwnd': 888, 'orig_ex_style': 42, 'prev_fg': 77,
            'was_iconic': True, 'was_visible': False, 'was_topmost': True, 'restore_maximized': True,
            'orig_prev_hwnd': 333, 'pids': [101],
        }
        cfg.atomic_write(path, pending_state)

        def upgrade_during_lookup(*, fresh=False, timeout=10.0):
            cfg.atomic_write(path, active_state, replace=True)
            return 101, [101, 202]

        captured: list[dict] = []
        with (
            mock.patch.object(uia, '_is_pid_alive_win32', return_value=False),
            mock.patch.object(self.drv, '_find_primary_pids', side_effect=upgrade_during_lookup),
            mock.patch.object(self.drv, '_uncloak_with_retry_and_fallback',
                              side_effect=lambda **kw: (captured.append(kw), {'ok': True, 'restored': True, 'confirmed': True})[1]),
        ):
            res = self.drv.emergency_uncloak_primary()
        self.assertTrue(res['ok'] and res['recovered'], res)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]['hwnd'], 888)
        self.assertEqual(captured[0]['orig_ex'], 42)
        self.assertEqual(captured[0]['prev_fg'], 77)
        self.assertIs(captured[0]['was_iconic'], True)
        self.assertIs(captured[0]['was_visible'], False)
        self.assertIs(captured[0]['was_topmost'], True)
        self.assertIs(captured[0]['restore_maximized'], True)
        self.assertEqual(captured[0]['orig_prev_hwnd'], 333)
        self.assertEqual(captured[0]['fallback_pids'], [101])
        self.assertEqual(captured[0]['allowed_pids'], {101})

        # Disjoint persisted_pids vs live_pids clears stale state without calling uncloak.
        cfg.atomic_write(path, active_state)
        with (
            mock.patch.object(uia, '_is_pid_alive_win32', return_value=False),
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(303, [303])),
            mock.patch.object(self.drv, '_uncloak_with_retry_and_fallback',
                              side_effect=AssertionError('must not touch unrelated PID 303')),
        ):
            res2 = self.drv.emergency_uncloak_primary()
        self.assertEqual((res2['ok'], res2['recovered'], res2['reason']), (True, False, 'gemini_not_running'))
        self.assertFalse(path.exists())

    def test_a4_03_compile_lock_respects_lock_timeout_budget(self):
        # A4-03: Holding module _COMPILE_LOCK causes ensure_compiled_helper(lock_timeout=0.05) to raise BusBusy promptly.
        entered = threading.Event()
        release = threading.Event()

        def hold_lock():
            with win._COMPILE_LOCK:
                entered.set()
                release.wait(5.0)

        t = threading.Thread(target=hold_lock, daemon=True)
        t.start()
        stub_cs = self.tmp / 'lock_timeout_stub.cs'
        stub_cs.write_text('class P { static void Main() {} }', encoding='utf-8', newline='\n')
        try:
            self.assertTrue(entered.wait(2.0))
            started = time.monotonic()
            with (
                mock.patch.object(win, 'ensure_private_dir_acl', return_value={'ok': True}),
                self.assertRaises(cfg.BusBusy),
            ):
                win.ensure_compiled_helper(
                    self.state, helper_cs_files=(stub_cs,),
                    find_csc=win._find_csc, lock_timeout=0.05,
                )
            self.assertLess(time.monotonic() - started, 2.0)
        finally:
            release.set()
            t.join(timeout=3.0)

    def test_a4_04_stale_sha256_preserved_when_locked_exe_cannot_be_deleted(self):
        # A4-04: Pruning stale helper builds must keep stale .sha256 when stale .exe is still locked,
        # while cleaning orphan .sha256 files that have no corresponding .exe.
        cache = self.tmp / 'prune_cache'
        cache.mkdir()
        locked_exe = cache / 'dock_uia_helper_oldlocked.exe'
        locked_sha = cache / 'dock_uia_helper_oldlocked.sha256'
        orphan_sha = cache / 'dock_uia_helper_orphan.sha256'
        locked_exe.write_bytes(b'MZ-old')
        locked_sha.write_text('abc\n', encoding='ascii')
        orphan_sha.write_text('def\n', encoding='ascii')

        orig_remove = win._remove_cache_file

        def keep_locked_exe(path: Path) -> None:
            if path == locked_exe:
                return  # Simulate PermissionError swallowed on still-mapped EXE
            orig_remove(path)

        def fake_csc_run(argv, **kwargs):
            out_flag = [a for a in argv if a.startswith('/out:')][0]
            Path(out_flag.split(':', 1)[1]).write_bytes(b'MZ-new-helper')
            return subprocess.CompletedProcess(argv, 0, '', '')

        fake_csc = self.tmp / 'csc.exe'
        fake_wpf = self.tmp / 'wpf'
        fake_wpf.mkdir()
        fake_csc.write_bytes(b'MZ')
        new_cs = self.tmp / 'new_helper.cs'
        new_cs.write_text('class NewHelper { static void Main() {} }', encoding='utf-8', newline='\n')
        with (
            mock.patch.object(win, 'ensure_private_dir_acl', return_value={'ok': True}),
            mock.patch.object(win, 'check_file_acl_private', return_value={'ok': True, 'warnings': []}),
            mock.patch.object(win, '_remove_cache_file', side_effect=keep_locked_exe),
            mock.patch.object(subprocess, 'run', side_effect=fake_csc_run),
        ):
            new_exe, _sha = win.ensure_compiled_helper(
                cache, helper_cs_files=(new_cs,),
                find_csc=lambda: (fake_csc, fake_wpf),
            )
        self.assertTrue(new_exe.is_file())
        self.assertTrue(locked_exe.exists())
        self.assertTrue(locked_sha.exists(), 'stale .sha256 must NOT be deleted while its .exe remains')
        self.assertFalse(orphan_sha.exists(), 'orphan .sha256 without .exe must be pruned')

    def test_a4_05_temporary_primary_cloak_respects_deadline_in_begin_and_callers(self):
        # A4-05: Expired deadline returns timed_out immediately without PID lookup/helper spawn;
        # short deadline bounds primary_cloak begin timeout and is propagated by callers.
        expired = time.monotonic() - 1.0
        with (
            mock.patch.object(self.drv, '_find_primary_pids', side_effect=AssertionError('must not query PIDs')),
            mock.patch.object(self.drv, '_run_helper', side_effect=AssertionError('must not run helper')),
        ):
            with self.drv.temporary_primary_cloak(deadline=expired) as res:
                self.assertEqual((res['ok'], res['cloaked'], res['error']), (False, False, 'timed_out'))

        # Short deadline caps begin timeout (< 15.0s).
        short_dl = time.monotonic() + 2.5
        seen_timeouts: list[float] = []

        def fake_helper(*args, **kwargs):
            if args[:2] == ('primary_cloak', 'begin'):
                seen_timeouts.append(kwargs['timeout'])
                return {'ok': True, 'cloaked': False, 'already_foreground': True}
            return {'ok': True}

        with (
            mock.patch.object(self.drv, '_find_pids_before', return_value=(42, [42])),
            mock.patch.object(self.drv, '_run_helper', side_effect=fake_helper),
        ):
            with self.drv.temporary_primary_cloak(deadline=short_dl) as res:
                self.assertTrue(res['ok'])
        self.assertEqual(len(seen_timeouts), 1)
        self.assertLessEqual(seen_timeouts[0], 2.6)

        # inspect_conversation forwards deadline to temporary_primary_cloak.
        dl = time.monotonic() + 10.0
        with (
            mock.patch.object(self.drv, '_find_pids_before', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak',
                              return_value=nullcontext({'ok': False, 'cloaked': False, 'error': 'timed_out'})) as cloak,
        ):
            res = self.drv.inspect_conversation('conv1234', deadline=dl)
        self.assertEqual(res['error'], 'timed_out')
        self.assertEqual(cloak.call_args.kwargs.get('deadline'), dl)

    def test_a4_06_visit_conversation_restores_after_clicked_or_empty_url_failure(self):
        # A4-06: open_conversation_not_navigated (even with empty url) and post-click retry no_main_doc
        # must keep switched_away=True so _restore_after_borrow runs.
        orig = {'ok': True, 'has_doc': True, 'has_quill': True, 'url': 'https://gemini.google.com/app/orig0001',
                'conversation_id': 'orig0001', 'ui_mode': 'task', 'current_model': 'neon'}
        for label, open_side_effect in [
            ('not_navigated_empty_url', [{'ok': False, 'error': 'open_conversation_not_navigated', 'url': ''}] * 4),
            ('click_then_no_main_doc', [
                {'ok': False, 'error': 'open_conversation_not_navigated', 'url': ''},
                {'ok': False, 'error': 'no_main_doc', 'url': ''},
            ]),
        ]:
            with (
                self.subTest(case=label),
                mock.patch.object(self.drv, '_find_pids_before', return_value=(42, [42])),
                mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
                mock.patch.object(self.drv, '_inspect_before_borrow', return_value=orig),
                mock.patch.object(self.drv, '_run_before_deadline', side_effect=open_side_effect),
                mock.patch.object(uia, '_wait_or_cancel', return_value=False),
                mock.patch.object(self.drv, '_restore_after_borrow') as restore,
            ):
                res = self.drv.inspect_conversation('target99')
                self.assertIs(res['ok'], False)
                restore.assert_called_once()
                self.assertEqual(restore.call_args.args[1], 'orig0001')

    def test_a4_07_a5_10_win32_fallback_prev_fg_styles_and_mini_title_regex(self):
        # A5-10: Python _MINI_TITLE_RE matches Mini windows only, not Minimalist/Minikube/Minimum.
        for title, is_mini in [
            ('Gemini Mini', True),
            ('Google Gemini Mini', True),
            ('Gemini Minibar', True),
            ('Gemini Miniwindow', True),
            ('Mini', True),
            ('Mini - Quick', True),
            ('Gemini - Minimalist', False),
            ('Minikube - Gemini', False),
            ('Minimum', False),
            ('Gemini Dummy Test Window', False),
        ]:
            self.assertIs(bool(win._MINI_TITLE_RE.search(title.strip())), is_mini, title)

        # A4-07: restore_foreground rejects prev_fg with WS_EX_NOACTIVATE, WS_EX_TRANSPARENT, or layered alpha==0.
        WS_EX_TRANSPARENT, WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x20, 0x80000, 0x08000000
        target_hwnd, bad_prev, good_fb = 100, 200, 300
        for label, prev_ex in [
            ('noactivate', WS_EX_NOACTIVATE),
            ('transparent', WS_EX_TRANSPARENT),
            ('layered_zero_alpha', WS_EX_LAYERED),
        ]:
            with self.subTest(case=label):
                calls: list[tuple] = []
                styles = {target_hwnd: 0x08080020, bad_prev: prev_ex, good_fb: 0}
                u32 = mock.MagicMock()
                u32.IsWindow.side_effect = lambda h: h in styles
                u32.IsWindowVisible.return_value = 1
                u32.IsIconic.return_value = 0
                u32.GetClassNameW.side_effect = lambda h, b, n: (setattr(b, 'value', 'Chrome_WidgetWin_1'), 18)[1]
                u32.GetWindowTextW.side_effect = lambda h, b, n: (setattr(b, 'value', 'Gemini - Minimalist'), 19)[1]
                u32.GetForegroundWindow.return_value = target_hwnd
                u32.GetWindowLongPtrW.side_effect = lambda h, idx: styles.get(h, 0)
                u32.SetWindowLongPtrW.side_effect = lambda h, idx, v: (styles.__setitem__(h, int(v)), 1)[1]

                def get_tp(h, ptr):
                    tid, pid = {target_hwnd: (1001, 42), bad_prev: (2001, 77), good_fb: (3001, 88)}.get(h, (0, 0))
                    if ptr is not None:
                        ctypes.cast(ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = pid
                    return tid

                u32.GetWindowThreadProcessId.side_effect = get_tp

                def get_lwa(h, _c, a_ptr, f_ptr):
                    if h in (target_hwnd, bad_prev):
                        ctypes.cast(a_ptr, ctypes.POINTER(ctypes.c_ubyte)).contents.value = 0
                        ctypes.cast(f_ptr, ctypes.POINTER(wintypes.DWORD)).contents.value = 2
                        return 1
                    return 0

                u32.GetLayeredWindowAttributes.side_effect = get_lwa

                def get_rect(h, r_ptr):
                    r = ctypes.cast(r_ptr, ctypes.POINTER(wintypes.RECT)).contents
                    r.left, r.top, r.right, r.bottom = 0, 0, 800, 600
                    return 1

                u32.GetWindowRect.side_effect = get_rect
                u32.SetLayeredWindowAttributes.return_value = 1
                u32.SetWindowPos.return_value = 1
                u32.ShowWindow.return_value = 1
                u32.AllowSetForegroundWindow.return_value = 1
                u32.AttachThreadInput.side_effect = lambda a, b, fl: (calls.append(('attach', a, b, bool(fl))), 1)[1]
                u32.SetForegroundWindow.side_effect = lambda h: (calls.append(('fg', h)), 1)[1]
                u32.EnumWindows.side_effect = lambda cb, lp: (cb(good_fb, lp), 1)[1]
                k32 = mock.MagicMock()
                k32.GetCurrentThreadId.return_value = 9000
                dwm = mock.MagicMock()
                dwm.DwmGetWindowAttribute.side_effect = lambda h, a, p, s: (
                    setattr(ctypes.cast(p, ctypes.POINTER(wintypes.DWORD)).contents, 'value', 0), 0,
                )[1]
                with mock.patch.object(win, '_win_dll', side_effect=lambda name, **kw: (
                    u32 if str(name).lower() == 'user32' else (k32 if str(name).lower() == 'kernel32' else dwm)
                )):
                    res = win._uncloak_hwnd_win32_fallback(target_hwnd, 0, False, True, {42}, prev_fg=bad_prev)
                self.assertTrue(res['ok'] and res['restored'], res)
                self.assertNotIn(('attach', 9000, 2001, True), calls)
                self.assertNotIn(('fg', bad_prev), calls)
                self.assertIn(('fg', good_fb), calls)

    def test_r4_02_acl_tightened_forces_recompile_and_file_acl_blocks_preplanted_cache(self):
        stub = 'class Audit4R402 { static void Main() {} }\n'
        stub_cs = self.tmp / 'audit4_r402.cs'
        stub_cs.write_text(stub, encoding='utf-8', newline='\n')
        digest = win.helper_sources_digest([(stub_cs.name, stub)])
        cache_dir = self.state / 'r402_tight'
        cache_dir.mkdir()
        exe_path = cache_dir / f'dock_uia_helper_{digest}.exe'
        sha_path = exe_path.with_suffix('.sha256')
        preplanted = b'MZ-preplanted-untrusted'
        exe_path.write_bytes(preplanted)
        sha_path.write_text(hashlib.sha256(preplanted).hexdigest() + '\n', encoding='ascii')

        def fake_csc(argv, **kwargs):
            out_arg = next(a[5:] for a in argv if str(a).startswith('/out:'))
            Path(out_arg).write_bytes(b'MZ-fresh-recompiled')
            return subprocess.CompletedProcess(argv, 0, '', '')

        # 1. tightened=True MUST skip fast-path & locked cache reuse, purge pre-existing cache, and recompile.
        with (
            mock.patch.object(win, 'ensure_private_dir_acl', return_value={'ok': True, 'tightened': True}),
            mock.patch.object(win, 'check_file_acl_private', return_value={'ok': True, 'warnings': []}),
            mock.patch.object(subprocess, 'run', side_effect=fake_csc) as run_csc,
        ):
            built_exe, built_sha = win.ensure_compiled_helper(
                cache_dir, helper_cs_files=(stub_cs,), find_csc=lambda: (Path('csc.exe'), Path('wpf')),
            )
        run_csc.assert_called_once()
        self.assertEqual(built_exe, exe_path)
        self.assertEqual(exe_path.read_bytes(), b'MZ-fresh-recompiled')
        self.assertEqual(built_sha, hashlib.sha256(b'MZ-fresh-recompiled').hexdigest())

        # 2. If pre-existing file survives purge after tightened=True -> raises _UiaHelperUnsafeError.
        with (
            mock.patch.object(win, 'ensure_private_dir_acl', return_value={'ok': True, 'tightened': True}),
            mock.patch.object(win, 'purge_helper_cache_files', return_value=0),
            mock.patch.object(subprocess, 'run', side_effect=AssertionError('must not compile when purge failed')),
        ):
            with self.assertRaises(win._UiaHelperUnsafeError):
                win.ensure_compiled_helper(
                    cache_dir, helper_cs_files=(stub_cs,), find_csc=lambda: (Path('csc.exe'), Path('wpf')),
                )

        # 3. If os.replace fails after tightened=True -> raises _UiaHelperUnsafeError (no fallback cache reuse).
        with (
            mock.patch.object(win, 'ensure_private_dir_acl', return_value={'ok': True, 'tightened': True}),
            mock.patch.object(win, 'check_file_acl_private', return_value={'ok': True, 'warnings': []}),
            mock.patch.object(subprocess, 'run', side_effect=fake_csc),
            mock.patch.object(os, 'replace', side_effect=PermissionError('locked')),
        ):
            with self.assertRaises(win._UiaHelperUnsafeError):
                win.ensure_compiled_helper(
                    cache_dir, helper_cs_files=(stub_cs,), find_csc=lambda: (Path('csc.exe'), Path('wpf')),
                )

        # 4. File-level ACL check blocks pre-planted binary even when directory tightened=False.
        exe_path.write_bytes(preplanted)
        sha_path.write_text(hashlib.sha256(preplanted).hexdigest() + '\n', encoding='ascii')
        with mock.patch.object(win, 'check_file_acl_private', return_value={'ok': False, 'warnings': ['unsafe owner']}):
            self.assertEqual(win._verify_helper_integrity(exe_path, sha_path), (False, ''))

        # 5. _helper() and _spawn_cloak_watchdog() use read-only check_dir_acl on SHA drift (never auto-tighten).
        self.drv._helper_exe = exe_path
        self.drv._helper_sha256 = 'a' * 64
        with (
            mock.patch.object(uia, '_current_helper_digest', return_value=digest),
            mock.patch.object(uia, 'verify_helper_integrity_locked', return_value=(False, '')),
            mock.patch.object(uia, 'check_dir_acl', return_value={'ok': False, 'warnings': ['world writable']}) as chk_dir,
            mock.patch.object(win, '_enforce_private_dir_acl', side_effect=AssertionError('must not auto-tighten')),
            mock.patch.object(uia, '_ensure_compiled_helper', return_value=(exe_path, 'b' * 64)) as rebuild,
        ):
            self.assertEqual(self.drv._helper(), exe_path)
        chk_dir.assert_called_once_with(self.state)
        rebuild.assert_called_once()
        self.assertEqual(self.drv._helper_sha256, 'b' * 64)

        self.drv._helper_exe = exe_path
        self.drv._helper_sha256 = 'a' * 64
        with (
            mock.patch.object(uia, 'verify_helper_integrity_locked', return_value=(True, 'c' * 64)),
            mock.patch.object(uia, 'check_dir_acl', return_value={'ok': False, 'warnings': ['unsafe dir']}),
            mock.patch.object(win, '_enforce_private_dir_acl', side_effect=AssertionError('must not auto-tighten')),
            mock.patch.object(uia, '_spawn_detached_win32', side_effect=AssertionError('must not spawn')),
        ):
            with self.assertRaises(uia._UiaHelperUnsafeError):
                self.drv._spawn_cloak_watchdog(
                    owner_pid=os.getpid(), cloak_path=self.state / 'primary_cloak.json', max_lease_sec=10, token='tok',
                )

    def test_a4_02_end_cloak_never_uncloaks_without_lock_on_bus_busy(self):
        begin_ok = {'ok': True, 'cloaked': True, 'hwnd': 123, 'orig_ex_style': 0, 'prev_fg': 0, 'was_visible': True}
        lock_timeouts: list[float] = []
        entered = False

        @contextmanager
        def lock_spy(timeout: float = 5.0):
            lock_timeouts.append(timeout)
            if entered:
                raise cfg.BusBusy('held by recovery')
            yield

        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, '_spawn_cloak_watchdog', return_value=True),
            mock.patch.object(self.drv, '_run_helper', return_value=begin_ok) as run,
            mock.patch.object(self.drv, '_cloak_file_lock', side_effect=lock_spy),
            mock.patch.object(self.drv, '_uncloak_with_retry_and_fallback',
                              side_effect=AssertionError('must never uncloak without lock')) as uncloak,
        ):
            with self.drv.temporary_primary_cloak() as cloak:
                self.assertTrue(cloak['ok'] and cloak['cloaked'])
                entered = True
        uncloak.assert_not_called()
        self.assertEqual([c.args[:2] for c in run.call_args_list], [('primary_cloak', 'begin')])
        self.assertGreaterEqual(lock_timeouts[-1], 15.0)
        self.assertFalse(self.drv.is_primary_cloaked)

    def test_a4_03_deadline_propagation_and_locked_stale_cleanup_fail_closed(self):
        # 1. ensure_running forwards deadline to _recover_stale_cloak_if_present and re-checks cancel/deadline after.
        ev = threading.Event()

        def recover_and_cancel(*, deadline=None):
            self.assertIsNotNone(deadline)
            ev.set()
            return {'ok': True, 'recovered': False}

        with (
            mock.patch.object(self.drv, '_recover_stale_cloak_if_present', side_effect=recover_and_cancel) as rec,
            mock.patch.object(self.drv, '_find_pids_before', side_effect=AssertionError('must stop after cancel')),
        ):
            res = self.drv.ensure_running(cancel_event=ev, deadline=time.monotonic() + 10.0)
        rec.assert_called_once()
        self.assertEqual(res['error'], 'cancelled')

        # 2. _spawn_cloak_watchdog bounds retry_timeout by deadline.
        exe = self.state / 'wd_dead.exe'
        exe.write_bytes(b'stub')
        sha = hashlib.sha256(b'stub').hexdigest()
        exe.with_suffix('.sha256').write_text(sha, encoding='ascii')
        self.drv._helper_exe = exe
        self.drv._helper_sha256 = sha
        with (
            mock.patch.object(uia, 'verify_helper_integrity_locked', return_value=(True, sha)) as verify,
            mock.patch.object(uia, '_spawn_detached_win32', return_value=1),
        ):
            self.drv._spawn_cloak_watchdog(
                owner_pid=os.getpid(), cloak_path=self.state / 'primary_cloak.json',
                max_lease_sec=10, token='tok', deadline=time.monotonic() + 0.5,
            )
        self.assertLessEqual(verify.call_args.kwargs['retry_timeout'], 0.55)

        # 3. emergency_uncloak_primary stale cleanup on not live_pids fails closed inside lock on unlink error.
        path = self.state / 'primary_cloak.json'
        cfg.atomic_write(path, {
            'owner_pid': os.getpid() + 99999, 'owner_token': 'dead', 'created_at': cfg.utc_now(),
            'token': 'tok_a403', 'state': 'active', 'hwnd': 0, 'orig_ex_style': 0, 'prev_fg': 0, 'pids': [101],
        })
        with (
            mock.patch.object(uia, '_is_pid_alive_win32', return_value=False),
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(None, [])),
            mock.patch.object(self.drv, '_clear_cloak_state_locked', side_effect=PermissionError('locked')),
        ):
            fail_res = self.drv.emergency_uncloak_primary()
        self.assertFalse(fail_res['ok'])
        self.assertEqual(fail_res['error'], 'invalid_cloak_state')
        self.assertTrue(path.exists())
        path.unlink(missing_ok=True)

    def test_a4_04_url_redaction_across_other_tab_ensure_running_submit_and_visit(self):
        # 1. _other_tab_approval redacts blocked_url while preserving blocked_conversation_id
        other = uia._other_tab_approval(
            {'url': 'https://gemini.google.com/app/conv777?auth=secret#frag', 'approval_buttons': ['Allow']},
            submitting=True,
        )
        self.assertEqual(other['blocked_url'], 'https://gemini.google.com/app/conv777')
        self.assertEqual(other['blocked_conversation_id'], 'conv777')

        # 2. ensure_running redacts login URL while still detecting accounts.google.com immediately
        login_state = {
            'ok': True, 'has_doc': True, 'needs_login': True, 'logged_in': False,
            'url': 'https://accounts.google.com/v3/signin?continue=secret&token=xyz#h',
        }
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, '_run_helper', return_value=login_state),
        ):
            er = self.drv.ensure_running()
        self.assertTrue(er['ok'] and er['needs_login'])
        self.assertEqual(er['url'], 'https://accounts.google.com/v3/signin')

        # 3. fast_submit_task and _visit_conversation redact returned url
        dirty_doc = self._doc('conv888', url='https://gemini.google.com/app/conv888?k=secret#frag')
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                dirty_doc, dirty_doc, dirty_doc, dict(dirty_doc, busy=True),
                dirty_doc, dict(dirty_doc, resp_count=1),
                dirty_doc, dict(dirty_doc, stopped=True),
            ]),
        ):
            sub = self.drv.fast_submit_task('hi', new_conversation=False, conversation_id='conv888')
            insp = self.drv.inspect_conversation('conv888')
            stp = self.drv.stop_conversation('conv888')
        for r in (sub, insp, stp):
            self.assertTrue(r['ok'], r)
            self.assertEqual(r['url'], 'https://gemini.google.com/app/conv888')

    def test_a4_05_fast_submit_no_click_nav_failure_skips_restore_and_clicked_restores(self):
        bare_orig = self._doc(url='https://gemini.google.com/app')
        conv_orig = self._doc('orig123')
        # 1. follow-up open_conversation fails with conversation_not_found (no click) -> skip restore
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_inspect_before_borrow', return_value=bare_orig),
            mock.patch.object(self.drv, '_open_conversation', return_value={'ok': False, 'error': 'conversation_not_found'}),
            mock.patch.object(self.drv, '_restore_after_borrow') as restore,
        ):
            r1 = self.drv.fast_submit_task('hi', new_conversation=False, conversation_id='missing123')
        self.assertEqual(r1['error'], 'conversation_not_found')
        restore.assert_not_called()

        # 2. new task _new_chat fails with new_chat_not_found (no click) -> skip restore
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_inspect_before_borrow', return_value=conv_orig),
            mock.patch.object(self.drv, '_new_chat', return_value={'ok': False, 'error': 'new_chat_not_found'}),
            mock.patch.object(self.drv, '_restore_after_borrow') as restore,
        ):
            r2 = self.drv.fast_submit_task('hi', new_conversation=True)
        self.assertEqual(r2['error'], 'new_chat_not_found')
        restore.assert_not_called()

        # 3. new task _new_chat fails AFTER clicking (new_chat_not_navigated, clicked=True) -> MUST restore
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_inspect_before_borrow', return_value=conv_orig),
            mock.patch.object(self.drv, '_new_chat', return_value={'ok': False, 'error': 'new_chat_not_navigated', 'clicked': True}),
            mock.patch.object(self.drv, '_restore_after_borrow') as restore,
        ):
            r3 = self.drv.fast_submit_task('hi', new_conversation=True)
        self.assertEqual(r3['error'], 'new_chat_not_navigated')
        restore.assert_called_once()

    def test_a4_06_a4_07_and_pid_mismatch_stale_cleanup_polish(self):
        # 1. A4-06: ensure_running ignores another thread's cloak ownership and calls temporary_primary_cloak.
        minimized = dict(ok=True, iconic=True, window_visible=False, has_doc=False)
        ready = dict(ok=True, logged_in=True, has_quill=True, controls_summary={'has_new_chat': True})
        self.drv._primary_cloak_depth = 1
        self.drv._cloak_owner_tid = threading.get_ident() + 1
        try:
            with (
                mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
                mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})) as cloak,
                mock.patch.object(self.drv, '_run_helper', side_effect=[minimized, ready]),
            ):
                res = self.drv.ensure_running()
        finally:
            self.drv._primary_cloak_depth = 0
            self.drv._cloak_owner_tid = None
        self.assertTrue(res['ok'] and res['was_cloaked_for_ready'], res)
        cloak.assert_called_once()

        # 2. A4-07: _assert_not_reparse_regular returns None on FileNotFoundError (no TOCTOU crash -> breaker).
        missing = self.state / 'vanished.exe'
        self.assertIsNone(win._assert_not_reparse_regular(missing))
        with mock.patch.object(Path, 'lstat', side_effect=FileNotFoundError('raced delete')):
            self.assertIsNone(win._assert_not_reparse_regular(missing))

        # 3. Polish: emergency_uncloak_primary clears stale state on pid_mismatch when owner dead & HWND recycled to non-Gemini.
        path = self.state / 'primary_cloak.json'
        lease = {
            'owner_pid': os.getpid() + 99999, 'owner_token': 'dead', 'created_at': cfg.utc_now(),
            'token': 'tok_pm', 'state': 'active', 'hwnd': 9876, 'orig_ex_style': 0, 'prev_fg': 0, 'pids': [101],
        }
        cfg.atomic_write(path, lease)
        with (
            mock.patch.object(uia, '_is_pid_alive_win32', return_value=False),
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(101, [101])),
            mock.patch.object(self.drv, '_uncloak_with_retry_and_fallback',
                              return_value={'ok': False, 'confirmed': False, 'error': 'pid_mismatch'}),
            mock.patch.object(uia, '_window_pid_win32', return_value=7777),
        ):
            cleared = self.drv.emergency_uncloak_primary()
        self.assertTrue(cleared['ok'] and cleared['confirmed'] and cleared.get('cleared_stale_state'), cleared)
        self.assertFalse(cleared['recovered'])
        self.assertFalse(path.exists())

        # If HWND still belongs to a live Gemini PID, pid_mismatch MUST NOT clear state.
        cfg.atomic_write(path, lease)
        with (
            mock.patch.object(uia, '_is_pid_alive_win32', return_value=False),
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(101, [101, 202])),
            mock.patch.object(self.drv, '_uncloak_with_retry_and_fallback',
                              return_value={'ok': False, 'confirmed': False, 'error': 'pid_mismatch'}),
            mock.patch.object(uia, '_window_pid_win32', return_value=202),
        ):
            kept = self.drv.emergency_uncloak_primary()
        self.assertFalse(kept['ok'])
        self.assertTrue(path.exists())
        path.unlink(missing_ok=True)

    def test_f01_emergency_uncloak_fallback_verifies_pid_tokens(self):
        path = self.state / 'primary_cloak.json'
        lease = {
            'owner_pid': os.getpid() + 99999, 'owner_token': 'filetime:0000000000000001',
            'created_at': cfg.utc_now(), 'token': 'tok_f01', 'state': 'active',
            'hwnd': 1234, 'orig_ex_style': 0, 'prev_fg': 0,
            'pids': [101, 202],
            'pid_tokens': {'101': 'filetime:00000000000000aa', '202': 'filetime:00000000000000bb'},
        }
        # Recycled PID (mismatched creation filetime) is treated as dead when helper lookup fails.
        cfg.atomic_write(path, lease)
        live_tokens = {101: 'filetime:00000000000000ff', 202: 'filetime:00000000000000ee'}
        with (
            mock.patch.object(self.drv, '_find_primary_pids', side_effect=OSError('wmi down')),
            mock.patch.object(cfg, '_process_token_win32', side_effect=lambda p: live_tokens.get(p)),
            mock.patch.object(uia, '_is_window_win32', return_value=False),
            mock.patch.object(uia, '_uncloak_hwnd_win32_fallback') as fallback,
        ):
            res = self.drv.emergency_uncloak_primary()
        self.assertTrue(res['ok'] and res['confirmed'], res)
        self.assertEqual(res['reason'], 'gemini_not_running')
        fallback.assert_not_called()
        self.assertFalse(path.exists())

        # Only the PID with a matching token survives into the Win32 fallback allow-list.
        cfg.atomic_write(path, lease)
        live_tokens = {101: 'filetime:00000000000000aa', 202: 'filetime:00000000000000ee'}
        with (
            mock.patch.object(self.drv, '_find_primary_pids', side_effect=OSError('wmi down')),
            mock.patch.object(cfg, '_process_token_win32', side_effect=lambda p: live_tokens.get(p)),
            mock.patch.object(uia, '_uncloak_hwnd_win32_fallback', return_value={'ok': True, 'restored': True}) as fb,
        ):
            res = self.drv.emergency_uncloak_primary()
        self.assertTrue(res['ok'] and res['recovered'], res)
        self.assertEqual(fb.call_args.args, (1234, 0, False, True, {101}))
        self.assertFalse(path.exists())

    def test_f03_compile_and_run_helper_pin_refs_and_cwd(self):
        base = self.tmp / 'Microsoft.NET' / 'Framework64' / 'v4.0.30319'
        wpf = base / 'WPF'
        wpf.mkdir(parents=True)
        (base / 'csc.exe').touch()
        for name in win._WPF_REFS:
            (wpf / name).touch()
        with mock.patch.object(win, '_windows_dir', return_value=self.tmp):
            self.assertEqual(win._find_csc(), (None, None))
            for name in win._FRAMEWORK_REFS:
                (base / name).touch()
            self.assertEqual(win._find_csc(), (base / 'csc.exe', wpf))
            (base / 'mscorlib.dll').unlink()
            self.assertEqual(win._find_csc(), (None, None))
            (base / 'mscorlib.dll').touch()

        exe_tmp = self.state / 'tmp_helper.exe'
        cs_tmp = self.state / 'tmp_helper.cs'
        cs_tmp.write_text('class P { static void Main() {} }\n', encoding='utf-8')

        def fake_compile(argv, **kwargs):
            self.assertIn('/nostdlib+', argv)
            self.assertEqual(kwargs.get('cwd'), str(exe_tmp.parent))
            for name in win._FRAMEWORK_REFS:
                self.assertIn(f'/r:{base / name}', argv)
            for name in win._WPF_REFS:
                self.assertIn(f'/r:{wpf / name}', argv)
            exe_tmp.write_bytes(b'MZ')
            return subprocess.CompletedProcess(argv, 0, '', '')

        with mock.patch.object(subprocess, 'run', side_effect=fake_compile):
            sha = win._compile_helper(base / 'csc.exe', wpf, exe_tmp, [cs_tmp])
        self.assertEqual(sha, hashlib.sha256(b'MZ').hexdigest())

        fake_exe = self.state / 'dock_uia_helper_deadbeef.exe'
        fake_exe.write_bytes(b'MZ')
        with (
            mock.patch.object(self.drv, '_helper', return_value=fake_exe),
            mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '{"ok":true}\n', '')) as run,
        ):
            out = self.real_run_helper(self.drv, 'inspect')
        self.assertTrue(out['ok'])
        self.assertEqual(run.call_args.kwargs.get('cwd'), str(self.state))

    def test_f07_win32_fallback_restores_update_layered_window_foreground(self):
        WS_EX_LAYERED = win.WS_EX_LAYERED
        CLOAK_MASK = win.CLOAK_MASK

        for mode in ('prev_fg', 'fallback', 'access_denied_prev'):
            with self.subTest(mode=mode):
                factory, events = self._make_win32_env(
                    ex_styles={100: CLOAK_MASK, 200: WS_EX_LAYERED, 300: WS_EX_LAYERED},
                    enum_windows=[300],
                    prev_fg=200 if mode != 'fallback' else 0,
                )
                u32 = factory('user32')

                def get_lwa(h, _key, alpha_ptr, flags_ptr):
                    if h == 100:
                        alpha_ptr._obj.value = 0 if not any(e[0] == 'set_lwa' for e in events) else 255
                        flags_ptr._obj.value = 2
                        return 1
                    if h == 200 and mode == 'access_denied_prev':
                        ctypes.set_last_error(5)
                        return 0
                    ctypes.set_last_error(win.ERROR_INVALID_PARAMETER)
                    return 0

                u32.GetLayeredWindowAttributes.side_effect = get_lwa
                with mock.patch.object(win, '_win_dll', side_effect=factory):
                    res = win._uncloak_hwnd_win32_fallback(
                        100, 0, False, True, {500}, prev_fg=200 if mode != 'fallback' else 0,
                    )
                self.assertTrue(res['ok'] and res['restored'], res)
                if mode == 'prev_fg':
                    self.assertIn(('set_fg', 200), events)
                    self.assertNotIn(('set_fg', 300), events)
                else:
                    self.assertNotIn(('set_fg', 200), events)
                    self.assertIn(('set_fg', 300), events)

        # Both ERROR_INVALID_PARAMETER (87) and Win11 error 0 are accepted only for live non-CLOAK_MASK windows.
        for err_code in (win.ERROR_INVALID_PARAMETER, 0):
            with self.subTest(err_code=err_code):
                u32_cloak = mock.MagicMock()
                u32_cloak.IsWindow.return_value = True

                def fail_lwa(*_args, _code=err_code):
                    ctypes.set_last_error(_code)
                    return 0

                u32_cloak.GetLayeredWindowAttributes.side_effect = fail_lwa
                self.assertEqual(win._read_alpha(u32_cloak, WS_EX_LAYERED, 200), 255)
                self.assertEqual(win._read_alpha(u32_cloak, CLOAK_MASK, 100), -1)
                u32_cloak.IsWindow.return_value = False
                self.assertEqual(win._read_alpha(u32_cloak, WS_EX_LAYERED, 200), -1)

    def test_f09_modal_blocked_fails_fast_in_new_chat_and_post_send(self):
        modal = self._doc(modal_blocked=True, modal_buttons=['Confirm', 'Cancel'])
        with (
            mock.patch.object(self.drv, '_run_helper', return_value=modal) as run,
            mock.patch.object(uia, '_wait_or_cancel', side_effect=AssertionError('should not sleep on modal_blocked')),
        ):
            res = self.drv._new_chat(['42'])
        self.assertFalse(res['ok'])
        self.assertEqual(res['error'], 'modal_blocked')
        self.assertTrue(res['modal_blocked'])
        self.assertEqual(res['modal_buttons'], ['Confirm', 'Cancel'])
        run.assert_called_once()

        bare = self._doc()
        post_modal = self._doc('new123', modal_blocked=True, modal_buttons=['OK'])
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                bare, {'ok': True, 'url': 'https://gemini.google.com/app'}, post_modal, bare,
            ]) as run,
            mock.patch.object(uia, '_wait_or_cancel', side_effect=AssertionError('should not sleep on modal_blocked')),
        ):
            sub = self.drv.fast_submit_task('hello')
        self.assertFalse(sub['ok'])
        self.assertEqual(sub['error'], 'modal_blocked')
        self.assertTrue(sub['modal_blocked'])
        self.assertEqual(sub['modal_buttons'], ['OK'])
        self.assertEqual(sub['conversation_id'], 'new123')
        self.assertEqual([c.args[0] for c in run.call_args_list], ['inspect', 'send', 'inspect', 'new_chat'])

    def test_f25_new_chat_propagates_sidebar_expanded_and_collapses_sidebar(self):
        stale = self._doc('old01', sidebar_expanded=True)
        clean = self._doc()
        with (
            mock.patch.object(uia, '_wait_or_cancel', return_value=False),
            mock.patch.object(self.drv, '_run_helper', side_effect=[stale, clean]),
        ):
            nc = self.drv._new_chat(['42'])
        self.assertTrue(nc['ok'] and nc.get('sidebar_expanded'), nc)

        with (
            mock.patch.object(uia.time, 'monotonic', side_effect=[9.0, 10.0]),
            mock.patch.object(self.drv, '_run_helper', return_value={'ok': False, 'error': 'new_chat_not_found', 'sidebar_expanded': True}),
        ):
            to = self.drv._new_chat(['42'], deadline=10.0)
        self.assertEqual(to['error'], 'timed_out')
        self.assertTrue(to.get('sidebar_expanded'), to)

        origin = self._doc('orig01')
        sent = self._doc('new02')
        with (
            mock.patch.object(self.drv, '_find_primary_pids', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_run_helper', side_effect=[
                origin, self._doc(sidebar_expanded=True), sent, origin, {},
            ]) as run,
        ):
            res = self.drv.fast_submit_task('hi', new_conversation=True)
        self.assertTrue(res['ok'], res)
        self.assertEqual([c.args[0] for c in run.call_args_list], ['inspect', 'new_chat', 'send', 'open_conv', 'collapse_sidebar'])

    def test_f26_stopped_result_fails_closed_on_empty_conversation_id(self):
        orig = self._doc('target01')
        with (
            mock.patch.object(self.drv, '_find_pids_before', return_value=(42, [42])),
            mock.patch.object(self.drv, 'temporary_primary_cloak', return_value=nullcontext({'ok': True})),
            mock.patch.object(self.drv, '_inspect_before_borrow', return_value=orig),
            mock.patch.object(self.drv, '_stop_generation', return_value={'ok': True, 'stopped': True}),
        ):
            res = self.drv.stop_conversation('target01')
        self.assertFalse(res['ok'])
        self.assertEqual(res['error'], 'conversation_switch_mismatch')

    def test_f30_fake_driver_and_cache_isolation(self):
        drv = FakeFastSubmitDriver()
        self.assertNotIn('ok', drv.inspect_state())
        self.assertTrue(drv.ensure_running()['ok'])
        self.assertTrue(drv.diagnose_uia()['ok'])
        drv.alive = False
        self.assertNotIn('ok', drv.inspect_state())
        self.assertFalse(drv.ensure_running()['ok'])
        self.assertFalse(drv.diagnose_uia()['ok'])
        self.assertEqual(drv.fast_submit_task('   ')['error'], 'empty_message')
        self.assertEqual(drv.fast_submit_task('hi', new_conversation=False, conversation_id='')['error'],
                         'invalid_conversation_id')
        self.assertEqual(drv.stop_conversation('')['error'], 'invalid_conversation_id')
        cancel = threading.Event()
        cancel.set()
        self.assertTrue(drv.stop_conversation('conv1', cancel_event=cancel)['cancelled'])
        with win._EXE_HASH_LOCK:
            win._EXE_HASH_CACHE = (('fake',), 1, '0' * 64)
        self.assertIsNotNone(win._EXE_HASH_CACHE)
