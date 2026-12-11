# ai-mcp

Local MCP servers that index any project's **documentation**, **source code**, and **issue tracker** into searchable, tool-callable resources, served over standard **MCP** endpoints. Any MCP-capable client works — Open WebUI, Claude Desktop, or your own code — giving you a per-project "expert" grounded in real docs, code, and bug history.

Each product is described in `config.yaml` as three *optional* sources:

- **`code:`** — a git repo (source + optional in-repo docs)
- **`docs:`** — external documentation sources (separate docs repo, Discourse, ...)
- **`issues:`** — a bug tracker (GitHub, Launchpad, Redmine, ...)

Only the tools corresponding to present sources are registered. A docs-only product has no `search_code`; a code-only product has no `search_docs`.

There are two ways to serve products:

- **Per-product servers** — one MCP server per product, for focused "expert" workspaces.
- **The hub** — one MCP server over all products, for a generalist assistant that routes by product.

---

## Layout
```
tools-root/
├── bootstrap.sh # one-command product setup
├── mcp/
│ ├── config.yaml # THE single source of truth
│ ├── server.py # parameterized MCP server (one per product)
│ ├── hub.py # one MCP server over all products
│ ├── refresh_all.py # daily: clone/pull → discourse → index → issue sync
│ ├── index_all.py # manifest-incremental docs indexing
│ ├── discourse_fetch.py
│ ├── requirements.txt
│ ├── lib/
│ │ ├── config.py # loader + resolver
│ │ ├── backend_tokens.py # GitHub/Redmine token reader
│ │ ├── gh_issues.py # GitHub backend
│ │ ├── lp_issues.py # Launchpad backend
│ │ ├── lp_auth.py # Launchpad one-time auth CLI
│ │ ├── redmine_issues.py # Redmine backend
│ │ ├── embedding.py # embedder + fingerprint helpers
│ │ ├── comment_rank.py # comment relevance ranking
│ │ ├── fanout.py # related-product search fan-out
│ │ └── bootstrap_resolve.py
│ └── services/
│ ├── ai-hat@.service # per-product systemd template
│ └── ai-hub.service # hub systemd unit
├── data/ # everything generated/synced (the "owned" tree)
│ ├── repos/ # git clones (+ /docs// subdirs)
│ ├── chroma/ # vector indexes (+ fingerprint.json, .reindex_.lock)
│ ├── issues/ # SQLite snapshots
│ └── discourse/ # discourse dumps (.md + .last_sync markers)
└── venv/ # Python virtualenv
```

---

## Quick start

```bash
# 1. create the venv and install deps
python3 -m venv venv
source ./venv/bin/activate
pip install -r mcp/requirements.txt

# 2. edit mcp/config.yaml (see reference below)

# 3. bootstrap a product (clone code + docs, fetch discourse, index docs)
./bootstrap.sh lxd

# 4. serve it (per-product)
sudo cp mcp/services/ai-hat@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ai-hat@lxd

# 5. point any MCP client at http://127.0.0.1:8002/mcp
```

First issue/PR sync is slow (it enumerates history). Run once:

```bash
python mcp/refresh_all.py
```

To run the generalist hub instead (all products, one endpoint):

```bash
sudo cp mcp/services/ai-hub.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ai-hub
# MCP URL: http://127.0.0.1:8100/mcp
```

---

## config.yaml reference

### Top-level `config:`

| Key | Default | Meaning |
|---|---|---|
| `token_file` | `~/.../mcp/env` | where backend tokens live |
| `launchpad.consumer_name` | `ai-mcp-reader` | launchpadlib OAuth app name |
| `launchpad.access_levels` | `[READ_PRIVATE]` | read public + private |
| `launchpad.service_root` | `production` | or `staging` |
| `data_dir` | `~/.../data` | umbrella for everything generated/synced |
| `repos_dir` | `~/.../data/repos` | git clone root |
| `chroma_dir` | `~/.../data/chroma` | vector index root |
| `issues_dir` | `~/.../data/issues` | SQLite snapshots root |
| `discourse_dir` | `~/.../data/discourse` | discourse dump root |
| `embeddings.backend` | `default` | `default` (built-in) or `openai` |
| `embeddings.base_url` | — | OpenAI-compatible endpoint (for `openai`) |
| `embeddings.model` | — | model name (e.g. `nomic-embed-text-v1-5`) |

#### Embeddings

`embeddings.backend: default` uses Chroma's built-in embedder (zero config).
`embeddings.backend: openai` uses any OpenAI-compatible embedding endpoint
(e.g. the `nomic-embed-text-v1-5` snap) — set `base_url` and `model`.

Switching the embedder changes the vector space, so existing collections must be
re-embedded. `index_all.py` detects the mismatch via a per-collection
`fingerprint_*.json` and **rebuilds** affected products automatically (dropping
the old collection). This also happens lazily on first query to a stale product,
via a reindex lock (`.reindex_*.lock`) that prevents duplicate concurrent rebuilds.

### Per-product sources

Each product may have `port`, `description`, `related`, `domain_hint`, and up to three source blocks. Backends share one vocabulary:

| `backend` value | `code:` | `docs:` | `issues:` |
|---|---|---|---|
| `github` | ✅ | ✅ (as a docs repo) | ✅ |
| `launchpad` | ✅ | ✅ (as a docs repo) | ✅ |
| `discourse` | — | ✅ | — |
| `redmine` | — | — | ✅ |
| `custom` | ✅ (no git history) | ✅ | ❌ (deferred) |

### `backend: custom` — bring your own fetcher

> **Note:** `custom` scripts are **trusted executables** — the framework runs them as the service user. Only point `path` at scripts you control.

For sources the built-in backends don't cover (a local MediaWiki, OCR'd PDF manuals, an internal API that emits docs), use `backend: custom`. Instead of fetching the source itself, the framework runs **your executable** and trusts it to leave files in the right place.

```yaml
house-wiki:
  port: 8060
  description: "Local house wiki (MediaWiki dump)"
  docs:
    - backend: custom
      path: /home/ubuntu/v2/scripts/wiki_dump.py
      args: ["--url", "http://192.168.1.10/api.php"]

apache-notes:
  port: 8061
  description: "Scanned PDF manuals (OCR)"
  docs:
    - backend: custom
      path: /home/ubuntu/v2/scripts/ocr_pdfs.sh
```

#### The contract

A custom script is an executable (shell, Python, a compiled binary — anything). It is:

1. **Invoked by `bootstrap.sh` (first run) and `refresh_all.py` (every run)** so your data stays fresh.
2. **Told where to write** via environment variables — it must not hard-code paths.
3. **Responsible only for materializing files** into `$AI_OUT_DIR`. It never touches Chroma, SQLite, or the MCP protocol.
4. **Idempotent-ish** — re-run on every refresh; just (re)write `$AI_OUT_DIR`. Exit `0` on success, non-zero on failure (logged).

#### Environment variables provided

| Var | Meaning |
|---|---|
| `AI_PRODUCT` | the product name |
| `AI_KIND` | `"code"` or `"docs"` |
| `AI_OUT_DIR` | **where to write output** (the only required contract) |
| `AI_REPOS_DIR` | the repos root (reference) |
| `AI_MCP_DIR` | the `mcp/` dir (reference) |
| `AI_CHROMA_DIR` | the vector index root (reference) |
| `AI_ISSUES_DIR` | the SQLite snapshots root (reference) |

The script's entire surface is: **read `$AI_OUT_DIR`, write `.md`/`.rst` (docs) or the source tree (code) into it.**

#### For `code:` custom sources

`code: { backend: custom }` behaves like any other code source **except** there is no git history, so `git_history`/`git_version`/`git_update` are **not registered**. `search_code` and `get_code` still work (they read whatever files the script leaves in `$AI_OUT_DIR`). `lang` and `docs_dirs` still apply:

```yaml
weird-source:
  code:
    backend: custom
    path: /opt/scripts/fetch_weird_source.sh
    lang: "*.{c,h}"
    docs_dirs: [docs]      # still optional, if the materialized tree has docs
```

#### Example: dump a MediaWiki as markdown

```python
#!/usr/bin/env python3
# scripts/wiki_dump.py — custom docs backend: MediaWiki -> .md files.
import argparse, os, sys
from pathlib import Path
import httpx2

ap = argparse.ArgumentParser()
ap.add_argument("--url", default=os.environ.get("WIKI_URL", "http://127.0.0.1:8080/api.php"))
args = ap.parse_args()

out = Path(os.environ["AI_OUT_DIR"])          # the ONE required env var
out.mkdir(parents=True, exist_ok=True)

titles, cont = [], None
while True:
    params = {"action": "query", "list": "allpages", "aplimit": "500", "format": "json"}
    if cont:
        params["apcontinue"] = cont
    data = httpx2.get(args.url, params=params).json()
    titles.extend(p["title"] for p in data["query"]["allpages"])
    cont = data.get("continue", {}).get("apcontinue")
    if not cont:
        break

written = 0
for title in titles:
    data = httpx2.get(args.url, params={"action": "parse", "page": title,
                                        "prop": "wikitext", "format": "json"}).json()
    wikitext = data.get("parse", {}).get("wikitext", {}).get("*", "")
    if not wikitext:
        continue
    slug = title.replace("/", "_").replace(" ", "_").replace("'", "")
    (out / f"{slug}.md").write_text(wikitext)
    written += 1

print(f"wrote {written}/{len(titles)} pages to {out}")
sys.exit(0)
```

> **Note:** raw wikitext is *close enough* to markdown for RAG chunking, but if you want cleaner text, add a light cleanup pass (e.g. `mwparserfromhell`) before writing.

#### `code:` — source repo

```yaml
code:
  backend: github            # github | launchpad | custom
  path: canonical/lxd        # "owner/repo" (or Launchpad/GitHub path)
  lang: "*.go"               # ripgrep glob for search_code
  docs_dirs: [doc]           # in-repo docs dir(s)
  private: false             # true = clone via SSH (github only)
```

`lang` supports ripgrep brace globs, e.g. `*.{go,py}` for a mixed-language repo, or `*.{c,h}` for C.

#### `docs:` — external docs sources (a LIST)

```yaml
docs:
  - backend: github          # a separate docs repo
    path: canonical/landscape-documentation
    docs_dirs: [docs]
    private: false

  - backend: discourse       # a Discourse CATEGORY
    base_url: https://discourse.ubuntu.com
    category_path: documentation/ceph-docs/53   # or the numeric id "53"

  - backend: discourse       # a Discourse TAG
    base_url: https://discourse.ubuntu.com
    tag: install-and-upgrade
```

`docs:` is a **list** because a product can have multiple docs sources. A single source may be written as a bare mapping (no `-`).
For Discourse, provide either `category_path` (category) or `tag` (tag), not both — same backend, different URL.

#### `issues:` — bug tracker

```yaml
issues:
  backend: github            # github | launchpad | redmine
  path: canonical/lxd       # github: owner/repo; launchpad/redmine: project id
  # base_url: https://tracker.ceph.com   # redmine only
```

#### `related` and `domain_hint` (hub routing)

```yaml
microcloud:
  description: "Canonical MicroCloud orchestration layer"
  related: [lxd, microceph, microovn]
  domain_hint: "MicroCloud orchestrates LXD (compute), MicroCeph (storage), "
               "MicroOVN (networking). Cluster/offline issues are often dqlite."
  aliases: [micro-cloud, mcloud]
```

`related` lists products to also consider when routing; `domain_hint` gives the generalist model per-product reasoning context. Both surface in the hub's `list_products`.
`aliases` (optional) lets the hub resolve common alternate names.

---

## Tools exposed per product

| Tool | Present when | What it does |
|---|---|---|
| `search_docs` | in-repo docs OR `docs:` exists | Semantic search over merged documentation |
| `search_code` | `code:` exists | ripgrep the source tree |
| `get_code` | `code:` exists | Read a code file by path + numbered line range (paginated) |
| `get_doc` | in-repo docs OR `docs:` exists | Read a documentation file by path + numbered line range (paginated) |
| `git_history` | `code.backend` is `github` or `launchpad` | `git log -S` — when was X introduced |
| `git_version` | `code.backend` is `github` or `launchpad` | Current checked-out version/tag |
| `git_update` | `code.backend` is `github` or `launchpad` | Pull latest source |
| `search_issues` | `issues:` exists | Compact list of matching bugs/issues |
| `get_issue` | `issues:` exists | Full detail + comments for one issue |
| `refresh_issues` | `issues:` exists | Re-sync the local issue snapshot |
| `search_prs` | `code.backend == github` | Compact list of matching pull requests |

Two-phase retrieval: `search_issues`/`search_prs` return compact lists; `get_issue` deep-dives one result. Keeps model context small.

The hub exposes the same tools, but each takes a `product` argument, plus a `list_products` tool for discovery.
The hub additionally exposes `list_products` (discover what's available), `get_product` (details for one product), and `get_pr` (PR details).

---

## Auth

### GitHub

1. Create a fine-grained PAT, read-only, "Public repositories" access.
2. Put it in the file at `config.token_file` as `GH_TOKEN=...`.
3. `private: true` products clone via SSH (your key), independent of the token.

### Launchpad (required for private bugs — e.g. Landscape)

1. Auth once (prints a URL; no local browser needed):

   ```bash
   BROWSER=/bin/echo python mcp/lib/lp_auth.py
   # open the URL in a browser, authorize, press Enter
   ```

2. Credentials cache in `~/.config/<consumer_name>/credentials` and are reused.
3. Verify with `python mcp/lib/lp_auth.py --check`.

The `consumer_name` + `access_levels` come from `config.yaml`, so the CLI and library never drift.

### Redmine

- Public trackers (e.g. tracker.ceph.com): no auth.
- Private: add `REDMINE_API_KEY=...` to the same env file as `GH_TOKEN`.

---

## Adding a product

```bash
./bootstrap.sh <product>
```

Per-field precedence: **CLI arg → config.yaml → default**. `bootstrap.sh`:

1. resolves the product via Python (single source of truth),
2. clones the code repo (if `code:`),
3. clones separate docs repos (if `docs:` git sources),
4. fetches Discourse (if `docs:` discourse source),
5. runs custom scripts (if `backend: custom`) — they materialize `$AI_OUT_DIR` before indexing.
6. indexes docs (manifest-incremental),
7. prints the `systemctl enable` + MCP URL to copy.

Issue/PR sync is **not** run by bootstrap — run `python mcp/refresh_all.py` once, or let cron do it.

---

## Daily maintenance

```cron
15 4 * * *  ubuntu  /path/to/tools-root/venv/bin/python /path/to/tools-root/mcp/refresh_all.py --cron >> /var/log/ai-mcp.log 2>&1
```

`refresh_all.py` runs, in order: clone/pull code → clone/pull docs repos → fetch Discourse → index docs (incremental) → sync issues.
`refresh_all.py --cron` runs in quiet mode (mile markers + failures only), suppressing the per-page/per-topic progress lines intended for interactive use.

---

## Requirements

`mcp/requirements.txt` (batteries included):

```
mcp>=2,<3
chromadb
langchain-text-splitters
httpx2
PyYAML
launchpadlib
lazr.restfulclient
openai
```
