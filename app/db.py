import json
import os
import sqlite3
import threading
from pathlib import Path

_OLD_PATH = Path(__file__).resolve().parent.parent / "data" / "ship.db"
# Kept outside the project folder so that cleaning or re-copying the code never touches user data.
DB_PATH = Path(os.environ.get("SHIP_DB") or Path.home() / ".ship-assistant" / "ship.db")


def _prepare_files():
    """One-time move from the old in-project location, plus one backup per day (last 7 kept)."""
    import shutil
    from datetime import date

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not DB_PATH.exists() and not os.environ.get("SHIP_DB") and _OLD_PATH.exists():
        shutil.copy2(_OLD_PATH, DB_PATH)
    if DB_PATH.exists():
        bdir = DB_PATH.parent / "backups"
        bdir.mkdir(exist_ok=True)
        today = bdir / f"ship-{date.today():%Y%m%d}.db"
        if not today.exists():
            shutil.copy2(DB_PATH, today)
        for old in sorted(bdir.glob("ship-*.db"))[:-7]:
            old.unlink()
_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  gitlab_path TEXT NOT NULL UNIQUE,
  jenkins_job TEXT NOT NULL DEFAULT '',
  type TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS envs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  label TEXT NOT NULL,
  target_branch TEXT NOT NULL,
  jenkins_env TEXT NOT NULL,
  auto_merge INTEGER NOT NULL DEFAULT 1,
  sort INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  req_no TEXT NOT NULL DEFAULT '',
  req_name TEXT NOT NULL DEFAULT '',
  source_branch TEXT NOT NULL DEFAULT '',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS task_projects (
  task_id INTEGER NOT NULL,
  project_id INTEGER NOT NULL,
  ord INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (task_id, project_id)
);
CREATE TABLE IF NOT EXISTS targets (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL,
  label TEXT NOT NULL DEFAULT '',
  target_branch TEXT NOT NULL,
  jenkins_env TEXT NOT NULL,
  auto_merge INTEGER NOT NULL DEFAULT 1,
  assignee_id INTEGER,
  assignee_name TEXT NOT NULL DEFAULT '',
  run_state TEXT NOT NULL DEFAULT 'idle',
  run_msg TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS target_projects (
  target_id INTEGER NOT NULL,
  project_id INTEGER NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  merge_state TEXT NOT NULL DEFAULT 'todo',
  merge_msg TEXT NOT NULL DEFAULT '',
  mr_iid INTEGER,
  mr_url TEXT NOT NULL DEFAULT '',
  merge_sha TEXT NOT NULL DEFAULT '',
  ci_state TEXT NOT NULL DEFAULT '',
  ci_url TEXT NOT NULL DEFAULT '',
  needs_deploy INTEGER NOT NULL DEFAULT 0,
  build_state TEXT NOT NULL DEFAULT 'todo',
  build_msg TEXT NOT NULL DEFAULT '',
  build_no INTEGER,
  build_url TEXT NOT NULL DEFAULT '',
  artifact TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (target_id, project_id)
);
CREATE TABLE IF NOT EXISTS merge_blocks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  ord INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS block_projects (
  project_id INTEGER PRIMARY KEY,
  block_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_tasks_arch ON tasks(archived, id);
CREATE INDEX IF NOT EXISTS ix_targets_task ON targets(task_id);
CREATE INDEX IF NOT EXISTS ix_tp_target ON target_projects(target_id);
CREATE INDEX IF NOT EXISTS ix_kp_task ON task_projects(task_id);
CREATE TABLE IF NOT EXISTS logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  target_id INTEGER NOT NULL,
  ts TEXT DEFAULT CURRENT_TIMESTAMP,
  level TEXT NOT NULL DEFAULT 'info',
  msg TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_logs_target ON logs(target_id, id);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  kind TEXT NOT NULL DEFAULT 'done',
  mode TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  brief TEXT NOT NULL DEFAULT '',
  task_id INTEGER,
  target_id INTEGER,
  detail TEXT NOT NULL DEFAULT '{}',
  is_read INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS task_sqls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL,
  ord INTEGER NOT NULL DEFAULT 0,
  kind TEXT NOT NULL,
  label TEXT NOT NULL DEFAULT '',
  sql TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sqls_task ON task_sqls(task_id, ord);
"""

# columns added after the first release: (table, column, definition)
MIGRATIONS = [
    ("projects", "no_deploy", "INTEGER NOT NULL DEFAULT 0"),
    ("targets", "run_mode", "TEXT NOT NULL DEFAULT ''"),  # merge | deploy | all: what the last run did
    ("tasks", "design_url", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "merge_order", "TEXT NOT NULL DEFAULT ''"),  # this task's own merge order (JSON); '' = follow the global one
    ("tasks", "sql_title", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "sql_fetched_at", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "sql_hash", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "sql_skipped", "TEXT NOT NULL DEFAULT ''"),
    ("targets", "sql_done", "INTEGER NOT NULL DEFAULT 0"),
    ("target_projects", "branch", "TEXT NOT NULL DEFAULT ''"),  # this project's own target branch; '' = the target's branch
    ("task_sqls", "db", "TEXT NOT NULL DEFAULT ''"),
    ("task_sqls", "tbl", "TEXT NOT NULL DEFAULT ''"),
]

DEFAULT_SETTINGS = {
    "gitlab_url": "",
    "gitlab_token": "",
    "jenkins_url": "",
    "jenkins_user": "",
    "jenkins_token": "",
    "gitlab_groups": "",  # one group path per line; projects under them are synced into the list
    "gitlab_group_filter": "",  # only sync projects whose name contains this text
    "jenkins_job_template": "k8s-compile-uat-{name}",
    "jenkins_branch_param": "branch",
    "jenkins_env_param": "",  # empty: the env name itself is a boolean param (uat5=true)
    "jenkins_extra_params": "{}",
    "confluence_url": "",  # Cloud: https://xxx.atlassian.net/wiki ; Server: https://wiki.example.com
    "confluence_user": "",  # empty = personal access token (Server/Data Center); email for Cloud
    "confluence_token": "",
    "artifact_regex": "",
    "verify_ssl": "0",
    "notify_mode": "system",  # when a merge/deploy run ends: system (desktop) | browser (page) | off
}


def conn():
    c = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    c.row_factory = sqlite3.Row
    return c


_c = None


def db():
    global _c
    if _c is None:
        _prepare_files()
        _c = conn()
        _c.executescript(SCHEMA)
        for table, col, ddl in MIGRATIONS:
            if col not in [r[1] for r in _c.execute(f"PRAGMA table_info({table})")]:
                _c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
        _c.commit()
        if _c.execute("SELECT COUNT(*) FROM envs").fetchone()[0] == 0:
            _c.executemany(
                "INSERT INTO envs(label,target_branch,jenkins_env,auto_merge,sort) VALUES(?,?,?,?,?)",
                [
                    ("测试环境", "uat", "uat5", 1, 0),
                    ("上线环境", "release-v{YYYY}.{MM}.{DD}", "uat3", 0, 1),
                ],
            )
            _c.commit()
        # early guesses saved by older versions -> real defaults
        _c.execute("UPDATE settings SET v='branch' WHERE k='jenkins_branch_param' AND v='BRANCH'")
        _c.execute("UPDATE settings SET v='' WHERE k='jenkins_env_param' AND v='ENV'")
        _c.execute("UPDATE projects SET type='' WHERE type='third'")  # the 第三方集成 group was removed
        _c.commit()
        # a restart kills runner threads: mark leftovers as interrupted
        _c.execute("UPDATE targets SET run_state='idle', run_msg='服务重启，已中断，请继续' WHERE run_state='running'")
        _c.commit()
    return _c


def q(sql, args=()):
    with _lock:
        return [dict(r) for r in db().execute(sql, args).fetchall()]


def q1(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def run(sql, args=()):
    with _lock:
        cur = db().execute(sql, args)
        db().commit()
        return cur.lastrowid


def get_settings() -> dict:
    s = dict(DEFAULT_SETTINGS)
    for r in q("SELECT k,v FROM settings"):
        s[r["k"]] = r["v"]
    return s


def save_settings(d: dict):
    with _lock:
        for k, v in d.items():
            if k in DEFAULT_SETTINGS:
                db().execute(
                    "INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                    (k, str(v)),
                )
        db().commit()


def extra_params() -> dict:
    try:
        v = json.loads(get_settings().get("jenkins_extra_params") or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}
