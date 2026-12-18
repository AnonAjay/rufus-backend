"""Native Windows Toast delivery for Rufus timer completions and reminders."""
from __future__ import annotations

import base64
import html
import logging
import subprocess
import sys
import threading

logger = logging.getLogger(__name__)

_TOAST_PS_TEMPLATE = """
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml(@"
<toast>
  <visual>
    <binding template="ToastGeneric">
      <text>{title}</text>
      <text>{body}</text>
    </binding>
  </visual>
  <audio src="ms-winsoundevent:Notification.Reminder"/>
</toast>
"@)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Microsoft.Windows.Explorer').Show($toast)
""".strip()


def _dispatch_windows_toast_sync(title: str, body: str) -> None:
    if sys.platform != "win32":
        return
    try:
        safe_title = html.escape((title or "Rufus").strip()[:120])
        safe_body = html.escape((body or "").strip()[:240])
        ps_script = _TOAST_PS_TEMPLATE.format(title=safe_title, body=safe_body)
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True,
            timeout=6,
            creationflags=flags,
        )
    except Exception as exc:
        logger.debug("Windows toast dispatch failed: %s", exc)


def send_windows_toast(title: str, body: str = "") -> None:
    """Trigger a native Windows Toast notification asynchronously without blocking the event loop."""
    if sys.platform != "win32":
        return
    t = threading.Thread(
        target=_dispatch_windows_toast_sync,
        args=(title, body),
        daemon=True,
        name="rufus-win-toast",
    )
    t.start()


def notify_windows_for_alerts(notifications: list[dict], dnd_enabled: bool = False) -> None:
    """Push native Windows Toast alerts for completed Rufus focus timers and due reminders."""
    if not notifications:
        return
    for item in notifications:
        kind = str(item.get("kind") or "").lower()
        if kind not in {"timer", "reminder"}:
            continue
        if dnd_enabled and not bool(item.get("bypassDnd")):
            continue
        send_windows_toast(str(item.get("title") or "Rufus"), str(item.get("body") or ""))
