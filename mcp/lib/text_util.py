# lib/text_util.py — small shared helpers for tool output and FTS queries.
from __future__ import annotations

import re

_HAS_WORD = re.compile(r"\w")
MAX_FTS_TOKENS = 8


def clip(s: str | None, n: int) -> str:
    """Trim long text but keep the START and the END: on bug trackers the
    workaround / resolution is often at the end of a long description."""
    s = (s or "").strip()
    if n <= 0 or len(s) <= n:
        return s
    half = n // 2
    return f"{s[:half]}\n[… {len(s) - n} chars omitted …]\n{s[-half:]}"


def fts_tokens(query: str | None) -> list[str]:
    """Split a model's query into FTS5-safe tokens: double quotes stripped,
    punctuation-only tokens dropped (they cause FTS5 syntax errors)."""
    out = []
    for t in (query or "").split():
        t = t.replace('"', "")
        if _HAS_WORD.search(t):
            out.append(t)
    return out[:MAX_FTS_TOKENS]


def fts_match(tokens: list[str], op: str = "AND") -> str:
    """FTS5 MATCH expression; each token is a quoted prefix phrase."""
    sep = " OR " if op.upper() == "OR" else " AND "
    return sep.join(f'"{t}"*' for t in tokens)
