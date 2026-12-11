#!/usr/bin/env python
# mcp/server.py — one parameterized MCP server per product.
#
# Select a product with:  python server.py microceph
# or via env:             AI_PRODUCT=microceph python server.py
#
# The product is resolved from config.yaml into {code, docs, issues} blocks,
# and tools are registered ONLY for the blocks that exist. build_server also
# returns the plain functions (TOOL_FUNCS) so hub.py can reuse them.

import argparse
import os
import subprocess
import sys
import re
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import chromadb
from mcp.server.mcpserver import MCPServer

from lib import config as cfg
from lib import fanout
from lib import gh_issues
from lib import lp_issues
from lib import redmine_issues
from lib import embedding
from lib import log

_CHROMA = None


def _chroma():
    global _CHROMA
    if _CHROMA is None:
        _CHROMA = chromadb.PersistentClient(str(cfg.path("chroma_dir")))
    return _CHROMA


STATE_HELP = {
    "launchpad": "state: '' = all (default; best for 'have we seen this?'), 'open', "
                 "'closed', 'fixed', or a Launchpad status like 'Triaged' or 'Fix Committed'.",
    "github": "state: '' = all (default), 'open', or 'closed'.",
    "redmine": "state: '' = all (default), 'open', 'closed', or one of this "
               "tracker's status names (an unknown value lists them).",
}

CODE_OUT_CHARS = 8000

def _ensure_docs_fresh(product: str) -> None:
    """Reindex JUST this product's docs if the embedder changed since indexing."""
    if embedding.fingerprint_mismatch(f"{product}_docs"):
        log.warning(f"    [{product}] docs index stale (embedder changed); reindexing once...")
        subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent / "index_all.py"), product],
            check=False,
        )
        log.info(f"    [{product}] reindex complete")
    # if fingerprint matches, this is a no-op

def _make_dispatcher(tool_kind, query, state="", limit=10):
    """Return a function that, given a product name, runs THAT product's own
    search. This is what allows fan-out to dispatch each sibling through its
    own backend/collection, not the original product's."""
    def dispatch(p):
        r = cfg.resolve_optional(p)
        if r is None:
            return f"unknown product '{p}'"

        if tool_kind == "search_issues":
            issues = r["issues"]
            if not issues:
                return "no issue tracker configured"
            if issues["backend"] == "launchpad":
                return lp_issues.search(issues["path"], query,
                                        status=state or None, limit=limit)
            if issues["backend"] == "redmine":
                return redmine_issues.search(issues["path"], query,
                                             status=state or None, limit=limit)
            return gh_issues.search(issues["path"], query,
                                    state=state or None, limit=limit)

        if tool_kind == "search_prs":
            code = r["code"]
            if not code or code["backend"] != "github":
                return "no GitHub PRs for this product"
            return gh_issues.search_prs(code["path"], query,
                                        state=state or None, limit=limit)

        if tool_kind == "search_docs":
            # docs search needs this product's own chroma collection
            has_docs = bool(r["docs"] or (r["code"] and r["code"]["docs_dirs"]))
            if not has_docs:
                return "no docs indexed for this product"
            _ensure_docs_fresh(p)
            ef = embedding.get_embedding_function()
            col = _chroma().get_collection(f"{p}_docs", embedding_function=ef)
            res = col.query(query_texts=[query], n_results=max(1, min(int(limit or 5), 10)))
            docs = (res.get("documents") or [[]])[0]
            metas = (res.get("metadatas") or [[]])[0]
            if not docs:
                return "no docs matching this query"
            return "\n\n".join(
                f"[{i}] {(m or {}).get('source', '?')}\n{d}"
                for i, (d, m) in enumerate(zip(docs, metas), 1)
            )

        raise ValueError(f"unknown tool kind {tool_kind}")
    return dispatch

def _read_from_roots(rel_path: str, start: int, end: int,
                     roots: list, source_label: str) -> str:
    """Read numbered lines from a file found under any of `roots`."""
    p = Path(rel_path.strip())
    if not p.is_absolute():
        for root in roots:
            candidate = (root / p).resolve()
            if candidate.is_file():
                p = candidate
                break
        else:
            return f"no such file: {rel_path} (use a path exactly as shown by {source_label})"
    else:
        p = p.resolve()

    if not p.is_file():
        return f"no such file: {rel_path}"

    lines = p.read_text(errors="ignore").splitlines()
    if not lines:
        return f"{rel_path} is empty"

    s = max(1, int(start or 1))
    e = min(len(lines), max(s, int(end or s + 199)), s + 399)
    body = "\n".join(f"{n:>5}  {lines[n-1]}" for n in range(s, e+1))
    return f"{p} — lines {s}-{e} of {len(lines)}\n{body}"

def build_server(product_name: str, r: dict):
    """r = cfg.resolve(product_name). Returns (mcp, port, TOOL_FUNCS)."""
    P = product_name
    TOOL_FUNCS = {}

    code, docs, issues = r["code"], r["docs"], r["issues"]
    has_docs = bool((code and code["docs_dirs"]) or docs)
    has_code = bool(code)
    has_issues = bool(issues)
    has_prs = bool(code and code["backend"] == "github")

    mcp = MCPServer(f"{P}-hat", description=r["description"])

    # --- code-derived values ---
    REPO = (cfg.path("repos_dir") / P).resolve() if code else None
    REPO_STR = str(REPO) if REPO else ""
    LANG = code.get("lang") if code else None
    DOCS_DIRS = list(code.get("docs_dirs", [])) if code else []
    PR_PATH = code["path"] if has_prs else None

    # --- issue-derived values ---
    ISSUE_BACKEND = issues["backend"] if issues else None
    ISSUE_PATH = issues["path"] if issues else None
    REDMINE_BASE_URL = issues.get("base_url") if issues else None

    col = _chroma().get_or_create_collection(f"{P}_docs") if has_docs else None

    DOC_ROOTS = []
    if code and code["docs_dirs"]:
        repo = cfg.path("repos_dir") / product_name
        for d in code["docs_dirs"]:
            DOC_ROOTS.append(repo / d)
    for src in r["docs"]:
        if src["backend"] in ("github", "launchpad"):
            slug = src["path"].split("/")[-1]
            DOC_ROOTS.append(cfg.path("repos_dir") / product_name / "_docs" / slug)
        elif src["backend"] == "discourse":
            DOC_ROOTS.append(cfg.path("discourse_dir") / product_name)

    # ==================== DOCS TOOLS ====================
    if has_docs:
        def search_docs(query: str, top_k: int = 5) -> str:
            # fanout uses the same dispatcher; top_k is folded into the query
            return fanout.fanout(
                P, query, "search_docs",
                _make_dispatcher("search_docs", query, limit=top_k),
            )

        def get_doc(doc_path: str, start: int = 1, end: int = 200) -> str:
            return _read_from_roots(doc_path, start, end, DOC_ROOTS, "search_docs")

    # ==================== CODE TOOLS ====================
    if has_code:
        _STOP = {"the", "and", "for", "with", "from", "that", "this", "not", "named",
                 "module", "error", "errors", "failed", "fail", "found", "file", "such",
                 "cannot", "could", "unable", "line", "none", "true", "false", "no",
                 "has", "have", "was", "are", "can", "into", "when", "while"}
        _EDGE = "\"'`()[]{}<>,;:.!?"
        _TEST_RE = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*$|_test\.\w+$")
        MAX_FILES_SHOWN = 15

        def _code_words(q):
            out = []
            for t in q.split():
                t = t.strip(_EDGE)
                if len(t) > 2 and t.lower() not in _STOP and t not in out:
                    out.append(t)
            return out[:8]

        def search_code(query: str, glob: str | None = None) -> str:
            q = (query or "").strip()
            if not q:
                return "empty query — pass an identifier, config key, or error fragment"
            g = glob or LANG
            filt = ["--glob", g] if g else []
            for d in DOCS_DIRS:
                filt += ["--glob", f"!{d}/**"]

            def rg(args, pattern, paths=(".",)):
                return subprocess.run(["rg", "-F", *args, *filt, "-e", pattern, "--", *paths],
                                      cwd=REPO_STR, capture_output=True, text=True, timeout=30)

            def files_with(pattern):
                res = rg(["-l"], pattern)
                if res.returncode == 2 and not res.stdout:
                    raise RuntimeError((res.stderr or "").strip()[:300])
                return [f.removeprefix("./") for f in res.stdout.splitlines()]

            try:
                used, note = q, ""
                files = files_with(q)                     # 1. whole phrase, literal
                if not files:                             # 2. most specific single word
                    cands = []
                    for w in _code_words(q):
                        fs = files_with(w)
                        if fs:
                            cands.append((len(fs), w, fs))
                    if not cands:
                        return f"no matches for '{q}'" + (f" in {g}" if g else "")
                    cands.sort()
                    _, used, files = cands[0]
                    note = (f"(no exact match for the whole phrase; showing the most "
                            f"specific word that matched: '{used}')\n")
                    if len(files) > 60:
                        return (f"no exact match for '{q}'. Its most specific word "
                                f"'{used}' appears in {len(files)} files, which is too "
                                f"common to be useful. For error messages, search_issues "
                                f"is usually better. Otherwise search a more specific "
                                f"identifier, or narrow with glob.")

                files.sort(key=lambda f: (bool(_TEST_RE.search(f)), f))
                n_test = sum(1 for f in files if _TEST_RE.search(f))
                shown = files[:MAX_FILES_SHOWN]
                res = rg(["-n", "-C", "2", "--max-count", "5", "--max-columns", "300",
                          "--no-heading", "--with-filename"], used, shown)
            except subprocess.TimeoutExpired:
                return "search_code timed out — use one distinctive identifier"
            except RuntimeError as e:
                return f"search_code error: {e}"

            body = "\n".join(l.removeprefix("./") for l in res.stdout.splitlines())
            head = (f"{note}{len(files)} files match '{used}' ({n_test} are tests); "
                    f"showing up to 5 matches from {len(shown)} files, non-test first:\n")
            if len(files) > len(shown):
                head += ("other matching files: " + ", ".join(files[len(shown):len(shown) + 10])
                         + (" …" if len(files) > len(shown) + 10 else "") + "\n")
            out = head + body
            if len(out) > CODE_OUT_CHARS:
                out = out[:CODE_OUT_CHARS] + "\n[output truncated — narrow with glob or get_code]"
            return out

        def get_code(rel_path: str, start: int = 1, end: int = 200) -> str:
            return _read_from_roots(rel_path, start, end, [REPO], "search_code")

        def git_update() -> str:
            res = subprocess.run(["git", "-C", REPO_STR, "pull"],
                                 capture_output=True, text=True, timeout=60)
            return (res.stdout + res.stderr)[-1500:]

        def git_history(query: str, path: str | None = None, max_commits: int = 10) -> str:
            n = max(1, min(int(max_commits or 10), 20))
            cmd = ["git", "-C", REPO_STR, "log", "-S", query, f"--max-count={n}",
                   "--date=short", "--format=%h %ad %s"]
            if path:
                cmd += ["--", path]
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            except subprocess.TimeoutExpired:
                return "git_history timed out — pass a path to narrow the search"
            if res.returncode != 0:
                return f"git_history error: {res.stderr.strip()[:300]}"
            lines = res.stdout.strip().splitlines()
            if not lines:
                return f"no commits found that add or remove '{query}'"
            out = []
            for ln in lines:
                sha = ln.split()[0]
                try:
                    t = subprocess.run(["git", "-C", REPO_STR, "describe", "--contains",
                                        "--tags", sha],
                                       capture_output=True, text=True, timeout=10)
                    tag = (t.stdout.strip().split("~")[0].split("^")[0]
                           if t.returncode == 0 else "not in any release tag yet")
                except subprocess.TimeoutExpired:
                    tag = "?"
                out.append(f"{ln}   [in: {tag}]")
            return ("commits (newest first; 'in' = nearest tag containing the commit):\n"
                    + "\n".join(out))

        def git_version() -> str:
            res = subprocess.run(["git", "-C", REPO_STR, "describe", "--tags", "--always"],
                                 capture_output=True, text=True, timeout=10)
            return res.stdout.strip() or "unknown (no tags)"

    # ==================== ISSUE TOOLS ====================
    if has_issues:
        def search_issues(query: str, state: str = "", limit: int = 10) -> str:
            return fanout.fanout(
                P, query, "search_issues",
                _make_dispatcher("search_issues", query, state=state, limit=limit),
            )

        def get_issue(issue_id: int, comments_offset: int = 0,
                      comments_limit: int = 10) -> str:
            kw = dict(comments_offset=comments_offset, comments_limit=comments_limit)
            if ISSUE_BACKEND == "launchpad":
                return lp_issues.get_issue(ISSUE_PATH, issue_id, **kw)
            if ISSUE_BACKEND == "redmine":
                return redmine_issues.get_issue(ISSUE_PATH, issue_id, **kw)
            return gh_issues.get_issue(ISSUE_PATH, issue_id, **kw)

    if has_prs:
        def search_prs(query: str, state: str = "", limit: int = 10) -> str:
            return fanout.fanout(
                P, query, "search_prs",
                _make_dispatcher("search_prs", query, state=state, limit=limit),
            )

        def get_pr(number: int) -> str:
            return gh_issues.get_issue(PR_PATH, number, comments_limit=0)

    if has_issues or has_prs:
        def refresh_issues() -> str:
            out = []
            if ISSUE_BACKEND == "launchpad":
                out.append(lp_issues.refresh(ISSUE_PATH))
            elif ISSUE_BACKEND == "redmine":
                out.append(redmine_issues.refresh(REDMINE_BASE_URL, ISSUE_PATH))
            elif ISSUE_BACKEND == "github":
                out.append(gh_issues.refresh(ISSUE_PATH))   # includes PRs of ISSUE_PATH
            # PRs live in the code repo; sync them separately unless already covered
            if has_prs and not (ISSUE_BACKEND == "github" and ISSUE_PATH == PR_PATH):
                out.append(gh_issues.refresh_prs(PR_PATH))
            return "\n".join(out)

    # ==================== REGISTRATION ====================
    def reg(fn, name, desc):
        mcp.add_tool(fn, name=name, description=desc)
        TOOL_FUNCS[name] = fn

    if has_docs:
        reg(search_docs, "search_docs",
            f"Semantic search of the {P} documentation. A natural-language phrase is "
            f"fine. Returns the top passages with their source path. Use for how-to, "
            f"concept, and configuration questions.")
        reg(get_doc, "get_doc",
            f"Read numbered lines from a {P} documentation file, using the path "
            f"from search_docs. Default lines 1-200; max 400 per call.")

    is_git = bool(code and code["backend"] in ("github", "launchpad"))

    if has_code:
        reg(search_code, "search_code",
            f"Search the {P} source tree (docs excluded). Pass LITERAL text, not regex: "
            f"an identifier, config key, or exact error fragment. The whole query is "
            f"tried as one literal phrase first; if nothing matches, the most "
            f"specific single word is searched instead (and flagged). Non-test files are listed first. "
            f"Optional glob, e.g. '*.py'. Returns relative/path:line matches with 2 lines of context; "
            f"then call get_code to read surrounding lines.")
        reg(get_code, "get_code",
            f"Read numbered lines from a code file in the {P} repo, using the relative path "
            f"from search_code. Default lines 1-200; max 400 per call.")

    if has_code and is_git:
        reg(git_history, "git_history",
            f"Find commits in {P} that added or removed an exact string (git log -S), "
            f"with date, subject, and the nearest release tag containing each commit. "
            f"Use for 'when was X added/changed/fixed?'. Optional path narrows it.")
        reg(git_version, "git_version",
            f"Current checked-out version (git describe) of the {P} repo.")
        reg(git_update, "git_update",
            f"Pull the latest {P} source. Maintenance tool; not for answering questions.")

    if has_issues:
        reg(search_issues, "search_issues",
            f"Keyword search of the {P} bug tracker. Pass 2-4 distinctive keywords or "
            f"an exact error fragment, not a sentence; all words must match, and if "
            f"none do, results matching any word are shown and flagged. "
            f"{STATE_HELP.get(ISSUE_BACKEND, '')} Returns IDs, status, titles, URLs; "
            f"then call get_issue on the best 1-3.")
        reg(get_issue, "get_issue",
            f"Full details for one {P} issue/bug: status, milestone, description, and "
            f"the most relevant comments (picked by relevance, shown in thread order). "
            f"If the fix or workaround isn't shown, call again with comments_offset=5, "
            f"10, ... as the output suggests. If it says DUPLICATE OF, fetch that bug too.")

    if has_prs:
        reg(search_prs, "search_prs",
            f"Keyword search of {P} pull requests, 1-3 keywords. state: '' (all), "
            f"'open', 'closed', or 'merged'. Then call get_pr(<number>).")
        reg(get_pr, "get_pr",
            f"Details of one {P} pull request (state incl. merged, description) by number.")

    if has_issues or has_prs:
        reg(refresh_issues, "refresh_issues",
            f"Re-sync {P} issues/PRs into the local snapshot. Maintenance tool; "
            f"not for answering questions.")

    return mcp, r["port"], TOOL_FUNCS


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("product", nargs="?", default=os.environ.get("AI_PRODUCT"))
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    if not args.product:
        raise SystemExit("usage: server.py <product>  (or set AI_PRODUCT)")

    r = cfg.resolve(args.product)
    mcp, port, _ = build_server(args.product, r)
    port = args.port or port

    has_docs = bool(r["docs"] or (r["code"] and r["code"]["docs_dirs"]))
    print(f"serving {args.product} on port {port} "
          f"(code={'Y' if r['code'] else 'N'}, docs={'Y' if has_docs else 'N'}, "
          f"issues={'Y' if r['issues'] else 'N'})", flush=True)

    mcp.run(transport="streamable-http", host="0.0.0.0", port=port,
            streamable_http_path="/mcp")


if __name__ == "__main__":
    main()
