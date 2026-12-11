#!/usr/bin/env python
# mcp/discourse_fetch.py — materialize Discourse categories OR tags as .md.
#
# Config: one `backend: discourse` with exactly ONE of:
#   category_path: <path after /c/>     (e.g. "documentation/ceph-docs/53")
#   tag:           <tag name>           (e.g. "install-and-upgrade")
#
# Writes the first post of every topic to data/discourse/<product>/<slug>.md.

import os
import sys
import random
import time
from pathlib import Path

import httpx2

from lib import config as cfg
from lib import log

DELAY = 0.3
PER_PAGE = 30          # Discourse's default topic-list page size
MAX_PAGES = 1000       # hard safety cap — never infinite-loop
MAX_BACKOFF = 30.0
MAX_RETRIES = 5
BASE_DELAY = 0.3

EPOCH = "1970-01-01T00:00:00.000Z"

def _fetch_base(base_url: str, src: dict) -> str:
    """Return the list endpoint URL for a category or a tag."""
    if src.get("category_path"):
        return f"{base_url}/c/{src['category_path'].lstrip('/')}.json"
    if src.get("tag"):
        return f"{base_url}/tag/{src['tag'].lstrip('/')}.json"
    raise ValueError("discourse source needs 'category_path' or 'tag'")


def _get(url, *, params=None):
    """GET with backoff/retry on connection errors and transient statuses."""
    attempt = 0
    while True:
        attempt += 1
        try:
            r = httpx2.get(url, params=params, timeout=30.0)
        except (httpx2.ConnectError, httpx2.ReadTimeout,
                httpx2.ConnectTimeout, httpx2.RemoteProtocolError) as e:
            if attempt > MAX_RETRIES:
                raise
            wait = min(MAX_BACKOFF, (2 ** attempt) + random.uniform(0, 1))
            log.warning(f"    [discourse] connection error ({e}); retrying in "
                  f"{wait:.0f}s ({attempt}/{MAX_RETRIES})")
            time.sleep(wait)
            continue

        if r.status_code in (429, 500, 502, 503, 504):
            if attempt > MAX_RETRIES:
                r.raise_for_status()
            wait = min(MAX_BACKOFF, (2 ** attempt) + random.uniform(0, 1))
            log.warning(f"    [discourse] HTTP {r.status_code}; retrying in "
                  f"{wait:.0f}s ({attempt}/{MAX_RETRIES})")
            time.sleep(wait)
            continue

        r.raise_for_status()
        time.sleep(BASE_DELAY)
        return r


def _iter_topics(base_url, src):
    is_tag = bool(src.get("tag"))
    if is_tag:
        base = f"{base_url}/tag/{src['tag'].lstrip('/')}.json"
    else:
        base = f"{base_url}/c/{src['category_path'].lstrip('/')}.json"

    page = 0
    while page < MAX_PAGES:
        params: dict[str, int | str] = {"page": page}
        if is_tag:
            params["match_all_tags"] = "true"
        r = _get(base, params=params)
        r.raise_for_status()
        topic_list = r.json().get("topic_list") or {}
        topics = topic_list.get("topics") or []
        if not topics:
            break
        for t in topics:
            yield t
        page += 1
        if len(topics) < PER_PAGE:
            break
        if not topic_list.get("more_topics_url"):
            break
        time.sleep(DELAY)


def _first_post(base_url: str, topic_id: int) -> dict | None:
    r = _get(f"{base_url}/t/{topic_id}.json")
    if r.status_code != 200:
        return None
    posts = r.json().get("post_stream", {}).get("posts", [])
    return posts[0] if posts else None


def _topic_url(base_url: str, topic: dict) -> str:
    slug = topic.get("slug")
    if slug:
        return f"{base_url}/t/{slug}/{topic['id']}"
    return f"{base_url}/t/{topic['id']}"


def _save(base: Path, topic: dict, topic_url: str, body: str) -> None:
    base.mkdir(parents=True, exist_ok=True)
    out = (
        f"---\n"
        f"source: discourse\n"
        f"title: {topic['title']}\n"
        f"url: {topic_url}\n"
        f"updated_at: {topic.get('bumped_at') or topic.get('last_posted_at')}\n"
        f"---\n\n"
        f"{body}\n"
    )
    slug = topic.get("slug") or str(topic["id"])
    (base / f"{slug}.md").write_text(out)


def _last_sync(dest: Path) -> str:
    marker = dest / ".last_sync"
    if marker.exists():
        return marker.read_text().strip() or EPOCH
    return EPOCH


def _save_last_sync(dest: Path, ts: str) -> None:
    (dest / ".last_sync").write_text(ts + "\n")


def fetch_product(name: str, src: dict) -> int:
    base_url = src["base_url"]
    dest = cfg.path("discourse_dir") / name
    dest.mkdir(parents=True, exist_ok=True)

    last_sync = _last_sync(dest)
    new_last = last_sync          # will track the newest bumped_at we see

    count = 0
    skipped = 0
    for i, topic in enumerate(_iter_topics(base_url, src), 1):
        bumped = topic.get("bumped_at") or topic.get("last_posted_at") or ""
        if bumped and bumped > new_last:
            new_last = bumped

        # skip topics that haven't changed since our last successful sync
        if bumped and bumped <= last_sync:
            skipped += 1
            continue

        post = _first_post(base_url, topic["id"])
        if not post:
            continue
        _save(dest, topic, _topic_url(base_url, topic), post.get("cooked", ""))
        count += 1

        if count % 25 == 0:
            log.info(f"    [discourse] {name}: {count} fetched, {skipped} unchanged...")
            _save_last_sync(dest, new_last)

    # write the watermark after a complete, successful walk
    _save_last_sync(dest, new_last)

    log.warning(f"    [discourse] {name}: "
                f"{src.get('category_path') or ('tag:' + src['tag'])} -> "
                f"{count} fetched, {skipped} unchanged -> {dest}")
    return count


def main() -> None:
    only = sys.argv[1] if len(sys.argv) > 1 else None
    products = {only: cfg.product(only)} if only else cfg.products()

    total = 0
    for name in products:
        r = cfg.resolve(name)
        for src in r["docs"]:
            if src.get("backend") == "discourse":
                total += fetch_product(name, src)

    log.info(f"[discourse] done: {total} topics total")


if __name__ == "__main__":
    main()
