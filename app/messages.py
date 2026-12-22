"""Message log: one record per merge/deploy run that ended by itself (done or aborted)."""
import json
import time

from . import db

KEEP = 500  # newest records kept


def add(kind, mode, title, brief, task_id, target_id, detail):
    mid = db.run(
        "INSERT INTO messages(kind,mode,title,brief,task_id,target_id,detail) VALUES(?,?,?,?,?,?,?)",
        (kind, mode, title, brief, task_id, target_id, json.dumps(detail, ensure_ascii=False)),
    )
    db.run("DELETE FROM messages WHERE id <= ?", (mid - KEEP,))
    return mid


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def project_rows(rows):
    """What each ticked project did in this run, for the detail view."""
    return [
        {
            "name": r["name"],
            "no_deploy": bool(r["no_deploy"]),
            "merge_state": r["merge_state"],
            "merge_msg": r["merge_msg"],
            "mr_url": r["mr_url"],
            "build_state": r["build_state"],
            "build_msg": r["build_msg"],
            "build_no": r["build_no"],
            "build_url": r["build_url"],
            "artifact": r["artifact"],
        }
        for r in rows
    ]


def brief_of(ok, mode, msg, projects):
    if not ok:
        return " ".join(str(msg or "").split())[:80]
    merged = sum(1 for p in projects if p["merge_state"] == "done")
    built = sum(1 for p in projects if p["build_state"] == "success")
    parts = []
    if mode in ("merge", "all"):
        parts.append(f"合并 {merged} 个")
    if mode in ("deploy", "all"):
        parts.append(f"发布 {built} 个")
    text = "，".join(parts)
    # a run that did nothing says so (final_msg), e.g. "没有需要发布的工程…"
    if not merged and not built and msg:
        return " ".join(str(msg).split())[:80]
    return text or str(msg or "")
