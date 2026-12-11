# lib/backend_tokens.py — tolerant reader for backend auth tokens.
#
# All backend tokens live in the env file (config.token_file) as KEY=value:
#
#   GH_TOKEN=github_pat_...
#   REDMINE_API_KEY=...          # optional, only for private Redmine
#
# The parser tolerates `export ` prefixes, quoting, and comments, so the same
# file can be sourced by a shell or read by this module without syntax drift.

import os
from pathlib import Path

from lib import config as cfg


def _read_env_file() -> dict:
    p = Path(cfg.config()["token_file"]).expanduser()
    if not p.exists():
        return {}
    out = {}
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        if "=" in line:
            key, _, val = line.partition("=")
            out[key.strip()] = val.strip().strip('"').strip("'")
    return out


def _get(name: str) -> str | None:
    """Look up a token: process env first, then the env file."""
    if os.getenv(name):
        return os.getenv(name)
    return _read_env_file().get(name)


def gh() -> str | None:
    """GitHub personal access token."""
    return _get("GH_TOKEN")


def redmine() -> str | None:
    """Redmine API key (optional)."""
    return _get("REDMINE_API_KEY")
