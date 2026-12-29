"""Zero-dependency Windows desktop notification for long-running tasks."""
from __future__ import annotations

from contextlib import suppress
import os
from pathlib import Path
import re
import subprocess
import threading

from .config import system_powershell_exe

_NOTIFICATION_HEADER = "$ErrorActionPreference='SilentlyContinue'\n$sent=$false\n"
# Try native WinRT Toast first; silently fall back to WinForms NotifyIcon balloon tip.
_NOTIFICATION_DISPLAY = r'''try {
  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
  [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
  $xmlText = '<toast><visual><binding template="ToastGeneric"><text>' + $xmlTitle + '</text><text>' + $xmlBody + '</text></binding></visual></toast>'
  $doc = New-Object Windows.Data.Xml.Dom.XmlDocument
  $doc.LoadXml($xmlText)
  $toast = [Windows.UI.Notifications.ToastNotification]::new($doc)
  $appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
  $sent=$true
} catch {}
if (-not $sent) {
  try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $n = New-Object System.Windows.Forms.NotifyIcon
    try {
      $n.Icon = [System.Drawing.SystemIcons]::Information
      $n.Visible = $true
      $n.ShowBalloonTip(4000, $title, $body, [System.Windows.Forms.ToolTipIcon]::Info)
      Start-Sleep -Milliseconds 3000
    } finally {
      $n.Visible = $false
      $n.Dispose()
    }
  } catch {}
}
'''

STATIC_NOTIFICATION_SCRIPT = _NOTIFICATION_HEADER + (
    '$title = [string]$env:GEMINI_NOTIFY_TITLE\n'
    '$body = [string]$env:GEMINI_NOTIFY_BODY\n'
    '$xmlTitle = [System.Security.SecurityElement]::Escape($title)\n'
    '$xmlBody = [System.Security.SecurityElement]::Escape($body)\n'
) + _NOTIFICATION_DISPLAY


_NOTIFY_SEMAPHORE = threading.BoundedSemaphore(2)
_NOTIFY_ENV = {
    'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'COMSPEC', 'TEMP', 'TMP', 'USERPROFILE', 'LOCALAPPDATA',
    'APPDATA', 'PROGRAMDATA', 'USERNAME', 'USERDOMAIN', 'COMPUTERNAME', 'SESSIONNAME', 'HOMEDRIVE',
    'HOMEPATH', 'PATHEXT', 'OS', 'PROCESSOR_ARCHITECTURE', 'NUMBER_OF_PROCESSORS', 'PSMODULEPATH', 'PATH',
}


def _clean_text(text: str, limit: int) -> str:
    return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', text)[:limit]


def send_completion_notification(task_id: str, status: str, cwd: str, elapsed_s: float) -> None:
    """Fire-and-forget Windows desktop notification on a daemon thread (bounded concurrency)."""
    label = {
        'completed': '已完成',
        'failed': '执行失败',
        'timed_out': '执行超时',
        'cancelled': '已取消',
    }.get(status, status)
    proj = Path(cwd).name or cwd
    title = f'gemini-subagent-win · {proj} {label}'
    body = f'任务 {task_id} 耗时 {elapsed_s:.1f}s'
    safe_title = _clean_text(title, 120)
    safe_body = _clean_text(body, 240)
    env = {k: v for k, v in os.environ.items() if k.upper() in _NOTIFY_ENV}
    env['GEMINI_NOTIFY_TITLE'] = safe_title
    env['GEMINI_NOTIFY_BODY'] = safe_body

    def _fire():
        try:
            with suppress(Exception):
                powershell = system_powershell_exe()
                if not powershell:
                    return
                subprocess.run(
                    [str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', STATIC_NOTIFICATION_SCRIPT],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
        finally:
            _NOTIFY_SEMAPHORE.release()

    if not _NOTIFY_SEMAPHORE.acquire(blocking=False):
        return
    try:
        threading.Thread(target=_fire, name=f'gemini-notify-{task_id}', daemon=True).start()
    except BaseException:
        _NOTIFY_SEMAPHORE.release()
        raise
