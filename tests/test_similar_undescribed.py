"""A test: with nothing described, the pin page still lists the pictures by their faces."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np

import similar


def open_db() -> sqlite3.Connection:
    import models

    conn = sqlite3.connect(models.get_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def test_an_undescribed_picture_still_ranks_by_its_face(data_dir: Path) -> None:
    """The tagger has not caught up yet; the faces already say which picture is the person."""
    conn = open_db()
    for index in range(3):
        conn.execute(
            "INSERT INTO pins (pin_id, file_id, file_extension, pinterest_url, original_url,"
            " source_date) VALUES (?, ?, 'jpg', 'u', 'o', 1)",
            (str(index), f"file-{index}"),
        )
        (data_dir / "originals" / f"file-{index}.jpg").write_bytes(b"\xff\xd8\xff")
    for file_id, vector in (("file-0", (1, 0, 0)), ("file-1", (0.95, 0.3, 0))):
        conn.execute(
            "INSERT INTO face (file_id, vector) VALUES (?, ?)",
            (file_id, np.array(vector, dtype=np.float32).tobytes()),
        )
    conn.commit()

    total, items = similar.similar(conn, "file-0", 0, 10)

    assert total == 1
    assert items[0]["pin_id"] == "1"
    assert items[0]["why"] == "same person"
    assert items[0]["tags"] is None
    # The third picture has neither tags nor a face: there is nothing to say about it
    assert "2" not in [item["pin_id"] for item in items]
    conn.close()
