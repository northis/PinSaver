"""
The archive's integrity check, run once at start, before the site answers.

Everything the "similar pins" rely on lives in tables that are filled in the background:
tags, descriptions and faces in `pin_tags`, `face` and `face_person`. A pin saved while the
model was down, or saved before the face detector was switched on, is in `pins` and missing
from them, and nothing would ever look at it again. This closes those gaps:

  - every pin's image is in `pin_tags` (a missing row is queued as a `describe` job);
  - every pin's image has faces stored (a missing one is queued as a `faces` job);
  - every face belongs to a person (`face_person` is re-grouped when it does not).

The ranking itself is computed from these tables on every request, so there is nothing else
to rebuild. Nothing here blocks a save or a request: a missing model only means the work
stays queued.
"""
from __future__ import annotations

import sqlite3
import time

import describe
import faces


def check(conn: sqlite3.Connection, log=print) -> dict:
    """
    Fill the gaps of the archive and say what was found.

    Returns the counts it acted on, so a start can print one line and a test can assert them.
    """
    started = time.perf_counter()
    described = describe.enqueue_undescribed(conn)
    peopled = describe.enqueue_faces(conn) if faces.available() else 0
    grouped = 0

    clusterer = faces.Clusterer(conn)
    if clusterer.needs_grouping():
        grouped = clusterer.assign_all()
        conn.commit()

    result = {
        "queued_describe": described,
        "queued_faces": peopled,
        "grouped": grouped,
        "seconds": round(time.perf_counter() - started, 1),
    }
    log(
        "PinSaver: integrity check - "
        f"{described} images to describe, {peopled} to scan for faces, "
        f"{grouped} faces grouped ({result['seconds']} s)"
    )
    return result
