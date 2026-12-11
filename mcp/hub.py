#!/usr/bin/env python
# mcp/hub.py — one MCP server for all products; every tool takes `product`.
#
# Generalist companion to the per-product servers: ~11 tools total instead of
# N servers x ~9 tools. Reuses the plain functions returned by build_server().
# Maintenance tools (git_update, refresh_issues) are never exposed here.

import difflib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver import MCPServer

from lib import config as cfg
from server import build_server

READ_TOOLS = {"search_docs", "search_code", "get_code", "get_doc", "git_history", "git_version",
              "search_issues", "get_issue", "search_prs", "get_pr"}
SOURCE_LABELS = (("search_docs", "docs"), ("search_issues", "issues"),
                 ("search_code", "code"), ("search_prs", "PRs"))


def _norm(p) -> str:
    return str(p or "").strip().lower().replace(" ", "-").replace("_", "-")


PRODUCTS, TOOLS, ALIASES = {}, {}, {}
for name in cfg.products():
    r = cfg.resolve(name)
    _, _, tools = build_server(name, r)
    PRODUCTS[name] = r
    TOOLS[name] = {k: v for k, v in tools.items() if k in READ_TOOLS}
    ALIASES[_norm(name)] = name
    for a in r.get("aliases", []):
        ALIASES[_norm(a)] = name

PRODUCT_IDS = ", ".join(sorted(PRODUCTS))


def _sources(p):
    return [label for tool, label in SOURCE_LABELS if tool in TOOLS[p]]


def _resolve(product):
    p = ALIASES.get(_norm(product))
    if p:
        return p, None
    close = difflib.get_close_matches(_norm(product), list(ALIASES), n=3, cutoff=0.6)
    hint = f" Did you mean: {', '.join(sorted({ALIASES[c] for c in close}))}?" if close else ""
    return None, f"unknown product '{product}'.{hint} Known products: {PRODUCT_IDS}."


def _dispatch(product, tool, **kw):
    p, err = _resolve(product)
    if err:
        return err
    fn = TOOLS[p].get(tool)
    if fn is None:
        have = ", ".join(sorted(TOOLS[p])) or "none"
        return f"{p} has no {tool} source. Tools available for {p}: {have}"
    try:
        return fn(**kw)
    except Exception as e:
        return f"error calling {tool} on {p}: {type(e).__name__}: {e}"


# ---------- tools ----------

def list_products() -> str:
    lines = []
    for n in sorted(PRODUCTS):
        r = PRODUCTS[n]
        lines.append(f"- {n}: {r['description']} [{', '.join(_sources(n)) or 'no sources'}]")
    return "\n".join(lines)


def get_product(product: str) -> str:
    p, err = _resolve(product)
    if err:
        return err
    r = PRODUCTS[p]
    out = [f"{p}: {r['description']}",
           f"  sources: {', '.join(_sources(p)) or 'none'}",
           f"  tools: {', '.join(sorted(TOOLS[p])) or 'none'}",
           f"  related products: {', '.join(r.get('related') or []) or 'none'}"]
    if r.get("aliases"):
        out.append(f"  also known as: {', '.join(r['aliases'])}")
    if r.get("issues"):
        out.append(f"  bug tracker: {r['issues']['backend']}")
    if r.get("domain_hint"):
        out.append(f"  hint: {r['domain_hint']}")
    return "\n".join(out)


def search_docs(product: str, query: str, top_k: int = 5) -> str:
    return _dispatch(product, "search_docs", query=query, top_k=top_k)


def search_issues(product: str, query: str, state: str = "", limit: int = 10) -> str:
    return _dispatch(product, "search_issues", query=query, state=state, limit=limit)


def get_issue(product: str, issue_id: int, comments_offset: int = 0,
              comments_limit: int = 10) -> str:
    return _dispatch(product, "get_issue", issue_id=issue_id,
                     comments_offset=comments_offset, comments_limit=comments_limit)


def search_prs(product: str, query: str, state: str = "", limit: int = 10) -> str:
    return _dispatch(product, "search_prs", query=query, state=state, limit=limit)


def get_pr(product: str, number: int) -> str:
    return _dispatch(product, "get_pr", number=number)


def search_code(product: str, query: str, glob: str | None = None) -> str:
    return _dispatch(product, "search_code", query=query, glob=glob)


def get_code(product: str, rel_path: str, start: int = 1, end: int = 200) -> str:
    return _dispatch(product, "get_code", rel_path=rel_path, start=start, end=end)


def get_doc(product: str, doc_path: str, start: int = 1, end: int = 200) -> str:
    return _dispatch(product, "get_doc", doc_path=doc_path, start=start, end=end)

def git_history(product: str, query: str, path: str | None = None,
                max_commits: int = 10) -> str:
    return _dispatch(product, "git_history", query=query, path=path,
                     max_commits=max_commits)


def git_version(product: str) -> str:
    return _dispatch(product, "git_version")


# ---------- registration ----------

mcp = MCPServer("canonical-hub", description="Canonical product docs, bugs, PRs, and source")

P = "product: a product id from list_products (aliases accepted)."

mcp.add_tool(list_products, name="list_products",
             description=f"List the products you can query, with their sources. "
                         f"Product ids: {PRODUCT_IDS}. Call this if unsure which product "
                         f"a question is about.")
mcp.add_tool(get_product, name="get_product",
             description="Details for one product: sources, tools, related products, "
                         "and a hint about what it covers. Use to decide between "
                         "similar products or find a related one to search next.")
mcp.add_tool(search_docs, name="search_docs",
             description=f"Semantic search of one product's documentation. {P} "
                         f"A natural-language phrase is fine. Returns the top passages "
                         f"with their source path.")
mcp.add_tool(search_issues, name="search_issues",
             description=f"Keyword search of one product's bug tracker. {P} Pass 2-4 "
                         f"distinctive keywords or an exact error fragment, not a sentence; "
                         f"all words must match, and if none do, results matching any word "
                         f"are shown and flagged. state: '' = all (default; best for 'have "
                         f"we seen this?'), 'open', 'closed'; Launchpad products also "
                         f"accept 'fixed' or an exact status like 'Fix Committed'; "
                         f"Redmine products accept their own status names. Returns "
                         f"IDs, status, titles, URLs; then call get_issue on the best 1-3.")
mcp.add_tool(get_issue, name="get_issue",
             description=f"Full details for one issue/bug by ID: status, milestone, "
                         f"description, and the most relevant comments (picked by "
                         f"relevance, shown in thread order with comment numbers). {P} "
                         f"If the fix or workaround isn't shown, call again with "
                         f"comments_offset=5, 10, ... as the output suggests. If it says "
                         f"DUPLICATE OF, fetch that bug too.")
mcp.add_tool(search_prs, name="search_prs",
             description=f"Keyword search of one product's pull requests (GitHub-hosted "
                         f"code only), 1-3 keywords. {P} state: '' (all), 'open', "
                         f"'closed', 'merged'. Then call get_pr.")
mcp.add_tool(get_pr, name="get_pr",
             description=f"Details of one pull request by number (state incl. merged, "
                         f"description), after search_prs. {P}")
mcp.add_tool(search_code, name="search_code",
             description=f"Search one product's source tree (docs excluded). {P} Pass "
                         f"LITERAL text, not regex: an identifier, config key, or exact "
                         f"error fragment. The whole query is tried as a phrase first; if "
                         f"nothing matches, lines matching any word are shown and flagged. "
                         f"Optional glob, e.g. '*.py'. Returns relative/path:line matches "
                         f"with context; then use get_code.")
mcp.add_tool(get_code, name="get_code",
             description=f"Read a code file's lines, path from search_code. {P}")
mcp.add_tool(get_doc, name="get_doc",
             description=f"Read a documentation file's lines, path from search_docs. {P}")
mcp.add_tool(git_history, name="git_history",
             description=f"Find commits that added or removed an exact string (git log -S), "
                         f"with date, subject, and the nearest release tag containing each "
                         f"commit. {P} Use for 'when was X added/changed/fixed?'.")
mcp.add_tool(git_version, name="git_version",
             description=f"Current checked-out version of a product's repo, to compare "
                         f"with release tags from git_history. {P}")


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="0.0.0.0",
            port=int(cfg.config().get("hub_port", 8100)),
            streamable_http_path="/mcp")
