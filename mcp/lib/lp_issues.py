#!/usr/bin/env python
# lib/lp_issues.py — Launchpad bugs (public + private) -> SQLite + FTS5.
#
# Sync model
#   refresh(project)            incremental: tasks modified since the last
#                               successful sync; messages re-fetched only for
#                               those bugs (+ any never synced). The first run
#                               on a new DB fetches everything.
#   refresh(project, full=True) every task, plus messages for every OPEN bug.
#                               Periodic safety net.
#   The FTS index is rebuilt in a side table and swapped in at the end, so
#   search keeps working while a long sync runs.
#
# Read side
#   get_issue: description shown separately (clipped head+tail, newlines kept);
#   messages[0] (= the description) is not counted as a comment; comments are
#   picked by comment_rank and printed in thread order with LP comment numbers.
#   search: open/closed/fixed mapped onto statuses; AND falls back to OR.

import datetime
import http.client
import os
import random
import re
import socket
import sqlite3
import sys
import time
import urllib.error
from pathlib import Path

from launchpadlib.credentials import AuthorizeRequestTokenWithURL
from launchpadlib.launchpad import Launchpad
from lazr.restfulclient.errors import HTTPError, ServerError

from lib import config as cfg
from lib import comment_rank
from lib import log
from lib.text_util import clip, fts_match, fts_tokens

API_VERSION = "devel"

MAX_BACKOFF = 30.0
MAX_RETRIES = 5
DESC_CHARS = 3000
COMMENT_CHARS = 1200

ALL_STATUSES = [
    "New", "Incomplete", "Opinion", "Invalid", "Won't Fix", "Expired",
    "Confirmed", "Triaged", "In Progress", "Deferred",
    "Fix Committed", "Fix Released", "Does Not Exist",
]
# no further work expected -> "closed"
CLOSED_STATUSES = {"Fix Released", "Invalid", "Won't Fix", "Expired",
                   "Opinion", "Does Not Exist"}
FIXED_STATUSES = ("Fix Committed", "Fix Released")
_STATUS_BY_LOWER = {s.lower(): s for s in ALL_STATUSES}

PUBLIC_TYPES = ["Public", "Public Security"]
PRIVATE_TYPES = ["Private Security", "Private", "Proprietary", "Embargoed"]

# Task titles look like:  Bug #2132663 in MAAS: "Custom images fail ..."
_TITLE_RE = re.compile(r'^Bug #\d+ in [^:]+:\s*"(.*)"\s*$', re.S)


def _db_path(project: str) -> Path:
    return cfg.path("issues_dir") / f"lp_{project}.sqlite"


def _tail(link) -> str:
    return str(link or "").rstrip("/").rsplit("/", 1)[-1]


def _tail_int(link):
    t = _tail(link)
    return int(t) if t.isdigit() else None


def _hide_private() -> bool:
    return bool(cfg.config().get("hide_private"))


def _clean_title(title: str) -> str:
    t = (title or "").strip()
    m = _TITLE_RE.match(t)
    return m.group(1).strip() if m else t


# --- auth ---

def _cred_file() -> Path:
    consumer = cfg.config()["launchpad"]["consumer_name"]
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / consumer / "credentials"


def _credential_save_failed():
    print(f"ERROR: could not save credentials to {_cred_file()}", file=sys.stderr)
    raise SystemExit(1)


_lp = None


def _get_lp() -> Launchpad:
    global _lp
    if _lp is not None:
        return _lp

    c = cfg.config()["launchpad"]
    cred_file = _cred_file()
    cred_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    engine = AuthorizeRequestTokenWithURL(
        service_root=c["service_root"],
        consumer_name=c["consumer_name"],
        allow_access_levels=c["access_levels"],
    )
    _lp = Launchpad.login_with(
        service_root=c["service_root"],
        launchpadlib_dir=str(Path.home() / ".launchpadlib"),
        authorization_engine=engine,
        credentials_file=str(cred_file),
        credential_save_failed=_credential_save_failed,
        version=API_VERSION,
    )
    if cred_file.exists():
        os.chmod(cred_file, 0o600)
    return _lp


# --- resilience ---

def _retryable(fn, *, what="launchpad call"):
    attempt = 0
    while True:
        try:
            return fn()
        except ServerError as e:
            attempt += 1
            if attempt > MAX_RETRIES:
                raise
            wait = min(MAX_BACKOFF, (2 ** attempt) + random.uniform(0, 1))
            log.warning(f"    [lp_issues] server error on {what} ({e}); retrying in "
                  f"{wait:.0f}s ({attempt}/{MAX_RETRIES})")
            time.sleep(wait)
        except HTTPError as e:
            if e.response is not None and e.response.status in (429, 503):
                attempt += 1
                if attempt > MAX_RETRIES:
                    raise
                wait = min(MAX_BACKOFF, (2 ** attempt) + random.uniform(0, 1))
                log.warning(f"    [lp_issues] HTTP {e.response.status} on {what}; "
                      f"retrying in {wait:.0f}s ({attempt}/{MAX_RETRIES})")
                time.sleep(wait)
            else:
                raise
        except (urllib.error.URLError, http.client.RemoteDisconnected,
                ConnectionResetError, socket.timeout, TimeoutError, OSError) as e:
            attempt += 1
            if attempt > MAX_RETRIES:
                raise
            wait = min(MAX_BACKOFF, (2 ** attempt) + random.uniform(0, 1))
            log.warning(f"    [lp_issues] connection error on {what} ({e}); retrying in "
                  f"{wait:.0f}s ({attempt}/{MAX_RETRIES})")
            time.sleep(wait)


# --- schema ---

def _schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS bug_meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("""CREATE TABLE IF NOT EXISTS bugs (
        id INTEGER PRIMARY KEY, title TEXT, description TEXT, status TEXT,
        importance TEXT, visibility TEXT, date_created TEXT, web_link TEXT,
        milestone TEXT, duplicate_of INTEGER,
        is_closed INTEGER DEFAULT 0, messages_synced INTEGER DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS bug_messages (
        id TEXT PRIMARY KEY, bug_id INTEGER NOT NULL,
        body TEXT, author TEXT, date_created TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS bm_bug ON bug_messages(bug_id)")
    # not dropped: the existing index serves searches until _rebuild_fts swaps
    conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS bugs_fts USING fts5(
        title, description, messages, content='')""")
    conn.commit()


# --- fetch ---

def _upsert_bug(conn, task, visibility, seen):
    """Insert/update one task. Returns the bug id, or None if skipped."""
    if not task.bug_link:
        return None
    bug_id = int(task.bug_link.rstrip("/").rsplit("/", 1)[-1])
    if bug_id in seen:
        return None
    seen.add(bug_id)

    status = task.status or ""
    milestone = _tail(task.milestone_link) if task.milestone_link else ""
    conn.execute(
        """INSERT INTO bugs(id, title, status, importance, visibility,
               date_created, web_link, milestone, is_closed)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET
              title=excluded.title, status=excluded.status,
              importance=excluded.importance, visibility=excluded.visibility,
              web_link=excluded.web_link, milestone=excluded.milestone,
              is_closed=excluded.is_closed""",
        (bug_id, _clean_title(task.title), status, task.importance or "",
         visibility, str(task.date_created or ""), task.web_link or "",
         milestone, 1 if status in CLOSED_STATUSES else 0),
    )
    return bug_id


def _search_tasks(project, information_types, since=None):
    statuses = list(ALL_STATUSES)
    kw = {"modified_since": since} if since else {}
    while True:
        try:
            return project.searchTasks(
                status=statuses,
                information_type=information_types,
                omit_duplicates=False,
                order_by="id",
                **kw,
            )
        except HTTPError as e:
            if (e.response is not None and e.response.status == 400
                    and "Deferred" in statuses):
                statuses.remove("Deferred")
                continue
            raise


def _fetch_bugs(project_name, conn, since=None):
    project = _retryable(lambda: _get_lp().projects[project_name],
                         what=f"project {project_name}")
    seen, changed = set(), set()
    pub = priv = 0
    for visibility, info_types in (("public", PUBLIC_TYPES), ("private", PRIVATE_TYPES)):
        tasks = _retryable(lambda it=info_types: _search_tasks(project, it, since),
                           what=f"searchTasks({visibility})")
        entries = _retryable(lambda t=tasks: list(t), what=f"iterate tasks ({visibility})")
        for task in entries:
            bug_id = _upsert_bug(conn, task, visibility, seen)
            if bug_id is None:
                continue
            changed.add(bug_id)
            if visibility == "private":
                priv += 1
            else:
                pub += 1
        conn.commit()
    return pub, priv, changed


def _fetch_messages(conn, changed=None, refetch_open=False):
    """Fetch description + messages for:
         - every bug never synced,
         - every OPEN bug if refetch_open (full refresh),
         - every bug in `changed` (incremental refresh)."""
    rows = conn.execute("SELECT id, is_closed, messages_synced FROM bugs").fetchall()
    todo = [bid for bid, closed, synced in rows
            if not synced
            or (refetch_open and not closed)
            or (changed is not None and bid in changed)]

    lp = _get_lp()
    got = 0
    for i, bug_id in enumerate(todo, 1):
        try:
            bug = _retryable(lambda b=bug_id: lp.bugs[b], what=f"bug {bug_id}")
            msgs = _retryable(lambda b=bug: list(b.messages), what=f"messages {bug_id}")
            desc = bug.description or ""
            dup = _tail_int(bug.duplicate_of_link)
        except (KeyError, HTTPError) as e:
            status = getattr(getattr(e, "response", None), "status", None)
            if isinstance(e, KeyError) or status in (401, 403, 404, 410):
                log.warning(f"    [lp_issues] skipping bug {bug_id} "
                      f"({'not found' if isinstance(e, KeyError) else f'HTTP {status}'})",
                      flush=True)
                conn.execute("UPDATE bugs SET messages_synced = 1 WHERE id = ?", (bug_id,))
                continue
            raise

        for m in msgs:
            conn.execute(
                """INSERT INTO bug_messages(id, bug_id, body, author, date_created)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                      body=excluded.body, author=excluded.author""",
                (str(m.self_link or f"{bug_id}-{m.date_created}"), bug_id,
                 m.content or "", _tail(m.owner_link), str(m.date_created or "")),
            )
            got += 1
        conn.execute("UPDATE bugs SET description = ?, duplicate_of = ?, "
                     "messages_synced = 1 WHERE id = ?", (desc, dup, bug_id))

        if i % 10 == 0:
            conn.commit()
        if i % 100 == 0:
            log.debug(f"    [lp_issues] messages: {i}/{len(todo)} bugs ({got} messages)")
    conn.commit()
    return got


def _rebuild_fts(conn):
    """Build the index in a side table, then swap it in (one short transaction).
    Contentless FTS5 tables can't be DELETEd from, so swap instead."""
    conn.commit()
    conn.execute("DROP TABLE IF EXISTS bugs_fts_new")
    conn.execute("""CREATE VIRTUAL TABLE bugs_fts_new USING fts5(
        title, description, messages, content='')""")
    conn.execute("""INSERT INTO bugs_fts_new(rowid, title, description, messages)
        SELECT b.id, COALESCE(b.title, ''), COALESCE(b.description, ''),
               COALESCE((SELECT group_concat(m.body, ' ')
                         FROM bug_messages m WHERE m.bug_id = b.id), '')
        FROM bugs b""")
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("DROP TABLE IF EXISTS bugs_fts")
    conn.execute("ALTER TABLE bugs_fts_new RENAME TO bugs_fts")
    conn.commit()


def refresh(project, full=False):
    db = _db_path(project)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db, timeout=120)
    try:
        conn.execute("PRAGMA journal_mode=WAL")   # readers aren't blocked by the sync
        _schema(conn)

        row = conn.execute("SELECT v FROM bug_meta WHERE k='last_sync'").fetchone()
        since = None if (full or not row) else row[0]
        # saved only after success; 10-minute margin for clock skew
        started = (datetime.datetime.now(datetime.timezone.utc)
                   - datetime.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        mode = "full" if full else ("all tasks" if since is None else f"since {since}")
        log.info(f"    [lp_issues] {project}: sync ({mode})")

        pub, priv, changed = _fetch_bugs(project, conn, since)
        log.info(f"    [lp_issues] {project}: {pub} public + {priv} private tasks fetched")

        msgs = _fetch_messages(conn,
                               changed=None if since is None else changed,
                               refetch_open=full)
        _rebuild_fts(conn)

        auto = comment_rank.save_automated(conn, "bug_meta",
                                           "SELECT author, body FROM bug_messages")

        conn.execute("""INSERT INTO bug_meta(k, v) VALUES('last_sync', ?)
                        ON CONFLICT(k) DO UPDATE SET v=excluded.v""", (started,))
        conn.commit()
        bugs = conn.execute("SELECT COUNT(*) FROM bugs").fetchone()[0]
        ms = conn.execute("SELECT COUNT(*) FROM bug_messages").fetchone()[0]
        return (f"{project} ({mode}): {len(changed)} bugs updated, {msgs} messages "
                f"fetched; snapshot={bugs} bugs / {ms} messages (private included) "
                f"; automated authors: {', '.join(auto) or 'none'}")
    finally:
        conn.close()


# --- search + get_issue ---

def _state_clause(state):
    """Map a model-supplied state onto SQL. Raises ValueError listing valid values."""
    s = (state or "").strip().lower()
    if s in ("", "all", "any"):
        return None, []
    if s in ("open", "active", "unresolved"):
        return "bugs.is_closed = 0", []
    if s in ("closed", "resolved", "done"):
        return "bugs.is_closed = 1", []
    if s == "fixed":
        return "bugs.status IN (?, ?)", list(FIXED_STATUSES)
    if s in _STATUS_BY_LOWER:
        return "bugs.status = ?", [_STATUS_BY_LOWER[s]]
    raise ValueError(f"unknown state '{state}'. Use '' (all), 'open', 'closed', "
                     f"'fixed', or a Launchpad status: {', '.join(ALL_STATUSES)}")


def _run_search(conn, match, state_sql, state_params, limit):
    where, params = ["bugs_fts MATCH ?"], [match]
    if state_sql:
        where.append(state_sql)
        params += state_params
    if _hide_private():
        where.append("bugs.visibility != 'private'")
    return conn.execute(
        f"""SELECT bugs.id, bugs.title, bugs.status, bugs.importance,
                   bugs.visibility, bugs.web_link, bugs.milestone, bugs.duplicate_of,
                   (SELECT MAX(COUNT(*) - 1, 0) FROM bug_messages bm
                    WHERE bm.bug_id = bugs.id) AS comment_count
            FROM bugs_fts JOIN bugs ON bugs.id = bugs_fts.rowid
            WHERE {' AND '.join(where)}
            ORDER BY bm25(bugs_fts) LIMIT ?""",
        (*params, limit)).fetchall()


def search(project, query, status=None, limit=10):
    db = _db_path(project)
    if not db.exists():
        return f"no Launchpad snapshot for {project} (ask an admin to sync it)"
    tokens = fts_tokens(query)
    if not tokens:
        return "empty query — pass 1-4 distinctive keywords"
    try:
        state_sql, state_params = _state_clause(status)
    except ValueError as e:
        return str(e)
    limit = max(1, min(int(limit or 10), 25))

    conn = sqlite3.connect(db, timeout=30)
    conn.row_factory = sqlite3.Row
    note = ""
    try:
        rows = _run_search(conn, fts_match(tokens, "AND"), state_sql, state_params, limit)
        if not rows and len(tokens) > 1:
            rows = _run_search(conn, fts_match(tokens, "OR"), state_sql, state_params, limit)
            if rows:
                note = ("(no bugs matched ALL keywords; these match ANY of them — "
                        "check relevance)\n")
    except sqlite3.OperationalError as e:
        return f"search failed: {e}"
    finally:
        conn.close()

    if not rows:
        filt = f" with state '{status}'" if status else ""
        return (f"no bugs matching '{query}'{filt} in {project}. Try fewer or "
                f"different keywords" + (", or no state filter." if status else "."))

    out = [f"{note}{len(rows)} bugs (call get_issue(<id>) for details):"]
    for r in rows:
        bits = [r["status"], r["importance"], f"{r['comment_count']} comments"]
        if r["milestone"]:
            bits.append(f"milestone {r['milestone']}")
        if r["duplicate_of"]:
            bits.append(f"duplicate of #{r['duplicate_of']}")
        vis = " [private]" if r["visibility"] == "private" else ""
        out.append(f"#{r['id']} [{', '.join(bits)}]{vis} — {r['title']}")
        out.append(f"  {r['web_link']}")
    return "\n".join(out)


def get_issue(project, bug_id, comments_offset=0, comments_limit=10):
    db = _db_path(project)
    if not db.exists():
        return f"no Launchpad snapshot for {project} (ask an admin to sync it)"
    try:
        bug_id = int(str(bug_id).strip().lstrip("#"))
    except ValueError:
        return f"invalid bug id '{bug_id}' — pass the number, e.g. 2172210"

    conn = sqlite3.connect(db, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        bug = conn.execute("SELECT * FROM bugs WHERE id=?", (bug_id,)).fetchone()
        if not bug or (_hide_private() and bug["visibility"] == "private"):
            return f"bug #{bug_id} not found in {project}"
        msgs = [dict(r) for r in conn.execute(
            """SELECT body, author, date_created FROM bug_messages
               WHERE bug_id=? ORDER BY date_created, rowid""", (bug_id,)).fetchall()]
        auto = comment_rank.load_automated(conn, "bug_meta")
    finally:
        conn.close()

    head = [f"bug #{bug['id']} — {bug['title']}",
            f"status: {bug['status']}   importance: {bug['importance']}   "
            f"milestone: {bug['milestone'] or 'none'}   visibility: {bug['visibility']}",
            f"created: {str(bug['date_created'])[:10]}",
            f"url: {bug['web_link']}"]
    if bug["duplicate_of"]:
        head.append(f"NOTE: DUPLICATE OF #{bug['duplicate_of']} — check that bug "
                    f"for status and fixes.")
    out = ["\n".join(head)]

    if bug["description"]:
        out.append("--- description ---\n" + clip(bug["description"], DESC_CHARS))

    comments = msgs[1:]       # messages[0] is the original description
    limit = int(comments_limit or 0)
    if comments and limit > 0:
        out.append(comment_rank.render(
            comments, int(comments_offset or 0), limit, bug_id, automated=auto,
            budget=int(cfg.config()["comment_budget"]), char_cap=COMMENT_CHARS))
    elif comments:
        out.append(f"({len(comments)} comments not shown)")
    return "\n\n".join(out)
