import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import db, runner  # noqa: E402
from app.main import app  # noqa: E402
from test_flow import FakeGL, env, wait  # noqa: E402,F401


def test_run_end_is_recorded_with_details(env):
    gid, pids = env
    runner.start(gid, "all")
    wait(gid)
    c = TestClient(app)
    r = c.get("/api/messages").json()
    assert r["total"] == 1 and r["unread"] == 1
    m = r["items"][0]
    assert m["title"] == "合并发布完成" and m["kind"] == "done" and m["label"] == "t" and m["req_name"] == "demo"
    assert m["brief"] == "合并 3 个，发布 3 个" and m["is_read"] == 0
    d = c.get(f"/api/messages/{m['id']}").json()
    assert d["task_exists"] and d["detail"]["target"]["jenkins_env"] == "uat5" and d["detail"]["task"]["req_name"] == "demo"
    assert {p["name"] for p in d["detail"]["projects"]} == {"biz-commons", "biz-center-trade", "biz-mall-application"}
    assert all(p["merge_state"] == "done" and p["build_state"] == "success" and p["artifact"] for p in d["detail"]["projects"])
    assert d["detail"]["started_at"] and d["detail"]["finished_at"]
    assert c.get("/api/messages/unread").json() == {"unread": 0}  # opening it marked it read


def test_failed_run_is_recorded_and_log_can_be_cleared(env):
    gid, pids = env
    FakeGL.merge_mode = "ci_failed"
    runner.start(gid, "merge")
    wait(gid)
    c = TestClient(app)
    m = c.get("/api/messages").json()["items"][0]
    assert m["kind"] == "failed" and m["title"] == "合并中止" and m["brief"]
    assert c.get(f"/api/messages/{m['id']}").json()["detail"]["mode"] == "merge"
    assert c.post("/api/messages/read").json() == {"ok": True}
    assert c.delete(f"/api/messages/{m['id']}").json() == {"ok": True}
    assert c.get("/api/messages").json()["total"] == 0
    assert c.get(f"/api/messages/{m['id']}").status_code == 404
    db.run("INSERT INTO messages(title) VALUES('x')")
    assert c.delete("/api/messages").json() == {"ok": True} and c.get("/api/messages").json()["total"] == 0
