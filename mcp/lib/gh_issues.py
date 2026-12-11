# lib/gh_issues.py — GitHub issues/comments/PRs -> local SQLite + FTS5
from __future__ import annotations

import datetime
import random
import sqlite3
import time
from pathlib import Path

import httpx2

from lib import config as cfg
from lib import backend_tokens as tok
from lib import comment_rank
from lib import log
from lib.text_util import clip, fts_match, fts_tokens

API = "https://api.github.com"

BASE_DELAY = 0.25
MAX_BACKOFF = 60.0
MAX_ATTEMPTS = 8
ISSUES_PER_PAGE = 100
OPEN_MAX_PAGES = 100
CLOSED_MAX_PAGES = 50
PR_MAX_PAGES = 100
BODY_CHARS = 3000
COMMENT_CHARS = 1200


class NoGitHubIssues(Exception):
    """Repo exposes no GitHub issues endpoint (likely tracked on Launchpad)."""


def _default_token():
    return tok.gh()


def _db_path(repo: str) -> Path:
    return cfg.path("issues_dir") / (repo.replace("/", "__") + ".sqlite")


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _started():
    """Watermark timestamp = now minus 10 minutes, so the next incremental run
    starts a little early and re-catches anything updated during a long sync
    (parity with lp_issues / redmine_issues)."""
    return (datetime.datetime.now(datetime.timezone.utc)
            - datetime.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _headers(token):
    h = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ai-tools-mcp",
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _retry_after(r):
    v = r.headers.get("Retry-After")
    if v:
        try:
            return float(v)
        except ValueError:
            pass
    reset = int(r.headers.get("X-RateLimit-Reset", "0") or 0)
    if reset:
        return max(reset - time.time(), 0) + 5
    return None


def _backoff(attempt):
    return min(MAX_BACKOFF, (2 ** attempt) + random.uniform(0, 1))


def _get(url, *, params=None, token=None, timeout=30.0):
    headers = _headers(token)
    attempt = 0
    while True:
        attempt += 1
        r = httpx2.get(url, params=params, headers=headers, timeout=timeout)
        # a 403 is only a rate limit if GitHub says so; otherwise it's a real error
        rate_limited = r.status_code == 429 or (
            r.status_code == 403 and (r.headers.get("X-RateLimit-Remaining") == "0"
                                      or "Retry-After" in r.headers))
        if (rate_limited or r.status_code >= 500) and attempt < MAX_ATTEMPTS:
            wait = (_retry_after(r) if rate_limited else None) or _backoff(attempt)
            log.warning(f"    [gh_issues] HTTP {r.status_code}; waiting {wait:.0f}s "
                  f"({attempt}/{MAX_ATTEMPTS})")
            time.sleep(wait)
            continue
        r.raise_for_status()
        time.sleep(BASE_DELAY)
        return r


def _schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("""CREATE TABLE IF NOT EXISTS issues (
        number INTEGER PRIMARY KEY, title TEXT, body TEXT, state TEXT,
        labels TEXT, created_at TEXT, updated_at TEXT, html_url TEXT,
        comments INTEGER, is_pr INTEGER DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS comments (
        id INTEGER PRIMARY KEY, issue_number INTEGER NOT NULL, body TEXT,
        user_login TEXT, created_at TEXT, html_url TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS cix ON comments(issue_number)")
    # NOT dropped: the old index serves searches until _rebuild_fts swaps
    conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS issues_fts USING fts5(
        title, body, comments, content='')""")
    conn.commit()


def _meta_get(conn, k):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row[0] if row else None


def _meta_set(conn, k, v):
    conn.execute("""INSERT INTO meta(k, v) VALUES(?, ?)
                    ON CONFLICT(k) DO UPDATE SET v=excluded.v""", (k, v))
    conn.commit()


def _upsert_issue(conn, it):
    """Returns True for issues, False for PRs."""
    pr = it.get("pull_request")
    is_pr = 1 if pr is not None else 0
    state = it["state"]
    if is_pr and isinstance(pr, dict) and pr.get("merged_at"):
        state = "merged"
    conn.execute(
        """INSERT INTO issues(number, title, body, state, labels,
               created_at, updated_at, html_url, comments, is_pr)
           VALUES (?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(number) DO UPDATE SET
              title=excluded.title, body=excluded.body, state=excluded.state,
              labels=excluded.labels, updated_at=excluded.updated_at,
              comments=excluded.comments, is_pr=excluded.is_pr""",
        (it["number"], it["title"], it.get("body") or "", state,
         ",".join(l["name"] for l in it.get("labels", [])),
         it["created_at"], it["updated_at"], it["html_url"],
         it.get("comments", 0), is_pr),
    )
    return not is_pr


def _fetch_issues(repo, token, conn, since=None):
    updated = skipped = 0
    for state, max_pages in (("open", OPEN_MAX_PAGES), ("closed", CLOSED_MAX_PAGES)):
        sort = "created" if state == "open" else "updated"
        page = seen = 0
        while page < max_pages:
            page += 1
            params = {"state": state, "per_page": ISSUES_PER_PAGE,
                      "sort": sort, "direction": "desc", "page": page}
            if since:
                params["since"] = since
            items = _get(f"{API}/repos/{repo}/issues", params=params, token=token).json()
            if not items:
                break
            for it in items:
                if _upsert_issue(conn, it):
                    updated += 1
                else:
                    skipped += 1
            seen += len(items)
            if page % 5 == 0:
                conn.commit()
            if len(items) < ISSUES_PER_PAGE:
                break
        log.debug(f"    [gh_issues] {state}: {page} pages, {seen} items "
              f"({updated} issues / {skipped} PRs so far)")
    conn.commit()
    return updated, skipped


def _fetch_prs(repo, token, conn, since=None):
    """PR sync via /pulls (works when the Issues tab is disabled, e.g. MAAS).
    /pulls has no `since` filter, so sort by updated desc and stop at the
    first PR older than `since`."""
    n = 0
    for page in range(1, PR_MAX_PAGES + 1):
        try:
            items = _get(f"{API}/repos/{repo}/pulls",
                         params={"state": "all", "sort": "updated", "direction": "desc",
                                 "per_page": ISSUES_PER_PAGE, "page": page},
                         token=token).json()
        except httpx2.HTTPStatusError as e:
            if e.response is not None and e.response.status_code in (404, 410):
                return None   # repo inaccessible (private + token lacks access)
            raise
        if not items:
            break
        stop = False
        for it in items:
            if since and (it.get("updated_at") or "") < since:
                stop = True
                break
            it["pull_request"] = {"merged_at": it.get("merged_at")}  # mark as PR
            _upsert_issue(conn, it)
            n += 1
        conn.commit()
        if page % 10 == 0:
            log.debug(f"    [gh_issues] PRs: {page} pages, {n} so far")
        if stop or len(items) < ISSUES_PER_PAGE:
            break
    return n


def _fetch_comments(repo, token, conn, only_changed=True):
    got = fetched = skipped = 0
    rows = conn.execute("SELECT number, comments FROM issues WHERE is_pr=0").fetchall()
    for i, (number, count) in enumerate(rows, 1):
        if only_changed:
            have = conn.execute("SELECT COUNT(*) FROM comments WHERE issue_number=?",
                                (number,)).fetchone()[0]
            if have == count:
                skipped += 1
                continue
        fetched += 1
        page = 0
        while True:
            page += 1
            items = _get(f"{API}/repos/{repo}/issues/{number}/comments",
                         params={"per_page": "100", "page": page}, token=token).json()
            if not items:
                break
            for c in items:
                conn.execute(
                    """INSERT INTO comments(id, issue_number, body,
                           user_login, created_at, html_url)
                       VALUES (?,?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET body=excluded.body""",
                    (c["id"], number, c.get("body") or "",
                     (c.get("user") or {}).get("login", "?"), c["created_at"],
                     c["html_url"]),
                )
                got += 1
            if len(items) < 100:
                break
        if i % 50 == 0:
            conn.commit()
            log.debug(f"    [gh_issues] comments: {i}/{len(rows)} issues "
                  f"({fetched} fetched, {skipped} up-to-date, {got} so far)")
    conn.commit()
    return got


def _rebuild_fts(conn):
    """Build in a side table, then swap (contentless FTS5 can't DELETE)."""
    conn.commit()
    conn.execute("DROP TABLE IF EXISTS issues_fts_new")
    conn.execute("""CREATE VIRTUAL TABLE issues_fts_new USING fts5(
        title, body, comments, content='')""")
    conn.execute("""INSERT INTO issues_fts_new(rowid, title, body, comments)
        SELECT i.number, COALESCE(i.title, ''), COALESCE(i.body, ''),
               COALESCE((SELECT group_concat(c.body, ' ') FROM comments c
                         WHERE c.issue_number = i.number), '')
        FROM issues i""")
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DROP TABLE IF EXISTS issues_fts")
    conn.execute("ALTER TABLE issues_fts_new RENAME TO issues_fts")
    conn.commit()


def _open_rw(repo):
    db = _db_path(repo)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db, timeout=120)
    conn.execute("PRAGMA journal_mode=WAL")
    _schema(conn)
    return conn


def _refresh_prs_conn(repo, token, conn):
    since = _meta_get(conn, "last_pr_sync")
    started = _started()
    n = _fetch_prs(repo, token, conn, since=since)
    if n is None:
        return (f"{repo}: PR sync skipped — repo not accessible via the API "
                f"(private repo? token has no access)")
    _rebuild_fts(conn)
    _meta_set(conn, "last_pr_sync", started)
    total = conn.execute("SELECT COUNT(*) FROM issues WHERE is_pr=1").fetchone()[0]
    return f"{repo}: {n} PRs synced (snapshot={total} PRs)"


def refresh_prs(repo, token=None):
    """PR-only sync, for products whose bugs live elsewhere (e.g. MAAS on Launchpad)."""
    token = token or _default_token()
    conn = _open_rw(repo)
    try:
        return _refresh_prs_conn(repo, token, conn)
    finally:
        conn.close()


def refresh(repo, token=None):
    token = token or _default_token()
    conn = _open_rw(repo)
    try:
        since = _meta_get(conn, "last_sync")
        started = _started()
        try:
            up, prs = _fetch_issues(repo, token, conn, since=since)
        except httpx2.HTTPStatusError as e:
            # 404/410: Issues tab disabled -> PRs only
            if e.response is not None and e.response.status_code in (404, 410):
                log.warning(f"    [gh_issues] {repo}: issues 404 "
                      f"(private repo? token has no access)")
                return _refresh_prs_conn(repo, token, conn)
            raise

        log.info(f"    [gh_issues] issues fetched: {up} updated, {prs} PRs")
        comments = _fetch_comments(repo, token, conn, only_changed=True)
        log.info(f"    [gh_issues] comments fetched: {comments}")
        _rebuild_fts(conn)
        auto = comment_rank.save_automated(conn, "meta",
                                           "SELECT user_login, body FROM comments")
        _meta_set(conn, "last_sync", started)

        iss = conn.execute("SELECT COUNT(*) FROM issues WHERE is_pr=0").fetchone()[0]
        pr_cnt = conn.execute("SELECT COUNT(*) FROM issues WHERE is_pr=1").fetchone()[0]
        cms = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
        return (f"{repo}: {up} updated ({prs} PRs), {comments} comments; "
                f"snapshot={iss} issues / {pr_cnt} PRs / {cms} comments "
                f"; automated authors: {', '.join(auto) or 'none'}")
    finally:
        conn.close()


# --- search + get_issue ---

def _state_clause(state):
    s = (state or "").strip().lower()
    if s in ("", "all", "any"):
        return None
    if s in ("open", "active"):
        return "issues.state = 'open'"
    if s in ("closed", "resolved", "done", "fixed"):
        return "issues.state IN ('closed', 'merged')"
    if s == "merged":
        return "issues.state = 'merged'"
    raise ValueError(f"unknown state '{state}'. Use '' (all), 'open', 'closed', "
                     f"or 'merged' (PRs only).")


def _fts_search(repo, query, limit, state, is_pr):
    """Returns (rows, note) or an error string."""
    db = _db_path(repo)
    if not db.exists():
        return f"no snapshot for {repo} (ask an admin to sync it)"
    tokens = fts_tokens(query)
    if not tokens:
        return "empty query — pass 1-4 distinctive keywords"
    try:
        state_sql = _state_clause(state)
    except ValueError as e:
        return str(e)
    limit = max(1, min(int(limit or 10), 25))

    def run(match):
        where = ["issues_fts MATCH ?", "issues.is_pr = ?"]
        if state_sql:
            where.append(state_sql)
        return conn.execute(
            f"""SELECT issues.number, issues.title, issues.state, issues.labels,
                       issues.updated_at, issues.html_url, issues.comments
                FROM issues_fts JOIN issues ON issues.number = issues_fts.rowid
                WHERE {' AND '.join(where)}
                ORDER BY bm25(issues_fts) LIMIT ?""",
            (match, is_pr, limit)).fetchall()

    conn = sqlite3.connect(db, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows, note = run(fts_match(tokens, "AND")), ""
        if not rows and len(tokens) > 1:
            rows = run(fts_match(tokens, "OR"))
            if rows:
                note = "(nothing matched ALL keywords; these match ANY — check relevance)\n"
        return rows, note
    except sqlite3.OperationalError as e:
        return f"search failed: {e}"
    finally:
        conn.close()


def search(repo, query, limit=10, state=None):
    res = _fts_search(repo, query, limit, state, is_pr=0)
    if isinstance(res, str):
        return res
    rows, note = res
    if not rows:
        return f"no matching issues for '{query}' in {repo}. Try fewer or different keywords."
    out = [f"{note}{len(rows)} issues (call get_issue(<number>) for details):"]
    for r in rows:
        lbl = f" [{r['labels']}]" if r["labels"] else ""
        out.append(f"#{r['number']} [{r['state']}, {r['comments']} comments]{lbl} — {r['title']}")
        out.append(f"  {r['html_url']}")
    return "\n".join(out)


def search_prs(repo, query, limit=10, state=None):
    res = _fts_search(repo, query, limit, state, is_pr=1)
    if isinstance(res, str):
        return res
    rows, note = res
    if not rows:
        return f"no matching PRs for '{query}' in {repo}. Try fewer or different keywords."
    out = [f"{note}{len(rows)} PRs (call get_pr(<number>) for details):"]
    for r in rows:
        lbl = f" [{r['labels']}]" if r["labels"] else ""
        out.append(f"PR #{r['number']} [{r['state']}, updated {str(r['updated_at'])[:10]}]"
                   f"{lbl} — {r['title']}")
        out.append(f"  {r['html_url']}")
    return "\n".join(out)


def get_issue(repo, number, comments_offset=0, comments_limit=10):
    db = _db_path(repo)
    if not db.exists():
        return f"no snapshot for {repo} (ask an admin to sync it)"
    try:
        number = int(str(number).strip().lstrip("#"))
    except ValueError:
        return f"invalid number '{number}'"

    conn = sqlite3.connect(db, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM issues WHERE number=?", (number,)).fetchone()
        if not row:
            return f"#{number} not found in {repo}"
        comments = [dict(r) for r in conn.execute(
            """SELECT body, user_login AS author, created_at AS date_created
               FROM comments WHERE issue_number=? ORDER BY created_at, id""",
            (number,)).fetchall()]
        auto = comment_rank.load_automated(conn, "meta")
    finally:
        conn.close()

    kind = "PR" if row["is_pr"] else "issue"
    out = [f"#{row['number']} ({kind}, {row['state']}) — {row['title']}\n"
           f"labels: {row['labels'] or 'none'}\n"
           f"updated: {str(row['updated_at'])[:10]}\n"
           f"url: {row['html_url']}"]
    if row["body"]:
        out.append("--- body ---\n" + clip(row["body"], BODY_CHARS))

    limit = int(comments_limit or 0)
    if comments and limit > 0:
        out.append(comment_rank.render(
            comments, int(comments_offset or 0), limit, number, automated=auto,
            budget=int(cfg.config()["comment_budget"]), char_cap=COMMENT_CHARS))
    elif comments:
        out.append(f"({len(comments)} comments not shown)")
    return "\n\n".join(out)


def live_search(repo, query, token=None, state="open", limit=8):
    token = token or _default_token()
    try:
        r = _get(f"{API}/search/issues",
                 params={"q": f"repo:{repo}+is:issue+state:{state}+{query}",
                         "per_page": limit}, token=token)
    except httpx2.HTTPStatusError as e:
        if e.response is not None and e.response.status_code in (404, 410):
            return f"{repo}: no GitHub issues endpoint — likely Launchpad."
        raise
    items = r.json().get("items", [])
    if not items:
        return f"no live results for '{query}'"
    return "\n\n".join(
        f"#{i['number']} ({i['state']}) {i['title']}\n{i['html_url']}" for i in items)
