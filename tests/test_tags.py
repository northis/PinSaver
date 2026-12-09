"""
The tag pipeline: the migration, the vision answer, the queue and the similar ranking.

No network, no models and no real archive: the vision answer is a fixture, and the embedder
and face detector are swapped for fakes, so what is tested is the code that decides what is
stored and what the pin page shows.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pytest

import describe
import embedder
import faces
import integrity
import models
import similar
import vision


def open_db() -> sqlite3.Connection:
    conn = sqlite3.connect(models.get_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def add_pin(conn: sqlite3.Connection, pin_id: str, file_id: str) -> None:
    conn.execute(
        "INSERT INTO pins (pin_id, file_id, file_extension, pinterest_url, original_url, "
        "source_date) VALUES (?, ?, 'jpg', ?, ?, 1)",
        (pin_id, file_id, f"https://pinterest.com/pin/{pin_id}/", f"https://i.pinimg.com/{file_id}.jpg"),
    )
    conn.commit()


def tag(conn: sqlite3.Connection, file_id: str, **fields) -> None:
    """Store tags directly: the ranking does not care who wrote them."""
    values = {
        "media_kind": "photo",
        "people_count": 0,
        "pose": "none",
        "outfit_top": "none",
        "outfit_bottom": "none",
        "shoes": "none",
        "outfit_layers": 0,
        "scene": "other",
        "tags": "[]",
    }
    values.update(fields)
    conn.execute(
        "INSERT OR REPLACE INTO pin_tags (file_id, media_kind, people_count, pose, outfit_top, "
        "outfit_bottom, shoes, outfit_layers, scene, tags, described_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
        (
            file_id, values["media_kind"], values["people_count"], values["pose"],
            values["outfit_top"], values["outfit_bottom"], values["shoes"],
            values["outfit_layers"], values["scene"], values["tags"],
        ),
    )
    conn.commit()


def image(data_dir: Path, file_id: str, payload: bytes = b"\xff\xd8\xfffake") -> None:
    (data_dir / "originals" / f"{file_id}.jpg").write_bytes(payload)


# ---------------------------------------------------------------- migration

def test_init_db_adds_the_new_tables_to_an_old_database(tmp_path: Path, monkeypatch) -> None:
    """A database of the previous release keeps its pins and gains the new tables."""
    monkeypatch.setenv("PINSAVER_DATA_DIR", str(tmp_path))
    db_path = tmp_path / "pinterest_archive.db"

    old = sqlite3.connect(db_path)
    old.execute(
        "CREATE TABLE pins (id INTEGER PRIMARY KEY AUTOINCREMENT, pin_id TEXT UNIQUE NOT NULL, "
        "file_id TEXT NOT NULL, file_extension TEXT NOT NULL DEFAULT 'jpg', pinterest_url TEXT "
        "NOT NULL, original_url TEXT NOT NULL, source_date INTEGER, rating INTEGER NOT NULL "
        "DEFAULT 0, is_deleted INTEGER NOT NULL DEFAULT 0)"
    )
    old.execute(
        "INSERT INTO pins (pin_id, file_id, pinterest_url, original_url) "
        "VALUES ('1', 'abc', 'u', 'o')"
    )
    old.commit()
    old.close()

    models.init_db()

    conn = open_db()
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"pin_tags", "face", "face_person", "jobs"} <= tables
    assert conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0] == 1
    # The old server reads `pins` with its own columns: they must all still be there
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pins)")}
    assert "source_url" in columns
    conn.close()


def test_init_db_twice_is_harmless(data_dir: Path) -> None:
    models.init_db()
    models.init_db()


# ---------------------------------------------------------------- vision

class FakeResponse:
    def __init__(self, payload, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status
        self.text = "" if status == 200 else str(payload)

    def json(self):
        return self._payload


def answer(content: str) -> FakeResponse:
    return FakeResponse({"choices": [{"message": {"content": content}}]})


def test_normalize_keeps_only_known_values() -> None:
    tags = vision.normalize({
        "media_kind": "Drawing",
        "people_count": 99,
        "pose": "dancing on a table",
        "outfit_top": "HOODIE",
        "outfit_bottom": "cape",
        "shoes": "sneakers",
        "outfit_layers": -2,
        "scene": "animals",
        "tags": ["Cat", "cat", "", "x" * 100],
    })

    assert tags["media_kind"] == "drawing"
    assert tags["people_count"] == vision.MAX_PEOPLE
    assert tags["pose"] == ""
    assert tags["outfit_top"] == "hoodie"
    assert tags["outfit_bottom"] == ""
    assert tags["outfit_layers"] == 0
    assert tags["tags"][0] == "cat"
    assert tags["tags"].count("cat") == 1
    assert all(len(item) <= vision.MAX_TAG_LENGTH for item in tags["tags"])


def test_parse_response_rejects_a_broken_answer() -> None:
    with pytest.raises(vision.VisionError):
        vision.parse_response(answer("not json"))
    with pytest.raises(vision.VisionError):
        vision.parse_response(FakeResponse({"error": "no choices"}, status=500))


def test_parse_response_returns_the_tags() -> None:
    content = '{"media_kind": "photo", "people_count": 1, "pose": "standing", ' \
              '"outfit_top": "coat", "outfit_bottom": "jeans", "shoes": "boots", ' \
              '"outfit_layers": 2, "scene": "people", "tags": ["street"]}'
    assert vision.parse_response(answer(content))["scene"] == "people"


def test_describe_without_a_key_says_so(monkeypatch) -> None:
    monkeypatch.delenv("PINSAVER_VISION_API_KEY", raising=False)
    with pytest.raises(vision.VisionError):
        vision.describe(Path("nowhere.jpg"))


# ---------------------------------------------------------------- queue

def test_a_saved_pin_is_queued(data_dir: Path) -> None:
    conn = open_db()
    add_pin(conn, "1", "file-1")

    describe.enqueue(conn, "file-1")
    describe.enqueue(conn, "file-1")

    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert describe.pending(conn) == 1
    conn.close()


def test_queue_skips_images_that_already_have_tags(data_dir: Path) -> None:
    conn = open_db()
    add_pin(conn, "1", "file-1")
    add_pin(conn, "2", "file-2")
    tag(conn, "file-1")

    assert describe.enqueue_undescribed(conn) == 1
    row = conn.execute("SELECT file_id FROM jobs").fetchone()
    assert row["file_id"] == "file-2"
    conn.close()


def test_a_failed_job_is_kept_with_its_reason(data_dir: Path, monkeypatch) -> None:
    conn = open_db()
    add_pin(conn, "1", "file-1")

    def boom(_path):
        raise vision.VisionError("provider is down")

    monkeypatch.setattr(vision, "describe", boom)
    image(data_dir, "file-1")
    describe.enqueue(conn, "file-1")

    assert describe.run_one(conn) is True
    row = conn.execute("SELECT attempts, last_error FROM jobs").fetchone()
    assert row["attempts"] == 1
    assert "provider is down" in row["last_error"]
    assert conn.execute("SELECT COUNT(*) FROM pin_tags").fetchone()[0] == 0
    conn.close()


def test_a_described_file_is_stored_and_leaves_the_queue(data_dir: Path, monkeypatch) -> None:
    conn = open_db()
    add_pin(conn, "1", "file-1")
    image(data_dir, "file-1")

    monkeypatch.setattr(vision, "describe", lambda path: {
        "media_kind": "photo", "people_count": 1, "pose": "standing", "outfit_top": "coat",
        "outfit_bottom": "jeans", "shoes": "boots", "outfit_layers": 2, "scene": "people",
        "tags": ["street"],
    })
    monkeypatch.setattr(embedder, "embed", lambda text: np.ones(4, dtype=np.float32).tobytes())

    describe.enqueue(conn, "file-1")
    assert describe.run_queue(conn) == 1

    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    row = conn.execute("SELECT scene, tags, embedding FROM pin_tags").fetchone()
    assert row["scene"] == "people"
    assert "street" in row["tags"]
    assert row["embedding"] is not None
    conn.close()


# ---------------------------------------------------------------- ranking

def face(conn: sqlite3.Connection, file_id: str, *vector: float) -> None:
    """A detected face of one image: the vectors are made up, only their angle matters."""
    conn.execute(
        "INSERT INTO face (file_id, vector) VALUES (?, ?)",
        (file_id, np.array(vector, dtype=np.float32).tobytes()),
    )
    conn.commit()


def test_the_same_person_comes_first(data_dir: Path) -> None:
    conn = open_db()
    for index in range(3):
        add_pin(conn, str(index), f"file-{index}")
        image(data_dir, f"file-{index}")

    tag(conn, "file-0", scene="people", pose="standing")
    # A stranger in the same pose: two matching fields
    tag(conn, "file-1", scene="people", pose="standing")
    # A different picture of the same person: one matching field, plus the shared face
    tag(conn, "file-2", scene="animals", pose="sitting")

    face(conn, "file-0", 1, 0, 0)
    face(conn, "file-2", 0.95, 0.3, 0)
    # A third person, nothing like the one on the pin
    face(conn, "file-1", 0, 1, 0)

    total, result = similar.similar(conn, "file-0")

    assert total == 2
    assert [item["file_id"] for item in result] == ["file-2", "file-1"]
    assert result[0]["person_match"] is True
    assert result[1]["person_match"] is False
    conn.close()


def test_a_group_picture_counts_for_the_person_on_it(data_dir: Path) -> None:
    """Any one face on the other picture is enough: the rest of the people do not matter."""
    conn = open_db()
    for index in range(2):
        add_pin(conn, str(index), f"file-{index}")
        image(data_dir, f"file-{index}")
    tag(conn, "file-0", scene="people")
    tag(conn, "file-1", scene="people")

    face(conn, "file-0", 1, 0, 0)
    face(conn, "file-1", 0, 1, 0)
    face(conn, "file-1", 0.98, 0.2, 0)

    _, result = similar.similar(conn, "file-0")

    assert result[0]["file_id"] == "file-1"
    assert result[0]["person_match"] is True
    conn.close()


def test_the_ranking_is_split_into_pages(data_dir: Path) -> None:
    conn = open_db()
    for index in range(5):
        add_pin(conn, str(index), f"file-{index}")
        image(data_dir, f"file-{index}")
        tag(conn, f"file-{index}", scene="people")

    total, first = similar.similar(conn, "file-0", offset=0, limit=2)
    _, second = similar.similar(conn, "file-0", offset=2, limit=2)

    assert total == 4
    assert [item["file_id"] for item in first] == ["file-1", "file-2"]
    assert [item["file_id"] for item in second] == ["file-3", "file-4"]
    conn.close()


def test_an_image_missing_from_disk_is_not_offered(data_dir: Path) -> None:
    conn = open_db()
    add_pin(conn, "0", "file-0")
    add_pin(conn, "1", "file-1")
    image(data_dir, "file-0")
    tag(conn, "file-0", scene="people")
    tag(conn, "file-1", scene="people")

    assert similar.similar(conn, "file-0") == (0, [])
    conn.close()


def test_a_pin_without_tags_still_gets_its_face_matches(data_dir: Path) -> None:
    conn = open_db()
    add_pin(conn, "0", "file-0")
    add_pin(conn, "1", "file-1")
    image(data_dir, "file-0")
    image(data_dir, "file-1")
    tag(conn, "file-1", scene="people")
    face(conn, "file-0", 1, 0, 0)
    face(conn, "file-1", 0.9, 0.4, 0)

    _, result = similar.similar(conn, "file-0")

    assert [item["file_id"] for item in result] == ["file-1"]
    assert result[0]["person_match"] is True
    conn.close()


def test_faces_are_grouped_by_person(data_dir: Path) -> None:
    """The same face twice is one person, another face is another person, even in a group."""
    conn = open_db()
    for index in range(3):
        add_pin(conn, str(index), f"file-{index}")
        image(data_dir, f"file-{index}")

    face(conn, "file-0", 1, 0, 0)
    face(conn, "file-0", 0, 1, 0)  # two people on one picture
    face(conn, "file-1", 0.97, 0.2, 0)
    face(conn, "file-2", 0, 0, 1)

    clusterer = faces.Clusterer(conn)
    assert clusterer.assign_all() == 4
    conn.commit()

    # The stranger is alone; the two faces of the first person are one person
    assert conn.execute("SELECT COUNT(DISTINCT person_id) FROM face_person").fetchone()[0] == 3
    assert conn.execute(
        "SELECT COUNT(DISTINCT person_id) FROM face_person WHERE face_id IN "
        "(SELECT id FROM face WHERE file_id IN ('file-0', 'file-1'))"
    ).fetchone()[0] == 2
    assert not faces.Clusterer(conn).needs_grouping()


def test_the_same_person_first_in_the_ranking_after_grouping(data_dir: Path) -> None:
    """A redraw of the person (same face, other style) outranks a stranger in the same room."""
    conn = open_db()
    for index in range(3):
        add_pin(conn, str(index), f"file-{index}")
        image(data_dir, f"file-{index}")
    tag(conn, "file-0", scene="people", tags='["anime", "bedroom"]')
    tag(conn, "file-1", scene="people", tags='["photo", "street"]')
    tag(conn, "file-2", scene="people", tags='["anime", "bedroom"]')

    face(conn, "file-0", 1, 0, 0)
    face(conn, "file-1", 0.95, 0.3, 0)
    face(conn, "file-2", 0, 1, 0)

    faces.Clusterer(conn).assign_all()
    conn.commit()

    _, result = similar.similar(conn, "file-0")
    assert [item["file_id"] for item in result][0] == "file-1"
    assert result[0]["person_match"] is True
    conn.close()


def test_a_face_without_a_person_and_a_pin_without_faces_are_fixed(data_dir: Path) -> None:
    """The start-up check queues what the models missed and groups what grouping missed."""
    conn = open_db()
    for index in range(2):
        add_pin(conn, str(index), f"file-{index}")
        image(data_dir, f"file-{index}")
    tag(conn, "file-0", scene="people")
    face(conn, "file-0", 1, 0, 0)
    face(conn, "file-1", 0.97, 0.2, 0)
    conn.commit()

    checks = integrity.check(conn, log=lambda line: None)

    assert checks["grouped"] == 2
    assert conn.execute("SELECT COUNT(DISTINCT person_id) FROM face_person").fetchone()[0] == 1
    # The undescribed image is queued for a description
    assert conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind = 'describe' AND file_id = 'file-1'"
    ).fetchone()[0] == 1
    conn.close()


def test_the_check_queues_face_scans_even_without_a_detector(data_dir: Path) -> None:
    """A build without the detector must say what is missing, not report a clean archive."""
    conn = open_db()
    for index in range(3):
        add_pin(conn, str(index), f"file-{index}")
        image(data_dir, f"file-{index}")
        tag(conn, f"file-{index}", scene="people")
    face(conn, "file-0", 1, 0, 0)
    conn.commit()

    checks = integrity.check(conn, log=lambda line: None)

    assert checks["queued_faces"] == 2
    assert checks["waiting_faces"] == 2
    assert describe.pending_faces(conn) == 2
    # Nothing is taken from the queue while the detector cannot run
    assert describe.run_one_face(conn) is False
    assert describe.pending_faces(conn) == 2
    conn.close()


def test_api_returns_the_pin_and_its_neighbours(data_dir: Path, client) -> None:
    conn = open_db()
    add_pin(conn, "10", "file-10")
    add_pin(conn, "11", "file-11")
    image(data_dir, "file-10")
    image(data_dir, "file-11")
    tag(conn, "file-10", scene="people", tags='["street"]')
    tag(conn, "file-11", scene="people")
    conn.close()

    pin = client.get("/api/pins/10")
    assert pin.status_code == 200
    assert pin.json()["pin"]["file_id"] == "file-10"
    assert pin.json()["tags"]["scene"] == "people"

    neighbours = client.get("/api/pins/10/similar")
    assert neighbours.status_code == 200
    assert [item["pin_id"] for item in neighbours.json()["similar"]] == ["11"]
    assert neighbours.json()["has_more"] is False


def test_api_answers_404_for_an_unknown_pin(client) -> None:
    assert client.get("/api/pins/nope").status_code == 404
    assert client.get("/api/pins/nope/similar").status_code == 404
