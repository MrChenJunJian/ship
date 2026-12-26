import json
from pathlib import Path

import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import blocks, db, design, notify, rules, runner, sqlx
from .confluence import Confluence, ConfluenceError, page_link
from .gitlab import GitLab, GitLabError
from .jenkins import Jenkins, JenkinsError, localize

import mimetypes  # noqa: E402

mimetypes.add_type("image/svg+xml", ".svg")  # Windows registry may say "image/svg", which browsers reject
ROOT = Path(__file__).resolve().parent.parent
app = FastAPI(title="发布助手")
MASK = "********"
SECRETS = ("gitlab_token", "jenkins_token", "confluence_token")


@app.middleware("http")
async def no_cache(request, call_next):
    """Always revalidate the page and its scripts, so an update never mixes old JS with a new server."""
    resp = await call_next(request)
    if not request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.exception_handler(GitLabError)
@app.exception_handler(JenkinsError)
@app.exception_handler(ConfluenceError)
async def _ext_err(request, exc):
    from fastapi.responses import JSONResponse

    return JSONResponse({"detail": str(exc)}, status_code=502)


# ---------------------------------------------------------------- settings
@app.get("/api/settings")
def get_settings():
    s = db.get_settings()
    for k in SECRETS:
        s[k] = MASK if s[k] else ""
    return s


@app.put("/api/settings")
def put_settings(body: dict):
    body = {k: v for k, v in body.items() if not (k in SECRETS and v == MASK)}
    db.save_settings(body)
    return {"ok": True}


# ---------------------------------------------------------------- message log
@app.get("/api/messages")
def list_messages(limit: int = 100, offset: int = 0):
    items = db.q(
        "SELECT id, created_at, kind, mode, title, brief, task_id, target_id, is_read, detail FROM messages ORDER BY id DESC LIMIT ? OFFSET ?",
        (max(1, min(limit, 500)), max(0, offset)),
    )
    for m in items:  # the env label is what people look for in the list
        try:
            j = json.loads(m.pop("detail"))
        except ValueError:
            j = {}
        m["req_name"] = (j.get("task") or {}).get("req_name", "")
        m["label"] = (j.get("target") or {}).get("label", "")
    total = db.q1("SELECT COUNT(*) n FROM messages")["n"]
    return {"items": items, "total": total, "unread": db.q1("SELECT COUNT(*) n FROM messages WHERE is_read=0")["n"]}


@app.get("/api/messages/unread")
def unread_messages():
    return {"unread": db.q1("SELECT COUNT(*) n FROM messages WHERE is_read=0")["n"]}


@app.post("/api/messages/read")
def read_all_messages():
    db.run("UPDATE messages SET is_read=1 WHERE is_read=0")
    return {"ok": True}


@app.delete("/api/messages")
def clear_messages():
    db.run("DELETE FROM messages")
    return {"ok": True}


@app.get("/api/messages/{mid}")
def get_message(mid: int):
    m = db.q1("SELECT * FROM messages WHERE id=?", (mid,))
    if not m:
        raise HTTPException(404, "消息不存在")
    db.run("UPDATE messages SET is_read=1 WHERE id=?", (mid,))
    try:
        m["detail"] = json.loads(m["detail"])
    except ValueError:
        m["detail"] = {}
    m["is_read"] = 1
    m["task_exists"] = bool(m["task_id"] and db.q1("SELECT id FROM tasks WHERE id=?", (m["task_id"],)))
    return m


@app.delete("/api/messages/{mid}")
def del_message(mid: int):
    db.run("DELETE FROM messages WHERE id=?", (mid,))
    return {"ok": True}


@app.post("/api/settings/notify-test")
def notify_test():
    ok, msg = notify.send("发布助手", "这是一条测试通知，能看到说明通知可用")
    return {"ok": ok, "msg": msg}


@app.post("/api/settings/test")
def test_settings(only: str = ""):
    out = {}
    want = lambda k: not only or only == k
    if want("gitlab"):
      try:
        out["gitlab"] = {"ok": True, "msg": "已连接，用户 " + GitLab().me().get("username", "")}
      except (GitLabError, requests.RequestException) as e:
        out["gitlab"] = {"ok": False, "msg": str(e)}
    if want("jenkins"):
      try:
        jk = Jenkins()
        r = jk.req("GET", f"{jk.base}/api/json", params={"tree": "mode"})
        out["jenkins"] = (
            {"ok": True, "msg": "已连接"} if r.ok else {"ok": False, "msg": f"Jenkins 返回 {r.status_code}，检查账号和 Token"}
        )
      except (JenkinsError, requests.RequestException) as e:
        out["jenkins"] = {"ok": False, "msg": str(e)}
    if want("confluence"):
      if not db.get_settings()["confluence_url"]:
        if only:
            out["confluence"] = {"ok": False, "msg": "还没填 Confluence 地址"}
      else:
        try:
            out["confluence"] = {"ok": True, "msg": Confluence().test()}
        except (ConfluenceError, requests.RequestException) as e:
            out["confluence"] = {"ok": False, "msg": str(e)}
    return out


@app.get("/api/jenkins/params")
def jenkins_params(job: str):
    return Jenkins().params_of(job)


@app.get("/api/gitlab/users")
def gitlab_users(search: str):
    return [
        {"id": u["id"], "name": u["name"], "username": u["username"]} for u in GitLab().users(search)
    ]


# ---------------------------------------------------------------- projects
class ProjectIn(BaseModel):
    name: str = ""
    gitlab_path: str
    jenkins_job: str = ""
    type: str = ""
    no_deploy: bool = False  # a pure dependency: merged, but never deployed


def _proj_out(p):
    t = p["type"] or rules.detect_type(p["name"])
    if p["jenkins_job"] == p["gitlab_path"].rsplit("/", 1)[-1]:
        p = {**p, "jenkins_job": ""}  # older versions stored the project name as the default job
    return {
        **p,
        "eff_type": t,
        "type_label": rules.type_label(t),
        "rank": rules.type_rank(t),
        "job_eff": rules.resolve_job(db.get_settings().get("jenkins_job_template", ""), p["gitlab_path"], p["jenkins_job"]),
    }


@app.get("/api/projects")
def list_projects():
    ps = [_proj_out(p) for p in db.q("SELECT * FROM projects")]
    return sorted(ps, key=lambda p: (p["rank"], p["name"]))


@app.post("/api/projects")
def add_project(p: ProjectIn):
    path = p.gitlab_path.strip().strip("/")
    name = p.name.strip() or path.rsplit("/", 1)[-1]
    if db.q1("SELECT 1 FROM projects WHERE gitlab_path=?", (path,)):
        raise HTTPException(400, "这个 GitLab 路径已经存在")
    pid = db.run(
        "INSERT INTO projects(name,gitlab_path,jenkins_job,type,no_deploy) VALUES(?,?,?,?,?)",
        (name, path, p.jenkins_job.strip(), p.type, int(p.no_deploy)),
    )
    return {"id": pid}


@app.put("/api/projects/{pid}")
def edit_project(pid: int, p: ProjectIn):
    db.run(
        "UPDATE projects SET name=?, gitlab_path=?, jenkins_job=?, type=?, no_deploy=? WHERE id=?",
        (p.name.strip(), p.gitlab_path.strip().strip("/"), p.jenkins_job.strip(), p.type, int(p.no_deploy), pid),
    )
    return {"ok": True}


@app.delete("/api/projects/{pid}")
def del_project(pid: int):
    if db.q1("SELECT 1 FROM task_projects WHERE project_id=?", (pid,)):
        raise HTTPException(400, "有任务正在使用这个工程，先从任务里移除")
    db.run("DELETE FROM block_projects WHERE project_id=?", (pid,))
    db.run("DELETE FROM projects WHERE id=?", (pid,))
    return {"ok": True}


class BulkIn(BaseModel):
    text: str


@app.post("/api/projects/sync_groups")
def sync_groups():
    """Add every project under the configured GitLab groups that is not in the list yet."""
    s = db.get_settings()
    groups = [g.strip().strip("/") for g in s["gitlab_groups"].replace(",", "\n").splitlines() if g.strip()]
    if not groups:
        raise HTTPException(400, "先在「设置」里填 GitLab 分组路径")
    keyword = s["gitlab_group_filter"].strip().lower()
    gl = GitLab()
    added, skipped, found, errors = [], 0, 0, []
    for g in groups:
        try:
            projs = gl.group_projects(g)
        except GitLabError as e:
            errors.append(str(e))
            continue
        for p in projs:
            path = p["path_with_namespace"]
            name = p.get("path") or path.rsplit("/", 1)[-1]
            if keyword and keyword not in name.lower():
                continue
            found += 1
            if db.q1("SELECT 1 FROM projects WHERE gitlab_path=?", (path,)):
                skipped += 1
                continue
            db.run("INSERT INTO projects(name,gitlab_path,jenkins_job,type) VALUES(?,?,'','')", (name, path))
            added.append(name)
    return {"found": found, "added": len(added), "skipped": skipped, "names": added[:30], "errors": errors}


@app.post("/api/projects/bulk")
def bulk_projects(b: BulkIn):
    """each line: gitlab_path [jenkins_job]   (separated by space, comma or tab)"""
    added, skipped = 0, 0
    for line in b.text.splitlines():
        parts = line.replace(",", " ").replace("\t", " ").split()
        if not parts:
            continue
        path = parts[0].strip("/")
        name = path.rsplit("/", 1)[-1]
        job = parts[1] if len(parts) > 1 else ""
        if db.q1("SELECT 1 FROM projects WHERE gitlab_path=?", (path,)):
            skipped += 1
            continue
        db.run("INSERT INTO projects(name,gitlab_path,jenkins_job,type) VALUES(?,?,?,'')", (name, path, job))
        added += 1
    return {"added": added, "skipped": skipped}


# ---------------------------------------------------------------- merge blocks
class BlockIn(BaseModel):
    name: str = ""
    project_ids: list[int] = []


class BlocksIn(BaseModel):
    blocks: list[BlockIn]


@app.get("/api/blocks")
def list_blocks():
    return blocks.load()


@app.put("/api/blocks")
def put_blocks(b: BlocksIn):
    return blocks.save([x.model_dump() for x in b.blocks])

# ---------------------------------------------------------------- envs
class EnvIn(BaseModel):
    label: str
    target_branch: str
    jenkins_env: str
    auto_merge: bool = True


@app.get("/api/envs")
def list_envs():
    es = db.q("SELECT * FROM envs ORDER BY sort,id")
    for e in es:
        e["preview"] = rules.render_branch(e["target_branch"])
    return es


@app.post("/api/envs")
def add_env(e: EnvIn):
    n = db.q1("SELECT COALESCE(MAX(sort),0)+1 AS n FROM envs")["n"]
    return {
        "id": db.run(
            "INSERT INTO envs(label,target_branch,jenkins_env,auto_merge,sort) VALUES(?,?,?,?,?)",
            (e.label, e.target_branch, e.jenkins_env, int(e.auto_merge), n),
        )
    }


@app.put("/api/envs/{eid}")
def edit_env(eid: int, e: EnvIn):
    db.run(
        "UPDATE envs SET label=?, target_branch=?, jenkins_env=?, auto_merge=? WHERE id=?",
        (e.label, e.target_branch, e.jenkins_env, int(e.auto_merge), eid),
    )
    return {"ok": True}


@app.delete("/api/envs/{eid}")
def del_env(eid: int):
    db.run("DELETE FROM envs WHERE id=?", (eid,))
    return {"ok": True}


# ---------------------------------------------------------------- scan
class ScanIn(BaseModel):
    branch: str


@app.post("/api/scan_branch")
def scan_branch(b: ScanIn):
    """Which configured projects have this branch? 'changed' = it has commits the default branch lacks."""
    from concurrent.futures import ThreadPoolExecutor

    branch = clean_branch(b.branch)
    if not branch:
        raise HTTPException(400, "先填开发分支")
    gl = GitLab()
    projects = db.q("SELECT * FROM projects")

    def one(p):
        res = {"id": p["id"], "name": p["name"], "exists": False, "changed": False, "error": ""}
        try:
            if gl.branch(p["gitlab_path"], branch):
                res["exists"] = True
                info = gl.project(p["gitlab_path"]) or {}
                base = info.get("default_branch")
                res["changed"] = True if not base or base == branch else gl.ahead(p["gitlab_path"], base, branch) > 0
        except GitLabError as e:
            res["error"] = str(e)
        return res

    with ThreadPoolExecutor(8) as ex:
        rs = list(ex.map(one, projects))
    return {"branch": branch, "results": rs}


class ParseDesignIn(BaseModel):
    url: str


@app.post("/api/parse_design")
def parse_design_doc(b: ParseDesignIn):
    """New-task helper: title -> requirement no./name; the bottom section 涉及工程 -> branch and projects."""
    url = b.url.strip()
    if not url:
        raise HTTPException(400, "先填设计文档的页面 ID 或链接")
    page = Confluence().page(url)
    return design.parse_design(page["title"], page["body"], db.q("SELECT * FROM projects"))


# ---------------------------------------------------------------- tasks
class TaskIn(BaseModel):
    req_no: str = ""
    req_name: str = ""
    source_branch: str = ""
    project_ids: list[int] | None = None
    design_url: str | None = None  # Confluence design document


def clean_branch(s: str) -> str:
    """Accept pasted names such as origin/feature/x or refs/heads/feature/x."""
    s = s.strip()
    for p in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if s.startswith(p):
            s = s[len(p):]
    return s


def _ordered_ids(ids: list[int], existing: list[int] | None = None) -> list[int]:
    """Keep the order of `existing`; insert new ids after the last item of same-or-lower rank."""
    info = {p["id"]: (rules.type_rank(p["type"] or rules.detect_type(p["name"])), p["name"]) for p in db.q("SELECT * FROM projects")}
    order = [i for i in (existing or []) if i in ids]
    new = sorted((i for i in ids if i not in order), key=lambda i: info[i])
    for i in new:
        pos = 0
        for n, j in enumerate(order):
            if info[j][0] <= info[i][0]:
                pos = n + 1
        order.insert(pos, i)
    return order


def _sync_projects(task_id: int, ids: list[int]):
    cur = [r["project_id"] for r in db.q("SELECT project_id FROM task_projects WHERE task_id=? ORDER BY ord", (task_id,))]
    order = _ordered_ids(ids, cur)
    targets = [t["id"] for t in db.q("SELECT id FROM targets WHERE task_id=?", (task_id,))]
    for pid in cur:
        if pid not in order:
            db.run("DELETE FROM task_projects WHERE task_id=? AND project_id=?", (task_id, pid))
            for t in targets:
                db.run("DELETE FROM target_projects WHERE target_id=? AND project_id=?", (t, pid))
    for n, pid in enumerate(order):
        db.run(
            "INSERT INTO task_projects(task_id,project_id,ord) VALUES(?,?,?) "
            "ON CONFLICT(task_id,project_id) DO UPDATE SET ord=excluded.ord",
            (task_id, pid, n),
        )
        for t in targets:
            db.run("INSERT OR IGNORE INTO target_projects(target_id,project_id) VALUES(?,?)", (t, pid))


@app.get("/api/tasks")
def list_tasks(archived: int = 0, q: str = "", target: str = "", source: str = "", limit: int = 30, offset: int = 0):
    """Paged and searchable. Every word of `q` must appear in the requirement no. or name.
    `target` / `source` filter by exact merge target branch / dev branch. `branches` lists the options
    for those two dropdowns, taken only from tasks with the same archived flag."""
    limit = max(1, min(limit, 500))
    where, args = ["archived=?"], [archived]
    for w in q.split():
        w = w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("(req_no LIKE ? ESCAPE '\\' OR req_name LIKE ? ESCAPE '\\')")
        args += [f"%{w}%"] * 2
    if target:
        where.append("id IN (SELECT task_id FROM targets WHERE target_branch=?)")
        args.append(target)
    if source:
        where.append("source_branch=?")
        args.append(source)
    cond = " AND ".join(where)
    total = db.q1(f"SELECT COUNT(*) n FROM tasks WHERE {cond}", args)["n"]
    items = db.q(f"SELECT * FROM tasks WHERE {cond} ORDER BY id DESC LIMIT ? OFFSET ?", [*args, limit, offset])
    if items:
        marks = ",".join("?" * len(items))
        ids = [t["id"] for t in items]
        counts = {r["task_id"]: r["n"] for r in db.q(f"SELECT task_id, COUNT(*) n FROM task_projects WHERE task_id IN ({marks}) GROUP BY task_id", ids)}
        targets = db.q(f"SELECT id, task_id, label, run_state, run_msg, run_mode, sql_done FROM targets WHERE task_id IN ({marks}) ORDER BY id", ids)
        sql_counts = {r["task_id"]: r["n"] for r in db.q(f"SELECT task_id, COUNT(*) n FROM task_sqls WHERE task_id IN ({marks}) GROUP BY task_id", ids)}
        stats = {}
        if targets:
            tm = ",".join("?" * len(targets))
            for r in db.q(
                # Each bar counts only what that step applies to: a project with no dev branch needs no merge,
                # a pure dependency (no_deploy) is never published.
                f"""SELECT tp.target_id, COUNT(*) total,
                           SUM(tp.merge_state != 'no_source') merge_total,
                           SUM(tp.merge_state IN ('done','nochange')) merged,
                           SUM(p.no_deploy = 0) build_total,
                           SUM(tp.build_state='success' AND p.no_deploy = 0) built
                    FROM target_projects tp JOIN projects p ON p.id = tp.project_id
                    WHERE tp.enabled=1 AND tp.target_id IN ({tm}) GROUP BY tp.target_id""",
                [g["id"] for g in targets],
            ):
                stats[r["target_id"]] = r
        by_task = {}
        for g in targets:
            s = stats.get(g["id"], {})
            by_task.setdefault(g["task_id"], []).append(
                {
                    "id": g["id"],
                    "label": g["label"],
                    "run_state": g["run_state"],
                    "run_msg": g["run_msg"],
                    "run_mode": g["run_mode"],
                    "sql_done": g["sql_done"],
                    "total": s.get("total", 0),
                    "merge_total": s.get("merge_total") or 0,
                    "merged": s.get("merged") or 0,
                    "build_total": s.get("build_total") or 0,
                    "built": s.get("built") or 0,
                }
            )
        for t in items:
            t["project_count"] = counts.get(t["id"], 0)
            t["sql_count"] = sql_counts.get(t["id"], 0)
            t["targets"] = by_task.get(t["id"], [])
    branches = {
        "targets": [
            r["b"]
            for r in db.q(
                "SELECT DISTINCT g.target_branch b FROM targets g JOIN tasks t ON t.id=g.task_id "
                "WHERE t.archived=? AND g.target_branch<>'' ORDER BY b",
                (archived,),
            )
        ],
        "sources": [
            r["b"]
            for r in db.q(
                "SELECT DISTINCT source_branch b FROM tasks WHERE archived=? AND source_branch<>'' ORDER BY b",
                (archived,),
            )
        ],
    }
    return {"items": items, "total": total, "branches": branches}

@app.post("/api/tasks")
def create_task(t: TaskIn):
    tid = db.run(
        "INSERT INTO tasks(req_no,req_name,source_branch,design_url) VALUES(?,?,?,?)",
        (t.req_no.strip(), t.req_name.strip(), clean_branch(t.source_branch), (t.design_url or "").strip()),
    )
    _sync_projects(tid, t.project_ids or [])
    return {"id": tid}


def _target_out(g, layout=None):
    rows = runner.rows_of(g["id"])
    on = [r for r in rows if r["enabled"]]
    names = {r["project_id"]: r["name"] for r in on}
    pre = blocks.prereqs_for(on, layout)
    pos = blocks.positions(layout)
    base = db.get_settings().get("jenkins_url", "")
    for r in rows:
        eff = r["ptype"] or rules.detect_type(r["name"])
        r["eff_branch"] = runner.eff_branch(g, r)
        r["type_label"] = rules.type_label(eff)
        r["rank"] = rules.type_rank(eff)
        r["wait_for"] = sorted(names[i] for i in pre.get(r["project_id"], ())) if r["enabled"] else []
        r["block"] = pos[r["project_id"]][1] if r["project_id"] in pos else ""
        r["build_url"] = localize(r["build_url"], base)
    rows.sort(key=lambda r: pos[r["project_id"]][0] if r["project_id"] in pos else -1)  # 列表按合并先后排：立即合并的在前，再按顺序块（同块保持原顺序）
    g["rows"] = rows
    g["running"] = g["id"] in runner.RUNNERS
    rn = runner.RUNNERS.get(g["id"])
    g["auto_deploy"] = bool(rn and rn.mode in ("deploy", "all"))  # this run deploys by itself
    return g


@app.get("/api/tasks/{tid}")
def get_task(tid: int):
    t = db.q1("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t:
        raise HTTPException(404, "任务不存在")
    t["project_ids"] = [r["project_id"] for r in db.q("SELECT project_id FROM task_projects WHERE task_id=? ORDER BY ord", (tid,))]
    layout = blocks.task_layout(t)
    t["merge_custom"] = layout is not None  # true: this task has its own merge order
    t["targets"] = [_target_out(g, layout) for g in db.q("SELECT * FROM targets WHERE task_id=? ORDER BY id", (tid,))]
    t["sqls"] = _sqls_out(tid)
    t["design_link"] = page_link(t["design_url"], db.get_settings()["confluence_url"])
    return t


@app.get("/api/tasks/{tid}/merge_order")
def get_merge_order(tid: int):
    """The order this task merges in. Not custom yet: the global order, cut down to this task's projects (a start for editing)."""
    t = db.q1("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t:
        raise HTTPException(404, "任务不存在")
    ids = [r["project_id"] for r in db.q("SELECT project_id FROM task_projects WHERE task_id=? ORDER BY ord", (tid,))]
    layout = blocks.task_layout(t)
    custom = layout is not None
    base = layout if custom else blocks.load()
    own = set(ids)
    out = [{"name": b["name"], "project_ids": [p for p in b["project_ids"] if p in own]} for b in base]
    if not custom:
        out = [b for b in out if b["project_ids"]]  # global blocks with none of this task's projects are just noise here
    return {"custom": custom, "blocks": out, "project_ids": ids}


@app.put("/api/tasks/{tid}/merge_order")
def put_merge_order(tid: int, b: BlocksIn):
    if not db.q1("SELECT id FROM tasks WHERE id=?", (tid,)):
        raise HTTPException(404, "任务不存在")
    return {"custom": True, "blocks": blocks.save_task(tid, [x.model_dump() for x in b.blocks])}


@app.delete("/api/tasks/{tid}/merge_order")
def reset_merge_order(tid: int):
    """Follow the global merge order again."""
    blocks.clear_task(tid)
    return {"custom": False}


@app.put("/api/tasks/{tid}")
def edit_task(tid: int, t: TaskIn):
    db.run(
        "UPDATE tasks SET req_no=?, req_name=?, source_branch=? WHERE id=?",
        (t.req_no.strip(), t.req_name.strip(), clean_branch(t.source_branch), tid),
    )
    if t.design_url is not None:
        db.run("UPDATE tasks SET design_url=? WHERE id=?", (t.design_url.strip(), tid))
    if t.project_ids is not None:
        _sync_projects(tid, t.project_ids)
    return {"ok": True}


class OrderIn(BaseModel):
    project_ids: list[int]


@app.put("/api/tasks/{tid}/order")
def set_order(tid: int, o: OrderIn):
    for n, pid in enumerate(o.project_ids):
        db.run("UPDATE task_projects SET ord=? WHERE task_id=? AND project_id=?", (n, tid, pid))
    return {"ok": True}


@app.post("/api/tasks/{tid}/archive")
def archive_task(tid: int, archived: int = 1):
    db.run("UPDATE tasks SET archived=? WHERE id=?", (archived, tid))
    return {"ok": True}


@app.delete("/api/tasks/{tid}")
def del_task(tid: int):
    for g in db.q("SELECT id FROM targets WHERE task_id=?", (tid,)):
        if g["id"] in runner.RUNNERS:
            raise HTTPException(400, "任务正在运行，先停止")
        _drop_target(g["id"])
    db.run("DELETE FROM task_projects WHERE task_id=?", (tid,))
    db.run("DELETE FROM task_sqls WHERE task_id=?", (tid,))
    db.run("DELETE FROM tasks WHERE id=?", (tid,))
    return {"ok": True}


# ---------------------------------------------------------------- SQL to run after the release
def _sqls_out(tid):
    rows = db.q("SELECT id, kind, label, db, tbl, sql FROM task_sqls WHERE task_id=? ORDER BY ord, id", (tid,))
    for r in rows:
        r["plain"] = sqlx.strip_comments(r["sql"]) if r["kind"] == "ddl" else r["sql"]  # same statement without COMMENT clauses
    return rows


def _store_sqls(tid, found, title=""):
    """Replace the task's SQL. If the content changed, every environment goes back to "not run yet"."""
    sts = found["statements"]
    new_hash = sqlx.digest(sts)
    old = db.q1("SELECT sql_hash FROM tasks WHERE id=?", (tid,))["sql_hash"]
    changed = new_hash != old
    db.run("DELETE FROM task_sqls WHERE task_id=?", (tid,))
    for n, s in enumerate(sts):
        db.run(
            "INSERT INTO task_sqls(task_id,ord,kind,label,db,tbl,sql) VALUES(?,?,?,?,?,?,?)",
            (tid, n, s["kind"], s["label"], s["db"], s["table"], s["sql"]),
        )
    skipped = "\n".join(dict.fromkeys(found["skipped"]))
    db.run(
        "UPDATE tasks SET sql_hash=?, sql_title=?, sql_skipped=?, sql_fetched_at=datetime('now','localtime') WHERE id=?",
        (new_hash, title, skipped[:1000], tid),
    )
    if changed and old:
        db.run("UPDATE targets SET sql_done=0 WHERE task_id=?", (tid,))
    return {"count": len(sts), "ddl": sum(s["kind"] == "ddl" for s in sts), "dml": sum(s["kind"] == "dml" for s in sts),
            "skipped": found["skipped"][:10], "changed": bool(changed and old), "title": title}


def _known_dbs():
    """A database is usually named like its project, so project names (and GitLab path ends) identify it in a document."""
    names = set()
    for p in db.q("SELECT name, gitlab_path FROM projects"):
        names.add(p["name"])
        names.add(p["gitlab_path"].rsplit("/", 1)[-1])
    return names


class SqlFetchIn(BaseModel):
    url: str | None = None


@app.post("/api/tasks/{tid}/sql/fetch")
def fetch_sql(tid: int, b: SqlFetchIn):
    """Read the design document from Confluence and keep its table-structure, INSERT and UPDATE statements."""
    t = db.q1("SELECT * FROM tasks WHERE id=?", (tid,))
    if not t:
        raise HTTPException(404, "任务不存在")
    url = (b.url if b.url is not None else t["design_url"]).strip()
    if not url:
        raise HTTPException(400, "先在任务里填设计文档页面 ID")
    if url != t["design_url"]:
        db.run("UPDATE tasks SET design_url=? WHERE id=?", (url, tid))
    page = Confluence().page(url)
    found = sqlx.extract(page["body"], is_html=True, known=_known_dbs())
    return _store_sqls(tid, found, page["title"])


class SqlPasteIn(BaseModel):
    text: str


@app.post("/api/tasks/{tid}/sql/paste")
def paste_sql(tid: int, b: SqlPasteIn):
    """Same extraction from text the user pasted (when Confluence cannot be reached)."""
    found = sqlx.extract(b.text, known=_known_dbs())
    if not found["statements"]:
        raise HTTPException(400, "没有找到表结构、INSERT 或 UPDATE 语句")
    return _store_sqls(tid, found, "手动粘贴")


@app.delete("/api/tasks/{tid}/sql/{sid}")
def delete_sql(tid: int, sid: int):
    db.run("DELETE FROM task_sqls WHERE id=? AND task_id=?", (sid, tid))
    return {"ok": True}


@app.delete("/api/tasks/{tid}/sql")
def clear_sql(tid: int):
    db.run("DELETE FROM task_sqls WHERE task_id=?", (tid,))
    db.run("UPDATE tasks SET sql_hash='', sql_title='', sql_skipped='', sql_fetched_at='' WHERE id=?", (tid,))
    return {"ok": True}


class SqlDoneIn(BaseModel):
    done: bool


@app.put("/api/targets/{gid}/sql_done")
def set_sql_done(gid: int, b: SqlDoneIn):
    db.run("UPDATE targets SET sql_done=? WHERE id=?", (int(b.done), gid))
    return {"ok": True}


# ---------------------------------------------------------------- targets
class TargetIn(BaseModel):
    env_id: int | None = None
    label: str = ""
    target_branch: str = ""
    jenkins_env: str = ""
    auto_merge: bool | None = None
    assignee_id: int | None = None
    assignee_name: str = ""


@app.post("/api/tasks/{tid}/targets")
def add_target(tid: int, b: TargetIn):
    label, branch, jenv, auto = b.label, b.target_branch, b.jenkins_env, b.auto_merge
    if b.env_id:
        e = db.q1("SELECT * FROM envs WHERE id=?", (b.env_id,))
        if not e:
            raise HTTPException(404, "环境不存在")
        label = label or e["label"]
        branch = branch or rules.render_branch(e["target_branch"])
        jenv = jenv or e["jenkins_env"]
        auto = bool(e["auto_merge"]) if auto is None else auto
    if not (branch and jenv):
        raise HTTPException(400, "目标分支和发布环境必填")
    gid = db.run(
        "INSERT INTO targets(task_id,label,target_branch,jenkins_env,auto_merge,assignee_id,assignee_name) VALUES(?,?,?,?,?,?,?)",
        (tid, label or branch, branch, jenv, int(auto if auto is not None else True), b.assignee_id, b.assignee_name),
    )
    for r in db.q("SELECT project_id FROM task_projects WHERE task_id=?", (tid,)):
        db.run("INSERT INTO target_projects(target_id,project_id) VALUES(?,?)", (gid, r["project_id"]))
    return {"id": gid}


@app.put("/api/targets/{gid}")
def edit_target(gid: int, b: TargetIn):
    _must_idle(gid)
    db.run(
        "UPDATE targets SET label=?, target_branch=?, jenkins_env=?, auto_merge=?, assignee_id=?, assignee_name=? WHERE id=?",
        (b.label, b.target_branch.strip(), b.jenkins_env.strip(), int(bool(b.auto_merge)), b.assignee_id, b.assignee_name, gid),
    )
    return {"ok": True}


def _drop_target(gid):
    db.run("DELETE FROM target_projects WHERE target_id=?", (gid,))
    db.run("DELETE FROM logs WHERE target_id=?", (gid,))
    db.run("DELETE FROM targets WHERE id=?", (gid,))


@app.delete("/api/targets/{gid}")
def del_target(gid: int):
    _must_idle(gid)
    _drop_target(gid)
    return {"ok": True}


def _must_idle(gid):
    if gid in runner.RUNNERS:
        raise HTTPException(400, "正在运行，先停止")


class EnabledIn(BaseModel):
    enabled: bool


@app.put("/api/targets/{gid}/projects/{pid}")
def set_enabled(gid: int, pid: int, b: EnabledIn):
    db.run("UPDATE target_projects SET enabled=? WHERE target_id=? AND project_id=?", (int(b.enabled), gid, pid))
    return {"ok": True}


# everything a run writes on a row; the user's own choices (enabled, branch) stay
_ROW_RESET = (
    "UPDATE target_projects SET merge_state='todo', merge_msg='', mr_iid=NULL, mr_url='', merge_sha='', "
    "ci_state='', ci_url='', needs_deploy=0, build_state='todo', build_msg='', build_no=NULL, build_url='', artifact='' "
    "WHERE target_id=?"
)


def _reset_banner(gid):
    db.run("UPDATE targets SET run_state='idle', run_msg='', run_mode='' WHERE id=?", (gid,))


@app.post("/api/targets/{gid}/projects/{pid}/reset")
def reset_row(gid: int, pid: int):
    _must_idle(gid)
    db.run(_ROW_RESET + " AND project_id=?", (gid, pid))
    _reset_banner(gid)
    return {"ok": True}


@app.post("/api/targets/{gid}/reset")
def reset_target(gid: int):
    _must_idle(gid)
    db.run(_ROW_RESET, (gid,))
    _reset_banner(gid)
    return {"ok": True}


@app.post("/api/targets/{gid}/preflight")
def preflight(gid: int):
    _must_idle(gid)
    return runner.preflight_all(gid)


@app.get("/api/targets/{gid}/projects/{pid}/branches")
def project_branches(gid: int, pid: int, q: str = ""):
    """Branches of one project in GitLab, for picking another target branch when the default one is missing."""
    p = db.q1("SELECT gitlab_path FROM projects WHERE id=?", (pid,))
    if not p:
        raise HTTPException(404, "工程不存在")
    return {"items": GitLab().branches(p["gitlab_path"], q.strip())}


class RowBranchIn(BaseModel):
    branch: str = ""  # '' = go back to the target's own branch


@app.put("/api/targets/{gid}/projects/{pid}/branch")
def set_row_branch(gid: int, pid: int, b: RowBranchIn):
    """Merge and deploy this one project against another branch than the target's. Checked in GitLab first."""
    _must_idle(gid)
    g = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    row = next((r for r in runner.rows_of(gid) if r["project_id"] == pid), None)
    if not g or not row:
        raise HTTPException(404, "工程不存在")
    br = clean_branch(b.branch)
    if br == g["target_branch"]:
        br = ""
    gl = GitLab()
    if br and not gl.branch(row["gitlab_path"], br):
        raise HTTPException(400, f"分支 {br} 不存在")
    db.run("UPDATE target_projects SET branch=? WHERE target_id=? AND project_id=?", (br, gid, pid))
    row["branch"] = br
    task = db.q1("SELECT * FROM tasks WHERE id=?", (g["task_id"],))
    try:
        res = runner.preflight_row(gl, task, g, row)
    except GitLabError:
        res = {"state": "todo", "msg": ""}
    db.run(
        "UPDATE target_projects SET merge_state=?, merge_msg=? WHERE target_id=? AND project_id=?",
        (res["state"], res["msg"], gid, pid),
    )
    return {"ok": True, "branch": br, "state": res["state"]}


class BranchIn(BaseModel):
    project_id: int


@app.post("/api/targets/{gid}/create_branch")
def create_branch(gid: int, b: BranchIn):
    g = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    p = db.q1("SELECT * FROM projects WHERE id=?", (b.project_id,))
    gl = GitLab()
    info = gl.project(p["gitlab_path"])
    if not info:
        raise HTTPException(404, "GitLab 上找不到这个工程")
    ref = info.get("default_branch") or "master"
    tp = db.q1("SELECT branch FROM target_projects WHERE target_id=? AND project_id=?", (gid, b.project_id)) or {}
    try:
        gl.create_branch(p["gitlab_path"], runner.eff_branch(g, tp), ref)
    except GitLabError as e:
        if e.status in (401, 403):
            raise HTTPException(403, "没有权限创建分支，请通知有权限的人")
        raise
    db.run(
        "UPDATE target_projects SET merge_state='todo', merge_msg='分支已创建' WHERE target_id=? AND project_id=?",
        (gid, b.project_id),
    )
    return {"ok": True, "from": ref}


class RunIn(BaseModel):
    mode: str = "all"  # merge | deploy | all
    project_ids: list[int] | None = None
    extra_deploy: list[int] | None = None  # mode "all": also deploy these, although they have no new commits
    all_at_once: bool = False  # create and merge every project at once, ignoring the merge blocks


@app.post("/api/targets/{gid}/run")
def run_target(gid: int, b: RunIn):
    g = db.q1("SELECT * FROM targets WHERE id=?", (gid,))
    if not g:
        raise HTTPException(404, "目标不存在")
    t = db.q1("SELECT * FROM tasks WHERE id=?", (g["task_id"],))
    if b.mode not in ("merge", "deploy", "all"):
        raise HTTPException(400, "mode 不对")
    if b.mode != "deploy" and not t["source_branch"]:
        raise HTTPException(400, "任务还没有填开发分支")
    if b.mode == "deploy" and gid in runner.RUNNERS:
        # a merge is still waiting for CI: the merged projects can be deployed right now
        try:
            r = runner.RUNNERS.get(gid)
            n = r.deploy_extra(b.project_ids or []) if r else 0
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "started": n}
    try:
        runner.start(gid, b.mode, b.project_ids, b.extra_deploy, b.all_at_once)
    except RuntimeError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/targets/{gid}/close_mrs")
def close_mrs(gid: int):
    return runner.close_mrs(gid)


@app.post("/api/targets/{gid}/projects/{pid}/close_mr")
def close_mr(gid: int, pid: int):
    return runner.close_mrs(gid, [pid])


@app.post("/api/targets/{gid}/stop")
def stop_target(gid: int, abort_jenkins: int = 0):
    return runner.stop(gid, bool(abort_jenkins))


@app.post("/api/targets/{gid}/projects/{pid}/cancel_build")
def cancel_build(gid: int, pid: int):
    return {"ok": runner.cancel_build(gid, pid)}


@app.post("/api/shutdown")
def shutdown():
    """Stop all runs and exit the service process."""
    import os
    import threading

    for gid in list(runner.RUNNERS):
        runner.stop(gid)
    threading.Timer(0.8, lambda: os._exit(0)).start()
    return {"ok": True}


@app.get("/api/targets/{gid}/logs")
def logs(gid: int, after: int = 0):
    return db.q("SELECT * FROM logs WHERE target_id=? AND id>? ORDER BY id DESC LIMIT 300", (gid, after))[::-1]


# ---------------------------------------------------------------- static
@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


