"""The category filter and the hidden filter line: one test for each."""
import json
import sqlite3
from pathlib import Path


def open_db() -> sqlite3.Connection:
    import models

    conn = sqlite3.connect(models.get_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def add(conn: sqlite3.Connection, pin_id: str, scene: str, tags: list[str]) -> None:
    file_id = f"file-{pin_id}"
    conn.execute(
        "INSERT OR REPLACE INTO pins (pin_id, file_id, file_extension, pinterest_url,"
        " original_url, source_date) VALUES (?, ?, 'jpg', 'u', 'o', ?)",
        (pin_id, file_id, int(pin_id)),
    )
    conn.execute(
        "INSERT OR REPLACE INTO pin_tags (file_id, scene, pose, outfit_top, outfit_bottom,"
        " shoes, media_kind, tags, described_at) VALUES (?, ?, 'standing', 'dress', 'none',"
        " 'none', 'photo', ?, 1)",
        (file_id, scene, json.dumps(tags)),
    )


def test_a_chip_can_filter_by_a_category(data_dir: Path, client) -> None:
    """The fixed categories on a pin page are filters too, as `field:value`."""
    conn = open_db()
    add(conn, "1", "people", ["anime"])
    add(conn, "2", "people", [])
    add(conn, "3", "animals", [])
    conn.commit()
    conn.close()

    answer = client.get("/api/pins?tag=scene%3Apeople").json()
    assert [pin["pin_id"] for pin in answer["pins"]] == ["2", "1"]

    assert client.get("/api/pins?tag=outfit_top%3Adress").json()["total"] == 3
    assert client.get("/api/pins?tag=outfit_top%3Anone").json()["total"] == 0
    # an unknown column is not a filter, and not an error either: it is a word nobody has
    assert client.get("/api/pins?tag=bogus%3Apeople").json()["total"] == 0
    # the word and the category still agree with the tag list
    assert client.get("/api/pins?tag=anime").json()["total"] == 1


def test_the_filter_line_is_hidden_without_a_tag() -> None:
    """`display: flex` would otherwise beat the `hidden` attribute the page sets."""
    css = (Path(__file__).resolve().parent.parent / "src" / "static" / "styles.css").read_text(
        encoding="utf-8")
    assert ".tag-filter[hidden]" in css
