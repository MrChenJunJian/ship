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

    # reset wipes every run result and the top error; the user's own choices stay
    dirty = ("UPDATE target_projects SET merge_state='ci_failed', merge_msg='m', mr_iid=1, mr_url='u', merge_sha='s', "
             "ci_state='failed', ci_url='u', needs_deploy=1, build_state='failed', build_msg='m', build_no=2, build_url='u', "
             "artifact='a.jar', branch='b' WHERE target_id=?")
    clean = {"merge_state": "todo", "merge_msg": "", "mr_iid": None, "mr_url": "", "merge_sha": "", "ci_state": "",
             "ci_url": "", "needs_deploy": 0, "build_state": "todo", "build_msg": "", "build_no": None, "build_url": "",
             "artifact": "", "branch": "b"}

    def rows():
        return db.q("SELECT * FROM target_projects WHERE target_id=? ORDER BY project_id", (g0["id"],))

    db.run(dirty, (g0["id"],))
    one = rows()[0]["project_id"]
    assert c.post(f"/api/targets/{g0['id']}/projects/{one}/reset").status_code == 200
    got = rows()
    assert {k: got[0][k] for k in clean} == clean and got[1]["ci_state"] == "failed"
    g = db.q1("SELECT * FROM targets WHERE id=?", (g0["id"],))
    assert (g["run_state"], g["run_msg"]) == ("idle", "")
    assert c.post(f"/api/targets/{g0['id']}/reset").status_code == 200
    assert all({k: r[k] for k in clean} == clean for r in rows())
    assert [r["enabled"] for r in rows()].count(0) == 1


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
    assert c.get("/api/tasks", params={"q": "feature/x4"}).json()["total"] == 0  # dev branch is no longer searched
    assert c.get("/api/tasks", params={"q": "订单 REQ-103"}).json()["total"] == 5  # REQ-1030..1039, odd ones only
    assert c.get("/api/tasks", params={"q": "100%"}).json()["total"] == 0  # % is not a wildcard


def test_task_branch_filters_and_options(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "s5.db")
    monkeypatch.setattr(db, "_c", None)
    from app.main import app

    c = TestClient(app)
    a = c.post("/api/tasks", json={"req_no": "REQ-1", "req_name": "a", "source_branch": "feature/a"}).json()
    b = c.post("/api/tasks", json={"req_no": "REQ-2", "req_name": "b", "source_branch": "feature/b"}).json()
    d = c.post("/api/tasks", json={"req_no": "REQ-3", "req_name": "c", "source_branch": "feature/old"}).json()
    c.post(f"/api/tasks/{a['id']}/targets", json={"label": "pre", "target_branch": "release/2026-12", "jenkins_env": "pre"})
    c.post(f"/api/tasks/{b['id']}/targets", json={"label": "test", "target_branch": "test", "jenkins_env": "test"})
    c.post(f"/api/tasks/{d['id']}/targets", json={"label": "old", "target_branch": "release/2025", "jenkins_env": "pre"})
    c.post(f"/api/tasks/{d['id']}/archive")

    # the search box only matches requirement no. / name, not branches
    assert c.get("/api/tasks", params={"q": "release/2026"}).json()["total"] == 0
    assert c.get("/api/tasks", params={"q": "feature/a"}).json()["total"] == 0

    r = c.get("/api/tasks").json()
    assert r["total"] == 2
    # dropdown options only come from non-archived tasks
    assert r["branches"] == {"targets": ["release/2026-12", "test"], "sources": ["feature/a", "feature/b"]}
    assert [t["req_no"] for t in c.get("/api/tasks", params={"target": "release/2026-12"}).json()["items"]] == ["REQ-1"]
    assert [t["req_no"] for t in c.get("/api/tasks", params={"source": "feature/b"}).json()["items"]] == ["REQ-2"]
    assert c.get("/api/tasks", params={"target": "test", "source": "feature/a"}).json()["total"] == 0
    assert c.get("/api/tasks", params={"target": "release/2025"}).json()["total"] == 0  # archived task not listed

    # archived view: options come only from archived tasks
    r = c.get("/api/tasks", params={"archived": 1}).json()
    assert r["branches"] == {"targets": ["release/2025"], "sources": ["feature/old"]}
    assert c.get("/api/tasks", params={"archived": 1, "target": "release/2025"}).json()["total"] == 1