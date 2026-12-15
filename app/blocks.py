"""Merge-order blocks. Blocks are merged one after another (top to bottom): every project of a block is merged
together, and the next block starts only when the whole block is merged and its target-branch CI passed.
A project that is in no block is merged immediately and nobody waits for it."""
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


def positions() -> dict[int, tuple[int, str]]:
    """project id -> (block index, block name)"""
    return {pid: (n, b["name"]) for n, b in enumerate(load()) for pid in b["project_ids"]}


def prereqs_for(rows) -> dict[int, set[int]]:
    """For each row: the rows (of `rows`) that must be merged first = all rows in earlier blocks.
    Rows in no block wait for nobody."""
    pos = positions()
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
