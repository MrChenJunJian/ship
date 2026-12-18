"""Merge-order blocks. Blocks are merged one after another (top to bottom): every project of a block is merged
together, and the next block starts only when the whole block is merged and its target-branch CI passed.
A project that is in no block is merged immediately and nobody waits for it."""
import json

from . import db


def load() -> list[dict]:
    """[{name, project_ids}] in merge order."""
    bs = db.q("SELECT id, name FROM merge_blocks ORDER BY ord, id")
    ps = db.q("SELECT block_id, project_id FROM block_projects ORDER BY rowid")
    by: dict[int, list[int]] = {}
    for p in ps:
        by.setdefault(p["block_id"], []).append(p["project_id"])
    return [{"name": b["name"], "project_ids": by.get(b["id"], [])} for b in bs]


def save(blocks: list[dict]) -> list[dict]:
    """Replace the whole layout. A project can be in one block only (the first one wins); unknown projects are dropped."""
    known = {r["id"] for r in db.q("SELECT id FROM projects")}
    seen: set[int] = set()
    with db._lock:
        c = db.db()
        c.execute("DELETE FROM block_projects")
        c.execute("DELETE FROM merge_blocks")
        for n, b in enumerate(blocks):
            bid = c.execute("INSERT INTO merge_blocks(name, ord) VALUES(?,?)", ((b.get("name") or "").strip() or f"顺序块 {n + 1}", n)).lastrowid
            for pid in b.get("project_ids") or []:
                if pid in known and pid not in seen:
                    seen.add(pid)
                    c.execute("INSERT INTO block_projects(project_id, block_id) VALUES(?,?)", (pid, bid))
        c.commit()
    return load()


def task_layout(task) -> list[dict] | None:
    """The merge order set on one task, or None when the task follows the global one.
    An empty list is a real setting: "this task merges everything at once"."""
    raw = (task or {}).get("merge_order") or ""
    if not raw:
        return None
    try:
        out = json.loads(raw)
    except ValueError:
        return None
    return out if isinstance(out, list) else None


def layout_of_task(tid: int) -> list[dict] | None:
    return task_layout(db.q1("SELECT merge_order FROM tasks WHERE id=?", (tid,)))


def save_task(tid: int, blocks: list[dict]) -> list[dict]:
    """Keep a merge order for this task only. Only the task's own projects count; a project is in one block only."""
    known = {r["project_id"] for r in db.q("SELECT project_id FROM task_projects WHERE task_id=?", (tid,))}
    seen: set[int] = set()
    out = []
    for n, b in enumerate(blocks):
        ids = []
        for pid in b.get("project_ids") or []:
            if pid in known and pid not in seen:
                seen.add(pid)
                ids.append(pid)
        out.append({"name": (b.get("name") or "").strip() or f"顺序块 {n + 1}", "project_ids": ids})
    db.run("UPDATE tasks SET merge_order=? WHERE id=?", (json.dumps(out, ensure_ascii=False), tid))
    return out


def clear_task(tid: int) -> None:
    """Back to the global merge order."""
    db.run("UPDATE tasks SET merge_order='' WHERE id=?", (tid,))


def positions(layout: list[dict] | None = None) -> dict[int, tuple[int, str]]:
    """project id -> (block index, block number as text). `layout` is a task's own order; None = the global one."""
    layout = load() if layout is None else layout
    # 块没有名字，只有位置：这里的「名字」就是第几块（"1"、"2"…）
    return {pid: (n, str(n + 1)) for n, b in enumerate(layout) for pid in b["project_ids"]}


def prereqs_for(rows, layout: list[dict] | None = None) -> dict[int, set[int]]:
    """For each row: the rows (of `rows`) that must be merged first = all rows in earlier blocks.
    Rows in no block wait for nobody."""
    pos = positions(layout)
    ids = {r["project_id"] for r in rows}
    return {i: ({j for j in ids if j in pos and pos[j][0] < pos[i][0]} if i in pos else set()) for i in ids}


def topo(order: list[int], pre: dict[int, set[int]]) -> list[int]:
    """`order` sorted so that every project comes after its prerequisites (stable)."""
    out, left = [], list(order)
    while left:
        nxt = next((i for i in left if not (pre[i] - set(out))), left[0])
        out.append(nxt)
        left.remove(nxt)
    return out
