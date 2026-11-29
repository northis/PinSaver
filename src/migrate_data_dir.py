"""
Move the archive from the repository root into `data/`, where the server looks for it now.

Run it once, on the host, with the site stopped — the container and `python src/server.py`
both hold the database open, and a file in use cannot even be renamed on Windows:

    docker compose down
    python src/migrate_data_dir.py --dry-run   # what would move
    python src/migrate_data_dir.py
    docker compose up -d

It moves the database with its journalling files, `originals/`, `backups/` and the load
measurements, checks that the pin and image counts are the same before and after, and says
what it did. Running it twice is safe: the second run finds nothing left to move.

The container mount has to follow: `PINSAVER_HOST_DATA_DIR` in `.env` must point at `data/`
(the default in docker-compose.yml), not at the repository root, or the container would mount
the empty root and start from a brand-new empty database. The script refuses to move anything
while that line still names the root.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

#: What makes up the archive under a data directory. `pinterest_archive.db*` covers the
#: `-wal`, `-shm` and `-journal` files of a database that is not cleanly closed.
DATABASE_GLOB = "pinterest_archive.db*"
PERF_GLOB = "perf.jsonl*"
DIRECTORY_NAMES = ("originals", "backups")


def archive_entries(root: Path) -> list[Path]:
    """Everything the archive consists of under `root`, in a stable order."""
    entries = sorted(root.glob(DATABASE_GLOB)) + sorted(root.glob(PERF_GLOB))
    entries += [root / name for name in DIRECTORY_NAMES if (root / name).is_dir()]
    return entries


def pin_count(db_path: Path) -> int | None:
    """Rows in `pins`, or None when there is no database (or no table) yet."""
    if not db_path.exists():
        return None
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0]
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def counts(root: Path) -> tuple[int | None, int]:
    """Pin rows and stored images under `root`, to compare before and after the move."""
    originals = root / "originals"
    images = len([p for p in originals.iterdir() if p.is_file()]) if originals.is_dir() else 0
    return pin_count(root / "pinterest_archive.db"), images


def env_mounts_the_root(env_path: Path, source: Path) -> bool:
    """True when `.env` still points the container mount at the repository root."""
    if not env_path.exists():
        return False
    for line in env_path.read_text(encoding="utf-8").splitlines():
        name, _, value = line.partition("=")
        if name.strip() != "PINSAVER_HOST_DATA_DIR" or not value.strip():
            continue
        value = value.strip().strip('"').strip("'")
        return (source / value).resolve() == source.resolve()
    return False


def migrate(source: Path, target: Path, dry_run: bool = False) -> None:
    """
    Move the archive from `source` to `target` and verify the result.

    Args:
        source: the old data directory (the repository root).
        target: the new one (`data/`).
        dry_run: only say what would move.
    """
    entries = archive_entries(source)
    if not entries:
        print(f"nothing to move: {source} holds no archive (it is already in {target})")
        return

    clashes = [entry.name for entry in entries if (target / entry.name).exists()]
    if clashes:
        raise SystemExit(
            f"{target} already holds {', '.join(clashes)} and {source} holds it too: "
            "decide which copy is the real one and remove the other before running this again"
        )

    before = counts(source)
    print(f"{before[0]} pins, {before[1]} images, {len(entries)} entries to move:")
    for entry in entries:
        print(f"  {entry.name}")

    if dry_run:
        print("dry run: nothing was moved")
        return

    target.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        shutil.move(str(entry), str(target / entry.name))

    after = counts(target)
    if after != before:
        raise SystemExit(
            f"moved to {target}, but the counts differ: {before[0]} pins/{before[1]} images "
            f"before, {after[0]} pins/{after[1]} images after. Nothing is deleted — both "
            "directories are as they are — check them before starting the site."
        )

    print(f"done: {before[0]} pins and {before[1]} images are in {target}")


def main() -> None:
    """Move the archive of this checkout, refusing any layout this script did not expect."""
    if os.getenv("PINSAVER_DATA_DIR"):
        raise SystemExit(
            "PINSAVER_DATA_DIR is set: this script is for the host, where the archive still "
            "sits in the repository root. Run it without that variable (and not in the container)"
        )

    target = Path(__file__).resolve().parent.parent / "data"
    env_path = REPO_ROOT / ".env"
    if env_mounts_the_root(env_path, REPO_ROOT) and archive_entries(REPO_ROOT):
        raise SystemExit(
            f"{env_path} mounts the repository root as /data: set PINSAVER_HOST_DATA_DIR to "
            "./data (or delete the line — docker-compose.yml defaults to it), then run this "
            "again. Moving the archive first would leave the container with an empty database"
        )

    migrate(REPO_ROOT, target, dry_run="--dry-run" in sys.argv)


if __name__ == "__main__":
    main()
