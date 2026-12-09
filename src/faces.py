"""
Faces: who is in the picture, and which faces are the same person.

A model is optional. Without `PINSAVER_FACES=1` (or without the packages it needs) every
function here is a no-op and the rest of the feature keeps working: nothing is ever detected,
and the ranking simply has no person to match on.

`detect` runs at save time. `assign_person` runs once after a batch (`describe.py --faces`),
because grouping 10 000 faces is a job of its own, not something a saved pin waits for.
"""
from __future__ import annotations

import os

import numpy as np

import embeds
from models import get_base_path

#: Cosine above which two faces are the same person. InsightFace's own suggestion for
#: buffalo_l; a lower one merges different people, a higher one splits the same face.
SAME_PERSON = 0.6

_app = None
_app_failed = False


def enabled() -> bool:
    """True when face detection is asked for in this process."""
    return os.getenv("PINSAVER_FACES", "") == "1"


def available() -> bool:
    """
    True when the detector can be loaded here.

    The packages are host-only (`requirements-tools.txt`), so the container answers False. The
    models download on first use, which is why a load is only attempted when `enabled()`.
    """
    return enabled() and _app_instance() is not None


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


def detect(path) -> list[dict]:
    """
    Faces in one image: bounding box and a normalized embedding.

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
        faces.append({"box": box, "vector": embeds.to_bytes(vector)})
    return faces


def same_person(one: np.ndarray, other: np.ndarray) -> bool:
    """Cosine similarity of two normalized vectors above the same-person threshold."""
    return float(one @ other) >= SAME_PERSON


def assign_person(conn) -> int:
    """
    Group every stored face by person and write the groups to `face_person`.

    Each face joins the person whose first face it matches, otherwise it starts a new person:
    comparing with one anchor per person keeps a loose match from chaining two people together
    through pictures that sit between them. Faces already grouped are left alone.

    Returns how many faces got a person.
    """
    rows = conn.execute(
        "SELECT id, vector FROM face "
        "WHERE id NOT IN (SELECT face_id FROM face_person) ORDER BY id"
    ).fetchall()
    if not rows:
        return 0

    anchors = [
        (embeds.from_bytes(row["vector"]), row["person_id"]) for row in conn.execute(
            "SELECT p.person_id AS person_id, f.vector AS vector FROM face_person p "
            "JOIN face f ON f.id = p.face_id WHERE p.face_id IN ("
            "  SELECT MIN(face_id) FROM face_person GROUP BY person_id) ORDER BY p.face_id"
        )
    ]

    next_person = conn.execute(
        "SELECT COALESCE(MAX(person_id), 0) FROM face_person"
    ).fetchone()[0]
    assigned = 0
    for row in rows:
        vector = embeds.from_bytes(row["vector"])
        person_id = None
        best = SAME_PERSON
        for anchor, known in anchors:
            if len(anchor) != len(vector):
                continue
            score = float(anchor @ vector)
            if score >= best:
                best, person_id = score, known
        if person_id is None:
            next_person += 1
            person_id = next_person
            anchors.append((vector, person_id))

        conn.execute(
            "INSERT OR REPLACE INTO face_person (face_id, person_id) VALUES (?, ?)",
            (row["id"], person_id),
        )
        assigned += 1

    conn.commit()
    return assigned
