import re
from urllib.parse import parse_qs, unquote, urlparse

import requests

from . import db


class ConfluenceError(Exception):
    pass


def page_ref(url: str):
    """-> ('id', '123') or ('title', (space, title)) or ('short', url)."""
    if re.fullmatch(r"\d{4,}", url.strip()):  # just the page id
        return "id", url.strip()
    u = urlparse(url.strip())
    qs = parse_qs(u.query)
    if qs.get("pageId"):
        return "id", qs["pageId"][0]
    m = re.search(r"/pages/(\d+)", u.path)
    if m:
        return "id", m.group(1)
    m = re.search(r"/display/([^/]+)/([^/?#]+)", u.path)
    if m:
        return "title", (unquote(m.group(1)), unquote(m.group(2).replace("+", " ")))
    if re.search(r"/x/[\w-]+", u.path):
        return "short", url.strip()
    raise ConfluenceError("看不懂这个 Confluence 链接，请复制页面地址栏里的完整链接")


def page_link(value: str, base: str) -> str:
    """The address to open in a browser: a full link as it is, a bare page id built from the configured site."""
    v = (value or "").strip()
    if re.fullmatch(r"\d{4,}", v):
        return f"{base.rstrip('/')}/pages/viewpage.action?pageId={v}" if base else ""
    return v


class Confluence:
    def __init__(self):
        s = db.get_settings()
        self.base = s["confluence_url"].rstrip("/")
        self.user = s["confluence_user"].strip()
        self.token = s["confluence_token"]
        self.verify = s["verify_ssl"] == "1"
        if not self.base or not self.token:
            raise ConfluenceError("请先在「设置」里填写 Confluence 地址和 Token")
        self.http = requests.Session()
        if self.user:  # Confluence Cloud (email + API token) or Server with a password
            self.http.auth = (self.user, self.token)
        else:  # Server / Data Center personal access token
            self.http.headers["Authorization"] = "Bearer " + self.token
        self.http.headers["Accept"] = "application/json"

    def get(self, path, **kw):
        url = path if path.startswith("http") else f"{self.base}{path}"
        try:
            r = self.http.get(url, timeout=30, verify=self.verify, allow_redirects=kw.pop("redirects", False), **kw)
        except requests.RequestException as e:
            raise ConfluenceError(f"连接 Confluence 失败: {e}")
        if r.status_code in (301, 302, 303, 307, 308) and "login" in (r.headers.get("Location") or "").lower():
            raise ConfluenceError("Confluence 让我去登录，说明 Token 无效或没有权限")
        if r.status_code in (401, 403):
            raise ConfluenceError(f"Confluence {r.status_code}：账号或 Token 不对，或没有这个页面的权限")
        if r.status_code == 404:
            raise ConfluenceError("Confluence 找不到这个页面（链接不对，或没有权限）")
        if r.status_code >= 400:
            raise ConfluenceError(f"Confluence {r.status_code}: {r.text[:200]}")
        return r

    def json(self, path, **kw):
        r = self.get(path, **kw)
        try:
            return r.json()
        except ValueError:
            raise ConfluenceError("Confluence 返回的不是数据（可能是登录页）。检查地址（Cloud 要带 /wiki）和 Token")

    def test(self):
        d = self.json("/rest/api/space", params={"limit": 1})
        return "已连接" if "results" in d else "已连接"

    def page(self, url: str) -> dict:
        """-> {id, title, body (storage format)}"""
        kind, ref = page_ref(url)
        if kind == "short":
            r = self.get(ref, redirects=True)
            kind, ref = page_ref(r.url)
        expand = "body.storage,version"
        if kind == "id":
            d = self.json(f"/rest/api/content/{ref}", params={"expand": expand})
        else:
            space, title = ref
            res = self.json("/rest/api/content", params={"spaceKey": space, "title": title, "expand": expand}).get("results", [])
            if not res:
                raise ConfluenceError(f"空间 {space} 里找不到标题为「{title}」的页面")
            d = res[0]
        return {"id": d.get("id", ""), "title": d.get("title", ""), "body": ((d.get("body") or {}).get("storage") or {}).get("value", "")}
