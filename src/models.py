"""
Database models and schema for Pinterest archive.
"""
import os
import sqlite3
from pathlib import Path
from dataclasses import dataclass
from typing import Optional

#: The checkout the code runs from; `data/` and `.git/` sit next to it.
REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Pin:
    """A pin with its metadata: a Pinterest pin, or an image saved from another site."""
    pin_id: str
    file_id: str
    file_extension: str
    pinterest_url: str
    original_url: str
    source_date: int
    id: Optional[int] = None
    rating: int = 0
    is_deleted: bool = False
    #: Page the image was found on. Empty for a Pinterest pin; a pin with it is third-party
    #: and never goes back to Pinterest (`GET /api/pins/sync`).
    source_url: str = ""
    #: Which copy of the image is stored: the kind or size of its `i.pinimg.com` URL (`orig`,
    #: `1200x`, `736x`…), `web` for another site. Empty for the rows saved before it was
    #: recorded — their `original_url` still says which copy it is.
    size: str = ""


def get_base_path() -> Path:
    """
    Returns the directory that holds the archive data.

    The archive lives in `data/` next to the code: the database, `originals/`, `backups/` and
    the load measurements. PINSAVER_DATA_DIR points at the mounted data directory inside the
    container, where docker-compose.yml mounts that same `data/` as `/data` — so both layouts
    are the same one and a file copied between them needs no translation.

    Read on every call, not at import time: tests and the container both point it
    somewhere else, and the running server must follow.
    """
    override = os.getenv("PINSAVER_DATA_DIR")
    if override:
        return Path(override)
    return REPO_ROOT / "data"


def legacy_archive_left_behind(db_path: Path, root: Path) -> bool:
    """
    True when the archive still sits in the repository root instead of in `data/`.

    Starting on an empty `data/` would create a brand-new database and show a site with no
    pins, which reads like the archive was lost. `migrate_data_dir.py` moves it; until then
    the server refuses to start.
    """
    return not db_path.exists() and (root / "pinterest_archive.db").is_file()


def get_db_path() -> Path:
    """Returns the path to the SQLite database."""
    return get_base_path() / "pinterest_archive.db"


def get_originals_path() -> Path:
    """Returns the directory with the archived original images."""
    return get_base_path() / "originals"


def init_db(db_path: Optional[Path] = None) -> None:
    """
    Initialize the SQLite database with the required schema.
    
    Args:
        db_path: Optional path to the database file. Uses default if not provided.
    """
    if db_path is None:
        db_path = get_db_path()
        if not os.getenv("PINSAVER_DATA_DIR") and legacy_archive_left_behind(db_path, REPO_ROOT):
            raise RuntimeError(
                "the archive is still in the repository root, but the server now reads "
                f"{db_path.parent}. Run `python src/migrate_data_dir.py` (with the site "
                "stopped) instead of starting on an empty directory."
            )

    # The archive directory is not in git: the first start on a fresh checkout creates it.
    db_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS pins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pin_id TEXT UNIQUE NOT NULL,
            file_id TEXT NOT NULL,
            file_extension TEXT NOT NULL DEFAULT 'jpg',
            pinterest_url TEXT NOT NULL,
            original_url TEXT NOT NULL,
            source_date INTEGER,
            rating INTEGER NOT NULL DEFAULT 0,
            is_deleted INTEGER NOT NULL DEFAULT 0,
            source_url TEXT NOT NULL DEFAULT '',
            size TEXT NOT NULL DEFAULT ''
        )
    """)
    
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_pin_id ON pins(pin_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_file_id ON pins(file_id)")

    # What the tags and similarity features need, next to `pins` and never in it: an older
    # server keeps reading `pins` and answering as before while these tables fill up.
    # `pin_tags` is keyed by file_id, so two pins sharing one image are described once.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS pin_tags (
            file_id TEXT PRIMARY KEY,
            media_kind TEXT NOT NULL DEFAULT '',
            people_count INTEGER NOT NULL DEFAULT 0,
            pose TEXT NOT NULL DEFAULT '',
            outfit_top TEXT NOT NULL DEFAULT '',
            outfit_bottom TEXT NOT NULL DEFAULT '',
            shoes TEXT NOT NULL DEFAULT '',
            outfit_layers INTEGER NOT NULL DEFAULT 0,
            scene TEXT NOT NULL DEFAULT '',
            tags TEXT NOT NULL DEFAULT '[]',
            embedding BLOB,
            described_at INTEGER NOT NULL DEFAULT 0
        )
    """)

    # One row per detected face. The vector is a normalized float32 array as bytes: a few
    # thousand of them fit in memory and a cosine comparison is a dot product.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS face (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id TEXT NOT NULL,
            box TEXT NOT NULL DEFAULT '',
            vector BLOB NOT NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_face_file_id ON face(file_id)")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS face_person (
            face_id INTEGER PRIMARY KEY,
            person_id INTEGER NOT NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_face_person ON face_person(person_id)")

    # Background work: the same queue serves the batch over the whole archive and the single
    # pin that was just saved, so there is one code path for both.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            run_after INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT ''
        )
    """)
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_kind_file ON jobs(kind, file_id)")
    
    # Migration: add rating column if it doesn't exist
    cursor.execute("PRAGMA table_info(pins)")
    columns = [col[1] for col in cursor.fetchall()]
    if 'rating' not in columns:
        cursor.execute("ALTER TABLE pins ADD COLUMN rating INTEGER NOT NULL DEFAULT 0")
    if 'is_deleted' not in columns:
        cursor.execute("ALTER TABLE pins ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0")
    if 'source_url' not in columns:
        cursor.execute("ALTER TABLE pins ADD COLUMN source_url TEXT NOT NULL DEFAULT ''")
    if 'size' not in columns:
        cursor.execute("ALTER TABLE pins ADD COLUMN size TEXT NOT NULL DEFAULT ''")
    
    conn.commit()
    conn.close()


def pin_exists(conn: sqlite3.Connection, pin_id: str) -> bool:
    """
    Check if a pin already exists in the database.
    
    Args:
        conn: SQLite connection.
        pin_id: The Pinterest pin ID to check.
    
    Returns:
        True if the pin exists, False otherwise.
    """
    cursor = conn.cursor()
    cursor.execute("SELECT 1 FROM pins WHERE pin_id = ?", (pin_id,))
    return cursor.fetchone() is not None


def insert_pin(conn: sqlite3.Connection, pin: Pin) -> bool:
    """
    Insert a pin into the database if it doesn't already exist.
    
    Args:
        conn: SQLite connection.
        pin: The Pin object to insert.
    
    Returns:
        True if inserted, False if already exists.
    """
    if pin_exists(conn, pin.pin_id):
        return False
    
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO pins (pin_id, file_id, file_extension, pinterest_url, original_url, source_date, rating, source_url, size)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (pin.pin_id, pin.file_id, pin.file_extension, pin.pinterest_url, pin.original_url, pin.source_date, pin.rating, pin.source_url, pin.size))
    except sqlite3.IntegrityError:
        # `pin_id` is unique and another request stored this pin between our lookup and
        # the insert: that is the same outcome as finding it above, not a server error
        conn.rollback()
        return False
    
    return True


def get_pin_count(conn: sqlite3.Connection) -> int:
    """
    Get the total number of pins in the database.
    
    Args:
        conn: SQLite connection.
    
    Returns:
        The number of pins.
    """
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM pins")
    return cursor.fetchone()[0]
