"""Pure helpers: project type, ordering, branch templates, artifact parsing."""
import re
from datetime import date

# Type order (used to sort and group projects): 公共组件 > 业务组件 > 业务中心 > (未匹配) > 应用组件 > 应用层
TYPES = {
    "common": ("公共组件", 0),
    "bizcomp": ("业务组件", 1),
    "center": ("业务中心", 2),
    "other": ("其他", 3),
    "appcomp": ("应用组件", 4),
    "app": ("应用层", 5),
}


def detect_type(name: str) -> str:
    n = name.rsplit("/", 1)[-1].lower()
    if n in ("biz-commons", "biz-common-component", "biz-modules-component") or n.startswith(
        ("biz-common", "biz-modules")
    ):
        return "common"
    if n.startswith("direct-center-"):
        return "bizcomp"
    if n.startswith("biz-center-"):
        return "center"
    if n.endswith("-component"):
        return "appcomp"
    if re.fullmatch(r"biz-.+-application", n):
        return "app"
    return "other"

def type_rank(t: str) -> int:
    return TYPES.get(t, TYPES["other"])[1]


def type_label(t: str) -> str:
    return TYPES.get(t, TYPES["other"])[0]


def render_branch(template: str, today: date | None = None) -> str:
    """release-v{YYYY}.{MM}.{DD} -> release-v2026.12.10 ; {date} = YYYY.MM.DD"""
    d = today or date.today()
    return (
        template.replace("{date}", f"{d:%Y.%m.%d}")
        .replace("{YYYY}", f"{d:%Y}")
        .replace("{MM}", f"{d:%m}")
        .replace("{DD}", f"{d:%d}")
    )


DEFAULT_ARTIFACT_RE = r"[A-Za-z][\w.\-]*?-\d{14}\.(?:jar|war)"


def find_artifact(text: str, project_name: str = "", pattern: str = "") -> str:
    """Pick the artifact name from a Jenkins console. Prefer the one named after the project."""
    try:
        rx = re.compile(pattern or DEFAULT_ARTIFACT_RE)
    except re.error:
        rx = re.compile(DEFAULT_ARTIFACT_RE)
    found = []
    for m in rx.finditer(text):
        s = m.group(1) if m.groups() else m.group(0)
        if s not in found:
            found.append(s)
    if not found:
        return ""
    short = project_name.rsplit("/", 1)[-1]
    for s in reversed(found):
        if short and s.startswith(short + "-"):
            return s
    return found[-1]


def resolve_job(template: str, gitlab_path: str, job: str = "") -> str:
    """Jenkins job of a project. An empty job (or one equal to the project name) uses the template."""
    short = gitlab_path.rsplit("/", 1)[-1]
    if job and job != short:
        return job
    return (template or "{name}").replace("{name}", short)


def build_params(s: dict, extra: dict, branch: str, env: str, all_envs: list[str]) -> dict:
    """Jenkins build parameters.
    env param empty -> every env is a boolean parameter: the chosen one is true, the others false.
    env param set   -> a single parameter that carries the env name."""
    params = dict(extra)
    params[s["jenkins_branch_param"] or "branch"] = branch
    if s.get("jenkins_env_param"):
        params[s["jenkins_env_param"]] = env
    else:
        for e in all_envs:
            if e and e != env:
                params[e] = "false"
        params[env] = "true"
    return params
