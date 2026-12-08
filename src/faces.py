"""
Faces: who is in the picture.

A model is optional. Without `PINSAVER_FACES=1` (or without the packages it needs) every
function here is a no-op and the rest of the feature keeps working: nothing is ever detected,
and the ranking simply has no person to match on.
"""
from __future__ import annotations

import os
from array import array

import numpy as np

from models import get_base_path

#: Cosine above which two faces are the same person. InsightFace's own suggestion for
#: buffalo_l; a lower one merges different people, a higher one splits the same face.
SAME_PERSON = 0.5

_app = None
_app_failed = False


def enabled() -> bool:
    """True when face detection is asked for and its packages are installed."""
    return os.getenv("PINSAVER_FACES", "") == "1"


def _app_instance():
    """The detector, loaded once. A failed load is not retried on every call."""
    global _app, _app_failed

    if _app is not None or _app_failed:
        return _app

    try:
        from insightface.app import FaceAnalysis
    except ImportError:
        _app_failed = True
        return None

    try:
        _app = FaceAnalysis(
            name="buffalo_l",
            allowed_modules=["detection", "recognition"],
            # InsightFace unpacks its models next to the code; they belong with the archive,
            # beside the embedder's.
            root=str(get_base_path() / "models"),
        )
        _app.prepare(ctx_id=-1, det_size=(640, 640))
    except Exception:
        _app_failed = True
        _app = None
    return _app


def vector_to_bytes(vector) -> bytes:
    """A float32 array as bytes, which is what SQLite stores."""
    return array("f", [float(value) for value in vector]).tobytes()


def bytes_to_array(blob: bytes) -> np.ndarray:
    """The inverse of `vector_to_bytes`: the bytes as a one-dimensional float32 vector."""
    return np.frombuffer(blob, dtype=np.float32)


def detect(path) -> list[dict]:
    """
    Faces in one image: bounding box, score and a normalized embedding.

    Returns an empty list when detection is off or the model cannot be loaded.
    """
    if not enabled():
        return []

    app = _app_instance()
    if app is None:
        return []

    import cv2

    image = cv2.imread(str(path))
    if image is None:
        return []

    faces = []
    for face in app.get(image):
        vector = np.asarray(face.normed_embedding, dtype=np.float32)
        box = ",".join(str(int(value)) for value in face.bbox)
        faces.append({"box": box, "vector": vector_to_bytes(vector)})
    return faces


def same_person(one: np.ndarray, other: np.ndarray) -> bool:
    """Cosine similarity of two normalized vectors above the same-person threshold."""
    return float(one @ other) >= SAME_PERSON
