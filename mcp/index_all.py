#!/usr/bin/env python
# mcp/index_all.py — incremental docs indexing via content hashes.
#
# Walks each product's code.docs_dirs (in-repo docs) and docs: list (external
# sources), and merges them all into ONE Chroma collection per product, tagging
# every chunk with source_kind so provenance is preserved.
#
# Usage:
#   python index_all.py            # all products
#   python index_all.py <product>  # just one product

import hashlib
import json
import sys
import time
from pathlib import Path

import chromadb
from lib import config as cfg
from lib import log
from lib import embedding
from langchain_text_splitters import RecursiveCharacterTextSplitter

CHROMA_DIR = cfg.path("chroma_dir")
MANIFEST_DIR = CHROMA_DIR / "manifests"
client = chromadb.PersistentClient(str(CHROMA_DIR))
splitter = RecursiveCharacterTextSplitter(chunk_size=800, chunk_overlap=120)
BATCH = 512

LOCK_TIMEOUT = 900          # seconds before a stale lock is removed
LOCK_POLL = 2               # seconds between lock checks


# --- manifest helpers (keyed by collection + source kind + dir) ---

def _hash_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _manifest_key(name: str, source_kind: str, root: Path) -> str:
    slug = str(root).replace("/", "_").replace(" ", "_")
    return f"{name}__{source_kind}__{slug}"


def _load_manifest(key: str) -> dict:
    f = MANIFEST_DIR / f"{key}.json"
    return json.loads(f.read_text()) if f.exists() else {}


def _save_manifest(key: str, m: dict) -> None:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    (MANIFEST_DIR / f"{key}.json").write_text(json.dumps(m, indent=2))


def _lock_path(name: str) -> Path:
    return CHROMA_DIR / f".reindex_{name}.lock"


def _acquire_lock(name: str, timeout: int = LOCK_TIMEOUT) -> bool:
    """Take the reindex lock for a product. If another reindex is already
    running, wait for it to finish and then return False (nothing for us to
    do — the first one already rebuilt the index). Stale locks are removed
    after `timeout` so a crash can't wedge reindexing forever."""
    lock = _lock_path(name)
    deadline = time.time() + timeout
    while lock.exists():
        if time.time() > deadline:
            log.warning(f"    [index] stale lock {lock}; removing")
            lock.unlink(missing_ok=True)
            break
        # the first reindex will finish and remove the lock; once it's gone,
        # the index is already fresh, so we have nothing to do.
        time.sleep(LOCK_POLL)
        if not lock.exists():
            return False
    lock.write_text(str(time.time()))
    return True


def _release_lock(name: str) -> None:
    _lock_path(name).unlink(missing_ok=True)


# --- indexing one source dir into one collection ---
def index_source(name: str, source_kind: str, root: Path, base: Path,
                 suffixes: tuple[str, ...]) -> None:
    ef = embedding.get_embedding_function()
    col = client.get_or_create_collection(name, embedding_function=ef)
    key = _manifest_key(name, source_kind, root)
    manifest = _load_manifest(key)

    log.info(f"    [{name}/{source_kind}] scanning {root} ...")

    current = {}
    for p in sorted(root.rglob("*")):
        if p.suffix in suffixes:
            current[str(p)] = _hash_file(p)

    # delete chunks for removed files
    removed = [path for path in manifest.keys() if path not in current]
    for path in removed:
        col.delete(where={"source": path})
        del manifest[path]

    # detect changed files, de-duplicating by path (a file can be yielded
    # twice by rglob if the tree contains symlinked/overlapping dirs)
    changed = []
    seen_paths = set()
    for path, h in current.items():
        if manifest.get(path) != h and path not in seen_paths:
            seen_paths.add(path)
            changed.append((path, h))

    log.info(f"    [{name}/{source_kind}] {len(changed)} changed / {len(current)} files")

    if not changed:
        _save_manifest(key, manifest)
        log.info(f"    [{name}/{source_kind}] nothing to index, skipping")
        return

    # embed changed files, with a de-duplicating flush so a duplicate id can
    # never reach chroma (structurally immune to DuplicateIDError)
    buf = []
    done = 0
    t0 = time.time()

    def _flush():
        seen = set()
        dedup = []
        for doc, meta, cid in buf:
            if cid in seen:
                continue
            seen.add(cid)
            dedup.append((doc, meta, cid))
        if dedup:
            col.add(documents=[d[0] for d in dedup],
                    metadatas=[d[1] for d in dedup],
                    ids=[d[2] for d in dedup])
        buf.clear()

    for path, h in changed:
        p = Path(path)
        if manifest.get(path) is not None:
            col.delete(where={"source": path})
        rel_slug = str(p.relative_to(base)).replace("/", "_").replace(" ", "_")[:100]
        for seq, chunk in enumerate(splitter.split_text(p.read_text(errors="ignore"))):
            chunk_id = f"{key}__{rel_slug}__{seq}"
            buf.append((chunk, {
                "source": path,
                "path": str(p.relative_to(base)),
                "source_kind": source_kind,
            }, chunk_id))
            if len(buf) >= BATCH:
                _flush()
        manifest[path] = h
        done += 1
        if done % 10 == 0 or done == len(changed):
            log.debug(f"      {name}/{source_kind}: {done}/{len(changed)} files "
                      f"({time.time()-t0:.0f}s)")

    _flush()   # flush any remainder
    _save_manifest(key, manifest)
    log.info(f"    [{name}/{source_kind}] DONE ({time.time()-t0:.0f}s)")


# --- orchestrating all sources for all products ---

def _sources_for(name: str, r: dict) -> list[tuple[str, Path, Path]]:
    """Return [(source_kind, root, base), ...] for one product."""
    out = []

    # in-repo docs (code.docs_dirs)
    if r["code"] and r["code"]["docs_dirs"]:
        repo = cfg.path("repos_dir") / name
        for d in r["code"]["docs_dirs"]:
            p = repo / d
            if p.exists():
                out.append(("inrepo", p, repo))
            else:
                log.info(f"  {name}: SKIP (no {d}/ in repo)")

    # external docs sources (docs: list)
    for src in r["docs"]:
        backend = src["backend"]
        if backend in ("github", "launchpad"):
            # a separate docs repo, cloned under repos/<product>/_docs/<slug>/
            slug = src["path"].split("/")[-1]
            doc_repo = cfg.path("repos_dir") / name / "_docs" / slug
            for d in src["docs_dirs"]:
                p = doc_repo / d
                if p.exists():
                    out.append(("docrepo", p, doc_repo))
                else:
                    log.info(f"  {name}: SKIP (no {d}/ in docs repo {src['path']})")
        elif backend == "discourse":
            # discourse dumps live under data/discourse/<product>/
            p = cfg.path("discourse_dir") / name
            if p.exists():
                out.append(("discourse", p, p))
            else:
                log.info(f"  {name}: SKIP (no discourse dump yet; run discourse_fetch.py)")

    return out


def main() -> None:
    only = sys.argv[1] if len(sys.argv) > 1 else None
    products = {only: cfg.product(only)} if only else cfg.products()
    suffixes = (".md", ".rst", ".markdown")

    for name in products:
        r = cfg.resolve(name)
        col_name = f"{name}_docs"

        # if the embedder changed, the old collection's vectors are in the
        # wrong space — drop it so it gets rebuilt with the current embedder
        if embedding.fingerprint_mismatch(col_name):
            log.warning(f"    [{name}] docs index built with a different embedder; rebuilding")
            try:
                client.delete_collection(col_name)
            except Exception:
                pass   # might not exist yet; that's fine

        sources = _sources_for(name, r)
        if not sources:
            log.info(f"  {name}: no docs sources")
            continue

        # acquire the reindex lock; if another reindex is already running,
        # wait and then skip (the other one already rebuilt this product).
        if not _acquire_lock(name):
            log.info(f"  {name}: another reindex is already running; skipping")
            continue

        try:
            for source_kind, root, base in sources:
                index_source(f"{name}_docs", source_kind, root, base, suffixes)
            embedding.write_fingerprint(f"{name}_docs")
        finally:
            _release_lock(name)


if __name__ == "__main__":
    main()
