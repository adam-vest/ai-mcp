# lib/fanout.py — cross-product search fan-out.
#
# When a search on a product finds nothing (or a related product is clearly
# stronger), also check the product's `related` list (operator-ordered by
# relevance) and either hint at, or directly return, sibling results.
#
# Rules (v1, rule-based, no embeddings):
#   * walk `related` in list order, checking at most MAX_SIBLINGS (3)
#   * stop early at the first sibling with >= STRONG_HITS (8)
#   * primary HAS results  -> return them + a one-line hint for the strongest sibling
#   * primary EMPTY        -> auto-search the strongest sibling + inline a capped
#                             block of its results, plus an optional "[also]" hint
#   * none of the siblings have hits -> omit the related block (or say so)

import os
import importlib

from lib import config as cfg
from lib import log

MAX_SIBLINGS = 3
STRONG_HITS = 5
RELATED_CAP = 3          # results to inline from an auto-searched sibling


def _count_hits(result: str) -> int:
    """Best-effort hit count from a tool result string.

    The search tools return a first line like '7 issues (call get_issue...)'
    or 'no bugs for ...'. Parse the leading integer where possible; fall back
    to 0 when a result clearly says 'no ...'/'empty'.
    """
    if not result:
        return 0
    low = result.lower()
    if "no " in low[:40] and ("match" in low or "bug" in low or "issue" in low or "result" in low):
        return 0
    # try to grab the leading integer (e.g. '7 issues ...', '3 matches ...')
    import re
    m = re.match(r"\s*(\d+)\s+", result)
    return int(m.group(1)) if m else 0


def fanout(product: str, query: str, tool_name: str, backend_fn) -> str:
    """Run `backend_fn(product, query, ...)` and weave in related-product results.

    backend_fn is a callable such as:
        lambda p: lp_issues.search(p, query, limit=...)   # (already bound query)
    Must return the same kind of string the direct search returns.
    """
    primary = backend_fn(product)

    related = cfg.resolve(product).get("related") or []
    related = [r for r in related if r and cfg.resolve_optional(r) is not None]

    if not related:
        return primary

    # --- walk related in order, capped, early-exit on a strong sibling ---
    hits = {}          # product -> hit count
    checked = []
    winner = None      # product with >= STRONG_HITS, first in order
    for r in related[:MAX_SIBLINGS]:
        result = backend_fn(r)
        c = _count_hits(result)
        hits[r] = c
        checked.append(r)
        if c >= STRONG_HITS:
            winner = r
            break

    if not checked:
        return primary

    # strongest sibling among those checked (winner if present, else max count)
    if winner:
        top = winner
    else:
        top = max(checked, key=lambda r: hits[r])

    primary_empty = _count_hits(primary) == 0

    if primary_empty:
        out = [primary] if primary else [f"[{product}] 0 results"]
        if hits[top] > 0:
            inline = _capped_results(backend_fn(top), RELATED_CAP)
            out.append(f"[related: {top}] (auto-searched) {inline}")
        others = [r for r in checked if r != top and hits[r] > 0]
        if others:
            nxt = others[0]
            out.append(f"[also] {nxt} has {hits[nxt]} more — "
                       f"run {tool_name}(\"{nxt}\", \"{query}\") to see them")
        elif hits[top] == 0:
            out.append("[related] related products also returned nothing")
        return "\n\n".join(out)

    # primary has results: hint the strongest sibling only
    if hits[top] > 0:
        return (primary
                + f"\n\n[related] {top} has {hits[top]} more — "
                + f"run {tool_name}(\"{top}\", \"{query}\") to see them")
    return primary


def _capped_results(result: str, cap: int) -> str:
    """Return only the first `cap` result lines from a search result string."""
    lines = result.splitlines()
    # keep the header line (e.g. '8 issues ...') plus the first cap entries
    kept = lines[:1] + lines[1:1 + 2 * cap]   # each result is ~2 lines (text + url)
    return "\n".join(kept)
