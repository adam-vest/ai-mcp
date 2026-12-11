#!/usr/bin/env python
# lib/redmine_issues.py — Redmine issues -> local SQLite + FTS5.
#
# Sync model
#   Incremental via an updated_on watermark, taken at sync START and saved only
#   after the sync succeeds. Every issue the fetch returns is flagged
#   comments_synced=0, so only changed issues get their journals re-fetched
#   (adding a note bumps updated_on in Redmine). refresh(..., full=True)
#   ignores the watermark and re-fetches everything.
#   The FTS index is rebuilt in a side table and swapped in, so search keeps
#   working during a sync.

import datetime
import random
import sqlite3
import time
from pathlib import Path

import httpx2

from lib import backend_tokens as tok
from lib import config as cfg
from lib import comment_rank
from lib import log
from lib.text_util import clip, fts_match, fts_tokens

PAGE_SIZE = 100
BASE_DELAY = 0.1
MAX_BACKOFF = 30.0
MAX_WAIT = 300.0
MAX_RETRIES = 6
RETRY_STATUSES = (429, 500, 502, 503, 504)
DESC_CHARS = 3000
COMMENT_CHARS = 1200


def _db_path(target: str) -> Path:
    return cfg.path("issues_dir") / f"rm_{target}.sqlite"


def _headers():
    h = {"Accept": "application/json"}
    k = tok.redmine()
    if k:
        h["X-Redmine-API-Key"] = k
    return h


def _backoff(attempt):
    return min(MAX_BACKOFF, (2 ** attempt) + random.uniform(0, 1))


def _retry_after(r):
    v = r.headers.get("Retry-After")
    try:
        return min(MAX_WAIT, float(v)) if v else None
    except ValueError:
        return None


def _get(url, *, params=None, allow_missing=False):
    """GET with bounded retries. allow_missing: return None on 403/404
    (issue deleted or hidden) instead of raising."""
    headers = _headers()
    attempt = 0
    while True:
        attempt += 1
        try:
            r = httpx2.get(url, params=params, headers=headers, timeout=30.0)
        except (httpx2.ConnectError, httpx2.ReadTimeout, httpx2.ConnectTimeout) as e:
            if attempt > MAX_RETRIES:
                raise
            wait = _backoff(attempt)
            log.warning(f"    [redmine] connection error ({e}); retrying in {wait:.0f}s "
                  f"({attempt}/{MAX_RETRIES})")
            time.sleep(wait)
            continue

        if r.status_code in RETRY_STATUSES and attempt <= MAX_RETRIES:
            wait = _retry_after(r) or _backoff(attempt)
            log.warning(f"    [redmine] HTTP {r.status_code}; retrying in {wait:.0f}s "
                  f"({attempt}/{MAX_RETRIES})")
            time.sleep(wait)
            continue

        if allow_missing and r.status_code in (403, 404):
            return None
        r.raise_for_status()
        time.sleep(BASE_DELAY)
        return r


def _schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("""CREATE TABLE IF NOT EXISTS issues (
        id INTEGER PRIMARY KEY, subject TEXT, description TEXT,
        tracker TEXT, status TEXT, priority TEXT, updated_at TEXT,
        web_url TEXT, is_closed INTEGER DEFAULT 0,
        comments_synced INTEGER DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS comments (
        id INTEGER PRIMARY KEY, issue_id INTEGER NOT NULL,
        body TEXT, author TEXT, created_at TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS rc ON comments(issue_id)")
    # not dropped: the existing index serves searches until _rebuild_fts swaps
    conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS issues_fts USING fts5(
        subject, description, comments, content='')""")
    conn.commit()


def _upsert(conn, it, base_url):
    status = it.get("status") or {}
    conn.execute(
        """INSERT INTO issues(id, subject, description, tracker, status,
               priority, updated_at, web_url, is_closed, comments_synced)
           VALUES (?,?,?,?,?,?,?,?,?,0)
           ON CONFLICT(id) DO UPDATE SET
              subject=excluded.subject, description=excluded.description,
              tracker=excluded.tracker, status=excluded.status,
              priority=excluded.priority, updated_at=excluded.updated_at,
              is_closed=excluded.is_closed, comments_synced=0""",
        (it["id"], it.get("subject") or "", it.get("description") or "",
         (it.get("tracker") or {}).get("name", ""),
         status.get("name", ""),
         (it.get("priority") or {}).get("name", ""),
         it.get("updated_on") or it.get("created_on") or "",
         f"{base_url.rstrip('/')}/issues/{it['id']}",
         1 if status.get("is_closed") else 0),
    )


def _fetch_issues(base_url, target, conn, since=None):
    n = offset = 0
    while True:
        params = {"project_id": target, "limit": PAGE_SIZE, "offset": offset,
                  "status_id": "*", "sort": "id"}
        if since:
            params["updated_on"] = f">={since}"
        data = _get(f"{base_url.rstrip('/')}/issues.json", params=params).json()
        items = data.get("issues", [])
        total = data.get("total_count", 0)
        for it in items:
            _upsert(conn, it, base_url)
            n += 1
        conn.commit()
        offset += len(items)
        if not items or offset >= total:
            break
        if offset % 500 == 0:
            log.debug(f"    [redmine] issues: {offset}/{total}")
    return n


def _fetch_comments(base_url, conn):
    """Journals for every issue flagged comments_synced=0 (new or changed)."""
    todo = [r[0] for r in conn.execute(
        "SELECT id FROM issues WHERE comments_synced = 0").fetchall()]
    got = 0
    for i, issue_id in enumerate(todo, 1):
        r = _get(f"{base_url.rstrip('/')}/issues/{issue_id}.json",
                 params={"include": "journals"}, allow_missing=True)
        if r is not None:
            for j in (r.json().get("issue") or {}).get("journals", []):
                notes = j.get("notes")
                if not notes:
                    continue
                conn.execute(
                    """INSERT INTO comments(id, issue_id, body, author, created_at)
                       VALUES (?,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET body=excluded.body""",
                    (j["id"], issue_id, notes,
                     (j.get("user") or {}).get("name", ""), j.get("created_on", "")),
                )
                got += 1
        conn.execute("UPDATE issues SET comments_synced = 1 WHERE id=?", (issue_id,))
        if i % 10 == 0:
            conn.commit()
        if i % 100 == 0:
            log.debug(f"    [redmine] comments: {i}/{len(todo)} issues ({got} notes)")
    conn.commit()
    return got


def _rebuild_fts(conn):
    """Build in a side table, then swap (contentless FTS5 can't DELETE)."""
    conn.commit()
    conn.execute("DROP TABLE IF EXISTS issues_fts_new")
    conn.execute("""CREATE VIRTUAL TABLE issues_fts_new USING fts5(
        subject, description, comments, content='')""")
    conn.execute("""INSERT INTO issues_fts_new(rowid, subject, description, comments)
        SELECT i.id, COALESCE(i.subject, ''), COALESCE(i.description, ''),
               COALESCE((SELECT group_concat(c.body, ' ') FROM comments c
                         WHERE c.issue_id = i.id), '')
        FROM issues i""")
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DROP TABLE IF EXISTS issues_fts")
    conn.execute("ALTER TABLE issues_fts_new RENAME TO issues_fts")
    conn.commit()


def refresh(base_url, target, full=False):
    db = _db_path(target)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db, timeout=120)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        _schema(conn)

        row = conn.execute("SELECT v FROM meta WHERE k='last_sync'").fetchone()
        since = None if (full or not row) else row[0]
        # saved only after success; 10-minute margin for clock skew
        started = (datetime.datetime.now(datetime.timezone.utc)
                   - datetime.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

        up = _fetch_issues(base_url, target, conn, since=since)
        log.info(f"    [redmine] {target}: {up} issues fetched "
              f"({'full' if since is None else f'since {since}'})")
        notes = _fetch_comments(base_url, conn)
        log.info(f"    [redmine] {target}: {notes} journal notes fetched")
        _rebuild_fts(conn)

        auto = comment_rank.save_automated(conn, "meta",
                                           "SELECT user_login, body FROM comments")
        conn.execute("""INSERT INTO meta(k, v) VALUES('last_sync', ?)
                        ON CONFLICT(k) DO UPDATE SET v=excluded.v""", (started,))
        conn.commit()
        total = conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0]
        c = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
        return (f"{target}: {up} issues updated; snapshot={total} issues / {c} journal notes "
                f"; templated: {', '.join(auto) or 'none'}")
    finally:
        conn.close()


# --- search + get_issue ---

def _state_clause(conn, state):
    """open/closed -> is_closed; otherwise a case-insensitive match on this
    tracker's own status names. Raises ValueError listing valid values."""
    s = (state or "").strip().lower()
    if s in ("", "all", "any"):
        return None, []
    if s in ("open", "active", "unresolved"):
        return "issues.is_closed = 0", []
    if s in ("closed", "resolved", "done"):
        return "issues.is_closed = 1", []
    known = [r[0] for r in conn.execute(
        "SELECT DISTINCT status FROM issues WHERE status != '' ORDER BY status")]
    for k in known:
        if k.lower() == s:
            return "issues.status = ?", [k]
    raise ValueError(f"unknown state '{state}'. Use '' (all), 'open', 'closed', or "
                     f"one of this tracker's statuses: {', '.join(known)}")


def _run_search(conn, match, state_sql, state_params, limit):
    where, params = ["issues_fts MATCH ?"], [match]
    if state_sql:
        where.append(state_sql)
        params += state_params
    return conn.execute(
        f"""SELECT issues.id, issues.subject, issues.tracker, issues.status,
                   issues.priority, issues.updated_at, issues.web_url,
                   (SELECT COUNT(*) FROM comments c
                    WHERE c.issue_id = issues.id) AS comment_count
            FROM issues_fts JOIN issues ON issues.id = issues_fts.rowid
            WHERE {' AND '.join(where)}
            ORDER BY bm25(issues_fts) LIMIT ?""",
        (*params, limit)).fetchall()


def search(target, query, status=None, limit=10):
    db = _db_path(target)
    if not db.exists():
        return f"no Redmine snapshot for {target} (ask an admin to sync it)"
    tokens = fts_tokens(query)
    if not tokens:
        return "empty query — pass 1-4 distinctive keywords"
    limit = max(1, min(int(limit or 10), 25))

    conn = sqlite3.connect(db, timeout=30)
    conn.row_factory = sqlite3.Row
    note = ""
    try:
        try:
            state_sql, state_params = _state_clause(conn, status)
        except ValueError as e:
            return str(e)
        rows = _run_search(conn, fts_match(tokens, "AND"), state_sql, state_params, limit)
        if not rows and len(tokens) > 1:
            rows = _run_search(conn, fts_match(tokens, "OR"), state_sql, state_params, limit)
            if rows:
                note = ("(no issues matched ALL keywords; these match ANY of them — "
                        "check relevance)\n")
    except sqlite3.OperationalError as e:
        return f"search failed: {e}"
    finally:
        conn.close()

    if not rows:
        filt = f" with state '{status}'" if status else ""
        return (f"no issues matching '{query}'{filt} in {target}. Try fewer or "
                f"different keywords" + (", or no state filter." if status else "."))

    out = [f"{note}{len(rows)} issues (call get_issue(<id>) for details):"]
    for r in rows:
        out.append(f"#{r['id']} [{r['tracker']}, {r['status']}, {r['priority']}, "
                   f"{r['comment_count']} comments] — {r['subject']}")
        out.append(f"  {r['web_url']}")
    return "\n".join(out)

def get_issue(target, issue_id, comments_offset=0, comments_limit=10):
    db = _db_path(target)
    if not db.exists():
        return f"no Redmine snapshot for {target} (ask an admin to sync it)"
    try:
        issue_id = int(str(issue_id).strip().lstrip("#"))
    except ValueError:
        return f"invalid issue id '{issue_id}'"

    conn = sqlite3.connect(db, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()
        if not row:
            return f"#{issue_id} not found in {target}"
        comments = [dict(r) for r in conn.execute(
            """SELECT body, author, created_at AS date_created
               FROM comments WHERE issue_id=? ORDER BY created_at, id""",
            (issue_id,)).fetchall()]
        auto = comment_rank.load_automated(conn, "meta")
    finally:
        conn.close()

    out = [f"#{row['id']} — {row['subject']}\n"
           f"tracker: {row['tracker']}   status: {row['status']}   "
           f"priority: {row['priority']}\n"
           f"updated: {str(row['updated_at'])[:10]}\n"
           f"url: {row['web_url']}"]
    if row["description"]:
        out.append("--- description ---\n" + clip(row["description"], DESC_CHARS))

    limit = int(comments_limit or 0)
    if comments and limit > 0:
        out.append(comment_rank.render(
            comments, int(comments_offset or 0), limit, issue_id, automated=auto,
            budget=int(cfg.config()["comment_budget"]), char_cap=COMMENT_CHARS,
            label="journal notes"))
    elif comments:
        out.append(f"({len(comments)} journal notes not shown)")
    return "\n\n".join(out)
