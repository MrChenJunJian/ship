import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402


def test_api_smoke(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "s.db")
    monkeypatch.setattr(db, "_c", None)
    from app.main import app

    c = TestClient(app)
    assert c.get("/").status_code == 200
    assert c.get("/static/app.js").status_code == 200
    r = c.post("/api/projects/bulk", json={"text": "g/biz-mall-application\ng/biz-center-trade job1\ng/biz-commons"}).json()
    assert r == {"added": 3, "skipped": 0}
    ps = c.get("/api/projects").json()
    assert [p["name"] for p in ps] == ["biz-commons", "biz-center-trade", "biz-mall-application"]
    t = c.post("/api/tasks", json={"req_no": "R1", "req_name": "x", "source_branch": "feat", "project_ids": [p["id"] for p in ps][::-1]}).json()
    env = c.get("/api/envs").json()
    assert env[1]["preview"].startswith("release-v20")
    c.post(f"/api/tasks/{t['id']}/targets", json={"env_id": env[0]["id"]})
    c.post(f"/api/tasks/{t['id']}/targets", json={"env_id": env[1]["id"]})
    d = c.get(f"/api/tasks/{t['id']}").json()
    g0, g1 = d["targets"]
    assert [r["name"] for r in g0["rows"]] == ["biz-commons", "biz-center-trade", "biz-mall-application"]
    assert (g0["target_branch"], g0["auto_merge"], g0["jenkins_env"]) == ("uat", 1, "uat5")
    assert (g1["auto_merge"], g1["jenkins_env"]) == (0, "uat3")
    # remove one project from a single run
    pid = g0["rows"][2]["project_id"]
    c.put(f"/api/targets/{g0['id']}/projects/{pid}", json={"enabled": False})
    d = c.get(f"/api/tasks/{t['id']}").json()
    assert [r["enabled"] for r in d["targets"][0]["rows"]] == [1, 1, 0]
    # run without gitlab config fails cleanly, no crash
    assert c.post(f"/api/targets/{g0['id']}/run", json={"mode": "merge"}).status_code == 200
    import time

    from app import runner

    r = runner.RUNNERS.get(g0["id"])
    if r:
        r.join(10)
    d = c.get(f"/api/tasks/{t['id']}").json()
    assert d["targets"][0]["run_state"] == "failed" and "GitLab" in d["targets"][0]["run_msg"]
    time.sleep(0)


def test_scan_branch(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "s2.db")
    monkeypatch.setattr(db, "_c", None)
    from app import main

    class GL:
        def branch(self, path, name):
            if path == "g/bad":
                from app.gitlab import GitLabError

                raise GitLabError("找不到工程 g/bad")
            return {"name": name} if path in ("g/a", "g/b") else None

        def project(self, path):
            return {"default_branch": "master"}

        def ahead(self, path, base, br):
            return 2 if path == "g/a" else 0

    monkeypatch.setattr(main, "GitLab", GL)
    for p in ("g/a", "g/b", "g/c", "g/bad"):
        db.run("INSERT INTO projects(name,gitlab_path,jenkins_job,type) VALUES(?,?,?,'')", (p[2:], p, p[2:]))
    c = TestClient(main.app)
    rs = {r["name"]: r for r in c.post("/api/scan_branch", json={"branch": "origin/feat/x"}).json()["results"]}
    assert rs["a"]["exists"] and rs["a"]["changed"]
    assert rs["b"]["exists"] and not rs["b"]["changed"]
    assert not rs["c"]["exists"] and not rs["c"]["error"]
    assert "找不到工程" in rs["bad"]["error"]


def test_sync_groups(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "s3.db")
    monkeypatch.setattr(db, "_c", None)
    from app import main

    class GL:
        def group_projects(self, g):
            assert g == "yofoto/biz"
            return [
                {"path": "biz-commons", "path_with_namespace": "yofoto/biz/biz-commons"},
                {"path": "biz-center-trade", "path_with_namespace": "yofoto/biz/sub/biz-center-trade"},
                {"path": "docs", "path_with_namespace": "yofoto/biz/docs"},
            ]

    monkeypatch.setattr(main, "GitLab", GL)
    c = TestClient(main.app)
    assert c.post("/api/projects/sync_groups").status_code == 400  # nothing configured
    db.save_settings({"gitlab_groups": "yofoto/biz\n", "gitlab_group_filter": "biz-"})
    r = c.post("/api/projects/sync_groups").json()
    assert (r["found"], r["added"], r["skipped"]) == (2, 2, 0)
    r = c.post("/api/projects/sync_groups").json()
    assert (r["added"], r["skipped"]) == (0, 2)
    names = [p["name"] for p in c.get("/api/projects").json()]
    assert names == ["biz-commons", "biz-center-trade"]


def test_task_search_and_paging(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "s4.db")
    monkeypatch.setattr(db, "_c", None)
    from app.main import app

    c = TestClient(app)
    for i in range(45):
        c.post("/api/tasks", json={"req_no": f"REQ-{1000 + i}", "req_name": "订单优化" if i % 2 else "会员积分", "source_branch": f"feature/x{i}"})
    r = c.get("/api/tasks").json()
    assert r["total"] == 45 and len(r["items"]) == 30 and r["items"][0]["req_no"] == "REQ-1044"
    assert len(c.get("/api/tasks?limit=100").json()["items"]) == 45
    assert c.get("/api/tasks", params={"q": "REQ-1007"}).json()["total"] == 1
    assert c.get("/api/tasks", params={"q": "订单"}).json()["total"] == 22
    assert c.get("/api/tasks", params={"q": "feature/x4"}).json()["total"] == 6  # x4, x40..x44
    assert c.get("/api/tasks", params={"q": "订单 x3"}).json()["total"] == 6  # x3, x30..x39 odd -> 31,33,35,37,39 + x3
    assert c.get("/api/tasks", params={"q": "100%"}).json()["total"] == 0  # % is not a wildcard
