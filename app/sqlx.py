"""Pull deployable SQL (table structure, INSERT, UPDATE) out of a Confluence page or pasted text."""
import hashlib
import html
import re

# What we keep. Everything else (SELECT, DELETE, DROP...) is not extracted.
_START = re.compile(
    r"""(?ix)
    \b(
        CREATE\s+(?:TEMPORARY\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<t1>[`"\w.\[\]]+)
      | ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?P<t2>[`"\w.\[\]]+)
      | CREATE\s+(?:UNIQUE\s+|FULLTEXT\s+|SPATIAL\s+)?INDEX\s+[`"\w.\[\]]+\s+ON\s+(?P<t3>[`"\w.\[\]]+)
      | (?:INSERT|REPLACE)\s+(?:IGNORE\s+)?INTO\s+(?P<t4>[`"\w.\[\]]+)
      | UPDATE\s+(?P<t5>[`"\w.\[\]]+)\s+SET\b
    )""",
)
# Statements we deliberately do not extract, but tell the user about so nothing is dropped silently.
_SKIPPED = re.compile(r"(?im)^[ \t]*(DELETE\s+FROM\s+\S+|DROP\s+(?:TABLE|INDEX|DATABASE)\s+\S+|TRUNCATE\s+(?:TABLE\s+)?\S+)")

_DB_LABEL = r"(?:数据库|库名|库|database|schema|db)"


def _db_in_line(line: str, known) -> str:
    """The database a line names, or "". Understands: 库：x / database: x / USE x; / `x` / -- x, where a bare
    name only counts when it is one of the known names (the project list), so ordinary words are not taken."""
    m = re.match(r"(?i)\s*USE\s+`?([\w.\-]+)`?\s*;", line)
    if m:
        return m.group(1)
    s = re.sub(r"^\s*(?:--+|#+|//|[-*>]+)\s*", "", line).strip()
    labelled = False
    m = re.match(rf"(?i){_DB_LABEL}\s*[：:]\s*(.+)$", s)
    if m:
        labelled, s = True, m.group(1)
    s = s.strip().strip("`'\"* ").strip()
    if re.fullmatch(r"[\w.\-]+", s) and (labelled or s in known):
        return s
    if known and len(line) <= 80 and re.search(r"库|database|schema|\bdb\b", line, re.I):  # a short sentence naming it
        for k in known:
            if re.search(rf"(?<![\w-]){re.escape(k)}(?![\w-])", line):
                return k
    return ""


def _db_marks(text: str, known) -> list:
    out, off = [], 0
    for line in text.split("\n"):
        d = _db_in_line(line, known)
        if d:
            out.append((off, d))
        off += len(line) + 1
    return out

_CODE_BODY = re.compile(r"<ac:plain-text-body>\s*<!\[CDATA\[(.*?)\]\]>\s*</ac:plain-text-body>", re.S)


_CODE_MACRO = re.compile(
    r"""<ac:structured-macro\b[^>]*?ac:name=["'](?P<name>code|noformat|markdown)["'][^>]*>(?P<inner>.*?)</ac:structured-macro>""", re.S
)
_LANG_PARAM = re.compile(r"""<ac:parameter\s+ac:name=["']language["']\s*>\s*([^<\s]*)\s*</ac:parameter>""", re.I)


def html_to_text(storage: str, fence: bool = False) -> str:
    """Confluence storage format -> plain text. Code/noformat macro bodies are kept verbatim.
    fence=True wraps each code macro in a ```lang fence, so the reader can tell code from prose."""
    codes = []

    def keep(m):
        codes.append(m.group(1))
        return f"\n\n\x00{len(codes) - 1}\x00\n\n"

    def keep_fenced(m):
        inner = m.group("inner")
        body = _CODE_BODY.search(inner)
        if m.group("name") == "markdown":  # the whole page is Markdown text: keep it as is, its own ```sql fences stay
            codes.append((body.group(1) if body else "").strip("\n"))
            return f"\n\n\x00{len(codes) - 1}\x00\n\n"
        lang = _LANG_PARAM.search(inner)
        codes.append(f"```{lang.group(1).lower() if lang else ''}\n{(body.group(1) if body else '').strip(chr(10))}\n```")
        return f"\n\n\x00{len(codes) - 1}\x00\n\n"

    s = _CODE_MACRO.sub(keep_fenced, storage or "") if fence else _CODE_BODY.sub(keep, storage or "")
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</(p|div|tr|li|h\d|pre|ac:structured-macro)>", "\n", s, flags=re.I)
    s = re.sub(r"</t[dh]>", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s).replace("\xa0", " ")
    # Confluence's autocorrect turns quotes in plain text into curly ones; SQL needs straight ones
    s = s.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"'})
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], s)


def _scan_end(text: str, i: int):
    """From position i (statement start) find where the statement ends. Returns (end_exclusive, closed_by_semicolon)."""
    n, depth, q = len(text), 0, None
    j = i
    while j < n:
        c = text[j]
        if q:
            if c == "\\" and q != "`":
                j += 2
                continue
            if c == q:
                if j + 1 < n and text[j + 1] == q and q != "`":  # '' inside a string
                    j += 2
                    continue
                q = None
        elif c in "'\"`":
            q = c
        elif c == "-" and text.startswith("--", j) and (j + 2 >= n or text[j + 2] in " \t\r\n"):
            k = text.find("\n", j)
            j = n if k < 0 else k
            continue
        elif c == "#":
            k = text.find("\n", j)
            j = n if k < 0 else k
            continue
        elif c == "/" and text.startswith("/*", j):
            k = text.find("*/", j + 2)
            j = n if k < 0 else k + 2
            continue
        elif c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        elif c == ";" and depth == 0:
            return j + 1, True
        elif c == "\n" and depth == 0:
            m = re.match(r"[ \t]*\r?\n", text[j + 1 : j + 40])
            if m:  # a blank line ends a statement that has no semicolon
                return j, False
            k = j + 1
            while k < n and text[k] in " \t":
                k += 1
            if _START.match(text, k):  # the next statement starts here
                return j, False
        j += 1
    return n, False


def _commented_out(text: str, pos: int) -> bool:
    line_start = text.rfind("\n", 0, pos) + 1
    prefix = text[line_start:pos].strip()
    return prefix.startswith(("--", "#", "//", "*", "/*"))


def _kind_label(m):
    g = m.group(0).split()
    head = " ".join(g[:2]).upper()
    for k in ("t1", "t2", "t3", "t4", "t5"):
        if m.group(k):
            table = m.group(k).strip('`"[]')
            break
    else:
        table = ""
    if k == "t1":
        return "ddl", f"CREATE TABLE {table}", table
    if k == "t2":
        return "ddl", f"ALTER TABLE {table}", table
    if k == "t3":
        return "ddl", f"CREATE INDEX ON {table}", table
    if k == "t4":
        return "dml", f"{head.split()[0]} {table}", table
    return "dml", f"UPDATE {table}", table


# A ```lang fence. Only these languages hold SQL we read; a fence with no language is read too.
_FENCE = re.compile(r"(?ms)^[ \t]*```[ \t]*(?P<lang>[\w+#.-]*)[^\n]*\n(?P<body>.*?)^[ \t]*```[ \t]*$")
_SQL_LANGS = {"", "sql", "mysql", "mariadb"}


def _sql_blocks(text: str, is_html: bool):
    """[(offset_in_text, body)] of the ```sql blocks. Prose, tables and other-language code are not read.
    Pasted text with no fence at all is taken whole, so plain SQL can still be pasted."""
    fences = list(_FENCE.finditer(text))
    if not fences:
        return [] if is_html else [(0, text)]
    return [(m.start("body"), m.group("body")) for m in fences if m.group("lang").lower() in _SQL_LANGS]


def extract(source: str, is_html: bool = False, known=()) -> dict:
    """-> {statements: [{kind,label,table,db,sql}], skipped: [str]}   kind: ddl (table structure) | dml (insert/update)
    Only the SQL inside ```sql blocks (Confluence code macros too) is read. Pasted text with no block is read whole.
    db is the database named by the closest line above (see _db_in_line). `known` are names recognised on their own,
    such as the project names (a database is called like its project). Empty if there is none."""
    text = html_to_text(source, fence=True) if is_html else (source or "")
    text = text.replace("\r\n", "\n")
    dbs = _db_marks(text, set(known))
    out, skipped = [], []
    for base, body in _sql_blocks(text, is_html):
        pos = 0
        while True:
            m = _START.search(body, pos)
            if not m:
                break
            if _commented_out(body, m.start()):
                pos = m.end()
                continue
            end, closed = _scan_end(body, m.start())
            sql = body[m.start() : end].strip()
            if not closed:
                sql = sql.rstrip(";").rstrip() + ";"
            kind, label, table = _kind_label(m)
            db_name = ""
            for at, name in dbs:
                if at < base + m.start():
                    db_name = name
            out.append({"kind": kind, "label": label, "table": table.split(".")[-1], "db": db_name, "sql": sql})
            pos = max(end, m.end())
        for m in _SKIPPED.finditer(body):
            if not _commented_out(body, m.start(1)):
                skipped.append(re.sub(r"\s+", " ", m.group(1)).strip())
    return {"statements": out, "skipped": skipped}


_COMMENT_KW = re.compile(r"(?i)\bCOMMENT\b")


def strip_comments(sql: str) -> str:
    """Remove COMMENT 'xxx' / COMMENT='xxx' clauses (column and table level) from a table-structure statement."""
    out, i, n = [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c in "'\"`":
            j = i + 1
            while j < n:
                if sql[j] == "\\" and c != "`":
                    j += 2
                    continue
                if sql[j] == c:
                    if j + 1 < n and sql[j + 1] == c and c != "`":
                        j += 2
                        continue
                    break
                j += 1
            out.append(sql[i : j + 1])
            i = j + 1
            continue
        if c == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            out.append(sql[i:j])
            i = j
            continue
        m = _COMMENT_KW.match(sql, i) if (c in "Cc" and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_"))) else None
        if m:
            k = m.end()
            r = re.match(r"\s*=?\s*", sql[k:])
            k += r.end()
            if k < n and sql[k] in "'\"":
                qc, j = sql[k], k + 1
                while j < n:
                    if sql[j] == "\\":
                        j += 2
                        continue
                    if sql[j] == qc:
                        if j + 1 < n and sql[j + 1] == qc:
                            j += 2
                            continue
                        break
                    j += 1
                while out and out[-1].strip() == "" and out[-1] != "\n":
                    out.pop()
                if out and out[-1].endswith((" ", "\t")):
                    out[-1] = out[-1].rstrip(" \t")
                i = j + 1
                continue
        out.append(c)
        i += 1
    res = "".join(out)
    res = re.sub(r"[ \t]+\n", "\n", res)
    res = re.sub(r"[ \t]+([,;)])", r"\1", res)
    if re.fullmatch(r"(?is)\s*ALTER\s+TABLE\s+\S+\s*;?\s*", res):
        return ""  # the statement only set a table comment
    return res


def digest(statements) -> str:
    h = hashlib.sha1()
    for s in statements:
        h.update((s.get("db", "") + "\n" + s["sql"]).encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()
