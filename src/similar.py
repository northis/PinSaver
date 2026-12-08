"""
"Similar pins": the ranking the pin page shows to the right of and below the pin itself.

Three levels, strongest first:
  1. the same person (`face_person`): two pictures of one person belong together whatever else
     they show;
  2. the same categories: scene, pose, outfit and media kind, one point each;
  3. the closeness of the descriptions (`pin_tags.embedding`), which catches "similar but not
     the same" where no category matches.

Nothing is stored: 10 000 rows are a fast query, and a stored ranking would have to be
rebuilt on every new pin.
"""
from __future__ import annotations

import json
import sqlite3

import embedder
from models import get_originals_path

import describe

#: Category fields compared with equality.
MATCH_FIELDS = ("scene", "media_kind", "pose", "outfit_top", "outfit_bottom", "shoes")

#: How much one shared person outweighs categories: a person match alone beats four
#: matching categories, and any person match comes first.
PERSON_WEIGHT = 10.0
CATEGORY_WEIGHT = 1.0
EMBEDDING_WEIGHT = 6.0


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


def _people(conn: sqlite3.Connection) -> dict[str, set[int]]:
    """Person ids per file id: one query builds the whole map."""
    people: dict[str, set[int]] = {}
    for row in conn.execute(
        "SELECT f.file_id AS file_id, p.person_id AS person_id "
        "FROM face f JOIN face_person p ON p.face_id = f.id"
    ):
        people.setdefault(row["file_id"], set()).add(row["person_id"])
    return people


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


def score(
    tags: dict | None,
    people: set[int],
    other: dict,
    other_people: set[int],
    other_vector,
    vector,
) -> float:
    """
    How similar `other` is to the pin, higher meaning closer; 0 means "not at all".

    Keep in step with the constants above: a person match alone outweighs any number of
    matching categories, so the face rows come first on the page.
    """
    total = 0.0

    if people and other_people and people & other_people:
        total += PERSON_WEIGHT

    if tags and other:
        for field in MATCH_FIELDS:
            if tags.get(field) and tags.get(field) == other.get(field):
                total += CATEGORY_WEIGHT

    if vector is not None and other_vector is not None and len(vector) == len(other_vector):
        total += EMBEDDING_WEIGHT * float(vector @ other_vector)

    return total


def similar(conn: sqlite3.Connection, file_id: str, limit: int = 24) -> list[dict]:
    """
    The pins closest to one image, best first.

    Images that are not on disk are left out: the page would trade a picture for a blank
    card. The result has no pin with the same file id, so a duplicate never shows up as its
    own neighbour.
    """
    source = conn.execute("SELECT * FROM pin_tags WHERE file_id = ?", (file_id,)).fetchone()
    tags = tags_for(conn, file_id)
    vector = embedder.from_bytes(source["embedding"]) if source else None

    people = _people(conn)
    own_people = people.get(file_id, set())

    rows = conn.execute(
        """
        SELECT t.file_id AS file_id, t.scene AS scene, t.media_kind AS media_kind,
               t.pose AS pose, t.outfit_top AS outfit_top, t.outfit_bottom AS outfit_bottom,
               t.shoes AS shoes, t.embedding AS embedding
        FROM pin_tags t
        WHERE t.file_id != ?
        """,
        (file_id,),
    ).fetchall()

    scored = []
    for row in rows:
        other = {
            "scene": row["scene"],
            "media_kind": row["media_kind"],
            "pose": row["pose"],
            "outfit_top": row["outfit_top"],
            "outfit_bottom": row["outfit_bottom"],
            "shoes": row["shoes"],
        }
        other_people = people.get(row["file_id"], set())
        value = score(
            tags, own_people, other, other_people,
            embedder.from_bytes(row["embedding"]), vector,
        )
        if value <= 0:
            continue
        scored.append((value, bool(own_people & other_people), row["file_id"]))

    # Ties: a person match first, then the best score, then whatever the id order gives, so
    # the page does not reshuffle between two requests.
    scored.sort(key=lambda item: (item[1], item[0]), reverse=True)

    result = []
    for value, person_match, candidate in scored:
        if len(result) >= limit:
            break
        if not _has_image(candidate):
            continue

        pin = conn.execute(
            "SELECT pin_id, file_id, file_extension, pinterest_url, source_url, source_date, rating "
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
            "person_match": person_match,
            "tags": tags_for(conn, candidate),
        })

    return result
