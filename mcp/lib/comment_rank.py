# lib/comment_rank.py — product-agnostic comment selection for get_issue.
#
# The tool doesn't try to recognise a good answer (the model is better at
# that). It (1) avoids hiding things: comments are packed into a char budget,
# so short threads come back whole; (2) pushes obvious noise down; (3) uses
# only signals that hold for any product on any tracker: resolution wording,
# the SHAPE of commands/config/patches (not a list of command names), links to
# fixes, and position in the thread.
from __future__ import annotations

import re
import json
from collections import Counter, defaultdict

from lib.text_util import clip

_RESOLUTION = re.compile(
    r"\b(?:work-?around|fixed in|fix(?:ed)? (?:committed|released)|root cause|"
    r"the fix|solution|resolved (?:by|in)|worked for me|this works|solved|"
    r"caused by|the problem is|the issue is|reproduced|patch|to verify)\b", re.I)
_FIX_LINK = re.compile(
    r"https?://\S*(?:/commit/|/commits?/|/pull/|/merge_requests/|\+merge/|"
    r"/review/|/c/\d|git\.)", re.I)
_NOISE = re.compile(r"(?:^|\s)\+1\b|\bme too\b|\bsame (?:here|issue|problem)\b|"
                    r"\bany (?:update|news|progress)\b|^\s*thanks?\b", re.I | re.M)

# --- shape of technical content (independent of which command/product) ---
# prompts: "$ cmd", "# cmd", "user@host:~$ cmd" ('>' excluded: that's email quoting)
_PROMPT = re.compile(r"^\s*(?:[$#]|[\w.-]+@[\w.-]+:\S*[$#])\s+\S")
_FLAG = re.compile(r"(?<![\w-])--?[A-Za-z][\w-]*(?:=\S+)?")
_SHELL_OP = re.compile(r"\s(?:\||&&|\|\||>>?|2>&1)\s")
_CMD_START = re.compile(r"(?:[a-z][\w.+-]*|\.{0,2}/[\w./-]+)$")   # lowercase word or a path
_DIFF = re.compile(r"^(?:\+\+\+ |--- |@@ )", re.M)
_KEYVAL = re.compile(r"^\s*[\w.-]+\s*=\s*\S", re.M)                 # config-file lines
_LOGLINE = re.compile(r"^\s*\[?(?:\d{4}-\d\d-\d\d|\w{3} +\d+ \d\d:\d\d:\d\d|\d\d:\d\d:\d\d)")


def _commandish(line: str) -> bool:
    s = line.strip()
    if not s or len(s) > 200:
        return False
    if _PROMPT.match(line):
        return True
    return bool(_CMD_START.fullmatch(s.split()[0])) and bool(
        _FLAG.search(s) or _SHELL_OP.search(s))


def _mostly_log(lines: list[str]) -> bool:
    return len(lines) >= 5 and sum(bool(_LOGLINE.match(l)) for l in lines) / len(lines) > 0.6


def score(body: str | None, is_last: bool = False) -> int:
    b = body or ""
    lines = b.splitlines()
    s = 0
    if _RESOLUTION.search(b):                                   s += 3
    if "```" in b or _DIFF.search(b) or any(_commandish(l) for l in lines):
        s += 2                                                  # commands / patch
    elif len(_KEYVAL.findall(b)) >= 2:
        s += 1                                                  # config snippet
    if _FIX_LINK.search(b):                                     s += 2
    elif "http" in b:                                           s += 1
    if len(b) > 250:                                            s += 1
    if _mostly_log(lines):                                      s -= 1   # raw log dump
    if is_last:                                                 s += 2   # threads often end with the outcome
    if len(b) < 40:                                             s -= 2
    if _NOISE.search(b) and len(b) < 200:                       s -= 2   # short "+1"/"any update?"
    return s

# --- templated-comment detection (behavioural, per comment, no name lists) ---
# A comment is "templated" when its first line, with URLs/numbers/hashes masked,
# is identical to >= MIN_TEMPLATE_COUNT other comments by the same author.
# Bots match almost entirely; humans who ran scripts under their own account
# (release managers, backport tooling) match only on the scripted comments.
_URL_RE = re.compile(r"https?://\S+")
_NUMISH = re.compile(r"\b[0-9a-f]{7,40}\b|\d+(?:\.\d+)*")
_WORD = re.compile(r"[a-z][a-z'-]*")
_EDGE_PUNCT = ".,;:!?()[]{}*\"'`"
_QUOTE_LINE = re.compile(r"^\s*>|\bwrote(?:\s+in\s+\S+)?:\s*$", re.I)
MIN_TEMPLATE_COUNT = 20
MIN_TEMPLATE_WORDS = 6   # without a URL/number placeholder, a line must be this long
MAX_GROUP_LINES = 12
LOW_PROSE_WORDS = 6        # fewer own-prose words than this = link/ID-only comment
MIN_LOW_PROSE_GROUP = 3    # group them only when there are at least this many


def _author(a) -> str:
    return str(a or "?").rstrip("/").rsplit("/", 1)[-1]


def _first_line(body, n=110) -> str:
    """First line of the comment's OWN text: skips reply attributions and
    quoted lines, so a quoted reply is keyed on what the person actually wrote."""
    lines = [x.strip() for x in (body or "").splitlines() if x.strip()]
    own = next((l for l in lines if not _QUOTE_LINE.search(l)), lines[0] if lines else "")
    return own if len(own) <= n else own[: n - 1] + "…"

def template_key(body) -> str:
    s = _NUMISH.sub("#", _URL_RE.sub("<url>", _first_line(body, 400).lower()))
    return " ".join(s.split())[:100]


def _literal_words(key: str) -> int:
    """Plain words in a masked line; paths, placeholders and IDs don't count."""
    return sum(1 for t in key.split() if _WORD.fullmatch(t.strip(_EDGE_PUNCT)))


def _scripted_looking(key: str) -> bool:
    """Scripted lines have fixed wording around a variable part ('reviewed: <url>',
    '<url> merged'). A line that is ONLY a link/path/number is how people start
    comments too, so it doesn't count. Long fixed lines count on their own."""
    n = _literal_words(key)
    has_var = "<url>" in key or "#" in key
    return (has_var and n >= 1) or n >= MIN_TEMPLATE_WORDS


def prose_words(body) -> int:
    """Words the author actually wrote: URLs, paths, IDs and quoted lines don't count."""
    n = 0
    for line in (body or "").splitlines():
        if _QUOTE_LINE.search(line):
            continue
        for t in _URL_RE.sub(" ", line).split():
            if _WORD.fullmatch(t.strip(_EDGE_PUNCT).lower()):
                n += 1
    return n


def find_templates(pairs, min_count=MIN_TEMPLATE_COUNT) -> list[list[str]]:
    cnt = Counter()
    for author, body in pairs:
        k = template_key(body)
        if k and _scripted_looking(k):
            cnt[(_author(author), k)] += 1
    return sorted([a, k] for (a, k), n in cnt.items() if n >= min_count)


def save_automated(conn, meta_table: str, sql: str) -> list[str]:
    """Recompute templates from (author, body) rows; store in meta.
    Returns a summary list for the refresh log."""
    tmpl = find_templates(conn.execute(sql))
    conn.execute(f"""INSERT INTO {meta_table}(k, v) VALUES('automated_authors', ?)
                     ON CONFLICT(k) DO UPDATE SET v=excluded.v""", (json.dumps(tmpl),))
    conn.commit()
    per = Counter(a for a, _ in tmpl)
    return [f"{a}({n})" for a, n in per.most_common()]


def load_automated(conn, meta_table: str) -> set:
    try:
        row = conn.execute(
            f"SELECT v FROM {meta_table} WHERE k='automated_authors'").fetchone()
    except Exception:
        return set()
    return {tuple(x) for x in json.loads(row[0])} if row else set()


# --- rendering ---
def _date(c) -> str:
    return str(c.get("date_created") or "?")[:10]

def _entry_text(e, char_cap) -> str:
    if "_group" not in e:
        return (f"[comment #{e['_n']} | {_date(e)} | {e['_author']} | score {e['_score']}]\n"
                f"{clip(e.get('body'), char_cap)}")
    m = e["_group"]
    mixed = e.get("_label") is not None
    head = e.get("_label") or f"{len(m)} templated/automated comments by {e['_author']}"
    lines = [f"[{head} | score {e['_score']}] first lines:"]
    shown = m if len(m) <= MAX_GROUP_LINES else m[:4] + [None] + m[-(MAX_GROUP_LINES - 4):]
    for c in shown:
        if c is None:
            lines.append(f"  … {len(m) - MAX_GROUP_LINES} more …")
        else:
            who = f" {c['_author']}:" if mixed else ""
            lines.append(f"  #{c['_n']} {_date(c)}{who} {_first_line(c.get('body'))}")
    if e.get("_full") is not None:
        f = e["_full"]
        lines.append(f"most recent long one (#{f['_n']}) in full:\n"
                     f"{clip(f.get('body'), char_cap)}")
    return "\n".join(lines)


def _group_entry(members, author, label=None):
    long_ = [m for m in members if len(m.get("body") or "") > 200]
    return {"_n": members[0]["_n"], "_author": author, "_group": members,
            "_full": None if label else (long_[-1] if long_ else None), "_label": label,
            "body": "\n".join(m.get("body") or "" for m in members)}


def render(comments: list[dict], offset: int, limit: int, issue_id, *,
           automated=frozenset(), budget: int = 6000, char_cap: int = 1200,
           label: str = "comments") -> str:
    """Group (a) templated comments per author and (b) link/ID-only comments
    across authors; rank entries; pack ranked[offset:] into `budget` chars
    (max `limit` entries); print in thread order."""
    total = len(comments)
    for i, c in enumerate(comments, 1):
        c["_n"] = i
        c["_author"] = _author(c.get("author"))
        c["_tmpl"] = (c["_author"], template_key(c.get("body"))) in automated

    singles, groups = [], defaultdict(list)
    for c in comments:
        (groups[c["_author"]] if c["_tmpl"] else singles).append(c)

    entries, grouped = [], False
    for a, members in groups.items():
        if len(members) == 1:
            singles.append(members[0])
        else:
            entries.append(_group_entry(members, a))
            grouped = True

    low = [c for c in singles if prose_words(c.get("body")) < LOW_PROSE_WORDS]
    if len(low) >= MIN_LOW_PROSE_GROUP:
        low_ids = {id(c) for c in low}
        singles = [c for c in singles if id(c) not in low_ids]
        low.sort(key=lambda c: c["_n"])
        entries.append(_group_entry(
            low, "various",
            label=f"{len(low)} short link/ID-only comments (e.g. 'seen again' reports, +1s)"))
        grouped = True
    entries += singles

    for e in entries:
        is_last = "_group" not in e and not e.get("_tmpl") and e["_n"] == total
        e["_score"] = score(e.get("body"), is_last=is_last)
        e["_text"] = _entry_text(e, char_cap)

    ranked = sorted(entries, key=lambda e: (-e["_score"], -e["_n"]))
    offset, limit = max(0, int(offset or 0)), max(0, int(limit or 0))
    page, used = [], 0
    for e in ranked[offset:]:
        if len(page) >= limit or (page and used + len(e["_text"]) > budget):
            break
        page.append(e)
        used += len(e["_text"])
    if not page:
        return f"(no {label} at comments_offset={offset}; this issue has {len(entries)} entries)"
    page.sort(key=lambda e: e["_n"])

    out = [f"--- {label}: {len(page)} of {len(entries)} entries shown ({total} total; "
           f"picked by relevance, listed in thread order"
           f"{'; templated and link-only comments grouped' if grouped else ''}) ---"]
    out += [e["_text"] for e in page]
    nxt = offset + len(page)
    if len(entries) > nxt:
        out.append(f"[{len(entries) - nxt} lower-ranked entries not shown. To see them, call "
                   f"get_issue again for #{issue_id} with comments_offset={nxt}]")
    return "\n\n".join(out)
