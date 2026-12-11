# lib/config.py — single loader for the deployment config.
from __future__ import annotations

import os
from pathlib import Path

import yaml

MCP_DIR = Path(__file__).resolve().parent.parent
# AI_MCP_CONFIG: point the eval at a frozen copy of the config/data.
CONFIG_PATH = Path(os.environ.get("AI_MCP_CONFIG") or (MCP_DIR / "config.yaml")).expanduser()

DEFAULTS = {
    "config": {
        "token_file": str(MCP_DIR / "env"),
        "comment_budget": 6000,
        "launchpad": {
            "consumer_name": "ai-mcp-reader",
            "access_levels": ["READ_PRIVATE"],
            "service_root": "production",
        },
        "repos_dir": str(MCP_DIR.parent / "data" / "repos"),
        "chroma_dir": str(MCP_DIR.parent / "data" / "chroma"),
        "issues_dir": str(MCP_DIR.parent / "data" / "issues"),
        "discourse_dir": str(MCP_DIR.parent / "data" / "discourse"),
        "data_dir": str(MCP_DIR.parent / "data"),
        "hide_private": False,   # True = search/get_issue never return private bugs
        "hub_port": 8100,
    },
    "products": {},
}

_cache = None


def load() -> dict:
    global _cache
    if _cache is None:
        data: dict = {}
        if CONFIG_PATH.exists():
            with open(CONFIG_PATH) as f:
                data = yaml.safe_load(f) or {}
        c = dict(DEFAULTS["config"])
        c.update(data.get("config") or {})
        lp = dict(DEFAULTS["config"]["launchpad"])
        lp.update((data.get("config") or {}).get("launchpad") or {})
        c["launchpad"] = lp
        _cache = {"config": c, "products": data.get("products") or {}}
    return _cache


def config() -> dict:
    return load()["config"]


def products() -> dict:
    return load()["products"]


def product(name: str) -> dict:
    p = products().get(name)
    if p is None:
        raise SystemExit(f"unknown product '{name}' in {CONFIG_PATH}")
    return dict(p)


def path(key: str) -> Path:
    return Path(config()[key]).expanduser()


def resolve(product_name: str) -> dict:
    """Normalize a raw product entry into {code, docs, issues} blocks."""
    raw = product(product_name)
    return {
        "name": product_name,
        "port": raw.get("port", 8000),
        "description": raw.get("description",
                               f"Canonical {product_name} documentation and source"),
        "related": raw.get("related", []),
        "domain_hint": raw.get("domain_hint", ""),
        "aliases": raw.get("aliases", []),
        "code": _code(raw.get("code"), product_name),
        "docs": _docs(raw.get("docs")),
        "issues": _issues(raw.get("issues"), product_name),
    }

def resolve_optional(product_name: str) -> dict | None:
    """Like resolve(), but returns None for an unknown product instead of
    raising. For cross-reference lookups (fan-out, related) where a bad name
    should be skipped, not fatal."""
    if product_name not in products():
        return None
    return resolve(product_name)

def _code(code, product_name):
    if code is None:
        return None
    backend = code.get("backend", "github")

    if backend == "custom":
        return {
            "backend": "custom",
            "path": code["path"],                      # executable script/binary
            "args": code.get("args", []),              # optional extra args
            "lang": code.get("lang"),                  # still applies to search_code
            "docs_dirs": code.get("docs_dirs", []),    # optional, in-tree docs
            "private": False,
            "git_url": None,
        }

    if backend == "svn":
        # placeholder for a future native backend; not implemented yet
        return {
            "backend": "svn",
            "path": code["path"],                      # the svn URL
            "lang": code.get("lang"),
            "docs_dirs": code.get("docs_dirs", []),
            "private": False,
            "git_url": None,
        }

    path_ = code.get("path", f"canonical/{product_name}")
    if backend == "launchpad":
        git_url = f"https://git.launchpad.net/{path_}"
    else:
        git_url = f"https://github.com/{path_}.git"

    return {
        "backend": backend,
        "path": path_,
        "lang": code.get("lang"),
        "docs_dirs": code.get("docs_dirs", []),
        "private": code.get("private", False),
        "git_url": git_url,
    }


def _docs(docs):
    if docs is None:
        return []
    if isinstance(docs, dict):
        docs = [docs]
    out = []
    for d in docs:
        backend = d.get("backend")

        if backend == "custom":
            out.append({
                "backend": "custom",
                "path": d["path"],
                "args": d.get("args", []),
            })
        elif backend == "discourse":
            out.append({
                "backend": "discourse",
                "base_url": d.get("base_url", "https://discourse.ubuntu.com"),
                "category_path": d.get("category_path", ""),
                "tag": d.get("tag", ""),
            })
        elif backend in ("github", "launchpad"):
            out.append({
                "backend": backend,
                "path": d["path"],
                "docs_dirs": d.get("docs_dirs", ["docs"]),
                "private": d.get("private", False),
            })
        else:
            raise ValueError(f"unknown docs backend: {backend}")
    return out


def _issues(issues, product_name):
    if issues is None:
        return None
    backend = issues.get("backend", "github")
    if backend == "redmine":
        return {"backend": "redmine", "base_url": issues["base_url"],
                "path": issues["path"]}
    if backend == "launchpad":
        return {"backend": "launchpad", "path": issues["path"]}
    return {"backend": "github",
            "path": issues.get("path", f"canonical/{product_name}")}
