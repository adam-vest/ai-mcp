#!/usr/bin/env python
# mcp/refresh_all.py — daily maintenance for every product in config.yaml.
#
# Order:
#   1. clone/pull code repos        (code: block)
#   2. clone/pull separate docs repos (docs: blocks with backend git)
#   3. materialize discourse categories (docs: blocks with backend discourse)
#   4. index all docs                (manifest-incremental)
#   5. sync issues                   (gh / lp / redmine)

import os
import subprocess
import sys
import argparse
import sys
from pathlib import Path

# make `lib` importable
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, os.getcwd())

from lib import config as cfg
from lib import gh_issues, lp_issues
from lib import run_custom
from lib import log

# redmine is optional; import lazily so GitHub-only users don't need the dep.
try:
    from lib import redmine_issues
except ImportError:
    redmine_issues = None


def _run(cmd, timeout=600):
    label = " ".join(cmd[:2])
    print(f"  -> {label}...", flush=True)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.stdout.strip():
        print(r.stdout[-400:], flush=True)
    return (r.stdout + r.stderr).strip()[-400:]


def _clone_or_pull(git_url: str, dest: Path, private: bool) -> None:
    """Clone if absent, pull if present. private=True flips github to SSH."""
    if (dest / ".git").exists():
        _run(["git", "-C", str(dest), "pull"])
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    if private and git_url.startswith("https://github.com/"):
        git_url = git_url.replace("https://github.com/", "git@github.com:", 1)
    _run(["git", "clone", "--depth", "1", git_url, str(dest)])


def _sync_custom(name: str, r: dict) -> None:
    code = r["code"]
    if code and code["backend"] == "custom":
        run_custom.run(name, code, "code")
    for src in r["docs"]:
        if src["backend"] == "custom":
            run_custom.run(name, src, "docs")


# --- 1. code repos ---

def _sync_code(name: str, r: dict) -> None:
    code = r["code"]
    if not code:
        return
    dest = cfg.path("repos_dir") / name
    _clone_or_pull(code["git_url"], dest, code.get("private", False))


# --- 2. separate docs repos ---

def _sync_docs_repos(name, r):
    for src in r["docs"]:
        if src["backend"] not in ("github", "launchpad"):
            continue
        slug = src["path"].split("/")[-1]
        dest = cfg.path("repos_dir") / name / "_docs" / slug
        if src["backend"] == "launchpad":
            git_url = f"https://git.launchpad.net/{src['path']}"
        else:
            git_url = f"https://github.com/{src['path']}.git"
        _clone_or_pull(git_url, dest, private=src.get("private", False))


# --- 3. discourse ---

def _sync_discourse(name: str, r: dict) -> None:
    import discourse_fetch
    for src in r["docs"]:
        if src.get("backend") == "discourse":
            discourse_fetch.fetch_product(name, src)


# --- 4. docs index ---

def _sync_index() -> None:
    _run([sys.executable, str(Path(__file__).resolve().parent / "index_all.py")])


# --- 5. issues ---

def _sync_issues(name, r):
    issues = r["issues"]
    if not issues:
        return
    backend = issues["backend"]
    if backend == "launchpad":
        print(lp_issues.refresh(issues["path"]), flush=True)
    elif backend == "redmine":
        print(redmine_issues.refresh(issues["base_url"], issues["path"]), flush=True)
    else:
        print(gh_issues.refresh(issues["path"]), flush=True)

# --- 6. pull requests ---

def _sync_prs(name, r):
    """Sync GitHub PRs for products whose code is on GitHub but whose issue
    backend is NOT github (so the normal issue sync didn't pull GitHub PRs)."""
    code = r["code"]
    issues = r["issues"]
    if code and code["backend"] == "github":
        if not issues or issues["backend"] != "github":
            print(gh_issues.refresh_prs(code["path"]), flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cron", action="store_true",
                    help="quiet mode: only mile markers and failures")
    args = ap.parse_args()
    log.setup(cron=args.cron)

    products = cfg.products()

    log.info("== code repos ==")
    for name in products:
        log.info(f"{name}...")
        r = cfg.resolve(name)
        _sync_code(name, r)

    log.info("== docs repos ==")
    for name in products:
        log.info(f"{name}...")
        r = cfg.resolve(name)
        _sync_docs_repos(name, r)

    log.info("== discourse ==")
    for name in products:
        log.info(f"{name}...")
        r = cfg.resolve(name)
        _sync_discourse(name, r)

    log.info("== custom sources ==")
    for name in products:
        r = cfg.resolve(name)
        _sync_custom(name, r)

    log.info("== index docs ==")
    _sync_index()

    log.info("== issues ==")
    for name in products:
        log.info(f"{name}...")
        r = cfg.resolve(name)
        _sync_issues(name, r)

    log.info("== pull requests (github-code / non-github-issues) ==")
    for name in products:
        r = cfg.resolve(name)
        _sync_prs(name, r)

    log.info("done.")


if __name__ == "__main__":
    main()
