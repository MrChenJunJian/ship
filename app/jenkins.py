import time

import requests

from . import db


class JenkinsError(Exception):
    pass


def job_path(job: str) -> str:
    """'folder/sub/job' -> 'job/folder/job/sub/job/job'. A full URL is also accepted."""
    parts = [p for p in job.strip("/").split("/") if p]
    out = []
    for p in parts:
        if p != "job":
            out.append("job")
        out.append(p)
    return "/".join(out) if parts and parts[0] != "job" else "/".join(parts)


def localize(url: str, base: str) -> str:
    """Jenkins reports its own URLs with the host of its "Jenkins URL" setting (often an IP). Use the configured host."""
    from urllib.parse import urlparse, urlunparse

    if not url or not base:
        return url
    u, b = urlparse(url), urlparse(base)
    if u.netloc and b.netloc and u.netloc != b.netloc:
        return urlunparse((b.scheme, b.netloc, u.path, u.params, u.query, u.fragment))
    return url


class Jenkins:
    def __init__(self):
        s = db.get_settings()
        self.s = s
        self.base = s["jenkins_url"].rstrip("/")
        self.verify = s["verify_ssl"] == "1"
        if not self.base or not s["jenkins_user"]:
            raise JenkinsError("请先在「设置」里填写 Jenkins 地址、账号和 Token")
        self.http = requests.Session()
        self.http.auth = (s["jenkins_user"], s["jenkins_token"])
        self._crumb = None

    def job_url(self, job):
        if job.startswith("http"):
            return job.rstrip("/")
        return f"{self.base}/{job_path(job)}"

    def _local(self, url):
        """Jenkins may report its own URLs with another host name (Root URL setting). Talk to the configured host."""
        return localize(url, self.base)

    def _fetch_crumb(self) -> bool:
        try:
            c = self.http.get(f"{self.base}/crumbIssuer/api/json", timeout=15, verify=self.verify)
            if c.ok:
                j = c.json()
                self._crumb = (j["crumbRequestField"], j["crumb"])
                return True
        except (requests.RequestException, ValueError, KeyError):
            pass
        return False

    def req(self, method, url, **kw):
        url = self._local(url)
        extra = kw.pop("headers", {})

        def do():
            h = dict(extra)
            if method == "POST" and self._crumb:
                h[self._crumb[0]] = self._crumb[1]
            return self.http.request(method, url, headers=h, timeout=30, verify=self.verify, **kw)

        try:
            r = do()
            if r.status_code == 403 and method == "POST" and self._fetch_crumb():
                r = do()  # first/stale crumb: refresh and retry once
        except requests.RequestException as e:
            raise JenkinsError(f"连接 Jenkins 失败: {e}")
        return r

    @staticmethod
    def forbidden(r, what):
        who = r.headers.get("X-You-Are-Authenticated-As", "")
        perm = r.headers.get("X-Required-Permission", "")
        msg = f"{what}被拒绝(403)"
        if perm:
            msg += f"：账号{(' ' + who) if who else ''}缺少权限 {perm}"
        else:
            msg += "：这个账号没有权限"
        return msg + "。请让 Jenkins 管理员授权，或到 Jenkins 页面手动操作"

    def params_of(self, job):
        r = self.req(
            "GET",
            f"{self.job_url(job)}/api/json",
            params={"tree": "property[parameterDefinitions[name,type,defaultParameterValue[value],choices]]"},
        )
        if r.status_code >= 400:
            raise JenkinsError(f"Jenkins {r.status_code}: 读取 job 失败，检查 job 名")
        out = []
        for p in r.json().get("property", []):
            for d in p.get("parameterDefinitions", []) or []:
                out.append(
                    {
                        "name": d.get("name"),
                        "type": d.get("type", "").replace("ParameterDefinition", ""),
                        "default": (d.get("defaultParameterValue") or {}).get("value"),
                        "choices": d.get("choices"),
                    }
                )
        return out

    def trigger(self, job, params: dict) -> str:
        """returns queue item url"""
        r = self.req("POST", f"{self.job_url(job)}/buildWithParameters", data=params)
        if r.status_code not in (200, 201, 202):
            raise JenkinsError(f"触发失败 {r.status_code}: {r.text[:150]}")
        loc = r.headers.get("Location", "")
        if not loc:
            raise JenkinsError("Jenkins 没有返回队列地址")
        return loc.rstrip("/")

    def queue_build(self, queue_url):
        """None while waiting; (number, url) when started; raises if cancelled."""
        r = self.req("GET", f"{queue_url}/api/json")
        if r.status_code == 404:
            raise JenkinsError("队列项已过期")
        j = r.json()
        if j.get("cancelled"):
            raise JenkinsError("构建在队列中被取消")
        ex = j.get("executable")
        if ex:
            return ex["number"], self._local(ex["url"].rstrip("/"))
        return None

    def build_status(self, build_url):
        r = self.req("GET", f"{build_url}/api/json", params={"tree": "building,result"})
        j = r.json()
        return j.get("building"), j.get("result")

    def stop_build(self, build_url):
        r = self.req("POST", f"{build_url}/stop")
        if r.status_code == 403:
            raise JenkinsError(self.forbidden(r, "取消构建") + f"（{build_url}）")
        if r.status_code >= 400:
            raise JenkinsError(f"取消构建失败 {r.status_code}（{build_url}）")

    def console(self, build_url) -> str:
        r = self.req("GET", f"{build_url}/consoleText")
        return r.text if r.ok else ""

    def cancel_queue(self, queue_url):
        qid = queue_url.rstrip("/").rsplit("/", 1)[-1]
        r = self.req("POST", f"{self.base}/queue/cancelItem", params={"id": qid})
        if r.status_code == 403:
            raise JenkinsError(self.forbidden(r, "取消排队"))
        if r.status_code >= 400:
            raise JenkinsError(f"取消排队失败 {r.status_code}")

    def wait_build(self, build_url, stop, interval=5, timeout=3600):
        t0 = time.time()
        last = 0.0
        while time.time() - t0 < timeout:
            if stop():  # checked every second so a stop takes effect quickly
                return None
            if time.time() - last >= interval:
                last = time.time()
                building, result = self.build_status(build_url)
                if not building and result:
                    return result
            time.sleep(1)
        raise JenkinsError("等待构建超时")
