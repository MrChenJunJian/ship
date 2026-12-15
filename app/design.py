"""Read a task out of a Confluence design document: title -> requirement no. + name, the section
"涉及工程" at the bottom -> development branch + projects."""
import re
from collections import Counter

from .sqlx import html_to_text

HEADING = "涉及工程"
_SPLIT = re.compile(r"[\s,，;；、|`'\"()（）\[\]【】{}<>:：*]+")
_NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)+")
_DEV_PREFIX = re.compile(r"(?:feature|feat|hotfix|bugfix|fix|dev|refactor)[/_-][\w./\-]*", re.I)
_LABEL = re.compile(r"(?:开发分支|源分支|分支名称|分支名|分支|branch)[ \t]*[：:]?[ \t]*[`'\"]?([A-Za-z0-9][\w./\-]*)", re.I)


def parse_title(title: str):
    """'【13681】模型图标与标签' -> ('13681', '模型图标与标签'). Other shapes: 'REQ-12 xxx', '13681-xxx', or no number."""
    t = (title or "").strip()
    m = re.match(r"^[【\[(（]\s*([^】\])）]+?)\s*[】\])）]\s*[-_:：]?\s*(.*)$", t)
    if m:
        no, name = m.group(1).strip(), m.group(2).strip()
        return (no, name) if name else ("", no)
    m = re.match(r"^([A-Za-z]+-?\d+|\d{3,})\s*[-_:：.、\s]\s*(.+)$", t)
    if m:
        return m.group(1), m.group(2).strip()
    return "", t


def _section(text: str) -> str | None:
    """The text after the "涉及工程" heading nearest the bottom (a short line, not a sentence)."""
    best = -1
    pos = 0
    for line in text.split("\n"):
        if HEADING in line and len(line.strip()) <= 24:
            best = pos + line.index(HEADING) + len(HEADING)
        pos += len(line) + 1
    if best < 0:
        best = text.rfind(HEADING)
        if best < 0:
            return None
        best += len(HEADING)
    return text[best:]


def _branches(section: str, project_paths: set) -> list:
    """Branch names in the section, best guess first: labelled ones, then feature/xxx style, then any a/b token."""
    def ok(b):
        b = b.strip(".,，;；、")
        return b and not b.startswith(("http", "//")) and b.lower() not in project_paths and not b.startswith("-")

    labelled = [m.group(1) for m in _LABEL.finditer(section)]
    labelled = [b for b in labelled if ok(b) and not re.fullmatch(r"[\u4e00-\u9fff]+", b)]
    if labelled:
        return list(dict.fromkeys(labelled))
    toks = [t for t in _SPLIT.split(section) if t]
    dev = [t for t in toks if _DEV_PREFIX.fullmatch(t) and ok(t)]
    if dev:
        return [b for b, _ in Counter(dev).most_common()]
    slash = [t for t in toks if "/" in t and re.fullmatch(r"[\w.\-]+(?:/[\w.\-]+)+", t) and ok(t)]
    return [b for b, _ in Counter(slash).most_common()]


_NONE = {"", "-", "--", "—", "–", "无", "/", "n/a", "无分支", "不涉及"}


def _table(section: str):
    """The first table of the section as a list of rows (list of cell texts), header first, separator row dropped.
    Stops at the first text line after the table, so a later table (e.g. project progress) is not read."""
    rows, started = [], False
    for line in section.split("\n"):
        s = line.strip()
        if s.startswith("|"):
            started = True
            cells = [c.strip().strip("`*") for c in s.strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            if any(cells):
                rows.append(cells)
        elif started and s:
            break
    return rows if len(rows) >= 2 else []


def _col(header: list, *keys) -> int:
    for i, h in enumerate(header):
        if any(k in h for k in keys):
            return i
    return -1


def _from_table(out: dict, rows: list, projects: list, section: str = ""):
    """Table columns: 工程 / 开发分支. A row whose branch is empty or "-" is a project with no code change: it is
    still part of the task (its dependency is upgraded and it is published again)."""
    header, body = rows[0], rows[1:]
    pc = _col(header, "工程", "项目", "应用", "服务", "模块")
    bc = _col(header, "分支", "branch")
    if pc < 0 and bc < 0:
        return None  # no header row we understand: fall back to scanning the text
    if pc < 0:
        pc = 0
    index = {}
    for p in projects:
        for k in {p["name"].lower(), (p["gitlab_path"] or "").lower(), (p["gitlab_path"] or "").split("/")[-1].lower()}:
            if k:
                index.setdefault(k, p)
    seen, branches = set(), []
    for r in body:
        name = (r[pc] if pc < len(r) else "").strip()
        if not name:
            continue
        br = (r[bc] if 0 <= bc < len(r) else "").strip().strip("`")
        p = index.get(name.lower())
        if not p:
            if name.lower() not in out["unmatched"]:
                out["unmatched"].append(name.lower())
            continue
        if p["id"] in seen:
            continue
        seen.add(p["id"])
        out["project_ids"].append(p["id"])
        out["matched"].append(p["name"])
        if br.lower() in _NONE:
            out["no_branch"].append(p["name"])
        else:
            branches.append(br)
    if not branches and bc < 0:  # the table has no branch column: look for a labelled branch in the section
        branches = _branches(section, {(p["gitlab_path"] or "").lower() for p in projects})
    out["branches"] = list(dict.fromkeys(branches))
    out["branch"] = out["branches"][0] if out["branches"] else ""
    return out


def parse_design(title: str, body: str, projects: list) -> dict:
    """projects: rows with id, name, gitlab_path. Returns what to fill into the new-task dialog."""
    no, name = parse_title(title)
    body = re.sub(r"</t[dh]\s*>", " | ", re.sub(r"<tr[^>]*>", "\n| ", body or ""), flags=re.I)  # HTML tables -> | a | b |
    text = html_to_text(body)
    out = {"title": title, "req_no": no, "req_name": name, "branch": "", "branches": [], "project_ids": [],
           "matched": [], "unmatched": [], "no_branch": [], "has_section": False}
    sec = _section(text)
    if sec is None:
        return out
    out["has_section"] = True
    rows = _table(sec)
    if rows:
        done = _from_table(out, rows, projects, sec)
        if done is not None:
            return done

    paths = {(p["gitlab_path"] or "").lower() for p in projects}
    br = _branches(sec, paths)
    out["branches"] = br
    out["branch"] = br[0] if br else ""

    index = {}
    for p in projects:
        for k in {p["name"].lower(), (p["gitlab_path"] or "").lower(), (p["gitlab_path"] or "").split("/")[-1].lower()}:
            if k:
                index.setdefault(k, p)
    prefixes = {p["name"].lower().split("-")[0] for p in projects}
    seen = set()
    for tok in (t.strip(".,，。") for t in _SPLIT.split(sec) if t):
        k = tok.lower()
        if k in index:
            p = index[k]
            if p["id"] not in seen:
                seen.add(p["id"])
                out["project_ids"].append(p["id"])
                out["matched"].append(p["name"])
        elif _NAME.fullmatch(k) and k.split("-")[0] in prefixes and len(k) >= 5 and tok not in br and k not in out["unmatched"]:
            out["unmatched"].append(k)
    return out
