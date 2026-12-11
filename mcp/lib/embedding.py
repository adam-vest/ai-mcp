# lib/embedding.py — pick the embedding function from config.
from chromadb.utils import embedding_functions
import json
from pathlib import Path

from lib import config as cfg

def fingerprint() -> dict:
    """Identity of the currently-configured embedder."""
    emb = cfg.config().get("embeddings") or {}
    return {
        "backend": emb.get("backend", "default"),
        "model": emb.get("model", ""),
    }


def _fingerprint_path(name: str) -> Path:
    return cfg.path("chroma_dir") / f"fingerprint_{name}.json"


def write_fingerprint(name: str) -> None:
    _fingerprint_path(name).write_text(json.dumps(fingerprint()))


def fingerprint_mismatch(name: str) -> bool:
    """True if the stored fingerprint differs from the configured embedder,
    or the fingerprint file is missing."""
    fp = _fingerprint_path(name)
    if not fp.exists():
        return True
    try:
        return json.loads(fp.read_text()) != fingerprint()
    except (json.JSONDecodeError, OSError):
        return True


def get_embedding_function():
    emb = cfg.config().get("embeddings") or {}
    backend = emb.get("backend", "default")

    if backend == "openai":
        base_url = emb.get("base_url")
        if not base_url:
            raise ValueError("embeddings.backend=openai requires base_url")
        return embedding_functions.OpenAIEmbeddingFunction(
            model_name=emb.get("model", "nomic-embed-text-v1-5"),
            api_base=base_url,
            api_key=emb.get("api_key") or "none",
        )

    # default: Chroma's built-in (all-MiniLM-L6-v2)
    return embedding_functions.DefaultEmbeddingFunction()
