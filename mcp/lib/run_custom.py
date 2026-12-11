# lib/run_custom.py — invoke custom-backend scripts with the documented env.
import os
import subprocess
from pathlib import Path

from lib import config as cfg
from lib import log


def _env(name: str, kind: str) -> dict:
    out_dir = cfg.path("repos_dir") / name / f"_custom_{kind}"
    return {
        "AI_PRODUCT": name,
        "AI_KIND": kind,
        "AI_OUT_DIR": str(out_dir),
        "AI_REPOS_DIR": str(cfg.path("repos_dir")),
        "AI_MCP_DIR": str(Path(__file__).resolve().parent.parent),
        "AI_CHROMA_DIR": str(cfg.path("chroma_dir")),
        "AI_ISSUES_DIR": str(cfg.path("issues_dir")),
    }


def run(name: str, src: dict, kind: str) -> bool:
    """Run one custom source (kind = "code" or "docs"). Returns success."""
    env = _env(name, kind)
    out = env["AI_OUT_DIR"]
    os.makedirs(out, exist_ok=True)

    cmd = [src["path"]] + list(src.get("args", []))
    log.info(f"    [custom:{kind}] {name}: {' '.join(cmd)}")

    r = subprocess.run(cmd, capture_output=True, text=True,
                       env={**os.environ, **env}, timeout=1800)
    if r.stdout.strip():
        log.info(r.stdout[-400:])
    if r.returncode != 0:
        log.warning(f"    [custom:{kind}] {name}: FAILED — {r.stderr.strip()[-400:]}")
        return False
    return True
