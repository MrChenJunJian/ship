import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import confluence, db, sqlx  # noqa: E402

PAGE = """
<h2>表结构</h2>
<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">sql</ac:parameter><ac:plain-text-body><![CDATA[
-- 订单扩展表
CREATE TABLE `t_order_ext` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键; id',
  `comment` varchar(255) DEFAULT NULL COMMENT 'it''s a "note"',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='订单扩展';

ALTER TABLE t_order ADD COLUMN ext_id bigint COMMENT '扩展ID';
SELECT * FROM t_order;
DELETE FROM t_order WHERE id = 1;
]]></ac:plain-text-body></ac:structured-macro>
<p>数据：</p>
<p>```sql<br/>INSERT INTO t_dict (code, name) VALUES (&apos;a&apos;, &apos;x;y&apos;);<br/>INSERT INTO t_dict (code, name) VALUES (&lsquo;b&rsquo;, &lsquo;z&rsquo;);<br/>```</p>
<p>```sql<br/>update t_config set val = &apos;1&apos; where k = &apos;comment&apos;<br/>```</p>
<p>请更新一下配置，update the docs</p>
<p>INSERT INTO t_noise (a) VALUES (1);</p>
<p>UPDATE t_noise SET a = 1;</p>
<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">java</ac:parameter><ac:plain-text-body><![CDATA[
String s = "UPDATE t_java SET a = 1";
]]></ac:plain-text-body></ac:structured-macro>
<p>```sql<br/>-- INSERT INTO t_dict(a) VALUES (1);<br/>```</p>
"""


def test_extract_from_confluence_storage():
    r = sqlx.extract(PAGE, is_html=True)
    labels = [(s["kind"], s["label"]) for s in r["statements"]]
    assert labels == [
        ("ddl", "CREATE TABLE t_order_ext"),
        ("ddl", "ALTER TABLE t_order"),
        ("dml", "INSERT t_dict"),
        ("dml", "INSERT t_dict"),
        ("dml", "UPDATE t_config"),
    ]
    sts = [s["sql"] for s in r["statements"]]
    assert sts[0].startswith("CREATE TABLE `t_order_ext` (") and sts[0].endswith("COMMENT='订单扩展';")
    assert "x;y" in sts[2]  # a semicolon inside a string does not end the statement
    assert "('b', 'z')" in sts[3]  # curly quotes from Confluence autocorrect are fixed
    assert sts[4].endswith("where k = 'comment';")  # no semicolon in the page: one is added
    assert r["skipped"] == ["DELETE FROM t_order"]


def test_strip_comments():
    ddl = sqlx.extract(PAGE, is_html=True)["statements"][0]["sql"]
    out = sqlx.strip_comments(ddl)
    assert "COMMENT" not in out and "订单扩展" not in out and "主键" not in out
    assert "`comment` varchar(255) DEFAULT NULL," in out  # a column named comment is kept
    assert "`id` bigint NOT NULL AUTO_INCREMENT," in out
    assert out.rstrip().endswith("DEFAULT CHARSET=utf8mb4;")
    assert sqlx.strip_comments("ALTER TABLE t COMMENT = 'x';") == ""


def test_page_ref():
    assert confluence.page_ref("https://w.x.com/pages/viewpage.action?pageId=12345") == ("id", "12345")
    assert confluence.page_ref("https://x.atlassian.net/wiki/spaces/DEV/pages/678/Title") == ("id", "678")
    assert confluence.page_ref("https://w.x.com/display/DEV/My+Design") == ("title", ("DEV", "My Design"))
    assert confluence.page_ref(" 123456 ") == ("id", "123456")  # just the page id
    assert confluence.page_link("123456", "https://w.x.com/") == "https://w.x.com/pages/viewpage.action?pageId=123456"
    assert confluence.page_link("https://w.x.com/pages/1", "https://w.x.com") == "https://w.x.com/pages/1"


def test_sql_api(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "q.db")
    monkeypatch.setattr(db, "_c", None)
    from app import main

    monkeypatch.setattr(main.Confluence, "__init__", lambda self: None)
    monkeypatch.setattr(main.Confluence, "page", lambda self, url: {"id": "1", "title": "设计", "body": PAGE})
    c = TestClient(main.app)
    t = c.post("/api/tasks", json={"req_no": "R", "req_name": "n", "source_branch": "f", "design_url": "http://w/pages/1"}).json()
    c.post(f"/api/tasks/{t['id']}/targets", json={"label": "测试", "target_branch": "uat", "jenkins_env": "uat5"})
    r = c.post(f"/api/tasks/{t['id']}/sql/fetch", json={}).json()
    assert (r["count"], r["ddl"], r["dml"]) == (5, 2, 3) and r["skipped"] == ["DELETE FROM t_order"]
    d = c.get(f"/api/tasks/{t['id']}").json()
    assert d["design_url"] == "http://w/pages/1" and len(d["sqls"]) == 5
    assert "COMMENT" in d["sqls"][0]["sql"] and "COMMENT" not in d["sqls"][0]["plain"]
    assert c.get("/api/tasks").json()["items"][0]["sql_count"] == 5
    gid = d["targets"][0]["id"]
    c.put(f"/api/targets/{gid}/sql_done", json={"done": True})
    assert c.get(f"/api/tasks/{t['id']}").json()["targets"][0]["sql_done"] == 1
    # the same document again: still done. A changed document: back to not run
    assert c.post(f"/api/tasks/{t['id']}/sql/fetch", json={}).json()["changed"] is False
    assert c.get(f"/api/tasks/{t['id']}").json()["targets"][0]["sql_done"] == 1
    c.post(f"/api/tasks/{t['id']}/sql/paste", json={"text": "INSERT INTO a(x) VALUES (1);"})
    assert c.get(f"/api/tasks/{t['id']}").json()["targets"][0]["sql_done"] == 0
    sid = c.get(f"/api/tasks/{t['id']}").json()["sqls"][0]["id"]
    c.delete(f"/api/tasks/{t['id']}/sql/{sid}")
    assert c.get(f"/api/tasks/{t['id']}").json()["sqls"] == []
    # secrets are masked
    c.put("/api/settings", json={"confluence_token": "abc"})
    assert c.get("/api/settings").json()["confluence_token"] == "********"


SAMPLE = """### 10.1 表结构变更（DDL）

库：`biz-third-integration`

```sql
ALTER TABLE `third_ai_model`
  ADD COLUMN `supports_web_search` tinyint(4) DEFAULT '0' COMMENT '是否支持联网搜索，0-否、1-是';

ALTER TABLE `third_ai_request_log`
  ADD COLUMN `web_search_price` decimal(20,6) DEFAULT '0.000000' COMMENT '单次联网搜索单价快照（AI豆），未联网或未结算为0' AFTER `web_search_count`;
```

执行前确认该列不存在：

库：`biz-third-integration`

```sql
SELECT `COLUMN_NAME` FROM `information_schema`.`COLUMNS`
WHERE `TABLE_SCHEMA` = DATABASE() AND `TABLE_NAME` = 'third_ai_model' AND `COLUMN_NAME` = 'model_intro';
```

### 10.2 数据初始化（DML）

库：`biz-other`

```sql
UPDATE `third_ai_model` SET `supports_web_search` = 1
WHERE `model_code` IN ('DeepSeek-V4.1-Flash', 'DeepSeek-V4.1-Flash-Eco',
                       'Doubao-seed-2.0-mini');

UPDATE `third_ai_model`
SET `model_intro` = '北京时间工作日 09:00-12:00、14:00-18:00为高峰时段，其余为空闲时段。'
WHERE `model_code` IN ('DeepSeek-V4.1-Flash', 'Doubao-Seed-2.1-lite');
```
"""


def test_database_and_table_names_are_extracted():
    r = sqlx.extract(SAMPLE)
    got = [(s["kind"], s["db"], s["table"]) for s in r["statements"]]
    assert got == [
        ("ddl", "biz-third-integration", "third_ai_model"),
        ("ddl", "biz-third-integration", "third_ai_request_log"),
        ("dml", "biz-other", "third_ai_model"),
        ("dml", "biz-other", "third_ai_model"),
    ]  # the SELECT check is not a statement to run
    assert r["statements"][2]["sql"].endswith("'Doubao-seed-2.0-mini');")
    assert "COMMENT" not in sqlx.strip_comments(r["statements"][1]["sql"])
    # the same thing as Confluence stores it: the database line is a paragraph with inline code
    html_page = (
        "<p>库：<code>biz-third-integration</code></p>"
        "<ac:structured-macro ac:name=\"code\"><ac:plain-text-body><![CDATA[ALTER TABLE `a` ADD COLUMN `b` int COMMENT 'x';]]>"
        "</ac:plain-text-body></ac:structured-macro>"
    )
    s = sqlx.extract(html_page, is_html=True)["statements"][0]
    assert (s["db"], s["table"]) == ("biz-third-integration", "a")
    assert sqlx.extract("USE shop;\nINSERT INTO t(a) VALUES (1);")["statements"][0]["db"] == "shop"


SAMPLE2 = """`biz-third-integration`

```sql
ALTER TABLE `third_ai_model`
  ADD COLUMN `supports_web_search` tinyint(4) DEFAULT '0' COMMENT '是否支持联网搜索，0-否、1-是';
```

执行前确认该列不存在：

```sql
-- biz-third-integration
SELECT `COLUMN_NAME` FROM `information_schema`.`COLUMNS` WHERE `TABLE_NAME` = 'third_ai_model';
```

在 biz-other-center 库执行：

```sql
UPDATE `third_ai_model` SET `supports_web_search` = 1 WHERE `model_code` IN ('a');
```

```sql
INSERT INTO `t_dict` (`a`) VALUES ('x');
```
"""


def test_database_name_found_without_a_label_through_the_project_list():
    known = {"biz-third-integration", "biz-other-center"}
    got = [(s["label"], s["db"]) for s in sqlx.extract(SAMPLE2, known=known)["statements"]]
    assert got == [
        ("ALTER TABLE third_ai_model", "biz-third-integration"),
        ("UPDATE third_ai_model", "biz-other-center"),
        ("INSERT t_dict", "biz-other-center"),  # still the closest one above
    ]
    # an unknown bare name is not guessed
    assert sqlx.extract(SAMPLE2)["statements"][0]["db"] == ""
    # a word that is not a project is never taken as a database
    assert sqlx.extract("SQL\n\nINSERT INTO t(a) VALUES (1);", known=known)["statements"][0]["db"] == ""


DESIGN_MD = """## 九、SQL 语句

### 9.1 表结构变更（DDL）

库：`biz-center-trade`

```sql
ALTER TABLE `tr_order_ext_source`
  ADD COLUMN `freight_detail` mediumtext DEFAULT NULL COMMENT '运费计算明细JSON，含下单明细和修改地址明细';
```

### 9.2 关键查询语句

库：`biz-center-trade`

```sql
-- 只更新运费明细列，不覆盖其他字段
UPDATE tr_order_ext_source
SET freight_detail = #{freightDetail}, update_time = NOW()
WHERE trade_no = #{tradeNo} AND dr = 0
```

## 十、文件改动清单

| 项目 | 文件路径 | 改动类型 |
| --- | --- | --- |
| biz-center-trade | `a/UPDATE.java` | 修改 |

项目进度表
1 技术设计
2 功能开发
INSERT INTO t_noise (a) VALUES (1);
"""


def test_only_sql_blocks_are_read():
    r = sqlx.extract(DESIGN_MD)
    assert [(s["label"], s["db"]) for s in r["statements"]] == [
        ("ALTER TABLE tr_order_ext_source", "biz-center-trade"),
        ("UPDATE tr_order_ext_source", "biz-center-trade"),
    ]
    assert r["statements"][1]["sql"].endswith("AND dr = 0;")  # the block ends the statement, nothing after it joins
    assert "t_noise" not in " ".join(s["sql"] for s in r["statements"])
    # text with fences but none of them sql gives nothing; a Confluence page with no sql block gives nothing
    assert sqlx.extract("```java\nUPDATE t SET a = 1;\n```")["statements"] == []
    assert sqlx.extract("<p>INSERT INTO t(a) VALUES (1);</p>", is_html=True)["statements"] == []

def test_confluence_markdown_macro_keeps_its_sql_blocks():
    page = (
        '<p><br /></p><ac:structured-macro ac:name="markdown" ac:schema-version="1"><ac:plain-text-body><![CDATA['
        "## A -->|x| B\n\n库：`biz-center-trade`\n\n```sql\nALTER TABLE `t` ADD COLUMN `c` int;\n```\n\n"
        "```java\nUPDATE t SET a = 1;\n```\n"
        "]]></ac:plain-text-body></ac:structured-macro><table><tr><td>INSERT INTO noise (a) VALUES (1);</td></tr></table>"
    )
    r = sqlx.extract(page, is_html=True)
    assert [(s["label"], s["db"]) for s in r["statements"]] == [("ALTER TABLE t", "biz-center-trade")]
