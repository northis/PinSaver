"""
The archive's integrity check, run once at start, before the site answers.

Everything the "similar pins" rely on lives in tables that are filled in the background:
tags, descriptions and faces in `pin_tags`, `face` and `face_person`. A pin saved while the
model was down, or saved before the face detector was switched on, is in `pins` and missing
from them, and nothing would ever look at it again. This closes those gaps:

  - every pin's image is in `pin_tags` (a missing row is queued as a `describe` job);
  - every pin's image has faces stored (a missing one is queued as a `faces` job);
  - every face belongs to a person (`face_person` is re-grouped when it does not).

What cannot be queued is the image itself: a file stored as a small Pinterest copy (a 236x
pin saved before the download chain tried the full sizes) is downloaded again, one at a time
by the background worker (see `repair_images.py`), so the archive fills up with the biggest
copy Pinterest has and never with the smallest.

The ranking itself is computed from these tables on every request, so there is nothing else
to rebuild. Nothing here blocks a save or a request: a missing model only means the work
stays queued.
"""
from __future__ import annotations

import sqlite3
import time

import archive
import describe
import faces
import repair_images
from models import get_originals_path


def check(conn: sqlite3.Connection, log=print) -> dict:
    """
    Fill the gaps of the archive and say what was found.

    Returns the counts it acted on, so a start can print one line and a test can assert them.
    A run without the detector still queues the face scans: they are what the archive is
    missing, and the worker picks them up as soon as a build that can detect is running.
    """
    started = time.perf_counter()
    described = describe.enqueue_undescribed(conn)
    peopled = describe.enqueue_faces(conn)
    grouped = 0

    clusterer = faces.Clusterer(conn)
    if clusterer.needs_grouping():
        grouped = clusterer.assign_all()
        conn.commit()

    waiting = describe.pending_faces(conn)
    result = {
        "queued_describe": described,
        "queued_faces": peopled,
        "waiting_faces": waiting,
        "grouped": grouped,
        "seconds": round(time.perf_counter() - started, 1),
    }
    detector = "on" if faces.available() else "off"
    log(
        "PinSaver: integrity check - "
        f"{described} images to describe, {peopled} to scan for faces "
        f"({waiting} waiting, detector {detector}), {grouped} faces grouped "
        f"({result['seconds']} s)"
    )
    return result


def run_upgrades(conn: sqlite3.Connection, limit: int = 20, log=print) -> int:
    """
    Re-download up to `limit` Pinterest images stored smaller than `archive.DEFAULT_SIZE`.

    Called by the background worker, never at start: a start must answer the site at once,
    and a minute of downloads would hold it back. Returns how many files were looked at, so
    the worker can keep asking until nothing is small any more.

    Only Pinterest pins (`archive.is_pinterest_pin`): an image from another site has no sizes
    behind it, and is skipped before anything is asked for.

    The queue is the database: nothing is written but the row of a file that was replaced, so
    a restart simply starts the next batch from the top.
    """
    rows = conn.execute(
        "SELECT id, pin_id, file_id, file_extension, original_url, pinterest_url, source_url, size"
        " FROM pins ORDER BY id"
    ).fetchall()
    small = {
        row["id"]
        for row in rows
        if archive.is_pinterest_pin(row) and archive.needs_larger(archive.stored_size(row))
    }
    if not small:
        return 0

    originals_path = get_originals_path()
    looked = 0
    client = archive.new_client()
    try:
        for row in rows:
            if looked >= limit:
                break
            if row["id"] not in small:
                continue
            looked += 1
            outcome, detail = repair_images.download_one(
                conn, row, originals_path, client, min_size=True
            )
            if outcome == "upgraded":
                log(f"PinSaver: full-size copy of {row['file_id']}: {detail}", flush=True)
            elif outcome == "failed":
                # The file is on disk and still served: a failure here waits for the next
                # manual `python src/repair_images.py`, not for this loop
                log(f"PinSaver: full-size copy of {row['file_id']} failed: {detail}", flush=True)
    finally:
        client.close()
    return looked
