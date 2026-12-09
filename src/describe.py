"""
Describing images: the one code path behind the batch and a freshly saved pin.

`describe_file` is what both call. `enqueue` puts a file id into the `jobs` table, and
`run_queue` works rows off it; `python src/describe.py` only fills that table for the whole
archive, so nothing about the two cases can drift apart.

A failure to describe is not a failure to archive: the pin is saved first and the job is
retried with a growing delay, with the error kept in `jobs.last_error`.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import embedder
import embeds
import faces
import vision
from models import get_db_path, get_originals_path

#: Failed attempts after which a file is left alone until someone retries it by hand
#: (`python src/describe.py --retry`).
MAX_ATTEMPTS = 5
#: Delay before the next attempt: doubles per attempt, so a broken key does not hammer the
#: provider or the log.
RETRY_BASE_SECONDS = 60
#: Filenames of the stored copies, in the order they are looked for: a converted HEIC leaves
#: the JPEG the site serves next to the HEIC itself.
IMAGE_SUFFIXES = ("jpg", "png", "webp", "avif", "gif", "heic")


def open_connection() -> sqlite3.Connection:
    """Connection to the archive with the row factory the queue code expects."""
    conn = sqlite3.connect(get_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def image_path(file_id: str) -> Path | None:
    """
    The stored image for a file id, whatever extension it was saved under.

    A converted HEIC leaves two files; the one the site serves is the JPEG.
    """
    originals = get_originals_path()
    for suffix in IMAGE_SUFFIXES:
        candidate = originals / f"{file_id}.{suffix}"
        if candidate.is_file():
            return candidate
    return None


def describe_file(conn: sqlite3.Connection, file_id: str) -> None:
    """
    Tag one stored image and record who is on it.

    Does nothing when the file is gone. Raises whatever the model raised, so the caller can
    record the reason; nothing is written in that case, and a retry starts over. The faces are
    written even when the model failed, so an image whose description is still on its way is
    already matchable by the people on it.
    """
    path = image_path(file_id)
    if path is None:
        raise FileNotFoundError(f"no image on disk for {file_id}")

    try:
        tags = vision.describe(path)
        embedding = embedder.embed(vision.text_for_embedding(tags))
    except Exception:
        _record_faces(conn, file_id, path)
        raise

    conn.execute(
        """
        INSERT INTO pin_tags (
            file_id, media_kind, people_count, pose, outfit_top, outfit_bottom, shoes,
            outfit_layers, scene, tags, embedding, described_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(file_id) DO UPDATE SET
            media_kind = excluded.media_kind,
            people_count = excluded.people_count,
            pose = excluded.pose,
            outfit_top = excluded.outfit_top,
            outfit_bottom = excluded.outfit_bottom,
            shoes = excluded.shoes,
            outfit_layers = excluded.outfit_layers,
            scene = excluded.scene,
            tags = excluded.tags,
            embedding = excluded.embedding,
            described_at = excluded.described_at
        """,
        (
            file_id,
            tags["media_kind"],
            tags["people_count"],
            tags["pose"],
            tags["outfit_top"],
            tags["outfit_bottom"],
            tags["shoes"],
            tags["outfit_layers"],
            tags["scene"],
            json.dumps(tags["tags"], ensure_ascii=False),
            embedding,
            int(time.time()),
        ),
    )

    conn.commit()


def _record_faces(conn: sqlite3.Connection, file_id: str, path: Path) -> int:
    """
    Detect, store and group the faces of one image; a failed model must not stop that.

    Returns how many were found. The groups come from `faces.Clusterer` when the archive's
    people still fit in memory, and the next start's integrity check groups everything else.
    """
    try:
        detected = faces.detect(path)
    except Exception as error:
        # The queue drops the job either way: say why, or a broken model looks like a
        # picture with no people on it
        print(f"PinSaver: faces failed for {file_id}: {error}", flush=True)
        return 0

    conn.execute("DELETE FROM face WHERE file_id = ?", (file_id,))
    for face in detected:
        conn.execute(
            "INSERT INTO face (file_id, box, vector) VALUES (?, ?, ?)",
            (file_id, face["box"], face["vector"]),
        )

    clusterer = faces.Clusterer(conn)
    if detected and clusterer.soft_available():
        clusterer.reload()
        for row in conn.execute(
            "SELECT id, vector FROM face WHERE file_id = ?", (file_id,)
        ):
            conn.execute(
                "INSERT OR REPLACE INTO face_person (face_id, person_id) VALUES (?, ?)",
                (row["id"], clusterer.person_for(embeds.from_bytes(row["vector"]))),
            )

    conn.commit()
    return len(detected)


def enqueue_faces(conn: sqlite3.Connection) -> int:
    """
    Queue every image that has no faces stored, and return how many were queued.

    `detect` runs inside the describe job, so a file that was described before faces were
    switched on has tags but no faces and is never picked up by the batch. An image with no
    face on it leaves no row either, so it is queued again on every start: that is one cheap
    no-op scan per face-free picture, and it is what keeps a missed one from staying missed.
    """
    conn.execute("DELETE FROM jobs WHERE kind = 'faces' AND file_id IN (SELECT file_id FROM face)")
    cursor = conn.execute(
        "INSERT OR IGNORE INTO jobs (file_id, kind) "
        "SELECT DISTINCT p.file_id, 'faces' FROM pins p "
        "WHERE p.file_id NOT IN (SELECT file_id FROM face)"
    )
    conn.commit()
    return cursor.rowcount


def pending_faces(conn: sqlite3.Connection) -> int:
    """How many face scans are waiting."""
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind = 'faces'"
    ).fetchone()[0]


def run_one_face(conn: sqlite3.Connection) -> bool:
    """
    Detect the faces of one queued image.

    Returns True when a job was taken. With the detector off nothing is taken, so the scans
    wait for a build that can do them instead of being dropped.
    """
    if not faces.available():
        return False

    row = conn.execute(
        "SELECT id, file_id FROM jobs WHERE kind = 'faces' ORDER BY id LIMIT 1"
    ).fetchone()
    if row is None:
        return False

    path = image_path(row["file_id"])
    if path is None:
        # Say it: a batch that scans nothing because the files are elsewhere looks like a
        # batch of pictures with no people on them
        print(
            f"PinSaver: no image on disk for {row['file_id']} "
            f"(looked in {get_originals_path()})",
            flush=True,
        )
    else:
        _record_faces(conn, row["file_id"], path)

    # A file that is gone from disk leaves the queue too: it is not coming back by itself
    conn.execute("DELETE FROM jobs WHERE id = ?", (row["id"],))
    conn.commit()
    return True


def enqueue(conn: sqlite3.Connection, file_id: str, kind: str = "describe") -> None:
    """
    Ask for a file to be described.

    A job that is already waiting for the same file is left as it is: saving one pin twice
    must not describe it twice.
    """
    conn.execute(
        "INSERT OR IGNORE INTO jobs (file_id, kind) VALUES (?, ?)", (file_id, kind)
    )
    conn.commit()


def enqueue_undescribed(conn: sqlite3.Connection) -> int:
    """
    Queue every stored image that has no tags yet, and return how many were queued.

    This is the batch: it reads the archive and writes jobs, nothing else.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT p.file_id FROM pins p
        LEFT JOIN pin_tags t ON t.file_id = p.file_id
        WHERE t.file_id IS NULL
        """
    ).fetchall()

    queued = 0
    for row in rows:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO jobs (file_id, kind) VALUES (?, 'describe')", (row["file_id"],)
        )
        queued += cursor.rowcount
    conn.commit()
    return queued


def pending(conn: sqlite3.Connection) -> int:
    """How many describe jobs are still waiting."""
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE kind = 'describe' AND attempts < ?", (MAX_ATTEMPTS,)
    ).fetchone()[0]


def run_one(conn: sqlite3.Connection) -> bool:
    """
    Describe one queued file.

    Returns True when a job was taken, so a caller can keep calling until it gets False.
    A failed attempt is kept with its reason and a delay that doubles.
    """
    row = conn.execute(
        """
        SELECT id, file_id, attempts FROM jobs
        WHERE kind = 'describe' AND attempts < ? AND run_after <= ?
        ORDER BY id LIMIT 1
        """,
        (MAX_ATTEMPTS, int(time.time())),
    ).fetchone()
    if row is None:
        return False

    try:
        describe_file(conn, row["file_id"])
    except Exception as error:
        attempts = row["attempts"] + 1
        delay = RETRY_BASE_SECONDS * (2 ** row["attempts"])
        conn.execute(
            "UPDATE jobs SET attempts = ?, run_after = ?, last_error = ? WHERE id = ?",
            (attempts, int(time.time()) + delay, str(error)[:500], row["id"]),
        )
        conn.commit()
        return True

    conn.execute("DELETE FROM jobs WHERE id = ?", (row["id"],))
    conn.commit()
    return True


def run_queue(conn: sqlite3.Connection, limit: int = 1_000_000) -> int:
    """Work off the queue, at most `limit` files, and return how many were processed."""
    done = 0
    while done < limit and run_one(conn):
        done += 1
    return done


def run_worker(conn: sqlite3.Connection, limit: int = 10) -> int:
    """
    One poll of the background worker: describe, then scan for faces, `limit` of each.

    The two kinds share the queue and this one entry point, so the server, `--run` and the
    tests all drive the same work in the same order: a saved pin is described before it is
    scanned, and both before the next picture.
    """
    done = run_queue(conn, limit)
    return done + run_faces(conn, limit)


def run_faces(conn: sqlite3.Connection, limit: int) -> int:
    """Scan at most `limit` queued images for faces and return how many were scanned."""
    scanned = 0
    while scanned < limit and run_one_face(conn):
        scanned += 1
    return scanned


def status(conn: sqlite3.Connection) -> dict:
    """What the archive holds: tagged images, images that have none, and jobs still to do."""
    return {
        "described": conn.execute("SELECT COUNT(*) FROM pin_tags").fetchone()[0],
        "images": conn.execute("SELECT COUNT(DISTINCT file_id) FROM pins").fetchone()[0],
        "peopled": conn.execute("SELECT COUNT(DISTINCT file_id) FROM face").fetchone()[0],
        "queued": pending(conn),
        "failing": conn.execute("SELECT COUNT(*) FROM jobs WHERE attempts > 0").fetchone()[0],
    }


import argparse
import sys

import faces
import vision
from models import REPO_ROOT


def load_env() -> None:
    """
    Read `.env` for a script started outside the server.

    `server.py` calls `load_dotenv` itself; a one-off run on a host whose variables are only
    in the file would otherwise report them as missing. Variables that already exist win, so
    a `docker compose exec` and a shell that exported them are unaffected.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(REPO_ROOT / ".env")


def main(argv: list[str] | None = None) -> int:
    """
    `python src/describe.py` — the batch over the whole archive.

    It only writes rows into `jobs`: the same worker that describes a freshly saved pin works
    them off, so the two cases share one code path. `--run` does that work here, for a host
    whose server is not running.
    """
    load_env()

    parser = argparse.ArgumentParser(description="Tag the archive's images")
    parser.add_argument("--run", action="store_true", help="work the queue here, not on the server")
    parser.add_argument("--status", action="store_true", help="show what is tagged and what waits")
    parser.add_argument("--retry", action="store_true", help="let given-up files be tried again")
    args = parser.parse_args(argv)

    conn = open_connection()
    try:
        if args.retry:
            conn.execute("UPDATE jobs SET attempts = 0, run_after = 0")
            conn.commit()
            print("failed files will be tried again")

        counts = status(conn)
        if args.status:
            print(f"described: {counts['described']} of {counts['images']} images")
            print(f"faces:     {counts['peopled']} images")
            print(f"queued:    {counts['queued']} ({counts['failing']} failed at least once)")
            print(f"faces queued: {pending_faces(conn)}")
            print(f"vision:    {'configured' if vision.configured() else 'PINSAVER_VISION_API_KEY is empty'}")
            print(f"detector:  {'on' if faces.available() else 'off - ' + (faces.unavailable_reason() or 'unknown')}")
            return 0

        # The same two batches and the same grouping the server runs at start
        print(f"queued {enqueue_undescribed(conn)} images and {enqueue_faces(conn)} face scans;"
              " the server works them off in the background")

        if args.run:
            print("describing here; Ctrl+C leaves the rest queued")
            try:
                print(f"described {run_queue(conn)} images")
                scanned = 0
                while run_one_face(conn):
                    scanned += 1
                print(f"scanned {scanned} images for faces")
                print(f"grouped {faces.Clusterer(conn).assign_all()} faces by person")
                conn.commit()
            except KeyboardInterrupt:
                return 130
    finally:
        conn.close()

    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
