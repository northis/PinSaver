"""
Shared helpers for anything stored as a vector: a description embedding or a face.

A vector column holds a normalized float32 array as bytes, so whole columns compare with one
matrix-multiply instead of a Python loop, and the inverse is a few lines.
"""
from __future__ import annotations

import numpy as np


def to_bytes(vector) -> bytes:
    """A float32 array as bytes, which is what SQLite stores."""
    return np.asarray(vector, dtype=np.float32).tobytes()


def from_bytes(blob: bytes) -> np.ndarray:
    """The inverse of `to_bytes`: the bytes as a one-dimensional float32 vector."""
    return np.frombuffer(blob, dtype=np.float32)


def matrix(rows: list[np.ndarray], width: int) -> np.ndarray:
    """
    Vectors as one (n, width) float32 matrix.

    `rows` holds every vector of a column, so a short or absent one leaves a zero row: it
    then compares as "not similar to anything" instead of breaking the multiply.
    """
    out = np.zeros((len(rows), width), dtype=np.float32)
    for index, row in enumerate(rows):
        if len(row) == width:
            out[index] = row
    return out


def has_rows(rows: list[np.ndarray], width: int) -> np.ndarray:
    """Mask of the rows `matrix` filled, so a cosine of two absent vectors stays zero."""
    return np.array([len(row) == width for row in rows], dtype=bool)
