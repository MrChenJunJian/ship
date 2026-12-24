"""Background runner: merge MRs in order, wait CI, trigger Jenkins, read artifact."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import blocks, db, messages, notify, rules
from .gitlab import GitLab, GitLabError
from .jenkins import Jenkins, JenkinsError

RUNNERS: dict[int, "Runner"] = {}
_reg_lock = threading.Lock()

WAIT_CI = {"running", "pending", "created", "preparing", "waiting_for_resource", "scheduled"}
CI_OK = {"success", "skipped", "manual"}
CI_BAD = {"failed", "canceled"}


class Stop(Exception):
    pass


class Cancelled(Exception):
    """The Jenkins build was cancelled (by the user). Not a failure: the run just stops."""


class Halt(Exception):
    """A project needs the user (conflict, CI failed...)."""


class MRClosed(Exception):
    """The MR was closed (by the user) instead of merged. Not a failure."""


class Aborted(Exception):
    """This project was not merged because a project it waits for, or another project, did not make it."""


# Seconds between "merged" and triggering Jenkins, so the target branch really has the new code.
DEPLOY_DELAY = 5


def project_type(p):
    return p.get("type") or rules.detect_type(p["name"])


def rows_of(target_id):
    return db.q(
        """SELECT tp.*, p.name, p.gitlab_path, p.jenkins_job, p.type AS ptype, p.no_deploy, k.ord
           FROM target_projects tp
           JOIN targets t ON t.id = tp.target_id
           JOIN projects p ON p.id = tp.project_id
           JOIN task_projects k ON k.task_id = t.task_id AND k.project_id = tp.project_id
           WHERE tp.target_id=? ORDER BY k.ord, p.name""",
        (target_id,),
    )


def eff_branch(target, r) -> str:
    """The branch this project merges into: its own pick if it has one, else the target's branch."""
    return (r.get("branch") or "").strip() or target["target_branch"]


def preflight_row(gl: GitLab, task, target, r):
    """Pure check, returns dict(state,msg). state in todo|nochange|no_source|no_target."""
    path = r["gitlab_path"]
    tb = eff_branch(target, r)
    has_target = gl.branch(path, tb)
    if not has_target:
        return {"state": "no_target", "msg": f"目标分支 {tb} 不存在"}
    if not gl.branch(path, task["source_branch"]):
        # Normal: the project has no change of its own (it only needs a dependency upgrade), so no dev branch.
        # Nothing to merge; it can still be deployed from the target branch.
        return {"state": "no_source", "msg": "没有开发分支，无需合并（依赖更新了的话，发布时勾上它）"}
    n = gl.ahead(path, tb, task["source_branch"])
    if n == 0:
        return {"state": "nochange", "msg": "没有新提交，无需合并"}
    return {"state": "todo", "msg": f"待合并 {n} 个提交"}


def preflight_all(target_id, only_enabled=True):
    t = db.q1("SELECT * FROM targets WHERE id=?", (target_id,))
    task = db.q1("SELECT * FROM tasks WHERE id=?", (t["task_id"],))
    gl = GitLab()
    rows = [r for r in rows_of(target_id) if r["enabled"] or not only_enabled]

    def one(r):
        try:
            return r, preflight_row(gl, task, t, r)
        except GitLabError as e:
            return r, {"state": "error", "msg": str(e)}

    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(one, rows))
    out = []
    for r, res in results:
        if r["merge_state"] in ("waiting_dep", "waiting_ci", "waiting_merge", "merging", "ci_running"):
            res = {"state": r["merge_state"], "msg": r["merge_msg"]}
        else:
            db.run(
                "UPDATE target_projects SET merge_state=?, merge_msg=? WHERE target_id=? AND project_id=?",
                (res["state"], res["msg"], target_id, r["project_id"]),
            )
        out.append({"project_id": r["project_id"], **res})
    return out


class Runner(threading.Thread):
    def __init__(self, target_id, mode="all", only=None, extra=None, flat=False):
        super().__init__(daemon=True)
        self.tid = target_id
        self.mode = mode
        self.only = set(only or [])
        self.extra = set(extra or [])  # deploy these too even if they have no new commits
        self._halt = threading.Event()
        self.queue_urls = {}
        self.flat = bool(flat)  # create and merge every project at once, ignoring the merge blocks
        self.close_all = False  # "close all MRs" was pressed: projects that have no MR yet must not create one
        self.closed = []
        # deploys the user starts by hand while this run is still waiting for CI (merge-only runs)
        self.jk = None
        self.deploy_on = mode in ("deploy", "all")
        self.merge_errs, self.deploy_errs, self.cancelled = [], [], []
        self.xdex = ThreadPoolExecutor(8)
        self._xlock = threading.Lock()
        self._xclosed = False
        self.final_msg = "全部完成"

    # ---- utilities
    def stopped(self):
        return self._halt.is_set()

    def stop(self):
        self._halt.set()

    def sleep(self, secs):
        end = time.time() + secs
        while time.time() < end:
            if self._halt.is_set():
                raise Stop()
            time.sleep(max(0, min(1, end - time.time())))

    def log(self, msg, level="info"):
        db.run("INSERT INTO logs(target_id,level,msg) VALUES(?,?,?)", (self.tid, level, msg))

    def set_target(self, state, msg=""):
        db.run("UPDATE targets SET run_state=?, run_msg=? WHERE id=?", (state, msg, self.tid))

    def upd(self, pid, **kw):
        cols = ",".join(f"{k}=?" for k in kw)
        db.run(f"UPDATE target_projects SET {cols} WHERE target_id=? AND project_id=?", (*kw.values(), self.tid, pid))

    def selected(self, rows):
        rows = [r for r in rows if r["enabled"]]
        if self.only:
            rows = [r for r in rows if r["project_id"] in self.only]
        return rows

    # ---- main
    def run(self):
        try:
            self.set_target("running", "运行中")
            self.t0, self.started_at = time.time(), messages.now()
            db.run("UPDATE targets SET run_mode=? WHERE id=?", (self.mode, self.tid))
            self.t = db.q1("SELECT * FROM targets WHERE id=?", (self.tid,))
            self.task = db.q1("SELECT * FROM tasks WHERE id=?", (self.t["task_id"],))
            self.execute()
            self.set_target("done", self.final_msg)
            self.log(self.final_msg, "ok")
            self.tell(True, self.final_msg)
        except Stop:
            self.clear_transient()
            self.set_target("stopped", "已停止，可以点按钮继续")
            self.log("已手动停止", "warn")
        except Cancelled as e:
            self.clear_transient()
            self.set_target("stopped", "已取消：" + str(e))
            self.log("已取消：" + str(e), "warn")
        except Halt as e:
            self.set_target("failed", str(e))
            self.log(str(e), "error")
            self.tell(False, str(e))
        except (GitLabError, JenkinsError) as e:
            self.set_target("failed", str(e))
            self.log(str(e), "error")
            self.tell(False, str(e))
        except Exception as e:  # noqa: BLE001
            self.set_target("failed", f"内部错误: {e}")
            self.log(f"内部错误: {e!r}", "error")
            self.tell(False, f"内部错误: {e}")
        finally:
            with self._xlock:
                self._xclosed = True
            self.xdex.shutdown(wait=False)
            with _reg_lock:
                if RUNNERS.get(self.tid) is self:
                    RUNNERS.pop(self.tid, None)

    def tell(self, ok, msg):
        """Desktop notification when the run ends by itself (a stop or cancel was the user's own doing)."""
        what = {"merge": "合并", "deploy": "发布"}.get(self.mode, "合并发布")
        task, t = getattr(self, "task", None) or {}, getattr(self, "t", None) or {}
        who = " ".join(x for x in (task.get("req_name") or task.get("req_no"), t.get("label")) if x)
        title = f"{what}完成" if ok else f"{what}中止"
        try:  # the message log keeps every ending, whatever the notification setting says
            rows = [r for r in self.selected(rows_of(self.tid))]
            projects = messages.project_rows(rows)
            t0 = getattr(self, "t0", time.time())
            messages.add(
                "done" if ok else "failed", self.mode, title, messages.brief_of(ok, self.mode, msg, projects),
                task.get("id"), self.tid,
                {
                    "task": {k: task.get(k, "") for k in ("id", "req_no", "req_name", "source_branch")},
                    "target": {k: t.get(k, "") for k in ("id", "label", "target_branch", "jenkins_env")},
                    "mode": self.mode, "msg": msg, "started_at": getattr(self, "started_at", ""),
                    "finished_at": messages.now(), "seconds": int(time.time() - t0), "projects": projects,
                },
            )
        except Exception:  # noqa: BLE001
            pass
        notify.notify(title, f"{who}：{msg}" if who else msg)

    def clear_transient(self):
        """After a stop, rows must not keep showing 'in progress'."""
        db.run(
            "UPDATE target_projects SET merge_state='todo', merge_msg='已停止' "
            "WHERE target_id=? AND merge_state IN ('checking','waiting_dep','waiting_ci','waiting_merge','merging','ci_running')",
            (self.tid,),
        )
        db.run(
            "UPDATE target_projects SET build_state='todo', build_msg='已停止（Jenkins 里的构建可能还在跑）' "
            "WHERE target_id=? AND build_state IN ('queued','building')",
            (self.tid,),
        )

    # ---- merge
    def execute(self):
        """Merge and deploy as a pipeline.

        Merges: projects in no block start at once; blocks go one after another (a block starts when every
        project of the earlier blocks is merged AND its target-branch CI is green). Deploys: each project is deployed on its own, DEPLOY_DELAY
        seconds after its own merge, without waiting for CI or for other deploys.
        """
        rows = self.selected(rows_of(self.tid))
        self.deploy_on = self.mode in ("deploy", "all")
        self.merge_failed = False
        gl, todo = None, []
        if self.mode in ("merge", "all"):
            gl = GitLab()
            todo = self.preflight(gl, rows)
        merged_ids = {r["project_id"] for r in todo}
        if self.mode == "deploy":
            now = rows  # the user asked for a deploy: every ticked project, merged just now or not
        elif self.mode == "all":
            # merged earlier but never deployed, or picked by the user although they have no new commits
            now = [r for r in rows if (r["needs_deploy"] or r["project_id"] in self.extra) and r["project_id"] not in merged_ids]
        else:
            now = []
        now = [r for r in now if not r["no_deploy"]]  # pure dependencies are merged but never deployed
        if self.deploy_on and not now and not todo:
            self.final_msg = "没有需要发布的工程（这次没有合并新内容，需要的话点单个工程的「发布」）"
            self.log(self.final_msg)
            return
        if self.deploy_on and not self.jk:
            self.jk = Jenkins()
        self.done = {r["project_id"]: threading.Event() for r in todo}
        self.ok = set()
        pre_all = blocks.prereqs_for(rows, blocks.task_layout(self.task)) if (self.mode == "all" and todo and not self.flat) else {}
        with ThreadPoolExecutor(max(1, min(16, len(now) + len(todo)))) as dex:
            self.dex = dex
            for r in now:
                # a project deployed without its own merge still waits for the projects it depends on that are merged now
                wait_for = [d for d in self.done if d in pre_all.get(r["project_id"], ())]
                dex.submit(self.deploy_job, r, DEPLOY_DELAY if wait_for else 0, wait_for)
            if todo:
                self.merge_all(gl, todo)
        with self._xlock:
            self._xclosed = True
        self.xdex.shutdown(wait=True)  # hand-started deploys finish before the run is "done"
        if self.stopped():
            raise Stop()
        msgs = list(self.merge_errs)
        if self.deploy_errs:
            msgs.append("发布失败：" + "；".join(self.deploy_errs))
        if msgs:
            raise Halt("；".join(msgs))
        if self.cancelled:
            raise Cancelled("；".join(self.cancelled))
        if self.closed:
            self.final_msg = f"{len(self.closed)} 个 MR 已关闭，没有合并：" + "、".join(self.closed)

    def preflight(self, gl, rows):
        """Check every ticked project first; any problem stops the run before something is merged. Returns rows to merge."""
        self.log(f"预检 {len(rows)} 个工程…")
        bad = []
        for r in rows:
            try:
                res = preflight_row(gl, self.task, self.t, r)
            except GitLabError as e:
                res = {"state": "error", "msg": str(e)}
            self.upd(r["project_id"], merge_state=res["state"], merge_msg=res["msg"])
            r["merge_state"] = res["state"]
            if res["state"] in ("no_target", "error"):
                bad.append(f"{r['name']}: {res['msg']}")
        if bad:
            raise Halt("预检未通过，没有合并任何工程。" + "；".join(bad))
        todo = [r for r in rows if r["merge_state"] not in ("nochange", "no_source")]
        skipped = len(rows) - len(todo)
        self.log(f"需要合并 {len(todo)} 个，无改动或没有开发分支跳过 {skipped} 个")
        return todo

    def merge_all(self, gl: GitLab, todo):
        by = {r["project_id"]: r for r in todo}
        pre = {r["project_id"]: set() for r in todo} if self.flat else blocks.prereqs_for(todo, blocks.task_layout(self.task))
        if self.flat:
            self.log("一次全部创建并合并，不按顺序块")
        order = blocks.topo([r["project_id"] for r in todo], pre)
        done, ok = self.done, self.ok
        if any(pre.values()):
            pos = blocks.positions(blocks.task_layout(self.task))
            self.log("合并顺序：" + " → ".join(
                f"[第{name}块] " + "、".join(by[p]["name"] for p in order if pos.get(p, (0, ""))[1] == name and p in by)
                for name in dict.fromkeys(pos[p][1] for p in order if p in pos)) + "；没放进块里的立即合并")

        def job(pid):
            r = by[pid]
            name = r["name"]
            try:
                waits = [d for d in order if d in pre[pid]]
                if waits:
                    self.upd(pid, merge_state="waiting_dep", merge_msg=f"等前面的块（{len(waits)} 个工程）合并并通过 CI")
                for d in waits:
                    while not done[d].wait(1):
                        if self.stopped():
                            return
                    if d not in ok:
                        raise Aborted(f"没有合并：依赖的 {by[d]['name']} 没有完成")
                if self.close_all:
                    raise Aborted("没有创建 MR：已一键关闭")
                if self.merge_failed:
                    raise Aborted("没有合并：其他工程出了问题")
                self.merge_one(gl, r)
                ok.add(pid)
            except Aborted as e:
                self.upd(pid, merge_state="todo", merge_msg=str(e))
            except MRClosed:
                self.closed.append(name)
                self.upd(pid, merge_state="mr_closed", merge_msg="MR 已关闭，没有合并")
                self.log(f"{name}: MR 已关闭，没有合并", "warn")
            except Stop:
                pass
            except Halt as e:
                self.merge_failed = True
                self.merge_errs.append(str(e))
            except GitLabError as e:
                self.merge_failed = True
                self.merge_errs.append(f"{name}: {e}")
                self.upd(pid, merge_state="error", merge_msg=str(e))
            except Exception as e:  # noqa: BLE001
                self.merge_failed = True
                self.merge_errs.append(f"{name}: 内部错误 {e!r}")
                self.upd(pid, merge_state="error", merge_msg=f"内部错误 {e!r}")
            finally:
                done[pid].set()

        # prerequisites are queued first, so a waiting project never blocks the one it waits for
        with ThreadPoolExecutor(max(1, min(12, len(order)))) as ex:
            for f in [ex.submit(job, pid) for pid in order]:
                f.result()

    def merge_one(self, gl: GitLab, r):
        pid, path, name = r["project_id"], r["gitlab_path"], r["name"]
        src, tgt = self.task["source_branch"], eff_branch(self.t, r)
        auto = bool(self.t["auto_merge"])
        aid = self.t["assignee_id"]
        title = f"[{self.task['req_no']}] {self.task['req_name']}".strip() or f"merge {src} into {tgt}"

        self.upd(pid, merge_state="checking", merge_msg="创建 MR…", ci_state="", ci_url="")
        mr = gl.find_mr(path, src, tgt)
        if not mr:
            mr = gl.create_mr(path, src, tgt, title, aid)
            self.log(f"{name}: 已创建 MR !{mr['iid']}")
        elif aid and (mr.get("assignee") or {}).get("id") != aid:
            gl.set_assignee(path, mr["iid"], aid)
        iid = mr["iid"]
        self.upd(pid, mr_iid=iid, mr_url=mr["web_url"])

        t0 = time.time()
        last_try = 0
        told_conflict = False
        while True:
            self.sleep(0 if time.time() - t0 < 1 else 5)
            if self.merge_failed:
                raise Aborted("已中止：其他工程出了问题，这个 MR 还没合并")
            mr = gl.mr(path, iid)
            st = mr["state"]
            if st == "merged":
                break
            if st == "closed":
                raise MRClosed()
            if mr.get("has_conflicts") or mr.get("detailed_merge_status") == "conflict":
                # the run does not end: this project waits, and carries on by itself once the conflict is solved in GitLab
                self.upd(pid, merge_state="conflict", merge_msg="有冲突，请到 GitLab 解决，解决后自动继续")
                if not told_conflict:
                    told_conflict = True
                    self.log(f"{name}: 合并冲突，请到 GitLab 解决，解决后自动继续 {mr['web_url']}", "warn")
                    notify.notify("合并冲突", f"{name}：请到 GitLab 解决，解决后自动继续")
                continue
            told_conflict = False
            hp = mr.get("head_pipeline") or {}
            ps = hp.get("status", "")
            self.upd(pid, ci_state=ps, ci_url=hp.get("web_url", ""))
            if ps in CI_BAD:
                self.upd(pid, merge_state="ci_failed", merge_msg=f"MR 流水线 {ps}")
                raise Halt(f"{name}: MR 流水线 {ps} {hp.get('web_url', '')}")
            if not auto:
                who = self.t["assignee_name"]
                self.upd(pid, merge_state="waiting_merge", merge_msg=f"等待 {who or '你'} 手动合并")
                continue
            if ps in WAIT_CI:
                self.upd(pid, merge_state="waiting_ci", merge_msg=f"等待 MR 流水线（{ps}）")
                continue
            if mr.get("detailed_merge_status") in ("checking", "unchecked", "preparing"):
                continue
            if time.time() - last_try < 15:
                continue
            last_try = time.time()
            self.upd(pid, merge_state="merging", merge_msg="合并中…")
            try:
                gl.merge_mr(path, iid)
            except GitLabError as e:
                self.upd(pid, merge_state="waiting_merge", merge_msg=f"暂不能合并: {e}")
        sha = mr.get("merge_commit_sha") or mr.get("squash_commit_sha") or mr.get("sha") or ""
        self.upd(pid, merge_state="ci_running", merge_msg="已合并，等待目标分支 CI", merge_sha=sha, needs_deploy=0 if r["no_deploy"] else 1)
        self.log(f"{name}: 已合并 !{iid}", "ok")
        if self.deploy_on and not r["no_deploy"]:
            # deploy right away (after a short delay); the CI wait below only gates the projects that depend on this one
            self.dex.submit(self.deploy_job, r, DEPLOY_DELAY)
        self.wait_target_ci(gl, r, sha)
        self.upd(pid, merge_state="done", merge_msg="已合并")

    def wait_target_ci(self, gl, r, sha):
        pid, path, name = r["project_id"], r["gitlab_path"], r["name"]
        t0 = time.time()
        while True:
            pls = gl.pipelines(path, sha) if sha else []
            if not pls:
                if time.time() - t0 > 60:
                    self.upd(pid, ci_state="", ci_url="")
                    self.log(f"{name}: 目标分支没有 CI，继续")
                    return
                self.sleep(5)
                continue
            p = pls[0]
            s = p["status"]
            self.upd(pid, ci_state=s, ci_url=p.get("web_url", ""))
            if s in CI_OK:
                return
            if s in CI_BAD:
                self.upd(pid, merge_state="ci_failed", merge_msg=f"目标分支 CI {s}")
                raise Halt(f"{name}: 目标分支 CI {s} {p.get('web_url', '')}")
            self.sleep(5)

    # ---- deploy
    def deploy_extra(self, project_ids) -> int:
        """Deploy already merged projects now, while this merge-only run still waits for the target-branch CI."""
        if self.deploy_on:
            raise RuntimeError("这次运行合并后会自动发布，不用手动发布")
        rows = {x["project_id"]: x for x in rows_of(self.tid)}
        picked = []
        for pid in project_ids:
            x = rows.get(pid)
            if not x:
                continue
            if x["no_deploy"]:
                raise RuntimeError(f"{x['name']} 是依赖工程，不用发布")
            if x["merge_state"] not in ("ci_running", "done"):
                raise RuntimeError(f"{x['name']} 还没合并完，不能发布")
            if x["build_state"] in ("queued", "building"):
                continue
            picked.append(x)
        if not picked:
            raise RuntimeError("没有可发布的工程（可能已经在发布）")
        with self._xlock:
            if self._xclosed:
                raise RuntimeError("这次运行刚结束，请再点一次发布")
            if self.jk is None:
                self.jk = Jenkins()
            for x in picked:
                self.upd(x["project_id"], build_state="queued", build_msg="触发 Jenkins…", artifact="", build_no=None, build_url="")
                self.log(f"{x['name']}: 不等 CI，手动发布")
                self.xdex.submit(self.deploy_job, x)
        return len(picked)

    def deploy_job(self, r, delay=0, wait_for=()):
        """Deploy one project. Never raises: failures are recorded so the other deploys keep going."""
        pid, name = r["project_id"], r["name"]
        try:
            if wait_for:
                names = {x["project_id"]: x["name"] for x in rows_of(self.tid)}
                self.upd(pid, build_state="queued", build_msg=f"等前面的块（{len(wait_for)} 个工程）合并并通过 CI 后发布", artifact="", build_no=None, build_url="")
                for d in wait_for:
                    while not self.done[d].wait(1):
                        if self.stopped():
                            return
                    if d not in self.ok:
                        self.upd(pid, build_state="todo", build_msg=f"没有发布：依赖的 {names.get(d, d)} 没有合并成功")
                        return
            if delay:
                self.upd(pid, build_state="queued", build_msg=f"已合并，{delay} 秒后触发 Jenkins…", artifact="", build_no=None, build_url="")
                self.sleep(delay)
            self.deploy_one(self.jk, r)
        except Stop:
            pass
        except Cancelled as e:
            self.cancelled.append(str(e))
        except (JenkinsError, GitLabError) as e:
            self.upd(pid, build_state="failed", build_msg=str(e))
            self.deploy_errs.append(f"{name}: {e}")
        except Exception as e:  # noqa: BLE001
            self.upd(pid, build_state="failed", build_msg=f"内部错误 {e!r}")
            self.deploy_errs.append(f"{name}: 内部错误 {e!r}")

    def deploy_one(self, jk: Jenkins, r):
        pid, name = r["project_id"], r["name"]
        s = db.get_settings()
        job = rules.resolve_job(s.get("jenkins_job_template", ""), r["gitlab_path"], r["jenkins_job"])
        all_envs = [e["jenkins_env"] for e in db.q("SELECT jenkins_env FROM envs")]
        params = rules.build_params(s, db.extra_params(), eff_branch(self.t, r), self.t["jenkins_env"], all_envs)
        self.upd(pid, build_state="queued", build_msg="触发 Jenkins…", artifact="", build_no=None, build_url="")
        q = jk.trigger(job, params)
        self.queue_urls[pid] = q
        self.log(f"{name}: 已触发 {job} {params}")
        started = None
        while not started:
            self.sleep(2)
            started = jk.queue_build(q)
        num, url = started
        self.upd(pid, build_state="building", build_msg=f"构建 #{num}", build_no=num, build_url=url)
        result = jk.wait_build(url, self.stopped)
        if result is None:
            raise Stop()
        if result == "ABORTED":
            self.upd(pid, build_state="aborted", build_msg="构建已取消")
            raise Cancelled(f"{name} 的构建被取消")
        if result != "SUCCESS":
            self.upd(pid, build_state="failed", build_msg=f"构建 {result}")
            raise JenkinsError(f"构建 {result} {url}")
        text = jk.console(url)
        art = rules.find_artifact(text, name, s["artifact_regex"])
        if not art:
            self.log(f"{name}: 构建成功，但日志里没找到制品名", "warn")
        self.upd(
            pid,
            build_state="success",
            build_msg="发布成功" if art else "发布成功（未找到制品名）",
            artifact=art,
            needs_deploy=0,
        )
        self.log(f"{name}: 发布成功 {art}", "ok")


def start(target_id, mode="all", only=None, extra=None, flat=False) -> Runner:
    with _reg_lock:
        if target_id in RUNNERS:
            raise RuntimeError("这个目标正在运行")
        r = Runner(target_id, mode, only, extra, flat)
        RUNNERS[target_id] = r
    r.start()
    return r


def _abort_row(jk, r, x):
    """Cancel one project's Jenkins build (running or still queued). True if something was cancelled."""
    if x["build_state"] == "building" and x["build_url"]:
        jk.stop_build(x["build_url"])
        return True
    if x["build_state"] == "queued" and r and x["project_id"] in r.queue_urls:
        jk.cancel_queue(r.queue_urls[x["project_id"]])
        return True
    return False


def stop(target_id, abort_jenkins=False) -> dict:
    """Stop the whole target (all its projects). With abort_jenkins, also cancel its Jenkins builds."""
    r = RUNNERS.get(target_id)
    rows = rows_of(target_id)  # read before the runner clears 'building' states
    if r:
        r.stop()
    aborted, errors = 0, []
    if abort_jenkins:
        jk = None
        for x in rows:
            if x["build_state"] in ("building", "queued"):
                try:
                    jk = jk or Jenkins()
                    aborted += _abort_row(jk, r, x)
                except JenkinsError as e:
                    errors.append(f"{x['name']}: {e}")
    return {"stopped": bool(r), "aborted": aborted, "errors": errors}


def cancel_build(target_id, project_id) -> bool:
    """Cancel the Jenkins build of ONE project; the run then stops with that project marked failed."""
    r = RUNNERS.get(target_id)
    x = next((x for x in rows_of(target_id) if x["project_id"] == project_id), None)
    if not x:
        return False
    return _abort_row(Jenkins(), r, x)



# merge states in which an MR may still be open
OPEN_MR_STATES = {"checking", "waiting_ci", "waiting_merge", "merging", "conflict", "ci_failed", "error", "todo"}


def close_mrs(target_id, project_ids=None) -> dict:
    """Close (not merge) the open MRs of a target: one project, or all of them when project_ids is empty.
    A run that is still going notices the closed MR by itself and marks the row; with 'all' it also stops
    creating MRs for the projects that are still waiting."""
    single = bool(project_ids)
    r = RUNNERS.get(target_id)
    if r and not single:
        r.close_all = True
    rows = [x for x in rows_of(target_id) if x["mr_iid"] and (x["project_id"] in project_ids if single else x["enabled"] and x["merge_state"] in OPEN_MR_STATES)]
    gl = GitLab() if rows else None
    closed, merged, errors = [], [], []
    for x in rows:
        try:
            mr = gl.mr(x["gitlab_path"], x["mr_iid"])
            if mr["state"] == "merged":
                merged.append(x["name"])
                continue
            if mr["state"] == "opened":
                gl.close_mr(x["gitlab_path"], x["mr_iid"])
            db.run(
                "UPDATE target_projects SET merge_state='mr_closed', merge_msg='MR 已关闭，没有合并' WHERE target_id=? AND project_id=?",
                (target_id, x["project_id"]),
            )
            db.run("INSERT INTO logs(target_id,level,msg) VALUES(?,?,?)", (target_id, "warn", f"{x['name']}: 已关闭 MR !{x['mr_iid']}"))
            closed.append(x["name"])
        except GitLabError as e:
            errors.append(f"{x['name']}: {e}")
    return {"closed": closed, "merged": merged, "errors": errors}
