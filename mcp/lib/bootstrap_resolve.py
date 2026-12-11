#!/usr/bin/env python3
# lib/bootstrap_resolve.py — emit resolved product fields as KEY=value lines
# for bootstrap.sh. Keeps ALL config parsing in Python; bash never touches YAML.

import shlex
import sys
from pathlib import Path

MCP_DIR = Path(__file__).resolve().parent.parent   # lib/ -> mcp/
sys.path.insert(0, str(MCP_DIR))

from lib import config as cfg

name = sys.argv[1]
raw = cfg.product(name)
r = cfg.resolve(name)

code = r["code"] or {}
docs = r["docs"]
issues = r["issues"]

has_code = "y" if r["code"] else "n"
has_docs = "y" if (docs or (r["code"] and r["code"]["docs_dirs"])) else "n"
has_issues = "y" if issues else "n"


def emit(key, value):
    print(f"{key}={shlex.quote(str(value))}")


emit("NAME", name)
emit("PORT", raw.get("port", ""))
emit("DESC", raw.get("description", f"Canonical {name} documentation and source code"))
emit("HAS_CODE", has_code)
emit("HAS_DOCS", has_docs)
emit("HAS_ISSUES", has_issues)

# code fields
emit("CODE_BACKEND", code.get("backend", ""))
emit("CODE_PATH", code.get("path", ""))          # was CODE_REPO_FULL
emit("CODE_LANG", code.get("lang", ""))
emit("CODE_DOCS_DIRS", ",".join(code.get("docs_dirs", [])))
emit("CODE_PRIVATE", code.get("private", "false"))
emit("CODE_GIT_URL", code.get("git_url", ""))

# docs git-repo fields
docs_git_urls, docs_slugs, docs_privates = [], [], []
for src in r["docs"]:
    if src["backend"] in ("github", "launchpad"):
        slug = src["path"].split("/")[-1]
        docs_slugs.append(slug)
        docs_privates.append("true" if src.get("private", False) else "false")
        if src["backend"] == "launchpad":
            docs_git_urls.append(f"https://git.launchpad.net/{src['path']}")
        else:
            docs_git_urls.append(f"https://github.com/{src['path']}.git")

emit("DOCS_GIT_URLS", ",".join(docs_git_urls))
emit("DOCS_REPO_SLUGS", ",".join(docs_slugs))
emit("DOCS_PRIVATES", ",".join(docs_privates))

custom_docs = [s for s in r["docs"] if s["backend"] == "custom"]
custom_code = [r["code"]] if (r["code"] and r["code"]["backend"] == "custom") else []

emit("HAS_CUSTOM_CODE", "y" if custom_code else "n")
emit("HAS_CUSTOM_DOCS", "y" if custom_docs else "n")
emit("CUSTOM_CODE_SCRIPT", custom_code[0]["path"] if custom_code else "")
emit("CUSTOM_CODE_ARGS", " ".join(custom_code[0].get("args", [])) if custom_code else "")
emit("CUSTOM_DOCS_SCRIPTS", ",".join(s["path"] for s in custom_docs))
emit("CUSTOM_DOCS_ARGS", ",".join(" ".join(s.get("args", [])) for s in custom_docs))
