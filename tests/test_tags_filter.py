"""Deleting a pin and filtering the gallery by a tag: the two edges of one change."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np


def open_db() -> sqlite3.Connection:
    import models

    conn = sqlite3.connect(models.get_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def add(conn: sqlite3.Connection, pin_id: str, file_id: str, tags: list[str] | None) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO pins (pin_id, file_id, file_extension, pinterest_url,"
        " original_url, source_date) VALUES (?, ?, 'jpg', 'u', 'o', ?)",
        (pin_id, file_id, int(pin_id) if pin_id.isdigit() else 1),
    )
    if tags is not None:
        conn.execute(
            "INSERT OR REPLACE INTO pin_tags (file_id, scene, tags, embedding, described_at)"
            " VALUES (?, 'people', ?, ?, 1)",
            (file_id, json.dumps(tags), np.ones(4, dtype=np.float32).tobytes()),
        )


def faces(conn: sqlite3.Connection, file_id: str, person: int) -> None:
    conn.execute("INSERT INTO face (file_id, vector) VALUES (?, ?)",
                 (file_id, np.ones(4, dtype=np.float32).tobytes()))
    conn.execute(
        "INSERT INTO face_person (face_id, person_id) VALUES (last_insert_rowid(), ?)", (person,)
    )


def image(data_dir: Path, file_id: str) -> None:
    (data_dir / "originals" / f"{file_id}.jpg").write_bytes(b"\xff\xd8\xff")


def test_deleting_a_pin_takes_its_description_and_faces(data_dir: Path, client) -> None:
    """The last pin of an image takes the image's rows: nothing is left describing nothing."""
    conn = open_db()
    add(conn, "1", "file-1", ["anime"])
    image(data_dir, "file-1")
    faces(conn, "file-1", 7)
    conn.commit()
    conn.close()

    assert client.delete("/api/pins/1", headers={"X-PinSaver-Request": "1"}).status_code == 200

    conn = open_db()
    for table in ("pin_tags", "face", "face_person"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    conn.close()


def test_a_second_pin_of_one_image_keeps_its_description(data_dir: Path, client) -> None:
    """Two pins can share one file: the rows go with the last of them, not the first."""
    conn = open_db()
    add(conn, "1", "file-shared", ["anime"])
    add(conn, "2", "file-shared", None)
    image(data_dir, "file-shared")
    faces(conn, "file-shared", 7)
    conn.commit()
    conn.close()

    assert client.delete("/api/pins/1", headers={"X-PinSaver-Request": "1"}).status_code == 200

    conn = open_db()
    assert conn.execute("SELECT COUNT(*) FROM pin_tags").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM face").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM face_person").fetchone()[0] == 1
    conn.close()

    assert client.delete("/api/pins/2", headers={"X-PinSaver-Request": "1"}).status_code == 200
    conn = open_db()
    assert conn.execute("SELECT COUNT(*) FROM pin_tags").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM face").fetchone()[0] == 0
    conn.close()


def test_the_gallery_filters_by_tag_and_keeps_the_sort(data_dir: Path, client) -> None:
    conn = open_db()
    add(conn, "1", "file-1", ["anime", "bedroom"])
    add(conn, "2", "file-2", ["anime"])
    add(conn, "3", "file-3", ["bedroom"])
    add(conn, "4", "file-4", None)
    conn.commit()
    conn.close()

    def pin_ids(query: str) -> list[str]:
        answer = client.get(f"/api/pins{query}").json()
        return [pin["pin_id"] for pin in answer["pins"]]

    assert pin_ids("?tag=anime") == ["2", "1"]
    assert pin_ids("?tag=anime&sort=oldest") == ["1", "2"]
    assert pin_ids("?tag=nothing") == []
    # a word that is only the start of another is not that tag
    assert pin_ids("?tag=anim") == []
    assert len(pin_ids("")) == 4


def test_the_tag_list_counts_the_words(data_dir: Path, client) -> None:
    conn = open_db()
    add(conn, "1", "file-1", ["anime", "bedroom"])
    add(conn, "2", "file-2", ["anime"])
    conn.commit()
    conn.close()

    tags = client.get("/api/tags").json()["tags"]

    assert tags[0] == {"tag": "anime", "count": 2}
    assert {"tag": "bedroom", "count": 1} in tags
