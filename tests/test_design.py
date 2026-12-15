import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import db, design  # noqa: E402

PROJECTS = [
    {"id": 1, "name": "biz-center-trade", "gitlab_path": "g/biz-center-trade"},
    {"id": 2, "name": "biz-mgmt-application", "gitlab_path": "g/app/biz-mgmt-application"},
    {"id": 3, "name": "biz-commons", "gitlab_path": "g/biz-commons"},
]

BODY = """
<h2>1. 背景</h2><p>本次涉及工程较多，见最后一节。</p>
<h2>10. 涉及工程</h2>
<p>开发分支：<code>feature/model-intro</code></p>
<table><tbody>
<tr><th>工程</th><th>说明</th></tr>
<tr><td>biz-center-trade</td><td>交易</td></tr>
<tr><td>Biz-Mgmt-Application</td><td>依赖升级</td></tr>
<tr><td>biz-center-ghost</td><td>不在清单里</td></tr>
</tbody></table>
"""


def test_parse_title():
    assert design.parse_title("【13681】模型图标与标签增量") == ("13681", "模型图标与标签增量")
    assert design.parse_title("[REQ-12] 订单导出") == ("REQ-12", "订单导出")
    assert design.parse_title("REQ-12 订单导出") == ("REQ-12", "订单导出")
    assert design.parse_title("13681-订单导出") == ("13681", "订单导出")
    assert design.parse_title("订单导出方案") == ("", "订单导出方案")
    assert design.parse_title("【订单导出方案】") == ("", "订单导出方案")


def test_parse_design_section():
    r = design.parse_design("【13681】模型图标", BODY, PROJECTS)
    assert (r["req_no"], r["req_name"]) == ("13681", "模型图标")
    assert r["branch"] == "feature/model-intro"
    assert r["project_ids"] == [1, 2] and r["matched"] == ["biz-center-trade", "biz-mgmt-application"]
    assert r["unmatched"] == ["biz-center-ghost"] and r["has_section"]


def test_branch_without_a_label_and_table_layout():
    body = "<p>涉及工程</p><table><tr><td>biz-commons</td><td>feature/x-1</td></tr><tr><td>biz-center-trade</td><td>feature/x-1</td></tr></table>"
    r = design.parse_design("T", body, PROJECTS)
    assert r["branch"] == "feature/x-1" and r["project_ids"] == [3, 1]


def test_projects_outside_the_section_are_ignored_and_no_section():
    body = "<p>biz-commons 要改</p><h2>涉及工程</h2><p>biz-center-trade</p>"
    assert design.parse_design("T", body, PROJECTS)["project_ids"] == [1]
    r = design.parse_design("【1】x", "<p>biz-commons</p>", PROJECTS)
    assert r["has_section"] is False and r["project_ids"] == [] and r["req_no"] == "1"


def test_gitlab_path_names_a_project_and_is_not_a_branch():
    body = "<h2>涉及工程</h2><p>g/biz-commons</p><p>开发分支: feature/a</p>"
    r = design.parse_design("T", body, PROJECTS)
    assert r["project_ids"] == [3] and r["branch"] == "feature/a"


REAL = """<p>涉及工程</p>
<p>| 工程名称 | 修改点 | 开发分支 | 备注 |
| --- | --- | --- | --- |
| biz-center-trade | 新规则 | optimize_2612.03/cjj | 先发布；有 SQL |
| biz-mgmt-application | 无代码修改 | - | 依赖 biz-center-trade，需升级依赖后重新发布 |
| biz-center-other | 无代码修改 | - | 不在清单 |</p>
<p>商城端不需要重新发布。</p>
<p>项目进度：</p>
<p>| 序号 | 阶段 | 责任人 |
| --- | --- | --- |
| 10 | 产品/业务 验收 | x |</p>"""


def test_parse_pipe_table_with_branch_column_and_no_branch_rows():
    r = design.parse_design("【13950】指定活动指定人群范围", REAL, PROJECTS)
    assert (r["req_no"], r["req_name"]) == ("13950", "指定活动指定人群范围")
    assert r["branch"] == "optimize_2612.03/cjj" and r["branches"] == ["optimize_2612.03/cjj"]
    assert r["project_ids"] == [1, 2] and r["no_branch"] == ["biz-mgmt-application"]
    assert r["unmatched"] == ["biz-center-other"]


def test_parse_design_api(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "d.db")
    monkeypatch.setattr(db, "_c", None)
    from app import main

    monkeypatch.setattr(main.Confluence, "__init__", lambda self: None)
    monkeypatch.setattr(main.Confluence, "page", lambda self, url: {"id": "1", "title": "【13681】模型图标", "body": BODY})
    c = TestClient(main.app)
    c.post("/api/projects/bulk", json={"text": "g/biz-center-trade\ng/app/biz-mgmt-application\ng/biz-commons"})
    ids = {p["name"]: p["id"] for p in c.get("/api/projects").json()}
    r = c.post("/api/parse_design", json={"url": "92782230"}).json()
    assert r["req_no"] == "13681" and r["branch"] == "feature/model-intro"
    assert r["project_ids"] == [ids["biz-center-trade"], ids["biz-mgmt-application"]]
    assert c.post("/api/parse_design", json={"url": " "}).status_code == 400
