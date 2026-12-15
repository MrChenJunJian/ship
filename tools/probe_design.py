"""Read one Confluence page with the settings saved in the app and show what the design parser finds.
Usage: python tools/probe_design.py 92782230   (prints no secrets; read-only)"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8")

from app import db, design  # noqa: E402
from app.confluence import Confluence  # noqa: E402
from app.sqlx import html_to_text  # noqa: E402

page = Confluence().page(sys.argv[1])
projects = db.q("SELECT * FROM projects")
print("TITLE:", page["title"])
text = html_to_text(page["body"])
i = text.rfind(design.HEADING)
print("--- text from the last 涉及工程 (max 1500 chars) ---")
print(text[i:i + 1500] if i >= 0 else "(没有找到「涉及工程」)")
print("--- parsed ---")
r = design.parse_design(page["title"], page["body"], projects)
print({k: v for k, v in r.items() if k != "title"})
print("projects in list:", len(projects))
