from __future__ import annotations

import os
import subprocess
import sys

# PowerShell's own application id: a toast needs a registered one, and this one exists on every Windows machine.
_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
_SCRIPT = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] "
    "| Out-Null; "
    "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
    "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
    "$x = $t.GetElementsByTagName('text'); "
    "$x.Item(0).AppendChild($t.CreateTextNode($env:JF_NOTICE_TITLE)) | Out-Null; "
    "$x.Item(1).AppendChild($t.CreateTextNode($env:JF_NOTICE_BODY)) | Out-Null; "
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:JF_NOTICE_APP).Show("
    "[Windows.UI.Notifications.ToastNotification]::new($t))"
)


def enabled() -> bool:
    return sys.platform == "win32" and os.environ.get("JF_NOTICES", "1") != "0"


def toast(title: str, body: str = "") -> bool:
    """Show one notice. True when PowerShell reported no error."""
    if not enabled():
        return False
    env = dict(os.environ, JF_NOTICE_TITLE=(title or "JobFinder")[:120], JF_NOTICE_BODY=(body or "")[:240],
               JF_NOTICE_APP=_APP_ID)
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _SCRIPT], env=env,
                              capture_output=True, timeout=20,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0
