"""
Faces: who is in the picture, and which faces are the same person.

A model is optional. Without `PINSAVER_FACES=1` (or without the packages it needs) every
function here is a no-op and the rest of the feature keeps working: nothing is ever detected,
and the ranking simply has no person to match on.

`detect` runs at save time, in the same pass that describes the image. `Clusterer` keeps the
people of the archive as one anchor per person, so a new picture joins them without reading
the whole table, and re-groups everything when the integrity check at start asks it to.
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np

import embeds
import models
from models import get_base_path

#: Cosine above which two faces are the same person. InsightFace's own suggestion for
#: buffalo_l; a lower one merges different people, a higher one splits the same face.
SAME_PERSON = 0.6

#: What a host running `describe.py` needs on top of requirements.txt, minus insightface
#: itself: that one builds a Cython extension for its 3D module and wants a C++ compiler, so a
#: host installs it by hand the way the Dockerfile does (sources, extension dropped).
#: The image needs the first two; `onnx` and `scikit-image` are for a host that runs the
#: library as shipped - the image drops the imports of those two, see the Dockerfile.
#: Nothing the runtime already pins belongs here (`typing-extensions`, numpy): everything is
#: installed with `--no-deps`, so this string is the whole list of extras. The Dockerfile
#: reads it as one line, and a line that wraps is not readable.
PACKAGES = "onnxruntime==1.23.2 opencv-python-headless==4.12.0.88 onnx==1.19.1 protobuf==6.31.1 ml-dtypes==0.5.4 scikit-image==0.25.2"
#: The library's version, for the sources the Dockerfile and a host copy in unbuilt.
INSIGHTFACE = "insightface==0.7.3"

_app = None
_app_failed = False


def enabled() -> bool:
    """True when face detection is asked for in this process."""
    return os.getenv("PINSAVER_FACES", "") == "1"


def unavailable_reason() -> str:
    """
    Why faces are off here, in one line, or '' when they are on.

    A host that never installed the detector and a container with the switch off look the
    same from outside; saying which it is saves the next reader a wrong guess.
    """
    if not enabled():
        try:
            import insightface  # noqa: F401
        except ImportError:
            return ("PINSAVER_FACES is not set, and InsightFace is not installed here - "
                    "faces are found by the container")
        return "PINSAVER_FACES is not set (set it to 1 to find faces here)"
    return "" if _app_instance() is not None else "the detector did not load (models or packages missing)"


def models_dir() -> Path:
    """
    Where InsightFace keeps the downloaded models: the archive's `models/models/<name>`.

    The library appends `models/<name>` to `root` itself, and it creates only the last folder,
    so `root` is `models/models` - read once and created here, since the mount may be empty.
    """
    directory = get_base_path() / "models" / "models"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def available() -> bool:
    """
    True when the detector can be loaded here.

    The model downloads on first use, which is why a load is only attempted when `enabled()`.
    """
    return enabled() and _app_instance() is not None


def _app_instance():
    """The detector, loaded once. A failed load is not retried on every call."""
    global _app, _app_failed

    if _app is not None or _app_failed:
        return _app

    try:
        # By name: the image empties the package `__init__`s, which re-export the model zoo,
        # the utils and the mask renderer - code this detector never runs (see the Dockerfile)
        from insightface.app.face_analysis import FaceAnalysis
    except ImportError:
        _app_failed = True
        return None

    try:
        _app = FaceAnalysis(
            name="buffalo_l",
            allowed_modules=["detection", "recognition"],
            # The models belong with the archive, beside the embedder's, and not in the image:
            # /data is the mount, so a restart does not download them again. InsightFace makes
            # the folder itself, so `root` must be the one that already exists.
            root=str(models_dir()),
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


class Clusterer:
    """
    The people of the archive, kept as one anchor per person for the run.

    An anchor is the first face of its person: a new face joins the person whose anchor it
    matches, otherwise it starts one of its own. Comparing against an anchor and not against
    the latest member keeps one loose match from chaining two people together.
    """

    def __init__(self, conn) -> None:
        self.conn = conn
        self.anchors: list[tuple[np.ndarray, int]] = []
        self.next_person = conn.execute(
            "SELECT COALESCE(MAX(person_id), 0) FROM face_person"
        ).fetchone()[0]

    def reload(self) -> None:
        """Start the run over from what the database holds (or from nothing)."""
        self.anchors = [
            (embeds.from_bytes(row["vector"]), row["person_id"]) for row in self.conn.execute(
                "SELECT p.person_id AS person_id, f.vector AS vector FROM face_person p "
                "JOIN face f ON f.id = p.face_id WHERE p.face_id IN ("
                "  SELECT MIN(face_id) FROM face_person GROUP BY person_id) ORDER BY p.face_id"
            )
        ]
        self.next_person = self.conn.execute(
            "SELECT COALESCE(MAX(person_id), 0) FROM face_person"
        ).fetchone()[0]

    def soft_available(self) -> bool:
        """True when a new picture's faces can be added without re-reading the archive."""
        return len(self.anchors) <= 2_000

    def person_for(self, vector: np.ndarray) -> int:
        """The person this face belongs to, a new one when it matches no anchor."""
        best, person_id = SAME_PERSON, None
        for anchor, known in self.anchors:
            if len(anchor) != len(vector):
                continue
            score = float(anchor @ vector)
            if score >= best:
                best, person_id = score, known
        if person_id is None:
            self.next_person += 1
            person_id = self.next_person
            self.anchors.append((vector, person_id))
        return person_id

    def assign_all(self) -> int:
        """
        Group the whole archive from scratch and write the groups to `face_person`.

        Returns how many faces were grouped. A failed run leaves the table as it was: the rows
        are written in one transaction after every face has a person.
        """
        rows = self.conn.execute("SELECT id, vector FROM face ORDER BY id").fetchall()
        self.anchors, self.next_person = [], 0
        groups = []
        for row in rows:
            groups.append((row["id"], self.person_for(embeds.from_bytes(row["vector"]))))
            if len(groups) >= 5_000:
                self._write(groups)
                groups = []
        self._write(groups)
        return len(rows)

    def _write(self, groups: list[tuple[int, int]]) -> None:
        self.conn.executemany(
            "INSERT OR REPLACE INTO face_person (face_id, person_id) VALUES (?, ?)", groups
        )

    def needs_grouping(self) -> bool:
        """True when some face has no person, or a person's face is gone (`face` was redone)."""
        orphan = self.conn.execute(
            "SELECT 1 FROM face WHERE id NOT IN (SELECT face_id FROM face_person) LIMIT 1"
        ).fetchone()
        stale = self.conn.execute(
            "SELECT 1 FROM face_person WHERE face_id NOT IN (SELECT id FROM face) LIMIT 1"
        ).fetchone()
        return orphan is not None or stale is not None
