"""Desktop notifications when a run ends. Windows, macOS and Linux. Never raises."""
import base64
import os
import platform
import shutil
import subprocess
import threading

from . import db

TITLE_MAX, MSG_MAX = 60, 180

# Windows: a toast under PowerShell's own app id, so no shortcut or registration is needed.
# Title and text come from environment variables, never from the command line, so they cannot break the script.
_WIN_PS = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$t = [Security.SecurityElement]::Escape($env:SHIP_N_TITLE)
$m = [Security.SecurityElement]::Escape($env:SHIP_N_MSG)
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$m</text></binding></visual></toast>")
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
$n = New-Object Windows.UI.Notifications.ToastNotification $x
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($n)
"""

_MAC_AS = ["on run argv", "display notification (item 2 of argv) with title (item 1 of argv)", "end run"]


def _clip(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def build(system, title, msg):
    """-> (argv, extra_env) for this OS, or (None, reason) when it cannot notify."""
    if system == "Windows":
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if not ps:
            return None, "找不到 PowerShell"
        enc = base64.b64encode(_WIN_PS.encode("utf-16-le")).decode()
        argv = [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]
        return argv, {"SHIP_N_TITLE": title, "SHIP_N_MSG": msg}
    if system == "Darwin":
        argv = ["osascript"]
        for line in _MAC_AS:
            argv += ["-e", line]
        return argv + [title, msg], {}
    ns = shutil.which("notify-send")
    if not ns:
        return None, "没有 notify-send，请安装 libnotify（Debian/Ubuntu：sudo apt install libnotify-bin）"
    return [ns, "-a", "发布助手", "--", title, msg], {}


def send(title, msg):
    """Show a notification now and wait for the result -> (ok, detail)."""
    title, msg = _clip(title, TITLE_MAX), _clip(msg, MSG_MAX)
    try:
        system = platform.system()
        argv, extra = build(system, title, msg)
        if argv is None:
            return False, extra
        kw = {"capture_output": True, "text": True, "errors": "replace", "timeout": 20, "env": {**os.environ, **extra}}
        if system == "Windows":
            kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        p = subprocess.run(argv, **kw)
        if p.returncode != 0:
            return False, (p.stderr or p.stdout or f"退出码 {p.returncode}").strip()[:200]
        return True, "已发送"
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:200]


def enabled():
    if os.environ.get("SHIP_NO_NOTIFY"):
        return False
    try:
        return db.get_settings().get("notify_mode", "system") == "system"
    except Exception:  # noqa: BLE001
        return False


def notify(title, msg):
    """Fire and forget. Does nothing when the user turned notifications off."""
    if enabled():
        threading.Thread(target=send, args=(title, msg), daemon=True).start()
