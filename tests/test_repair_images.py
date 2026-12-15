"""
Restoring image files that are missing from `originals/`.

No network and no real archive: the download goes through a mock transport and
`PINSAVER_DATA_DIR` (see conftest) points `originals/` and the database at a temporary
directory.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable

import httpx

import models
import repair_images

FILE_ID = "28a577052cef6a39e431f87d7f1d5664"
ORIGINAL_URL = f"https://i.pinimg.com/originals/28/a5/77/{FILE_ID}.jpg"
PAYLOAD = b"\xff\xd8\xff\xe0not-a-real-jpeg"


PIN_URL = f"https://pinterest.com/pin/4609715820662870592/"


def add_row(
    data_dir: Path,
    extension: str = "jpg",
    original_url: str = ORIGINAL_URL,
    pinterest_url: str = PIN_URL,
) -> None:
    conn = sqlite3.connect(models.get_db_path())
    conn.execute(
        "INSERT INTO pins (pin_id, file_id, file_extension, pinterest_url, original_url,"
        " source_date) VALUES (?, ?, ?, ?, ?, 0)",
        (f"pin-{extension}", FILE_ID, extension, pinterest_url, original_url),
    )
    conn.commit()
    conn.close()


def client_with(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def respond_with_payload(request: httpx.Request) -> httpx.Response:
    """The original answers; a row whose extension is not `jpg` tries it first and gets a 403."""
    if str(request.url) == ORIGINAL_URL:
        return httpx.Response(200, content=PAYLOAD)
    return httpx.Response(403)


def repair(data_dir: Path, client: httpx.Client, dry_run: bool = False, force: bool = False,
           originals_only: bool = False) -> dict:
    return repair_images.repair_archive(
        data_dir / "originals",
        models.get_db_path(),
        dry_run=dry_run,
        client=client,
        force=force,
        originals_only=originals_only,
    )


def test_missing_file_is_downloaded(data_dir: Path) -> None:
    add_row(data_dir)

    stats = repair(data_dir, client_with(respond_with_payload))

    assert stats["missing"] == 1
    assert stats["repaired"] == 1
    assert stats["failed"] == 0
    assert (data_dir / "originals" / f"{FILE_ID}.jpg").read_bytes() == PAYLOAD


def test_file_on_disk_is_not_downloaded(data_dir: Path) -> None:
    add_row(data_dir)
    (data_dir / "originals" / f"{FILE_ID}.jpg").write_bytes(PAYLOAD)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("nothing should be downloaded")

    stats = repair(data_dir, client_with(handler))

    assert stats["pins"] == 1
    assert stats["missing"] == 0


def test_dry_run_writes_nothing(data_dir: Path) -> None:
    add_row(data_dir)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("nothing should be downloaded")

    stats = repair(data_dir, client_with(handler), dry_run=True)

    assert stats["missing"] == 1
    assert not (data_dir / "originals" / f"{FILE_ID}.jpg").exists()


def test_format_of_the_bytes_wins_over_the_row(data_dir: Path) -> None:
    add_row(data_dir, extension="png")

    stats = repair(data_dir, client_with(respond_with_payload))

    assert stats["rows_updated"] == 1
    assert (data_dir / "originals" / f"{FILE_ID}.jpg").read_bytes() == PAYLOAD
    conn = sqlite3.connect(models.get_db_path())
    try:
        row = conn.execute("SELECT file_extension FROM pins").fetchone()
    finally:
        conn.close()
    assert row[0] == "jpg"


def test_unreachable_image_is_counted_as_failed(data_dir: Path) -> None:
    add_row(data_dir)

    stats = repair(data_dir, client_with(lambda request: httpx.Response(404)))

    assert stats["missing"] == 1
    assert stats["failed"] == 1
    assert stats["repaired"] == 0
    assert not (data_dir / "originals" / f"{FILE_ID}.jpg").exists()


#: A pin saved as the 236x copy before the chain knew the full sizes.
SMALL_URL = f"https://i.pinimg.com/236x/28/a5/77/{FILE_ID}.jpg"
BIG_URL = f"https://i.pinimg.com/1200x/28/a5/77/{FILE_ID}.jpg"
BIG_PAYLOAD = b"\xff\xd8\xff\xe1the-big-one"
SMALL_PAYLOAD = b"\xff\xd8\xff\xe0the-thumbnail"


def add_small_row(data_dir: Path) -> None:
    conn = sqlite3.connect(models.get_db_path())
    conn.execute(
        "INSERT INTO pins (pin_id, file_id, file_extension, pinterest_url, original_url,"
        " source_date) VALUES (?, ?, 'jpg', ?, ?, 0)",
        (f"pin-{FILE_ID[:4]}", FILE_ID, PIN_URL, SMALL_URL),
    )
    conn.commit()
    conn.close()
    (data_dir / "originals" / f"{FILE_ID}.jpg").write_bytes(SMALL_PAYLOAD)


def bigger_only(request: httpx.Request) -> httpx.Response:
    if str(request.url) == BIG_URL:
        return httpx.Response(200, content=BIG_PAYLOAD)
    return httpx.Response(403)


def test_small_file_is_replaced_with_a_bigger_one(data_dir: Path) -> None:
    add_small_row(data_dir)

    stats = repair(data_dir, client_with(bigger_only))

    assert stats["small"] == 1
    assert stats["upgraded"] == 1
    assert stats["rows_updated"] == 1
    assert (data_dir / "originals" / f"{FILE_ID}.jpg").read_bytes() == BIG_PAYLOAD
    conn = sqlite3.connect(models.get_db_path())
    try:
        row = conn.execute("SELECT size, original_url FROM pins").fetchone()
    finally:
        conn.close()
    # The row names the copy that is now on disk, not the thumbnail it used to point at
    assert row[0] == "1200x"
    assert row[1] == BIG_URL


def test_force_asks_again_about_a_file_recorded_as_full_size(data_dir: Path) -> None:
    """A row says `orig` but the file is really the small one: only --force looks at it."""
    add_small_row(data_dir)
    conn = sqlite3.connect(models.get_db_path())
    conn.execute("UPDATE pins SET original_url = ?", (ORIGINAL_URL,))
    conn.commit()
    conn.close()

    assert repair(data_dir, client_with(bigger_only))["small"] == 0

    stats = repair(data_dir, client_with(bigger_only), force=True)

    assert stats["small"] == 1
    assert stats["upgraded"] == 1
    assert (data_dir / "originals" / f"{FILE_ID}.jpg").read_bytes() == BIG_PAYLOAD


def test_small_file_stays_when_pinterest_has_nothing_bigger(data_dir: Path) -> None:
    add_small_row(data_dir)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == SMALL_URL:
            return httpx.Response(200, content=SMALL_PAYLOAD)
        return httpx.Response(403)

    stats = repair(data_dir, client_with(handler))

    assert stats["small"] == 1
    assert stats["upgraded"] == 0
    assert stats["small_failed"] == 1
    assert (data_dir / "originals" / f"{FILE_ID}.jpg").read_bytes() == SMALL_PAYLOAD


def test_a_good_file_is_never_downloaded_again(data_dir: Path) -> None:
    """736x is the size the archive has always kept: nothing to redo there."""
    add_row(data_dir)
    (data_dir / "originals" / f"{FILE_ID}.jpg").write_bytes(PAYLOAD)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("nothing should be downloaded")

    stats = repair(data_dir, client_with(handler))

    assert stats["small"] == 0
    assert stats["upgraded"] == 0


def test_originals_only_passes_over_a_row_already_at_originals(data_dir: Path) -> None:
    """Nothing on Pinterest is bigger than the original: do not ask at all."""
    add_row(data_dir)
    (data_dir / "originals" / f"{FILE_ID}.jpg").write_bytes(PAYLOAD)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("nothing should be downloaded")

    stats = repair(data_dir, client_with(handler), force=True, originals_only=True)

    assert stats["small"] == 0
    assert stats["upgraded"] == 0


def test_originals_only_still_catches_a_small_row(data_dir: Path) -> None:
    add_small_row(data_dir)

    stats = repair(data_dir, client_with(bigger_only), force=True, originals_only=True)

    assert stats["small"] == 1
    assert stats["upgraded"] == 1


def test_an_image_from_another_site_is_never_asked_about(data_dir: Path) -> None:
    add_row(
        data_dir,
        original_url="https://pbs.twimg.com/media/HWXjFjpXQAETcvw?format=jpg&name=large",
        pinterest_url="",
    )
    (data_dir / "originals" / f"{FILE_ID}.jpg").write_bytes(PAYLOAD)

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("nothing should be downloaded")

    stats = repair(data_dir, client_with(handler), force=True)

    assert stats["small"] == 0
    assert stats["upgraded"] == 0
