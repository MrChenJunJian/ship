"""Silent launcher: start the server without a console window, wait until it answers, then open the page.
Double-click it, or use the desktop shortcut made by make_shortcut.ps1. Safe to run twice."""
import ctypes
import os
import subprocess
import sys
import time
import urllib.request
import webbrowser
from urllib.parse import urlencode
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PORT = 5010
URL = f"http://127.0.0.1:{PORT}"
LOG = Path.home() / ".ship-assistant" / "server.log"
LOADING = ROOT / "loading.html"


def is_up() -> bool:
    try:
        with urllib.request.urlopen(URL + "/api/envs", timeout=1.5) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def message(text: str):
    ctypes.windll.user32.MessageBoxW(0, text, "发布助手", 0x10)


def main():
    opened = False
    if not is_up():
        # open the page at once: it shows a loading animation, waits for the server, then moves on by itself
        if LOADING.exists():
            webbrowser.open(LOADING.as_uri() + "?" + urlencode({"url": URL, "log": str(LOG)}))
            opened = True
        LOG.parent.mkdir(parents=True, exist_ok=True)
        py = Path(sys.executable).with_name("python.exe")
        if not py.exists():
            py = Path(sys.executable)
        log = open(LOG, "ab")
        proc = subprocess.Popen(
            [str(py), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
            cwd=str(ROOT),
            stdout=log,
            stderr=log,
            stdin=subprocess.DEVNULL,
            creationflags=0x08000000 | 0x00000008,  # CREATE_NO_WINDOW | DETACHED_PROCESS
        )
        for _ in range(180):  # up to 45 s, the same as the loading page
            if is_up():
                break
            if proc.poll() is not None:
                break
            time.sleep(0.25)
        if not is_up():
            tail = ""
            try:
                tail = LOG.read_text(encoding="utf-8", errors="replace")[-600:]
            except OSError:
                pass
            message("发布助手启动失败。\n\n日志：" + str(LOG) + "\n\n" + tail)
            return
    if not opened:
        webbrowser.open(URL)


if __name__ == "__main__":
    os.chdir(ROOT)
    main()
