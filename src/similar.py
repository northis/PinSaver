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


#: Spare tag rows kept by `similar()` so the cards of a page do not re-read them one by one.
_page_tags: dict[str, dict] = {}


def tags_for(conn: sqlite3.Connection, file_id: str) -> dict | None:
    """Tags of one image, as the API hands them out; None when it has none yet."""
    if file_id in _page_tags:
        return _page_tags[file_id]
    row = conn.execute("SELECT * FROM pin_tags WHERE file_id = ?", (file_id,)).fetchone()
    return _tags_of(row) if row is not None else None


def _tags_of(row) -> dict:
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


def _face_scores(conn: sqlite3.Connection, file_id: str) -> dict[str, float]:
    """
    How alike the best pair of face of the pin and of another image is, per file.

    One matrix of every face in the archive against the pin's faces: a face's best cosine is
    its row's maximum, and an image takes the best of its own faces. Every face of the pin is
    compared, so a group picture ranks high when any one person on it is on the pin.
    """
    others = conn.execute(
        "SELECT file_id, vector FROM face WHERE file_id != ?", (file_id,)
    ).fetchall()
    mine = conn.execute("SELECT vector FROM face WHERE file_id = ?", (file_id,)).fetchall()

    if not mine or not others:
        return {}

    width = len(embeds.from_bytes(mine[0]["vector"]))
    ours = embeds.matrix([embeds.from_bytes(row["vector"]) for row in mine], width)
    theirs = embeds.matrix([embeds.from_bytes(row["vector"]) for row in others], width)

    # Every face of the pin against every face of the archive, in one product
    best = (theirs @ ours.T).max(axis=1)
    scores: dict[str, float] = {}
    for row, score in zip(others, best):
        file_key = row["file_id"]
        if score > scores.get(file_key, 0.0):
            scores[file_key] = float(score)
    return scores


def _image_index(conn: sqlite3.Connection) -> dict[str, str]:
    """
    The stored extension of every file id that has a pin: one query for the whole archive.

    Built once per `similar()` call; it is what the cards and the disk check need, and it is
    cheaper than a query per candidate.
    """
    return {
        row["file_id"]: row["file_extension"] or "jpg"
        for row in conn.execute("SELECT file_id, file_extension FROM pins")
    }


def _has_image(file_id: str, extension: str) -> bool:
    """
    True when a stored copy of the image is still on disk.

    The answer is kept for the life of the process: the archive directory is read on every
    page, and a `stat` per candidate per page is what the first version spent its time on.
    `repair_images.py` or a manual delete shows up on the next start, not mid-request.
    """
    known = _has_image.cache.get(file_id)
    if known is None:
        originals = get_originals_path()
        known = (originals / f"{file_id}.{extension}").is_file() or any(
            (originals / f"{file_id}.{suffix}").is_file()
            for suffix in describe.IMAGE_SUFFIXES
        )
        _has_image.cache[file_id] = known
    return known


_has_image.cache = {}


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

    # One matrix of every face in the archive against the pin's faces: a loop over images, with
    # a product each, was the whole cost of the request
    face_scores = _face_scores(conn, file_id)
    marks.append(("faces", time.perf_counter()))

    # Only the tags are read here: the pins are joined where they are needed, because an image
    # with no tags and no face has nothing to score anyway
    rows = conn.execute(
        """
        SELECT file_id, scene, media_kind, pose, outfit_top, outfit_bottom, shoes, embedding
        FROM pin_tags
        WHERE file_id != ?
        """,
        (file_id,),
    ).fetchall()
    marks.append(("rows", time.perf_counter()))

    # Everyone in one embedding matrix, one product against the pin's vector: the per-image
    # loop, a `from_bytes` and a dot product each, is where the time went
    scored = []
    cosines = None
    if rows and vector is not None:
        width = len(vector)
        vectors = [embedder.from_bytes(row["embedding"]) for row in rows]
        others = embeds.matrix(
            [item if item is not None else np.zeros(0, np.float32) for item in vectors], width
        )
        cosines = others @ vector

    for index, row in enumerate(rows):
        # How alike the faces of the pin and the best face on this image are: the strongest
        # signal there is, and the one that survives a redraw into another style
        same_face = face_scores.get(row["file_id"], 0.0)
        value = FACE_WEIGHT * same_face
        why = "same person" if same_face >= faces.SAME_PERSON else ""

        if cosines is not None:
            value += EMBEDDING_WEIGHT * float(cosines[index])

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

    # No card is built here: the page asks for its slice, so a page costs the same wherever
    # it is in the list. The faces are said in the card's `why`, which needs no extra query.
    _last_timings.update(_phases(marks))
    return scored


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
    """
    One page of the ranking and how many neighbours there are in all.

    Only the page's cards are built: the ranking of the whole archive is a list of ids and
    scores, so a page costs the same whether it is the first or the tenth.
    """
    _page_tags.clear()
    started = time.perf_counter()
    order = ranked(conn, file_id)
    ranked_at = time.perf_counter()
    total, cards = _page(conn, order, offset, limit)
    marks = [("whole", started), ("rank", ranked_at), ("page", time.perf_counter())]
    _last_timings.update(_phases(marks))
    return total, cards


def _page(
    conn: sqlite3.Connection, order: list[tuple[float, str, str]], offset: int, limit: int
) -> tuple[int, list[dict]]:
    """
    The cards of one slice of the ranking, and how many candidates it has in all.

    A candidate whose image is gone from disk is skipped here and not on every page: `total`
    counts the ones that still have their picture, which is what the page will show. Only the
    candidates before the window pay it, so a page costs the same wherever it is.
    """
    extensions = _image_index(conn)
    shown: list[dict] = []
    available = 0
    for value, candidate, why in order:
        extension = extensions.get(candidate)
        if extension is None or not _has_image(candidate, extension):
            continue
        index = available
        available += 1
        if index < offset:
            continue
        if len(shown) >= limit:
            break
        shown.append(_card(conn, value, candidate, why, extension))
    return available, [card for card in shown if card is not None]


def _card(
    conn: sqlite3.Connection, value: float, candidate: str, why: str, extension: str
) -> dict | None:
    """One card, with its tags read once and kept for the rest of the page."""
    pin = conn.execute(
        "SELECT pin_id, file_id, pinterest_url, source_url, source_date, rating "
        "FROM pins WHERE file_id = ? ORDER BY id LIMIT 1",
        (candidate,),
    ).fetchone()
    if pin is None:
        return None

    row = conn.execute("SELECT * FROM pin_tags WHERE file_id = ?", (candidate,)).fetchone()
    _page_tags[candidate] = _tags_of(row) if row is not None else None

    return {
        "pin_id": pin["pin_id"],
        "file_id": pin["file_id"],
        "pinterest_url": pin["pinterest_url"],
        "source_url": pin["source_url"],
        "source_date": pin["source_date"],
        "rating": pin["rating"] or 0,
        "image_url": f"/images/{candidate}.{extension}",
        "score": round(value, 3),
        "why": why,
        "tags": _page_tags[candidate],
    }
