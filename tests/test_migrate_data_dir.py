"""
The move of the archive from the repository root into data/: nothing may be lost or half-moved.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import migrate_data_dir
import models


def old_layout(root: Path) -> Path:
    """A repository root as it was before 2.20: the archive next to the code."""
    models.init_db(root / "pinterest_archive.db")
    conn = sqlite3.connect(root / "pinterest_archive.db")
    conn.execute(
        "INSERT INTO pins (pin_id, file_id, file_extension, pinterest_url, original_url)"
        " VALUES ('1', 'f1', 'jpg', 'https://p/pin/1/', 'https://i/1.jpg')"
    )
    conn.commit()
    conn.close()

    (root / "originals").mkdir()
    (root / "originals" / "f1.jpg").write_bytes(b"jpeg")
    (root / "backups").mkdir()
    (root / "backups" / "archive.zip").write_bytes(b"zip")
    (root / "perf.jsonl").write_text("{}\n", encoding="utf-8")
    return root


def test_everything_moves_and_the_counts_match(tmp_path: Path) -> None:
    source = old_layout(tmp_path / "repo")
    target = source / "data"

    migrate_data_dir.migrate(source, target)

    assert not migrate_data_dir.archive_entries(source)
    assert sorted(p.name for p in target.iterdir()) == [
        "backups", "originals", "perf.jsonl", "pinterest_archive.db"
    ]
    assert migrate_data_dir.counts(target) == (1, 1)


def test_a_second_run_has_nothing_to_do(tmp_path: Path) -> None:
    source = old_layout(tmp_path / "repo")
    migrate_data_dir.migrate(source, source / "data")

    migrate_data_dir.migrate(source, source / "data")  # no exception, no copy

    assert (source / "data" / "originals" / "f1.jpg").exists()


def test_a_dry_run_moves_nothing(tmp_path: Path) -> None:
    source = old_layout(tmp_path / "repo")

    migrate_data_dir.migrate(source, source / "data", dry_run=True)

    assert (source / "pinterest_archive.db").exists()
    assert not (source / "data").exists()


def test_two_copies_are_refused(tmp_path: Path) -> None:
    source = old_layout(tmp_path / "repo")
    (source / "data").mkdir()
    (source / "data" / "pinterest_archive.db").write_bytes(b"")

    with pytest.raises(SystemExit):
        migrate_data_dir.migrate(source, source / "data")


def test_a_mount_of_the_repository_root_is_detected(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("PINSAVER_HOST_DATA_DIR=.\n", encoding="utf-8")

    assert migrate_data_dir.env_mounts_the_root(tmp_path / ".env", tmp_path)


def test_a_leftover_archive_in_the_root_stops_the_first_start(tmp_path: Path) -> None:
    (tmp_path / "pinterest_archive.db").write_bytes(b"legacy")

    assert models.legacy_archive_left_behind(tmp_path / "data" / "pinterest_archive.db", tmp_path)


def test_a_migrated_archive_is_served_from_data(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "pinterest_archive.db").write_bytes(b"")

    assert not models.legacy_archive_left_behind(tmp_path / "data" / "pinterest_archive.db", tmp_path)


def test_a_mount_of_the_data_directory_passes(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("PINSAVER_HOST_DATA_DIR=./data\n", encoding="utf-8")

    assert not migrate_data_dir.env_mounts_the_root(tmp_path / ".env", tmp_path)
