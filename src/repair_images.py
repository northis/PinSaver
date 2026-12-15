"""
Restore image files that are missing from `originals/`, and re-download the small ones.

A row is only half a pin: the site serves `originals/<file_id>.<file_extension>`, so a file
deleted by hand or lost in a copy leaves a card that cannot load. This script walks the
database and downloads every missing file again from the link in `original_url`, through the
same candidates as a save (`archive.download_image`: the originals first, then the sizes
Pinterest still serves from big to small) and the same format rules (`images.prepare`: HEIC
becomes JPEG).

A file stored smaller than the 736x copy the archive has always kept (a 474x or 236x pin from
before the chain got its full sizes) came from a last resort, not from the picture: it is
downloaded again and replaced when Pinterest has a bigger copy. That is what makes the whole
archive full-resolution. Saving a pin runs the same check, and the background worker walks
the archive one batch at a time (`integrity.run_upgrades`), so a start never waits for it and
a restart simply carries on where the last one stopped.

A restored file is written now, so its mtime is newer than the last backup watermark and the
next `python src/backup.py` picks it up: no separate full backup is needed.

    python src/repair_images.py --dry-run   # only list what is missing or small
    python src/repair_images.py             # download and write the files
    python src/repair_images.py --force     # ask again about every image, whatever its size
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import archive
import images
from models import get_db_path, get_originals_path


def repair_archive(
    originals_path: Path,
    db_path: Path,
    dry_run: bool = False,
    client=None,
    force: bool = False,
    originals_only: bool = False,
) -> dict:
    """
    Find every pin whose image file is not on disk and download it again.

    A file that is on disk but was stored as a size smaller than `DEFAULT_SIZE` is downloaded
    again as well, and replaced only when a bigger copy comes back.

    Args:
        originals_path: The folder with the archived images.
        db_path: The SQLite database.
        dry_run: Only report what is missing or small.
        client: Optional download client (tests inject one with a mock transport).
        force: Ask Pinterest again about every Pinterest image, whatever its recorded size
            says — the answer is still only kept when it is really bigger.
        originals_only: Skip the rows whose `original_url` is already an `/originals/` one:
            that is the biggest copy Pinterest has.

    Returns:
        Counters: `pins` (rows looked at), `missing`, `repaired`, `failed`, `rows_updated`
        (rows whose `file_extension`, `size` or `original_url` followed the downloaded copy),
        `small` (files stored below the default size), `upgraded` (replaced with a bigger
        copy) and `small_failed`.
    """
    stats = {
        "pins": 0,
        "missing": 0,
        "repaired": 0,
        "failed": 0,
        "rows_updated": 0,
        "small": 0,
        "upgraded": 0,
        "small_failed": 0,
    }

    if not db_path.exists():
        print(f"Nothing to do: {db_path} does not exist")
        return stats

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    own_client = None
    seen: set[str] = set()

    try:
        rows = conn.execute(
            "SELECT file_id, file_extension, original_url, pinterest_url, source_url, size"
            " FROM pins ORDER BY id"
        ).fetchall()

        for row in rows:
            stats["pins"] += 1
            file_id = row["file_id"]
            if file_id in seen:
                # Duplicates share one file: check it once, not once per pin
                continue
            seen.add(file_id)

            image_path = originals_path / f"{file_id}.{row['file_extension']}"
            present = image_path.is_file() and image_path.stat().st_size
            # Only a Pinterest pin has sizes to ask for: an image from another site is left
            # alone, whatever it is (its `original_url` may not even be a link)
            pinterest = archive.is_pinterest_pin(row)
            stored = archive.stored_size(row)
            original = stored == "orig"
            small = pinterest and (force or archive.needs_larger(stored))

            if present and not small:
                continue
            if originals_only and original:
                # The row points at /originals/ already: nothing bigger exists on Pinterest
                continue

            if present:
                stats["small"] += 1
                print(f"  small {image_path.name} ({stored})")
            else:
                stats["missing"] += 1
                print(f"  missing {image_path.name}")

            if not pinterest:
                stats["failed"] += 1
                print(f"  failed {image_path.name}: not a Pinterest pin, nothing to ask for")
                continue
            if not row["original_url"]:
                stats["failed"] += 1
                print(f"  failed {image_path.name}: no original_url in the database")
                continue
            if dry_run:
                continue

            if client is None:
                if own_client is None:
                    own_client = archive.new_client()
                client = own_client

            outcome, detail = download_one(conn, row, originals_path, client, min_size=small)
            if outcome == "failed":
                stats["failed"] += 1
                print(f"  failed {image_path.name}: {detail}")
            elif outcome == "kept":
                # Pinterest has nothing bigger than what is already stored: it stays
                stats["small_failed"] += 1
                print(f"  kept {image_path.name}: {detail}")
            elif outcome == "upgraded":
                stats["upgraded"] += 1
                stats["rows_updated"] += 1
                print(f"  upgraded {detail}")
            else:
                stats["repaired"] += 1
                stats["rows_updated"] += 1
                print(f"  restored {detail}")
    finally:
        if own_client is not None:
            own_client.close()
        conn.close()

    return stats


def download_one(conn, row, originals_path: Path, client, min_size: bool = False):
    """
    Download one pin's image again and store it, replacing the file only when it is better.

    Args:
        conn: open SQLite connection (this function commits).
        row: a `pins` row.
        originals_path: the folder the stored image sits in.
        client: download client.
        min_size: only a copy at least `archive.DEFAULT_SIZE` counts, and the current file
            stays when Pinterest has none.

    Returns:
        (outcome, detail): `restored`/`upgraded`/`kept`/`failed`, and what to print.
    """
    file_id = row["file_id"]
    image_path = originals_path / f"{file_id}.{row['file_extension']}"
    present = image_path.is_file() and image_path.stat().st_size

    try:
        downloaded, failures = archive.download_image(
            client,
            file_id,
            row["file_extension"],
            min_size=archive.DEFAULT_SIZE if min_size else "",
        )
    except archive.AddPinError as error:
        return "failed", error.detail

    if downloaded is None:
        if min_size:
            return "kept", f"no bigger copy ({failures[-1] if failures else ''})"
        return "failed", "; ".join(failures[-3:])

    try:
        prepared = images.prepare(downloaded.content, downloaded.extension)
    except images.ImageConversionError:
        # Same rule as a save: an undecodable HEIC is stored as it came
        prepared = images.PreparedImage(downloaded.content, downloaded.extension)

    originals_path.mkdir(parents=True, exist_ok=True)
    target = originals_path / f"{file_id}.{prepared.extension}"
    target.write_bytes(prepared.content)
    if prepared.original:
        original_path = originals_path / f"{file_id}.{prepared.original_extension}"
        original_path.write_bytes(prepared.original)

    # The bytes decide the format, not the row: keep `/images/` at the name on disk, and name
    # the copy that is now stored — the page or the extension may have pointed at a thumbnail
    conn.execute(
        "UPDATE pins SET file_extension = ?, size = ?, original_url = ? WHERE file_id = ?",
        (prepared.extension, downloaded.size, downloaded.url, file_id),
    )
    conn.commit()

    if present:
        return "upgraded", f"{target.name} to {downloaded.size} from {downloaded.url}"
    return "restored", f"{target.name} from {downloaded.url} ({downloaded.size})"


def main() -> None:
    """Entry point."""

    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="only report what would change")
    parser.add_argument(
        "--force",
        action="store_true",
        help="ask Pinterest again about every image, even one recorded as full-size",
    )
    parser.add_argument(
        "--originals-only",
        action="store_true",
        help="skip rows whose link is already an /originals/ one, the biggest copy there is",
    )
    args = parser.parse_args()

    originals_path = get_originals_path()
    db_path = get_db_path()

    print("Image check: missing files, and copies smaller than Pinterest has")
    print("=" * 40)
    print(f"Originals: {originals_path}")
    print(f"Database: {db_path}")

    stats = repair_archive(
        originals_path,
        db_path,
        dry_run=args.dry_run,
        force=args.force,
        originals_only=args.originals_only,
    )

    print()
    print("Dry run, nothing changed" if args.dry_run else "Repair complete")
    print("=" * 40)
    print(f"Pins checked: {stats['pins']}")
    print(f"Missing files: {stats['missing']}")
    print(f"Small files: {stats['small']}")
    if not args.dry_run:
        print(f"Restored: {stats['repaired']}")
        print(f"Upgraded to a bigger copy: {stats['upgraded']}")
        print(f"Kept (no bigger copy): {stats['small_failed']}")
        print(f"Failed: {stats['failed']}")
        print(f"Database rows updated: {stats['rows_updated']}")
        if stats["repaired"] or stats["upgraded"]:
            print("Run `python src/backup.py` to put the new files into the next backup")


if __name__ == "__main__":
    main()
