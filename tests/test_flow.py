import sys
import time
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import blocks, db, rules, runner  # noqa: E402


def test_type_and_order():
    names = ["biz-mall-application", "biz-mall-component", "biz-third-integration", "biz-center-trade", "direct-center-pay",
             "biz-commons", "foo", "biz-modules-component"]
    got = sorted(names, key=lambda n: rules.type_rank(rules.detect_type(n)))
    assert got == ["biz-commons", "biz-modules-component", "direct-center-pay", "biz-center-trade",
                   "biz-third-integration", "foo", "biz-mall-component", "biz-mall-application"]
    assert rules.type_label(rules.detect_type("group/direct-center-pay")) == "业务组件"
    assert rules.type_label(rules.detect_type("biz-mall-component")) == "应用组件"
    assert rules.type_label(rules.detect_type("biz-common-component")) == "公共组件"  # -component, but a common one
    assert rules.type_label(rules.detect_type("biz-third-integration")) == "其他"  # the third-party group is gone
    assert rules.type_label("third") == "其他"  # old saved value still works

def test_branch_template():
    assert rules.render_branch("release-v{YYYY}.{MM}.{DD}", date(2026, 12, 10)) == "release-v2026.12.10"
    assert rules.render_branch("release-v{date}", date(2026, 1, 2)) == "release-v2026.01.02"
    assert rules.render_branch("uat") == "uat"


def test_artifact():
    log = "... Uploading target/biz-center-trade-20261210092841.jar ...\nbiz-commons-20261210090000.jar\n"
    assert rules.find_artifact(log, "group/biz-center-trade") == "biz-center-trade-20261210092841.jar"
    assert rules.find_artifact("nothing") == ""


# ---------------------------------------------------------------- fakes
class FakeGL:
    branches = {}  # (path, branch) -> True
    ahead_n = {}
    mrs = {}
    merge_mode = "ok"  # ok | conflict | ci_failed
    ci_status = "success"

    def branch(self, path, name):
        return {"name": name} if (path, name) in self.branches else None

    def ahead(self, path, target, source):
        return self.ahead_n.get(path, 1)

    def find_mr(self, path, s, t):
        return None

    def create_mr(self, path, s, t, title, aid=None):
        self.mrs[path] = {"iid": 1, "web_url": f"http://gl/{path}/mr/1", "state": "opened", "assignee": None}
        return self.mrs[path]

    def mr(self, path, iid):
        m = self.mrs[path]
        if self.merge_mode == "conflict":
            return {**m, "has_conflicts": True}
        if self.merge_mode == "ci_failed":
            return {**m, "head_pipeline": {"status": "failed", "web_url": "http://ci"}, "detailed_merge_status": "ci_must_pass"}
        return {**m, "head_pipeline": {"status": "success", "web_url": "http://ci"}, "detailed_merge_status": "mergeable"}

    def merge_mr(self, path, iid):
        self.mrs[path]["state"] = "merged"
        self.mrs[path]["merge_commit_sha"] = "abc"

    def pipelines(self, path, sha):
        return [{"status": self.ci_status, "web_url": "http://tci"}]

    def set_assignee(self, *a):
        pass

    def close_mr(self, path, iid):
        self.mrs[path]['state'] = 'closed'


class FakeJK:
    triggered = []

    def trigger(self, job, params):
        self.triggered.append((job, params))
        return "http://jk/queue/" + job

    def queue_build(self, q):
        return 7, "http://jk/job/" + q.rsplit("/", 1)[1] + "/7"

    def wait_build(self, url, stop, **kw):
        return "SUCCESS"

    def console(self, url):
        job = url.split("/job/")[1].split("/")[0]
        return f"Finished: {job.replace('k8s-compile-uat-', '')}-20261210092841.jar\n"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(db, "_c", None)
    FakeGL.branches = {}
    FakeGL.ahead_n = {}
    FakeGL.mrs = {}
    FakeGL.merge_mode = "ok"
    FakeGL.ci_status = "success"
    FakeJK.triggered = []
    monkeypatch.setattr(runner, "GitLab", FakeGL)
    monkeypatch.setattr(runner, "Jenkins", FakeJK)
    monkeypatch.setattr(runner, "DEPLOY_DELAY", 0)
    monkeypatch.setattr(db, "get_settings", lambda: {**db.DEFAULT_SETTINGS})
    pids = {}
    for n in ("biz-commons", "biz-center-trade", "biz-mall-application"):
        pids[n] = db.run("INSERT INTO projects(name,gitlab_path,jenkins_job,type) VALUES(?,?,?,'')", (n, f"g/{n}", n))
        FakeGL.branches[(f"g/{n}", "feat")] = True
        FakeGL.branches[(f"g/{n}", "uat")] = True
    tid = db.run("INSERT INTO tasks(req_no,req_name,source_branch) VALUES('R1','demo','feat')")
    for i, n in enumerate(pids):
        db.run("INSERT INTO task_projects VALUES(?,?,?)", (tid, pids[n], i))
    gid = db.run("INSERT INTO targets(task_id,label,target_branch,jenkins_env,auto_merge) VALUES(?,?,?,?,1)", (tid, "t", "uat", "uat5"))
    for n in pids:
        db.run("INSERT INTO target_projects(target_id,project_id) VALUES(?,?)", (gid, pids[n]))
    return gid, pids


def wait(gid):
    r = runner.RUNNERS.get(gid)
    if r:
        r.join(20)


def test_full_run_and_incremental(env):
    gid, pids = env
    runner.start(gid, "all")
    wait(gid)
    t = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    assert t["run_state"] == "done", t["run_msg"]
    rows = {r["name"]: r for r in runner.rows_of(gid)}
    assert all(r["merge_state"] == "done" and r["build_state"] == "success" for r in rows.values())
    assert rows["biz-center-trade"]["artifact"] == "biz-center-trade-20261210092841.jar"
    assert FakeJK.triggered[0][0].startswith("k8s-compile-uat-biz-")
    assert FakeJK.triggered[0][1] == {"branch": "uat", "uat5": "true", "uat3": "false"}

    # only one project has new commits the second time
    FakeJK.triggered.clear()
    FakeGL.ahead_n = {"g/biz-commons": 0, "g/biz-mall-application": 0}
    runner.start(gid, "all")
    wait(gid)
    assert [j for j, _ in FakeJK.triggered] == ["k8s-compile-uat-biz-center-trade"]


def test_missing_target_blocks(env):
    gid, pids = env
    del FakeGL.branches[("g/biz-center-trade", "uat")]
    runner.start(gid, "merge")
    wait(gid)
    t = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    assert t["run_state"] == "failed" and "biz-center-trade" in t["run_msg"]
    assert all(r["merge_state"] != "done" for r in runner.rows_of(gid))


def test_project_branch_override_merges_and_deploys(env, monkeypatch):
    """One project lacks the env's branch: pick another branch for it, the rest keep the env's branch."""
    gid, pids = env
    del FakeGL.branches[("g/biz-center-trade", "uat")]
    FakeGL.branches[("g/biz-center-trade", "uat-hotfix")] = True
    db.run("UPDATE target_projects SET branch='uat-hotfix' WHERE target_id=? AND project_id=?", (gid, pids["biz-center-trade"]))
    targets = {}
    orig = FakeGL.create_mr
    monkeypatch.setattr(FakeGL, "create_mr", lambda self, path, s, t, title, aid=None: (targets.update({path: t}), orig(self, path, s, t, title, aid))[1])
    runner.start(gid, "all")
    wait(gid)
    t = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    assert t["run_state"] == "done", t["run_msg"]
    assert targets == {"g/biz-commons": "uat", "g/biz-center-trade": "uat-hotfix", "g/biz-mall-application": "uat"}
    by_job = {j: p for j, p in FakeJK.triggered}
    assert by_job["k8s-compile-uat-biz-center-trade"]["branch"] == "uat-hotfix"
    assert by_job["k8s-compile-uat-biz-commons"]["branch"] == "uat"


def test_set_row_branch_endpoint(env, monkeypatch):
    from fastapi.testclient import TestClient

    from app import main as m

    gid, pids = env
    monkeypatch.setattr(m, "GitLab", FakeGL)
    del FakeGL.branches[("g/biz-center-trade", "uat")]
    FakeGL.branches[("g/biz-center-trade", "uat-hotfix")] = True
    pid = pids["biz-center-trade"]
    tid = db.q1("SELECT task_id FROM targets WHERE id=?", (gid,))["task_id"]
    c = TestClient(m.app)
    url = f"/api/targets/{gid}/projects/{pid}/branch"

    runner.preflight_all(gid)
    assert [r["merge_state"] for r in runner.rows_of(gid) if r["project_id"] == pid] == ["no_target"]

    assert c.put(url, json={"branch": "nope"}).status_code == 400  # must exist in GitLab
    r = c.put(url, json={"branch": "origin/uat-hotfix"}).json()  # pasted names are cleaned
    assert r["branch"] == "uat-hotfix" and r["state"] == "todo"
    row = next(x for x in runner.rows_of(gid) if x["project_id"] == pid)
    assert row["branch"] == "uat-hotfix" and row["merge_state"] == "todo"
    out = c.get(f"/api/tasks/{tid}").json()
    assert {x["project_id"]: x["eff_branch"] for x in out["targets"][0]["rows"]}[pid] == "uat-hotfix"

    # back to the env's own branch (missing again) clears the override
    r = c.put(url, json={"branch": "uat"}).json()
    assert r["branch"] == "" and r["state"] == "no_target"
    assert next(x for x in runner.rows_of(gid) if x["project_id"] == pid)["branch"] == ""


def test_conflict_waits_and_continues_by_itself(env):
    gid, pids = env
    FakeGL.merge_mode = "conflict"
    # block 1 -> block 2 -> block 3: the later blocks wait while the first has a conflict
    blocks.save([{"name": f"b{i}", "project_ids": [pids[n]]} for i, n in enumerate(["biz-commons", "biz-center-trade", "biz-mall-application"])])
    runner.start(gid, "all")
    for _ in range(50):
        if any(r["merge_state"] == "conflict" for r in runner.rows_of(gid)):
            break
        time.sleep(0.1)
    rows = {r["name"]: r for r in runner.rows_of(gid)}
    assert rows["biz-commons"]["merge_state"] == "conflict" and "自动继续" in rows["biz-commons"]["merge_msg"]
    assert rows["biz-center-trade"]["merge_state"] == "waiting_dep"
    assert gid in runner.RUNNERS and not FakeJK.triggered  # the run did not end
    FakeGL.merge_mode = "ok"  # the conflict is solved in GitLab
    wait(gid)
    t = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    assert t["run_state"] == "done", t["run_msg"]
    assert all(r["merge_state"] == "done" and r["build_state"] == "success" for r in runner.rows_of(gid))


def test_conflict_can_be_stopped(env):
    gid, pids = env
    FakeGL.merge_mode = "conflict"
    runner.start(gid, "merge")
    for _ in range(50):
        if any(r["merge_state"] == "conflict" for r in runner.rows_of(gid)):
            break
        time.sleep(0.1)
    assert runner.stop(gid)["stopped"]
    wait(gid)
    assert db.q1("SELECT * FROM targets WHERE id=?", (gid,))["run_state"] == "stopped"

def test_stop_clears_progress(env):
    gid, pids = env
    db.run("UPDATE targets SET auto_merge=0 WHERE id=?", (gid,))
    runner.start(gid, "merge")
    for _ in range(50):
        if any(r["merge_state"] == "waiting_merge" for r in runner.rows_of(gid)):
            break
        time.sleep(0.2)
    assert runner.stop(gid)["stopped"]
    wait(gid)
    t = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    assert t["run_state"] == "stopped"
    assert all(r["merge_state"] == "todo" for r in runner.rows_of(gid))
    assert gid not in runner.RUNNERS


def test_job_and_params():
    tpl = "k8s-compile-uat-{name}"
    assert rules.resolve_job(tpl, "g/sub/biz-center-trade") == "k8s-compile-uat-biz-center-trade"
    assert rules.resolve_job(tpl, "g/biz-center-trade", "biz-center-trade") == "k8s-compile-uat-biz-center-trade"
    assert rules.resolve_job(tpl, "g/x", "custom-job") == "custom-job"
    s = {**db.DEFAULT_SETTINGS}
    assert rules.build_params(s, {"upload_artifactory": "true"}, "uat", "uat5", ["uat5", "uat3"]) == {
        "upload_artifactory": "true", "branch": "uat", "uat3": "false", "uat5": "true"}
    s["jenkins_env_param"] = "ENV"
    assert rules.build_params(s, {}, "uat", "uat5", ["uat5"]) == {"branch": "uat", "ENV": "uat5"}



def test_deploy_button_deploys_ticked_rows_even_if_not_merged_now(env):
    gid, pids = env
    runner.start(gid, "deploy")
    wait(gid)
    t = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    assert t["run_state"] == "done"
    assert len(FakeJK.triggered) == 3
    assert all(r["build_state"] == "success" for r in runner.rows_of(gid))


def test_one_click_with_nothing_merged_says_so(env):
    gid, pids = env
    FakeGL.ahead_n = {"g/biz-commons": 0, "g/biz-center-trade": 0, "g/biz-mall-application": 0}
    runner.start(gid, "all")
    wait(gid)
    t = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    assert "没有需要发布" in t["run_msg"] and not FakeJK.triggered


def test_jenkins_403_messages_and_crumb_retry(monkeypatch):
    from app import jenkins as J

    monkeypatch.setattr(db, "get_settings", lambda: {**db.DEFAULT_SETTINGS, "jenkins_url": "http://jk", "jenkins_user": "u"})

    class Resp:
        def __init__(self, code, headers=None, body=None):
            self.status_code, self.headers, self._b = code, headers or {}, body or {}
            self.ok = code < 400
            self.text = ""

        def json(self):
            return self._b

    calls = []

    class Sess:
        auth = None

        def request(self, method, url, headers=None, **kw):
            calls.append((method, url, dict(headers or {})))
            if "Jenkins-Crumb" not in (headers or {}):
                return Resp(403)
            return Resp(200)

        def get(self, url, **kw):
            return Resp(200, body={"crumbRequestField": "Jenkins-Crumb", "crumb": "abc"})

    jk = J.Jenkins()
    jk.http = Sess()
    # missing crumb -> fetched and retried -> works; also a build url with another host is redirected to the configured one
    jk.stop_build("http://internal-name:8080/job/x/3/")
    assert calls[-1][1] == "http://jk/job/x/3//stop" or calls[-1][1].startswith("http://jk/job/x/3")

    class Denied(Sess):
        def request(self, method, url, headers=None, **kw):
            return Resp(403, {"X-Required-Permission": "hudson.model.Item.Cancel", "X-You-Are-Authenticated-As": "bob"})

    jk.http = Denied()
    with pytest.raises(J.JenkinsError) as e:
        jk.stop_build("http://jk/job/x/3")
    assert "Item.Cancel" in str(e.value) and "bob" in str(e.value)


def test_cancelled_build_is_not_a_failure(env, monkeypatch):
    gid, pids = env
    monkeypatch.setattr(FakeJK, "wait_build", lambda self, url, stop, **kw: "ABORTED")
    runner.start(gid, "deploy")
    wait(gid)
    t = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    assert t["run_state"] == "stopped" and "取消" in t["run_msg"]
    states = {r["build_state"] for r in runner.rows_of(gid)}
    assert "aborted" in states and "failed" not in states
    assert all(r["needs_deploy"] in (0, 1) for r in runner.rows_of(gid))


def test_projects_in_no_block_merge_together_and_deploy_without_waiting(env, monkeypatch):
    gid, pids = env
    events = []
    orig_merge = FakeGL.merge_mr
    monkeypatch.setattr(FakeGL, "merge_mr", lambda self, path, iid: (events.append(("merge", path)), orig_merge(self, path, iid))[1])
    monkeypatch.setattr(FakeJK, "trigger", lambda self, job, params: (events.append(("deploy", job)), "http://jk/queue/" + job)[1])
    # target CI never finishes for any project: deploys must still happen
    monkeypatch.setattr(FakeGL, "pipelines", lambda self, path, sha: [{"status": "running", "web_url": "http://tci"}])
    runner.start(gid, "all")
    time.sleep(6)
    assert sorted(j for k, j in events if k == "deploy") == sorted("k8s-compile-uat-" + n for n in pids)
    assert [k for k, _ in events].index("deploy") > 0  # after at least one merge
    runner.stop(gid)
    wait(gid)


def test_blocks_merge_in_order_and_wait_for_ci(env, monkeypatch):
    gid, pids = env
    # block 1 = commons + center, block 2 = mall
    blocks.save([
        {"name": "A", "project_ids": [pids["biz-commons"], pids["biz-center-trade"]]},
        {"name": "B", "project_ids": [pids["biz-mall-application"]]},
    ])
    order = []
    orig_merge = FakeGL.merge_mr
    monkeypatch.setattr(FakeGL, "merge_mr", lambda self, path, iid: (order.append("merge " + path), orig_merge(self, path, iid))[1])
    monkeypatch.setattr(FakeGL, "pipelines", lambda self, path, sha: (order.append("ci " + path), [{"status": "success", "web_url": "x"}])[1])
    # a slow deploy must not delay the others
    monkeypatch.setattr(FakeJK, "wait_build", lambda self, url, stop, **kw: (time.sleep(1.5), "SUCCESS")[1])
    t0 = time.time()
    runner.start(gid, "all")
    wait(gid)
    assert db.q1("SELECT run_state FROM targets WHERE id=?", (gid,))["run_state"] == "done"
    m = order.index("merge g/biz-mall-application")
    assert "ci g/biz-commons" in order[:m] and "ci g/biz-center-trade" in order[:m]
    assert time.time() - t0 < 6  # 3 deploys of 1.5s in parallel, not one after another


def test_unassigned_projects_do_not_wait_for_blocks(env):
    gid, pids = env
    blocks.save([{"name": "A", "project_ids": [pids["biz-commons"]]}, {"name": "B", "project_ids": [pids["biz-center-trade"]]}])
    pre = blocks.prereqs_for(runner.rows_of(gid))
    assert pre[pids["biz-commons"]] == set()
    assert pre[pids["biz-center-trade"]] == {pids["biz-commons"]}
    assert pre[pids["biz-mall-application"]] == set()  # in no block: merges at once, nobody waits for it


def test_blocks_api(env):
    from fastapi.testclient import TestClient

    from app import main

    gid, pids = env
    c = TestClient(main.app)
    a, b = pids["biz-commons"], pids["biz-center-trade"]
    r = c.put("/api/blocks", json={"blocks": [{"name": "先", "project_ids": [a, b]}, {"name": "", "project_ids": [b, 999]}]})
    assert r.status_code == 200
    got = c.get("/api/blocks").json()
    assert got == [{"name": "先", "project_ids": [a, b]}, {"name": "顺序块 2", "project_ids": []}]  # one block per project, unknown dropped
    row = {x["name"]: x for x in c.get(f"/api/tasks/{db.q1('SELECT id FROM tasks')['id']}").json()["targets"][0]["rows"]}
    assert row["biz-commons"]["block"] == "1" and row["biz-mall-application"]["block"] == ""


def test_unchanged_project_deployed_only_when_picked(env):
    gid, pids = env
    FakeGL.ahead_n = {"g/biz-mall-application": 0}  # no new commits there
    runner.start(gid, "all")
    wait(gid)
    assert sorted(j for j, _ in FakeJK.triggered) == ["k8s-compile-uat-biz-center-trade", "k8s-compile-uat-biz-commons"]

    FakeJK.triggered.clear()
    FakeGL.ahead_n = {"g/biz-commons": 0, "g/biz-center-trade": 0, "g/biz-mall-application": 0}
    runner.start(gid, "all", extra=[pids["biz-mall-application"]])
    wait(gid)
    assert [j for j, _ in FakeJK.triggered] == ["k8s-compile-uat-biz-mall-application"]
    assert db.q1("SELECT run_state FROM targets WHERE id=?", (gid,))["run_state"] == "done"


def test_picked_unchanged_project_waits_for_earlier_blocks(env, monkeypatch):
    gid, pids = env
    blocks.save([{"name": "A", "project_ids": [pids["biz-commons"], pids["biz-center-trade"]]}, {"name": "B", "project_ids": [pids["biz-mall-application"]]}])
    FakeGL.ahead_n = {"g/biz-mall-application": 0}
    events = []
    orig = FakeGL.merge_mr
    monkeypatch.setattr(FakeGL, "merge_mr", lambda self, path, iid: (events.append("merge " + path), orig(self, path, iid))[1])
    monkeypatch.setattr(FakeJK, "trigger", lambda self, job, params: (events.append("deploy " + job), "http://jk/queue/" + job)[1])
    runner.start(gid, "all", extra=[pids["biz-mall-application"]])
    wait(gid)
    i = events.index("deploy k8s-compile-uat-biz-mall-application")
    assert "merge g/biz-commons" in events[:i] and "merge g/biz-center-trade" in events[:i]


def test_jenkins_urls_use_the_configured_host():
    from app.jenkins import localize

    assert localize("http://10.1.2.3:8080/job/x/12", "https://jenkins.corp.com") == "https://jenkins.corp.com/job/x/12"
    assert localize("https://jenkins.corp.com/job/x/12", "https://jenkins.corp.com") == "https://jenkins.corp.com/job/x/12"
    assert localize("http://10.1.2.3:8080/job/x/12?a=1", "http://jk:8080/") == "http://jk:8080/job/x/12?a=1"
    assert localize("", "http://jk") == ""


def test_project_without_dev_branch_is_not_an_error_and_can_be_deployed(env):
    gid, pids = env
    del FakeGL.branches[("g/biz-mall-application", "feat")]  # only depends on an updated component, no own change
    runner.start(gid, "all")
    wait(gid)
    assert db.q1("SELECT run_state FROM targets WHERE id=?", (gid,))["run_state"] == "done"
    assert sorted(j for j, _ in FakeJK.triggered) == ["k8s-compile-uat-biz-center-trade", "k8s-compile-uat-biz-commons"]
    st = db.q1("SELECT merge_state FROM target_projects WHERE target_id=? AND project_id=?", (gid, pids["biz-mall-application"]))
    assert st["merge_state"] == "no_source"

    FakeJK.triggered.clear()
    runner.start(gid, "all", extra=[pids["biz-mall-application"]])
    wait(gid)
    assert "k8s-compile-uat-biz-mall-application" in [j for j, _ in FakeJK.triggered]
    assert db.q1("SELECT run_state FROM targets WHERE id=?", (gid,))["run_state"] == "done"


def test_no_dev_branch_and_no_target_branch_still_reported(env):
    gid, pids = env
    del FakeGL.branches[("g/biz-mall-application", "feat")]
    del FakeGL.branches[("g/biz-mall-application", "uat")]
    runner.start(gid, "all")
    wait(gid)
    assert db.q1("SELECT run_state FROM targets WHERE id=?", (gid,))["run_state"] == "failed"


def _wait_states(gid, state, n):
    for _ in range(100):
        if sum(r["merge_state"] == state for r in runner.rows_of(gid)) == n:
            return True
        time.sleep(0.1)
    return False


def test_all_at_once_ignores_blocks(env):
    gid, pids = env
    db.run("UPDATE targets SET auto_merge=0 WHERE id=?", (gid,))
    blocks.save([{"name": f"b{i}", "project_ids": [pids[n]]} for i, n in enumerate(["biz-commons", "biz-center-trade", "biz-mall-application"])])
    runner.start(gid, "merge", flat=True)
    # with blocks only the first block would have an MR; now all three are open at once
    assert _wait_states(gid, "waiting_merge", 3)
    runner.stop(gid)
    wait(gid)

def test_close_one_mr_then_all(env):
    gid, pids = env
    db.run("UPDATE targets SET auto_merge=0 WHERE id=?", (gid,))
    runner.start(gid, "merge")
    assert _wait_states(gid, "waiting_merge", 3)

    res = runner.close_mrs(gid, [pids["biz-commons"]])
    assert res["closed"] == ["biz-commons"] and not res["errors"]
    assert FakeGL.mrs["g/biz-commons"]["state"] == "closed"
    assert FakeGL.mrs["g/biz-center-trade"]["state"] == "opened"
    assert _wait_states(gid, "mr_closed", 1)  # the running job keeps its other MRs

    res = runner.close_mrs(gid)  # one click: the rest
    assert sorted(res["closed"]) == ["biz-center-trade", "biz-mall-application"]
    wait(gid)
    t = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    assert t["run_state"] == "done" and "已关闭" in t["run_msg"], t["run_msg"]
    assert all(r["merge_state"] == "mr_closed" for r in runner.rows_of(gid))


def test_close_does_not_touch_a_merged_mr(env):
    gid, pids = env
    runner.start(gid, "merge")
    wait(gid)
    res = runner.close_mrs(gid, [pids["biz-commons"]])
    assert res["closed"] == [] and res["merged"] == ["biz-commons"]
    assert FakeGL.mrs["g/biz-commons"]["state"] == "merged"

def test_deploy_merged_project_while_target_ci_runs(env):
    gid, pids = env
    FakeGL.ci_status = "running"  # the target-branch CI never finishes during this test
    runner.start(gid, "merge")
    assert _wait_states(gid, "ci_running", 3)
    r = runner.RUNNERS[gid]
    assert r.deploy_extra([pids["biz-commons"]]) == 1
    for _ in range(100):
        if db.q1("SELECT build_state FROM target_projects WHERE target_id=? AND project_id=?", (gid, pids["biz-commons"]))["build_state"] == "success":
            break
        time.sleep(0.1)
    row = {x["name"]: x for x in runner.rows_of(gid)}["biz-commons"]
    assert row["build_state"] == "success" and row["artifact"].startswith("biz-commons-")
    assert [j for j, _ in FakeJK.triggered] == ["k8s-compile-uat-biz-commons"]
    assert gid in runner.RUNNERS  # the run itself keeps waiting for CI
    runner.stop(gid)
    wait(gid)


def test_run_that_deploys_itself_refuses_manual_deploy(env):
    gid, pids = env
    FakeGL.ci_status = "running"
    db.run("UPDATE targets SET auto_merge=0 WHERE id=?", (gid,))
    runner.start(gid, "all")
    assert _wait_states(gid, "waiting_merge", 3)
    with pytest.raises(RuntimeError):
        runner.RUNNERS[gid].deploy_extra([pids["biz-commons"]])
    runner.stop(gid)
    wait(gid)

def test_dependency_project_is_merged_but_never_deployed(env):
    gid, pids = env
    db.run("UPDATE projects SET no_deploy=1 WHERE id=?", (pids["biz-commons"],))
    runner.start(gid, "all")
    wait(gid)
    assert db.q1("SELECT run_state FROM targets WHERE id=?", (gid,))["run_state"] == "done"
    rows = {r["name"]: r for r in runner.rows_of(gid)}
    assert rows["biz-commons"]["merge_state"] == "done" and rows["biz-commons"]["needs_deploy"] == 0
    assert rows["biz-commons"]["build_state"] == "todo"
    assert sorted(j for j, _ in FakeJK.triggered) == ["k8s-compile-uat-biz-center-trade", "k8s-compile-uat-biz-mall-application"]
    # the list counts publishing only for the projects that are published
    from fastapi.testclient import TestClient
    from app import main
    g = TestClient(main.app).get("/api/tasks").json()["items"][0]["targets"][0]
    assert (g["merged"], g["merge_total"], g["built"], g["build_total"]) == (3, 3, 2, 2)

    # even when picked by hand it is not deployed
    FakeJK.triggered.clear()
    FakeGL.ahead_n = {"g/biz-commons": 0, "g/biz-center-trade": 0, "g/biz-mall-application": 0}
    runner.start(gid, "all", extra=[pids["biz-commons"]])
    wait(gid)
    assert FakeJK.triggered == []

def test_task_merge_order_overrides_global(env, monkeypatch):
    from fastapi.testclient import TestClient

    from app import main

    gid, pids = env
    tid = db.q1("SELECT id FROM tasks")["id"]
    com, ctr, mall = pids["biz-commons"], pids["biz-center-trade"], pids["biz-mall-application"]
    blocks.save([{"name": "全局A", "project_ids": [com]}, {"name": "全局B", "project_ids": [ctr]}])  # global: commons first
    c = TestClient(main.app)

    got = c.get(f"/api/tasks/{tid}/merge_order").json()  # nothing set yet: starts from the global order
    assert got["custom"] is False and [b["name"] for b in got["blocks"]] == ["全局A", "全局B"]
    assert c.get(f"/api/tasks/{tid}").json()["merge_custom"] is False

    # this task: mall first, then commons; center-trade is in no block (unknown ids are dropped)
    r = c.put(f"/api/tasks/{tid}/merge_order", json={"blocks": [
        {"name": "先", "project_ids": [mall]}, {"name": "", "project_ids": [com, 999]}]})
    assert r.status_code == 200
    d = c.get(f"/api/tasks/{tid}").json()
    assert d["merge_custom"] is True
    row = {x["name"]: x for x in d["targets"][0]["rows"]}
    assert row["biz-mall-application"]["block"] == "1" and row["biz-commons"]["block"] == "2"
    assert row["biz-center-trade"]["block"] == ""  # global order no longer applies to this task
    assert row["biz-commons"]["wait_for"] == ["biz-mall-application"]
    assert [x["name"] for x in d["targets"][0]["rows"]] == ["biz-center-trade", "biz-mall-application", "biz-commons"]  # 列表按合并先后排
    assert blocks.load()[0]["name"] == "全局A"  # the global order is untouched

    order = []
    orig = FakeGL.merge_mr
    monkeypatch.setattr(FakeGL, "merge_mr", lambda self, path, iid: (order.append(path), orig(self, path, iid))[1])
    runner.start(gid, "all")
    wait(gid)
    assert order.index("g/biz-mall-application") < order.index("g/biz-commons")

    assert c.delete(f"/api/tasks/{tid}/merge_order").json() == {"custom": False}  # back to the global order
    d = c.get(f"/api/tasks/{tid}").json()
    assert d["merge_custom"] is False
    assert {x["name"]: x["block"] for x in d["targets"][0]["rows"]}["biz-commons"] == "1"


def test_task_merge_order_empty_means_merge_all_at_once(env):
    gid, pids = env
    tid = db.q1("SELECT id FROM tasks")["id"]
    blocks.save([{"name": "A", "project_ids": [pids["biz-commons"]]}, {"name": "B", "project_ids": [pids["biz-center-trade"]]}])
    blocks.save_task(tid, [])
    pre = blocks.prereqs_for(runner.rows_of(gid), blocks.layout_of_task(tid))
    assert all(not v for v in pre.values())
