"""
"Similar pins": the ranking the pin page shows to the right of and below the pin itself.

Strongest first:
  1. the people on the main pin (`face`: how alike the best pair of faces is) — the main
     criterion, as asked for: a picture of the same person belongs with it whatever else it
     shows, and an anime redraw of that person counts too, because faces compare as faces;
  2. the closeness of the descriptions (`pin_tags.embedding`): the free tags carry what no
     category does — the same room, the same style, a redraw — and a scene match falls out
     of the same cosine;
  3. the categories that match exactly, one point each.

Everything compares as one matrix-multiply over the whole archive, so the cost does not grow
with a loop over pins. Nothing is stored: a stored ranking would have to be rebuilt on every
new pin.
"""
from __future__ import annotations

import json
import sqlite3
import time

import numpy as np

import describe
import embeds
import embedder
import faces
from models import get_originals_path

#: Category fields compared with equality.
MATCH_FIELDS = ("scene", "media_kind", "pose", "outfit_top", "outfit_bottom", "shoes")

#: How much each part of the ranking weighs. The faces are the main criterion: the best pair
#: of faces alone (10) beats a perfect description match (6), and with a weaker pair the two
#: add up, so "same person in another room" still ranks above "another person in this room".
FACE_WEIGHT = 10.0
EMBEDDING_WEIGHT = 6.0
CATEGORY_WEIGHT = 1.0


def file_id_for(conn: sqlite3.Connection, pin_id: str) -> str | None:
    """The stored image of a pin, or None when there is no such pin."""
    row = conn.execute("SELECT file_id FROM pins WHERE pin_id = ?", (pin_id,)).fetchone()
    return row["file_id"] if row else None


def tags_for(conn: sqlite3.Connection, file_id: str) -> dict | None:
    """Tags of one image, as the API hands them out; None when it has none yet."""
    row = conn.execute("SELECT * FROM pin_tags WHERE file_id = ?", (file_id,)).fetchone()
    if row is None:
        return None

    return {
        "media_kind": row["media_kind"],
        "people_count": row["people_count"],
        "pose": row["pose"],
        "outfit_top": row["outfit_top"],
        "outfit_bottom": row["outfit_bottom"],
        "shoes": row["shoes"],
        "outfit_layers": row["outfit_layers"],
        "scene": row["scene"],
        "tags": json.loads(row["tags"] or "[]"),
    }


def _by_file(conn: sqlite3.Connection, query: str, params: tuple = ()) -> dict[str, list[np.ndarray]]:
    """Vectors of one query, keyed by the file they belong to."""
    grouped: dict[str, list[np.ndarray]] = {}
    for row in conn.execute(query, params):
        grouped.setdefault(row["file_id"], []).append(embeds.from_bytes(row["vector"]))
    return grouped


def _best_match(
    own: list[np.ndarray], others: dict[str, list[np.ndarray]]
) -> dict[str, float]:
    """
    How alike the best pair of faces of the pin and of another image is, per file.

    Every face of the pin against every face of the other image: the picture of a group ranks
    high when any one person on it is the person on the pin. Zero when both sides have no face.
    """
    if not own or not others:
        return {}

    width = len(own[0])
    mine = embeds.matrix(own, width)
    result = {}
    for file_id, vectors in others.items():
        if len(vectors[0]) != width:
            continue
        theirs = embeds.matrix(vectors, width)
        result[file_id] = float((mine @ theirs.T).max())
    return result


def _has_image(file_id: str) -> bool:
    """True when at least one stored copy of the image is still on disk."""
    originals = get_originals_path()
    return any((originals / f"{file_id}.{suffix}").is_file()
               for suffix in describe.IMAGE_SUFFIXES)


def _image_url(conn: sqlite3.Connection, file_id: str) -> str:
    """The URL the site serves this image under, with its stored extension."""
    row = conn.execute(
        "SELECT file_extension FROM pins WHERE file_id = ? LIMIT 1", (file_id,)
    ).fetchone()
    return f"/images/{file_id}.{row['file_extension'] if row else 'jpg'}"


def ranked(conn: sqlite3.Connection, file_id: str) -> list[dict]:
    """
    Every pin of the archive ordered by how close it is to one image, best first.

    The whole list, not a page: the pin page scrolls through it and asks for slices, so the
    order cannot change between two requests.

    A candidate with no description of its own still ranks: its faces may be the very person
    on the pin, and the card says why it is there (`why`). Only an image nothing can be said
    about - no tags and no face - is left out.
    """
    marks = [("start", time.perf_counter())]
    source = conn.execute("SELECT * FROM pin_tags WHERE file_id = ?", (file_id,)).fetchone()
    tags = tags_for(conn, file_id)
    vector = embedder.from_bytes(source["embedding"]) if source else None
    marks.append(("pin", time.perf_counter()))

    face_scores = _best_match(
        _by_file(conn, "SELECT file_id, vector FROM face WHERE file_id = ?", (file_id,))
        .get(file_id, []),
        _by_file(conn, "SELECT file_id, vector FROM face WHERE file_id != ?", (file_id,)),
    )
    marks.append(("faces", time.perf_counter()))

    rows = conn.execute(
        """
        SELECT p.file_id AS file_id,
               t.scene AS scene, t.media_kind AS media_kind, t.pose AS pose,
               t.outfit_top AS outfit_top, t.outfit_bottom AS outfit_bottom,
               t.shoes AS shoes, t.embedding AS embedding
        FROM pins p LEFT JOIN pin_tags t ON t.file_id = p.file_id
        WHERE p.file_id != ?
        """,
        (file_id,),
    ).fetchall()
    marks.append(("rows", time.perf_counter()))

    scored = []
    for row in rows:
        # How alike the faces of the pin and the best face on this image are: the strongest
        # signal there is, and the one that survives a redraw into another style
        same_face = face_scores.get(row["file_id"], 0.0)
        value = FACE_WEIGHT * same_face
        why = "same person" if same_face >= faces.SAME_PERSON else ""

        other_vector = embedder.from_bytes(row["embedding"])
        if vector is not None and other_vector is not None and len(vector) == len(other_vector):
            value += EMBEDDING_WEIGHT * float(vector @ other_vector)

        fields = 0
        if tags:
            for field in MATCH_FIELDS:
                if tags.get(field) and tags.get(field) == row[field]:
                    value += CATEGORY_WEIGHT
                    fields += 1
        if fields and not why:
            why = f"{fields} categories"

        if value <= 0:
            continue
        scored.append((value, row["file_id"], why))

    # Best score first; equal scores keep the id order the query returned, so two requests,
    # and two pages of one list, never reshuffle the same archive
    scored.sort(key=lambda item: item[0], reverse=True)
    marks.append(("score", time.perf_counter()))

    result = []
    for value, candidate, why in scored:
        if not _has_image(candidate):
            continue

        pin = conn.execute(
            "SELECT pin_id, file_id, pinterest_url, source_url, source_date, rating "
            "FROM pins WHERE file_id = ? ORDER BY id LIMIT 1",
            (candidate,),
        ).fetchone()
        if pin is None:
            continue

        result.append({
            "pin_id": pin["pin_id"],
            "file_id": pin["file_id"],
            "pinterest_url": pin["pinterest_url"],
            "source_url": pin["source_url"],
            "source_date": pin["source_date"],
            "rating": pin["rating"] or 0,
            "image_url": _image_url(conn, candidate),
            "score": round(value, 3),
            "face_match": round(face_scores.get(candidate, 0.0), 3),
            "person_match": face_scores.get(candidate, 0.0) >= faces.SAME_PERSON,
            "why": why,
            "tags": tags_for(conn, candidate),
        })

    _last_timings.update(_phases(marks))
    return result


def _phases(marks: list[tuple[str, float]]) -> dict[str, float]:
    """The gaps between two marks, in milliseconds, named after the phase they end."""
    return {
        name: round((stamp - previous) * 1000, 2)
        for (_, previous), (name, stamp) in zip(marks, marks[1:])
    }


def timings() -> dict[str, float]:
    """
    Where the last `ranked` call spent its time, in milliseconds, by phase.

    The endpoint puts these in the `Server-Timing` header, so the browser's own profiling
    shows which phase costs the request and not just how long the answer took.
    """
    return dict(_last_timings)


_last_timings: dict[str, float] = {}


def similar(
    conn: sqlite3.Connection, file_id: str, offset: int = 0, limit: int = 50
) -> tuple[int, list[dict]]:
    """One page of `ranked` and how many neighbours there are in all."""
    started = time.perf_counter()
    order = ranked(conn, file_id)
    ranked_at = time.perf_counter()
    page = order[offset:offset + limit]
    marks = [("whole", started), ("rank", ranked_at), ("page", time.perf_counter())]
    _last_timings.update(_phases(marks))
    return len(order), page
