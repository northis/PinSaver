"""
Embeddings and the ranking behind "similar pins".

Text embeddings come from a small local model (fastembed, the same one memsave uses), so the
tags of 10 000 images cost nothing to compare. It is optional: without the package or a
downloaded model, `similar.py` ranks on categories and faces alone.

The models download into the archive's `models/` directory on first use, the way memsave
does, so the image stays small and a restart does not fetch them twice.
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np

import embeds
from models import get_base_path

MODEL_NAME = os.getenv(
    "PINSAVER_EMBEDDING_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
)

_model = None
_model_failed = False


def models_dir() -> Path:
    """Where fastembed keeps the downloaded model, inside the archive directory."""
    return get_base_path() / "models"


def _model_instance():
    """The embedder, loaded once per process. A failed load is not retried on every call."""
    global _model, _model_failed

    if _model is not None or _model_failed:
        return _model

    try:
        from fastembed import TextEmbedding
    except ImportError:
        _model_failed = True
        return None

    try:
        models_dir().mkdir(parents=True, exist_ok=True)
        _model = TextEmbedding(model_name=MODEL_NAME, cache_dir=str(models_dir()))
    except Exception:
        _model_failed = True
        _model = None
    return _model


def available() -> bool:
    """True when an embedding can be computed in this process."""
    return _model_instance() is not None


def embed(text: str) -> bytes | None:
    """
    Embed a sentence, normalized, as float32 bytes.

    Returns None when the embedder is not available or the text is empty, which makes the
    caller skip the vector rather than store a meaningless one.
    """
    if not text.strip():
        return None

    model = _model_instance()
    if model is None:
        return None

    vector = np.asarray(next(iter(model.embed([text]))), dtype=np.float32)
    norm = float(np.linalg.norm(vector))
    if norm == 0:
        return None
    return embeds.to_bytes(vector / norm)


def from_bytes(blob: bytes | None) -> np.ndarray | None:
    """A stored embedding as a vector, or None when there is none."""
    if not blob:
        return None
    return embeds.from_bytes(blob)
