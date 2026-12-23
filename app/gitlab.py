from urllib.parse import quote

import requests

from . import db


class GitLabError(Exception):
    def __init__(self, msg, status=0):
        super().__init__(msg)
        self.status = status


class GitLab:
    def __init__(self):
        s = db.get_settings()
        self.base = s["gitlab_url"].rstrip("/")
        self.token = s["gitlab_token"]
        self.verify = s["verify_ssl"] == "1"
        if not self.base or not self.token:
            raise GitLabError("请先在「设置」里填写 GitLab 地址和 Token")
        self.http = requests.Session()
        self.http.headers["PRIVATE-TOKEN"] = self.token

    def req(self, method, path, ok404=False, **kw):
        url = f"{self.base}/api/v4{path}"
        try:
            r = self.http.request(method, url, timeout=30, verify=self.verify, **kw)
        except requests.RequestException as e:
            raise GitLabError(f"连接 GitLab 失败: {e}")
        if r.status_code == 404 and ok404:
            return None
        if r.status_code >= 400:
            try:
                j = r.json()
                msg = j.get("message") or j.get("error") or r.text
            except ValueError:
                msg = r.text[:200]
            raise GitLabError(f"GitLab {r.status_code}: {msg}", r.status_code)
        return r.json() if r.content else {}

    @staticmethod
    def pid(path):
        return quote(path, safe="")

    # ---- projects / branches
    def project(self, path):
        return self.req("GET", f"/projects/{self.pid(path)}", ok404=True)

    def branch(self, path, name):
        """Branch dict, or None if the branch is really missing.
        Raises GitLabError if the project itself cannot be found (wrong path or no access)."""
        b = self.req("GET", f"/projects/{self.pid(path)}/repository/branches/{quote(name, safe='')}", ok404=True)
        if b:
            return b
        # Fallback without the branch name in the URL path: some proxies break "%2F" in paths.
        lst = self.req(
            "GET",
            f"/projects/{self.pid(path)}/repository/branches",
            ok404=True,
            params={"search": name, "per_page": 100},
        )
        if lst is None:
            raise GitLabError(f"找不到工程 {path}（路径写错，或 Token 没有这个工程的权限）", 404)
        for x in lst:
            if x.get("name") == name:
                return x
        return None

    def branches(self, path, search="", limit=50):
        """Branch names of a project (substring match on `search`), default branch first."""
        lst = self.req(
            "GET",
            f"/projects/{self.pid(path)}/repository/branches",
            params={"search": search, "per_page": limit},
        )
        out = [{"name": b["name"], "default": bool(b.get("default"))} for b in lst or []]
        out.sort(key=lambda b: (not b["default"], b["name"]))
        return out

    def create_branch(self, path, name, ref):
        return self.req(
            "POST", f"/projects/{self.pid(path)}/repository/branches", params={"branch": name, "ref": ref}
        )

    def ahead(self, path, target, source):
        """commits in source that target does not have."""
        r = self.req(
            "GET",
            f"/projects/{self.pid(path)}/repository/compare",
            params={"from": target, "to": source, "straight": "false"},
        )
        return len(r.get("commits") or [])

    # ---- merge requests
    def find_mr(self, path, source, target):
        r = self.req(
            "GET",
            f"/projects/{self.pid(path)}/merge_requests",
            params={"state": "opened", "source_branch": source, "target_branch": target},
        )
        return r[0] if r else None

    def create_mr(self, path, source, target, title, assignee_id=None):
        data = {"source_branch": source, "target_branch": target, "title": title, "remove_source_branch": False}
        if assignee_id:
            data["assignee_id"] = assignee_id
        return self.req("POST", f"/projects/{self.pid(path)}/merge_requests", data=data)

    def mr(self, path, iid):
        return self.req("GET", f"/projects/{self.pid(path)}/merge_requests/{iid}")

    def set_assignee(self, path, iid, assignee_id):
        return self.req("PUT", f"/projects/{self.pid(path)}/merge_requests/{iid}", data={"assignee_id": assignee_id})

    def close_mr(self, path, iid):
        return self.req("PUT", f"/projects/{self.pid(path)}/merge_requests/{iid}", data={"state_event": "close"})

    def merge_mr(self, path, iid):
        return self.req("PUT", f"/projects/{self.pid(path)}/merge_requests/{iid}/merge")

    # ---- pipelines
    def pipelines(self, path, sha):
        return self.req("GET", f"/projects/{self.pid(path)}/pipelines", params={"sha": sha, "per_page": 5})

    # ---- groups
    def group_projects(self, group):
        """All non-archived projects of a group, including sub-groups."""
        out = []
        for page in range(1, 51):
            r = self.req(
                "GET",
                f"/groups/{self.pid(group)}/projects",
                ok404=True,
                params={"include_subgroups": "true", "archived": "false", "simple": "true", "per_page": 100, "page": page},
            )
            if r is None:
                raise GitLabError(f"找不到分组 {group}（路径写错，或 Token 没有权限）", 404)
            out += r
            if len(r) < 100:
                break
        return out

    # ---- users
    def users(self, search):
        return self.req("GET", "/users", params={"search": search, "active": "true", "per_page": 10})

    def me(self):
        return self.req("GET", "/user")
