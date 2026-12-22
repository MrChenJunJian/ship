import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, notify, runner  # noqa: E402
from test_flow import env, wait  # noqa: E402,F401


def test_build_per_os(monkeypatch):
    monkeypatch.setattr(notify.shutil, "which", lambda n: "/bin/" + n)
    argv, extra = notify.build("Windows", "标题", "内容")
    assert argv[0].endswith("powershell") and "-EncodedCommand" in argv
    assert "ToastNotificationManager" in base64.b64decode(argv[-1]).decode("utf-16-le")
    assert extra == {"SHIP_N_TITLE": "标题", "SHIP_N_MSG": "内容"}  # text never goes into the script
    argv, _ = notify.build("Darwin", "标题", "内容")
    assert argv[0] == "osascript" and argv[-2:] == ["标题", "内容"]
    argv, _ = notify.build("Linux", "-x", "内容")
    assert argv[0].endswith("notify-send") and argv[-3:] == ["--", "-x", "内容"]


def test_linux_without_notify_send_says_why(monkeypatch):
    monkeypatch.setattr(notify.shutil, "which", lambda n: None)
    argv, why = notify.build("Linux", "a", "b")
    assert argv is None and "notify-send" in why
    monkeypatch.setattr(notify.platform, "system", lambda: "Linux")
    ok, detail = notify.send("a", "b")
    assert not ok and "notify-send" in detail


def test_off_switch(monkeypatch):
    monkeypatch.delenv("SHIP_NO_NOTIFY", raising=False)
    monkeypatch.setattr(db, "get_settings", lambda: {"notify_mode": "browser"})
    assert not notify.enabled()
    monkeypatch.setattr(db, "get_settings", lambda: {"notify_mode": "system"})
    assert notify.enabled()
    monkeypatch.setenv("SHIP_NO_NOTIFY", "1")
    assert not notify.enabled()


def test_finished_run_notifies(env, monkeypatch):
    gid, pids = env
    got = []
    monkeypatch.setattr(notify, "notify", lambda t, m: got.append((t, m)))
    runner.start(gid, "all")
    wait(gid)
    assert got and got[-1][0] == "合并发布完成" and "demo" in got[-1][1]


def test_failed_run_title(env, monkeypatch):
    gid, pids = env
    got = []
    monkeypatch.setattr(notify, "notify", lambda t, m: got.append((t, m)))
    r = runner.Runner(gid, "merge")
    r.task, r.t = {"req_name": "demo"}, {"label": "t"}
    r.tell(False, "CI 失败")
    assert got == [("合并中止", "demo t：CI 失败")]
