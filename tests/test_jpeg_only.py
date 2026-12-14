"""
Every picture the archive stores is a JPEG.

PNG, WebP and AVIF are re-encoded on the way in and by `convert_heic.py`, the original kept
next to the JPEG, nothing resized. GIF is left alone: a JPEG would flatten its animation.

Offline: the images are drawn with Pillow, and `PINSAVER_DATA_DIR` (see conftest) points
`originals/` and the database at a temporary directory.
"""
from __future__ import annotations

import io
import sqlite3
from pathlib import Path

import httpx
import models
from PIL import Image

import archive
import convert_heic
import images

PIN_ID = "4609715820662870592"
FILE_ID = "28a577052cef6a39e431f87d7f1d5664"
SIZE = (37, 91)


def drawn(image_format: str) -> bytes:
    """A small opaque image in the given format, with an odd size no thumbnail would have."""
    output = io.BytesIO()
    Image.new("RGB", SIZE, (10, 120, 200)).save(output, format=image_format)
    return output.getvalue()


def test_png_is_stored_as_jpeg_and_the_png_kept(data_dir: Path) -> None:
    payload = drawn("PNG")
    url = f"https://i.pinimg.com/originals/28/a5/77/{FILE_ID}.png"
    client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=payload))
    )
    conn = sqlite3.connect(models.get_db_path())
    conn.row_factory = sqlite3.Row

    try:
        result = archive.add_pin_from_url(conn, PIN_ID, url, client)
        row = conn.execute("SELECT file_extension, original_url FROM pins").fetchone()
    finally:
        conn.close()

    originals = data_dir / "originals"
    assert result.file_extension == "jpg"
    assert row["file_extension"] == "jpg"
    # The link is never rewritten, whatever the file on disk became
    assert row["original_url"] == url
    assert (originals / f"{FILE_ID}.png").read_bytes() == payload
    with Image.open(originals / f"{FILE_ID}.jpg") as stored:
        assert stored.format == "JPEG"
        assert stored.size == SIZE


def test_web_image_is_stored_as_jpeg(data_dir: Path) -> None:
    conn = sqlite3.connect(models.get_db_path())
    conn.row_factory = sqlite3.Row
    try:
        result = archive.add_web_image_bytes(conn, drawn("WEBP"), "https://example.com/a.webp")
    finally:
        conn.close()

    assert result.file_extension == "jpg"
    path = data_dir / "originals" / f"{result.file_id}.jpg"
    with Image.open(path) as stored:
        assert stored.format == "JPEG"
        assert stored.size == SIZE


def test_script_converts_the_existing_archive(data_dir: Path) -> None:
    originals = data_dir / "originals"
    payload = drawn("PNG")
    (originals / f"{FILE_ID}.png").write_bytes(payload)
    conn = sqlite3.connect(models.get_db_path())
    try:
        conn.execute(
            "INSERT INTO pins (pin_id, file_id, file_extension, pinterest_url, original_url,"
            " source_date) VALUES (?, ?, 'png', '', 'https://example.com/a.png', 0)",
            (PIN_ID, FILE_ID),
        )
        conn.commit()
    finally:
        conn.close()

    stats = convert_heic.convert_archive(originals, models.get_db_path())

    assert stats["converted"] == 1
    assert stats["rows_updated"] == 1
    assert (originals / f"{FILE_ID}.png").read_bytes() == payload
    with Image.open(originals / f"{FILE_ID}.jpg") as stored:
        assert stored.format == "JPEG"
        assert stored.size == SIZE


def test_script_leaves_an_animated_gif_alone(data_dir: Path) -> None:
    originals = data_dir / "originals"
    frames = [Image.new("P", (4, 4), color) for color in (1, 2)]
    output = io.BytesIO()
    frames[0].save(output, format="GIF", save_all=True, append_images=frames[1:])
    (originals / f"{FILE_ID}.gif").write_bytes(output.getvalue())

    stats = convert_heic.convert_archive(originals, models.get_db_path())

    assert stats["converted"] == 0
    assert not (originals / f"{FILE_ID}.jpg").exists()


def test_script_leaves_a_jpeg_alone(data_dir: Path) -> None:
    originals = data_dir / "originals"
    (originals / f"{FILE_ID}.jpg").write_bytes(drawn("JPEG"))

    assert convert_heic.convert_archive(originals, models.get_db_path())["converted"] == 0


def test_quality_is_95() -> None:
    assert images.JPEG_QUALITY == 95
