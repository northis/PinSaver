"""
FastAPI server for Pinterest archive viewer.
"""
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from html import escape
from pathlib import Path
from typing import Mapping, Optional
from urllib.parse import unquote

from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, Header, Query, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import backup
import describe
import faces
import images
import integrity
import similar
from archive import AddPinError, add_pin_from_url, add_web_image, add_web_image_bytes
from buildinfo import build_info
from models import get_base_path, get_db_path, get_originals_path, init_db
from pinterest import PinLookupError, extract_pin_id, resolve_pin

load_dotenv(Path(__file__).parent.parent / ".env")

HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))
#: The maintenance page listens on its own socket, which is published on local addresses
#: only (see README). 0 disables it; it must differ from PORT, otherwise the admin routes
#: would answer on the public listener.
ADMIN_HOST = os.getenv("PINSAVER_ADMIN_HOST", "127.0.0.1")
ADMIN_PORT = int(os.getenv("PINSAVER_ADMIN_PORT", "8001"))
if ADMIN_PORT == PORT:
    ADMIN_PORT = 0

app = FastAPI(title="Pinterest Archive Viewer")

STATIC_PATH = Path(__file__).parent / "static"
#: The web app manifest, served from the root rather than from /static: Android builds the
#: WebAPK on Google's servers and those fetch it without a session, so this one path stays
#: public (see deploy/sitehub/pinsaver.yml and README).
MANIFEST_PATH = STATIC_PATH / "manifest.webmanifest"
app.mount("/static", StaticFiles(directory=STATIC_PATH), name="static")

# CSS and JS links get a ?v=<version> suffix so a new release is not served
# from the browser cache
VERSIONED_ASSET_RE = re.compile(r'(["\'])(/static/[^"\']+\.(?:css|js))\1')


def is_pinterest_origin(origin: str) -> bool:
    """Check if origin is a valid Pinterest domain (any subdomain)."""
    if not origin:
        return False
    import re
    return bool(re.match(r'^https://([a-z0-9-]+\.)?pinterest\.com$', origin))


CSRF_HEADER = "X-PinSaver-Request"
DEFAULT_PORTS = (":80", ":443")

#: Seconds the background tagger waits before looking at the queue again when it is empty.
TAG_WORKER_IDLE_SECONDS = 5.0


def _strip_default_port(host: str) -> str:
    """Drop a default port so `example.com` and `example.com:443` compare equal."""
    for port in DEFAULT_PORTS:
        if host.endswith(port):
            return host[: -len(port)]
    return host


def _effective_host(request: Request) -> str:
    """Host the request was addressed to: X-Forwarded-Host first (Traefik sets it)."""
    forwarded = request.headers.get("x-forwarded-host")
    host = forwarded.split(",")[0] if forwarded else (request.headers.get("host") or "")
    return _strip_default_port(host.strip().lower())


def _origin_host(origin: str) -> str | None:
    """Host of an Origin header, or None when it is not a usable URL."""
    if not origin or origin == "null":
        return None
    from urllib.parse import urlsplit

    try:
        netloc = urlsplit(origin).netloc
    except ValueError:
        return None
    return _strip_default_port(netloc.lower()) or None


def require_csrf(request: Request) -> None:
    """
    Guard every mutating request: a custom header plus a cross-site check.

    A foreign page cannot set the header (its preflight would be refused), and a
    cross-site web page always sends an http(s) Origin that does not match our host.
    Non-browser clients (curl, the extension, the service worker) send either no Origin
    or a `chrome-extension://` one, so they pass.
    """
    if request.headers.get(CSRF_HEADER) != "1":
        raise HTTPException(
            status_code=403,
            detail="missing X-PinSaver-Request header — reload the extension"
        )

    origin = request.headers.get("origin") or ""
    if origin.startswith(("http://", "https://")) and _origin_host(origin) != _effective_host(request):
        raise HTTPException(status_code=403, detail="cross-site request rejected")


def is_local_admin(request: Request) -> bool:
    """
    Check whether the request arrived on the admin listener.

    The port comes from the socket that accepted the connection (`scope["server"]`), never
    from a header: `Host` and `X-Forwarded-*` are the client's to write. A request to the
    site's own port therefore never counts as admin, whatever it claims.
    """
    if not ADMIN_PORT:
        return False
    server = request.scope.get("server") or ()
    return len(server) == 2 and server[1] == ADMIN_PORT


def require_local(request: Request) -> None:
    """
    Guard every admin route: off the admin listener they do not exist (404, not 403).

    The maintenance page can read the database and hand out the whole archive, so it is
    published on local addresses only and answers nowhere else.
    """
    if not is_local_admin(request):
        raise HTTPException(status_code=404, detail="Not Found")


@app.middleware("http")
async def cors_middleware(request: Request, call_next):
    """Custom CORS middleware to support all Pinterest subdomains."""
    from fastapi.responses import Response
    
    origin = request.headers.get("origin", "")
    
    # Handle preflight OPTIONS requests
    if request.method == "OPTIONS" and is_pinterest_origin(origin):
        response = Response(status_code=200)
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, Access-Control-Request-Private-Network"
        response.headers["Access-Control-Max-Age"] = "86400"
        # Private Network Access (PNA) support for Chrome
        if request.headers.get("Access-Control-Request-Private-Network") == "true":
            response.headers["Access-Control-Allow-Private-Network"] = "true"
        return response
    
    response = await call_next(request)
    
    if is_pinterest_origin(origin):
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, Access-Control-Request-Private-Network"
        # Private Network Access (PNA) support for Chrome
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    
    return response


@app.middleware("http")
async def server_timing_middleware(request: Request, call_next):
    """
    Say how long the app itself spent on the request: `Server-Timing: app;dur=12.3`.

    The browser keeps that number next to its own timings (DevTools → Network → Timing) and
    hands it back to the page, so the two sides of one request never have to be matched by
    clock. For a file response it covers building the response only, not sending the bytes:
    the download side is what the browser measures anyway.
    """
    started = time.perf_counter()
    response = await call_next(request)
    response.headers["Server-Timing"] = f"app;dur={(time.perf_counter() - started) * 1000:.1f}"
    return response


class AddPinRequest(BaseModel):
    """Request model for adding a new pin."""
    pin_id: str
    original_url: str


def get_db_connection() -> sqlite3.Connection:
    """Create a database connection with row factory."""
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    return conn


#: The category columns a pin page chip can name (`vision.MATCH_FIELDS` plus the layers).
ALLOWED_CATEGORIES = (
    "scene", "media_kind", "pose", "outfit_top", "outfit_bottom", "shoes", "outfit_layers",
)


def tag_condition(tag: str) -> str:
    """
    The SQL that keeps the pins whose description has `tag` - a word or a category.

    A word is one item of `pin_tags.tags` (a JSON list), a category is one allowed column with
    that exact value. The chips on a pin page name both, and both are filters of this archive,
    so one query serves them.
    """
    field, sep, value = tag.partition(":")
    if sep and field in ALLOWED_CATEGORIES:
        return f"file_id IN (SELECT file_id FROM pin_tags WHERE {field} = ? AND {field} != '')"
    return "file_id IN (SELECT file_id FROM pin_tags WHERE tags LIKE ?)"


def tag_params(tag: str) -> list:
    """The parameters `tag_condition` binds for `tag`."""
    field, sep, value = tag.partition(":")
    if sep and field in ALLOWED_CATEGORIES:
        return [value]
    return [f'%"{tag}"%']


@app.get("/api/pins")
def get_pins(
    offset: int = Query(0, ge=0, description="Number of pins to skip"),
    limit: int = Query(50, ge=1, le=100, description="Number of pins to return"),
    sort: str = Query("newest", description="Sort order: newest, oldest, top, random, or deleted"),
    deleted: bool = Query(False, description="Show only deleted pins"),
    tag: str = Query("", description="Show only pins whose description has this tag"),
    category: str = Query(
        "", description="Show only pins whose description has this category, as field:value"
    ),
):
    """
    Get paginated list of pins with configurable sort order.

    Args:
        offset: Number of pins to skip.
        limit: Number of pins to return (max 100).
        sort: Sort order - 'newest' (default), 'oldest', 'top', 'random', or 'deleted'.
        deleted: If True, show only deleted pins.
        tag: If given, only pins whose description has this word (`pin_tags.tags`).
        category: If given as `field:value` (`scene:people`, `media_kind:anime`), only pins
            whose description has that value in that column.

    Returns:
        Dictionary with pins array and total count.
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    conditions = ["is_deleted = 1"] if deleted else []
    params: list = []
    if tag:
        conditions.append(tag_condition(tag))
        params.extend(tag_params(tag))
    if category:
        field, _, value = category.partition(":")
        if field in ALLOWED_CATEGORIES:
            conditions.append(
                f"file_id IN (SELECT file_id FROM pin_tags WHERE {field} = ?)"
            )
            params.append(value)
    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    cursor.execute(f"SELECT COUNT(*) as total FROM pins {where_clause}", params)
    total = cursor.fetchone()["total"]

    if sort == "oldest":
        order_clause = "ORDER BY source_date ASC, id ASC"
    elif sort == "random":
        order_clause = "ORDER BY RANDOM()"
    elif sort == "top":
        order_clause = "ORDER BY rating DESC, source_date DESC, id DESC"
    else:
        order_clause = "ORDER BY source_date DESC, id DESC"

    cursor.execute(f"""
        SELECT id, pin_id, file_id, file_extension, pinterest_url, original_url, source_date, rating, is_deleted, source_url
        FROM pins
        {where_clause}
        {order_clause}
        LIMIT ? OFFSET ?
    """, (*params, limit, offset))
    
    pins = []
    for row in cursor.fetchall():
        pins.append({
            "id": row["id"],
            "pin_id": row["pin_id"],
            "file_id": row["file_id"],
            "file_extension": row["file_extension"],
            "pinterest_url": row["pinterest_url"],
            "original_url": row["original_url"],
            "source_date": row["source_date"],
            "rating": row["rating"] or 0,
            "is_deleted": bool(row["is_deleted"]),
            "source_url": row["source_url"],
            "image_url": f"/images/{row['file_id']}.{row['file_extension']}"
        })
    
    conn.close()
    
    return {
        "pins": pins,
        "total": total,
        "offset": offset,
        "limit": limit,
        "sort": sort,
        "has_more": offset + len(pins) < total
    }


@app.get("/api/tags")
def get_tags():
    """
    The words the archive's descriptions hold, most common first.

    Only what a filter needs: the word and how many pins carry it. The gallery offers these
    in its filter box, so the list can never name a tag nobody has.
    """
    conn = get_db_connection()
    try:
        counts: dict[str, int] = {}
        for row in conn.execute("SELECT tags FROM pin_tags"):
            try:
                words = json.loads(row["tags"] or "[]")
            except ValueError:
                continue
            for word in words:
                counts[str(word)] = counts.get(str(word), 0) + 1
    finally:
        conn.close()

    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return {"tags": [{"tag": word, "count": count} for word, count in ordered]}


@app.get("/api/pins/sync")
def get_pins_for_sync():
    """
    Get list of all non-deleted Pinterest pin IDs for syncing to Pinterest favorites.

    Images saved from other sites are left out: they have no Pinterest pin to repin.
    
    Returns:
        Dictionary with pin_ids array and total count.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    
    cursor.execute("""
        SELECT pin_id
        FROM pins
        WHERE is_deleted = 0 AND source_url = ''
        ORDER BY source_date DESC, id DESC
    """)
    
    pin_ids = [row["pin_id"] for row in cursor.fetchall()]
    conn.close()
    
    return {
        "pin_ids": pin_ids,
        "total": len(pin_ids)
    }


@app.get("/api/pins/{pin_id}")
def get_pin(pin_id: str):
    """
    One pin with the tags it was described with.

    This is what the pin page shows on the left: the picture, its source, and the categories
    the background tagger filled in (`tags` is null until they arrive).

    Args:
        pin_id: the Pinterest pin id, or `web-<hash>` for an image saved from another site.

    Returns:
        The pin, its image URL and its tags.
        Raises:
        HTTPException: 404 when there is no such pin.
    """
    conn = get_db_connection()
    try:
        row = conn.execute(
            """
            SELECT id, pin_id, file_id, file_extension, pinterest_url, original_url,
                   source_date, rating, is_deleted, source_url
            FROM pins WHERE pin_id = ?
            """,
            (pin_id,),
        ).fetchone()

        if row is None:
            raise HTTPException(status_code=404, detail=f"Pin {pin_id} not found")

        return {
            "pin": {
                "id": row["id"],
                "pin_id": row["pin_id"],
                "file_id": row["file_id"],
                "file_extension": row["file_extension"],
                "pinterest_url": row["pinterest_url"],
                "original_url": row["original_url"],
                "source_date": row["source_date"],
                "rating": row["rating"] or 0,
                "is_deleted": bool(row["is_deleted"]),
                "source_url": row["source_url"],
                "image_url": f"/images/{row['file_id']}.{row['file_extension']}",
            },
            "tags": similar.tags_for(conn, row["file_id"]),
        }
    finally:
        conn.close()


@app.get("/api/pins/{pin_id}/similar")
def get_similar_pins(
    pin_id: str,
    response: Response,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
):
    """
    One page of the pins closest to this one: the faces first, then the description.

    The ranking is computed per request and never stored (`similar.py`); it covers the whole
    archive on every page, so the order cannot change while the pin page scrolls. Each phase
    it goes through is reported in `Server-Timing`, next to the app's own total, so `?perf=1`
    shows which one costs the request.

    Args:
        pin_id: the pin to find neighbours for.
        offset: how many neighbours to skip.
        limit: how many to return (max 100).

    Returns:
        Dictionary with the `similar` array, each entry carrying its own pin fields, its
        image URL, a `score`, why it matched (`why`), and `total`/`has_more` for the next page.

    Raises:
        HTTPException: 404 when there is no such pin.
    """
    started = time.perf_counter()
    conn = get_db_connection()
    try:
        file_id = similar.file_id_for(conn, pin_id)
        if file_id is None:
            raise HTTPException(status_code=404, detail=f"Pin {pin_id} not found")
        lookup = time.perf_counter() - started

        total, items = similar.similar(conn, file_id, offset, limit)
        body = {
            "pin_id": pin_id,
            "similar": items,
            "total": total,
            "offset": offset,
            "has_more": offset + len(items) < total,
        }
        response.headers["X-Similar-Timing"] = _timing_header(lookup)
        return body
    finally:
        conn.close()


def _timing_header(lookup: float) -> str:
    """
    The phases of the last ranking, as a `Server-Timing` value, in milliseconds.

    A response built here keeps its headers: the app's own total comes from the middleware,
    which sets the header on a plain response and would replace it on one of those.
    """
    phases = {"lookup": round(lookup * 1000, 1), **similar.timings()}
    return ", ".join(
        f"{name};dur={value}" for name, value in phases.items() if name != "whole"
    )


@app.post("/api/pins")
def add_pin(request: AddPinRequest, _: None = Depends(require_csrf)):
    """
    Add a new pin to the archive.

    Downloads the original image and saves it to the originals folder,
    then adds the pin metadata to the database.

    Args:
        request: AddPinRequest with pin_id and original_url.

    Returns:
        Dictionary with status and pin info.
    """
    conn = get_db_connection()
    try:
        result = add_pin_from_url(conn, request.pin_id, request.original_url)
    except AddPinError as error:
        status_code = 400 if error.reason == "invalid_url" else 500
        raise HTTPException(status_code=status_code, detail=error.detail or error.reason)
    finally:
        conn.close()

    response = {"status": result.status, "message": result.message}
    if result.status == "added":
        response["pin"] = {
            "pin_id": result.pin_id,
            "file_id": result.file_id,
            "file_extension": result.file_extension
        }
    return response


class AddWebPinRequest(BaseModel):
    """Request model for saving an image from any site (the extension's context menu)."""

    image_url: str
    page_url: str = ""


#: HTTP status for every way an image from another site can fail to save.
WEB_PIN_STATUS = {"invalid_url": 400, "not_an_image": 400, "image_unavailable": 502}


def _web_pin_response(result) -> dict:
    """What both ways of saving an image from another site answer with."""
    return {
        "status": result.status,
        "pin_id": result.pin_id,
        "file_id": result.file_id,
        "file_extension": result.file_extension,
        "message": result.message,
    }


@app.post("/api/pins/web")
def add_web_pin(request: AddWebPinRequest, _: None = Depends(require_csrf)):
    """
    Save an image from any website as a third-party pin.

    The extension sends the image the user right-clicked and the page it sits on. That page
    becomes the pin's `source_url`: the gallery shows it, and the Pinterest sync skips the
    pin, because there is no Pinterest pin behind it.

    Args:
        request: AddWebPinRequest with the image link and the page it was found on.

    Returns:
        Dictionary with status, pin_id, file_id, file_extension and message.
    """
    started = time.monotonic()
    # Says whether the request reached the app at all: without this line in the log, the
    # proxy answered and nothing was downloaded
    print(f"web pin: fetching {request.image_url[:200]!r} for {request.page_url[:200]!r}", flush=True)

    conn = get_db_connection()
    try:
        result = add_web_image(conn, request.image_url, request.page_url)
    except AddPinError as error:
        print(
            f"web pin: {error.reason} ({error.detail}) after {time.monotonic() - started:.1f}s"
            f" for {request.image_url[:200]!r}",
            flush=True,
        )
        raise HTTPException(status_code=WEB_PIN_STATUS[error.reason], detail=error.reason)
    finally:
        conn.close()

    print(
        f"web pin: {result.status} {result.pin_id} in {time.monotonic() - started:.1f}s"
        f" from {request.page_url[:200]!r}",
        flush=True,
    )
    return _web_pin_response(result)


@app.post("/api/pins/web/upload")
def add_web_pin_upload(
    payload: bytes = Body(..., description="The image file itself"),
    page_url: str = Header("", alias="X-PinSaver-Page-Url"),
    image_url: str = Header("", alias="X-PinSaver-Image-Url"),
    _: None = Depends(require_csrf),
):
    """
    Save an image the extension downloaded in its own browser.

    The context menu falls back to this when the archive cannot fetch the picture itself: a
    bot wall or a host on the user's own network answers the server with 403, while the
    browser already has the bytes. The two links arrive percent-encoded in headers, because
    a header cannot carry a URL as it is.

    Args:
        payload: The image bytes, as they came from the site.
        page_url: Encoded page the image was right-clicked on.
        image_url: Encoded link to the image itself, empty for a `data:` link.

    Returns:
        Dictionary with status, pin_id, file_id, file_extension and message.
    """
    conn = get_db_connection()
    try:
        result = add_web_image_bytes(conn, payload, unquote(image_url), unquote(page_url))
    except AddPinError as error:
        print(f"web pin upload: {error.reason} ({error.detail})", flush=True)
        raise HTTPException(status_code=WEB_PIN_STATUS[error.reason], detail=error.reason)
    finally:
        conn.close()

    print(f"web pin upload: {result.status} {result.pin_id} ({len(payload)} bytes)", flush=True)
    return _web_pin_response(result)


class ResolvePinRequest(BaseModel):
    """
    Request model for saving a pin by its link.

    The share target sends all three of its fields at once, and Pinterest fills whichever of
    them it likes with the link and the pin's title; the site's own "Save link" field only
    fills `url`.
    """

    url: str
    text: Optional[str] = None
    title: Optional[str] = None

    def shared_text(self) -> str:
        """Everything the client sent, `url` first: a real link field beats a caption."""
        return " ".join(part for part in (self.url, self.text, self.title) if part)


#: HTTP status for every way a link can fail to resolve.
LOOKUP_STATUS = {
    "not_a_pin_link": 400,
    "pin_not_found": 404,
    "pinterest_unavailable": 502,
    "image_unavailable": 502,
}


@app.post("/api/pins/resolve")
def resolve_pin_by_link(request: ResolvePinRequest, _: None = Depends(require_csrf)):
    """
    Save a pin by its Pinterest link.

    Does exactly what the phone's share sheet does: turn the link into a pin, download the
    image and add it through the shared code path.

    Args:
        request: ResolvePinRequest with the link the user pasted or shared; it may sit in any
            of the three share fields, next to the pin's title.

    Returns:
        Dictionary with status, pin_id, file_id, size and message.
    """
    shared = request.shared_text()
    try:
        pin_id = extract_pin_id(shared)
        pin = resolve_pin(pin_id)
    except PinLookupError as error:
        print(f"resolve: {error.reason} ({error.detail}) for {shared[:200]!r}", flush=True)
        raise HTTPException(status_code=LOOKUP_STATUS[error.reason], detail=error.reason)

    conn = get_db_connection()
    try:
        result = add_pin_from_url(conn, pin.pin_id, pin.image_url)
    except AddPinError as error:
        print(f"resolve: {error.reason} ({error.detail}) for pin {pin.pin_id}", flush=True)
        raise HTTPException(status_code=502, detail=error.reason)
    finally:
        conn.close()

    return {
        "status": result.status,
        "pin_id": result.pin_id,
        "file_id": result.file_id,
        "size": result.size,
        "message": result.message,
    }


class PinCheckItem(BaseModel):
    """Single pin item for batch check."""
    pin_id: str
    file_id: Optional[str] = None


class CheckPinsRequest(BaseModel):
    """Request model for checking multiple pins."""
    pins: list[PinCheckItem]


@app.post("/api/pins/check")
def check_pins_exist(request: CheckPinsRequest, _: None = Depends(require_csrf)):
    """
    Check which pins from a list already exist in the archive.
    Checks both pin_id and file_id - if either matches, pin is considered existing.
    
    Args:
        request: CheckPinsRequest with list of pins containing pin_id and file_id.
    
    Returns:
        Dictionary with existing pin IDs.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    
    existing = []
    for pin in request.pins:
        # Check by pin_id
        cursor.execute("SELECT 1 FROM pins WHERE pin_id = ?", (pin.pin_id,))
        if cursor.fetchone():
            existing.append(pin.pin_id)
            continue
        
        # Check by file_id
        if pin.file_id:
            cursor.execute("SELECT 1 FROM pins WHERE file_id = ?", (pin.file_id,))
            if cursor.fetchone():
                existing.append(pin.pin_id)
    
    conn.close()
    return {"existing": existing}


def delete_original_files(file_id: str) -> bool:
    """
    Remove every file the archive stored for an image.

    A converted HEIC leaves two: the JPEG the site serves and the HEIC it was made from,
    so the extension in the database does not name every file.

    Args:
        file_id: The 32-character file id shared by the copies.

    Returns:
        True when at least one file was removed.
    """
    originals_path = get_originals_path()
    if not originals_path.is_dir():
        return False

    deleted = False
    for candidate in originals_path.iterdir():
        if candidate.is_file() and candidate.stem == file_id:
            candidate.unlink()
            deleted = True
    return deleted


@app.delete("/api/pins/{pin_id}")
def delete_pin(
    pin_id: str,
    delete_file: bool = Query(False, description="Also delete the image file"),
    _: None = Depends(require_csrf)
):
    """
    Delete a pin from the archive.
    
    Args:
        pin_id: The Pinterest pin ID to delete.
        delete_file: If True, also delete the image file from originals folder.
    
    Returns:
        Dictionary with status and message.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    
    cursor.execute("SELECT file_id FROM pins WHERE pin_id = ?", (pin_id,))
    row = cursor.fetchone()
    
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail=f"Pin {pin_id} not found")
    
    file_id = row["file_id"]
    
    cursor.execute("DELETE FROM pins WHERE pin_id = ?", (pin_id,))

    # The image's own rows go with its last pin: two pins can share a file id, so the
    # description, the faces and their people only leave when nothing refers to them any
    # more. The jobs of the file go too - there is nothing left to describe.
    cursor.execute("SELECT 1 FROM pins WHERE file_id = ? LIMIT 1", (file_id,))
    if cursor.fetchone() is None:
        cursor.execute(
            "DELETE FROM face_person WHERE face_id IN (SELECT id FROM face WHERE file_id = ?)",
            (file_id,),
        )
        cursor.execute("DELETE FROM face WHERE file_id = ?", (file_id,))
        cursor.execute("DELETE FROM pin_tags WHERE file_id = ?", (file_id,))
        cursor.execute("DELETE FROM jobs WHERE file_id = ?", (file_id,))

    conn.commit()
    conn.close()
    
    file_deleted = delete_original_files(file_id) if delete_file else False
    
    return {
        "status": "deleted",
        "message": f"Pin {pin_id} deleted from archive",
        "file_deleted": file_deleted
    }


@app.get("/images/{filename}")
def get_image(filename: str):
    """
    Serve an image from the originals folder.

    Only a bare file name with an image extension is accepted: anything with a path
    separator (on Windows `\\` counts, and `%5c` reaches the handler as an ordinary
    character) would let a request read files outside `originals/`, and a stray database,
    note or backup that ended up in the folder is not a picture to hand out.

    The content type comes from the bytes, not from the extension: a file stored before
    2.7.3 may still be HEIC, which no Chromium browser can show, so it is converted to
    JPEG here. New pins are converted when they are saved (`archive.py`), and
    `convert_heic.py` fixes the files already on disk.

    Args:
        filename: The image filename (file_id.extension).

    Returns:
        The image file, as JPEG when it had to be converted.
    """
    originals_path = get_originals_path().resolve()
    file_path = (originals_path / filename).resolve()

    if Path(filename).name != filename or not file_path.is_relative_to(originals_path):
        raise HTTPException(status_code=404, detail="image not found")

    if not images.is_image_name(filename):
        raise HTTPException(status_code=404, detail="image not found")

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="image not found")

    with file_path.open("rb") as handle:
        head = handle.read(images.SNIFF_BYTES)

    detected = images.sniff(head)
    media_type = images.media_type(detected, filename)

    if detected in images.CONVERTED_FORMATS:
        try:
            converted = images.to_jpeg(file_path.read_bytes())
        except images.ImageConversionError:
            # The file exists and still downloads; serving it as it is beats a 404.
            pass
        else:
            return Response(content=converted, media_type="image/jpeg")

    return FileResponse(file_path, media_type=media_type)


@app.get("/favicon.ico")
def favicon() -> RedirectResponse:
    """
    Send the browser's conventional /favicon.ico to the SVG icon.

    Browsers ask for /favicon.ico by convention, and keep asking from their cache when the
    page already points at /static/favicon.svg.
    """
    return RedirectResponse("/static/favicon.svg")


@app.get("/manifest.webmanifest")
def manifest() -> FileResponse:
    """
    Web app manifest: the site installed as an app.

    An explicit route rather than a file under /static: `.webmanifest` is missing from some
    mimetype tables, and Chrome ignores a manifest served as text/plain.
    """
    return FileResponse(
        MANIFEST_PATH,
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"}
    )


@app.get("/health")
def health():
    """Health check endpoint used by the browser extension and uptime checks."""
    return {"status": "ok"}


@app.get("/api/version")
def version():
    """
    Version, commit and repository links of the running checkout.

    Shown as a badge in the site header and on the extension options page.
    """
    return build_info()


#: Page-load measurements posted by the site opened with `?perf=1`: one JSON line per page
#: view. Rotated in place once it grows past the limit, so a forgotten measurement cannot
#: fill the archive directory.
PERF_LOG_NAME = "perf.jsonl"
PERF_LOG_LIMIT = 4 * 1024 * 1024
PERF_RECORD_LIMIT = 512 * 1024


@app.post("/api/perf", dependencies=[Depends(require_csrf)])
def post_perf(payload: dict = Body(...)):
    """
    Append one page-load measurement to `perf.jsonl` in the archive directory.

    The record holds the browser's own timings for the page and for every image and API call
    it made, each with the `Server-Timing` header that answer carried: both sides of one load
    sit in the same line, so nothing has to be matched by clock. In the container the file
    lands in the mounted data directory, next to the database. Only a site opened with
    `?perf=1` sends anything; `tools/perf_report.py` reads the file.
    """
    line = json.dumps({"at": int(time.time()), "page": payload}, ensure_ascii=False) + "\n"
    if len(line) > PERF_RECORD_LIMIT:
        raise HTTPException(status_code=413, detail="measurement too large")

    path = get_base_path() / PERF_LOG_NAME
    if path.exists() and path.stat().st_size > PERF_LOG_LIMIT:
        path.replace(path.with_name(PERF_LOG_NAME + ".old"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
    return {"status": "ok"}


#: Copy for every outcome the share page can show. The keys are the `status` and `error`
#: parameters the service worker puts into the URL.
SHARE_STATES = {
    "not_a_pin_link": (
        "Not a pin link",
        "Share a pin link, long or short: https://www.pinterest.com/pin/<id>/ or "
        "https://pin.it/AbCdEf."
    ),
    "pin_not_found": ("Pin not found", "Pinterest does not serve this pin anymore."),
    "pinterest_unavailable": ("Pinterest is not answering", "Try again in a minute."),
    "image_unavailable": ("Image unavailable", "Pinterest did not return an image for this pin."),
    "not_an_image": ("Not an image", "PinSaver cannot store this file. Try another picture."),
    "invalid_url": ("Nothing to save", "The share did not contain a picture."),
    "empty": ("Nothing to save", "The share did not contain a link or a picture."),
    "sw": ("The app has not updated", "Close and reopen the app, then share again."),
}
SHARE_START = ("PinSaver", "Share a pin from Pinterest to save it.")
SHARE_UNKNOWN_ERROR = ("Something went wrong", "Try sharing the pin again.")
SIZE_LABELS = {"local": "already on disk"}


def clean_parameter(value: Optional[str], limit: int = 64) -> str:
    """Flatten a URL parameter: no newlines, no walls of text, safe to put into the page."""
    return " ".join((value or "").split())[:limit]


def share_text(params: Mapping[str, str]) -> tuple[str, str]:
    """Heading and message for the share page, from the URL parameters alone."""
    status = clean_parameter(params.get("status"))
    error = clean_parameter(params.get("error"))
    pin = clean_parameter(params.get("pin"), 32)
    size = clean_parameter(params.get("size"), 16)

    if status == "added":
        label = SIZE_LABELS.get(size, size)
        suffix = f" ({label})" if label else ""
        return "Saved", f"Pin {pin} saved{suffix}."
    if status == "exists":
        return "Already in the archive", "Rating is now one higher."
    if status == "uploaded":
        return "Saved", f"Image {pin} saved to the archive."
    if status == "restored":
        return "Restored", f"Pin {pin} was deleted from Pinterest and is back in the archive."
    if error:
        return SHARE_STATES.get(error, SHARE_UNKNOWN_ERROR)
    return SHARE_START


def render_share_page(params: Mapping[str, str]) -> str:
    """
    Fill the share page template from the URL parameters.

    Every value is escaped: anyone who knows the URL can open this page with any parameters,
    and it has to stay a page that only displays text.
    """
    heading, message = share_text(params)
    html = (STATIC_PATH / "share.html").read_text(encoding="utf-8")
    return html.replace("{{heading}}", escape(heading)).replace("{{message}}", escape(message))


@app.get("/share", response_class=HTMLResponse)
def share_result(request: Request):
    """
    The share outcome page.

    Everything it shows comes from the URL, so it can be reloaded or forged without any
    effect; only the service worker produces those parameters (see `POST /share`).
    """
    return HTMLResponse(
        render_share_page(request.query_params),
        headers={"Cache-Control": "no-store"}
    )


@app.post("/share")
def share_fallback() -> RedirectResponse:
    """
    Safety net for an install whose service worker is not active yet.

    The body is never read: only the worker turns a share into an archive entry, so a plain
    POST says so and sends the browser to the outcome page.
    """
    return RedirectResponse("/share?error=sw", status_code=303)


@app.get("/sw.js")
def service_worker() -> FileResponse:
    """
    Service worker served from the root.

    An explicit route rather than `/static/sw.js`: a worker under `/static/` could only
    control `/static/`, while the share target posts to `/share`.
    """
    return FileResponse(
        STATIC_PATH / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"}
    )


@app.get("/", response_class=HTMLResponse)
def index():
    """Serve the main HTML page with cache-busted static asset URLs."""
    return HTMLResponse(render_static_page("index.html"), headers={"Cache-Control": "no-cache"})


def render_static_page(name: str) -> str:
    """Read a page from static/ and version the CSS and JS links it pulls in."""
    html = (STATIC_PATH / name).read_text(encoding="utf-8")
    return VERSIONED_ASSET_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}?v={build_info()['version']}{match.group(1)}",
        html
    )


# --------------------------------------------------------------------------- maintenance
# The maintenance page: reachable on the admin listener only (see require_local), so it can
# hand out the archive without an account of its own. Every route below takes that guard;
# the mutating one takes require_csrf as well, like every other mutating route.

#: Backups are served by bare file name only: a separator (on Windows `\` counts, and `%5c`
#: reaches the handler as an ordinary character) would read files outside backups/.
BACKUP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.zip$")

#: Only one incremental backup at a time: each one reads the database and every image that
#: changed, and two at once would put the same images into two archives and race on the
#: state file that says what the next backup should contain.
BACKUP_LOCK = threading.Lock()


@app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(require_local)])
def admin_page():
    """The maintenance page: archive totals, backups, download links."""
    return HTMLResponse(render_static_page("admin.html"), headers={"Cache-Control": "no-store"})


@app.get("/api/admin/state", dependencies=[Depends(require_local)])
def admin_state():
    """
    What the maintenance page shows on load: archive totals and backup state.

    Sizes are read from disk on every call, so the page never shows a stale estimate.
    """
    paths = backup.get_paths()

    # A fresh install has no database yet: the page then shows zeroes instead of an error.
    total = deleted = 0
    if paths.db_path.exists():
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS total, COALESCE(SUM(is_deleted), 0) AS deleted FROM pins"
            ).fetchone()
            total, deleted = row["total"], row["deleted"]
        finally:
            conn.close()

    originals = backup.originals_stats(paths.originals_path)
    backups = backup.list_backups(paths)

    return {
        "admin_port": ADMIN_PORT,
        "database": {
            "path": str(paths.db_path),
            "bytes": paths.db_path.stat().st_size if paths.db_path.exists() else 0,
        },
        "originals": {
            "path": str(paths.originals_path),
            "files": originals["files"],
            "bytes": originals["bytes"],
        },
        "pins": {
            "total": total,
            "active": total - deleted,
            "deleted": deleted,
        },
        "backups": {
            "path": str(paths.output_dir),
            "count": len(backups),
            "bytes": sum(item["bytes"] for item in backups),
            "last_backup_utc": backup.last_backup_utc(paths),
        },
    }


@app.get("/api/admin/backups", dependencies=[Depends(require_local)])
def admin_backups():
    """Every backup zip in backups/, newest first."""
    return {"backups": backup.list_backups()}


@app.get("/api/admin/backups/{name}", dependencies=[Depends(require_local)])
def admin_download_backup(name: str):
    """
    Download one stored backup.

    Args:
        name: File name of a zip inside backups/, without any path.
    """
    output_dir = backup.get_paths().output_dir.resolve()
    file_path = (output_dir / name).resolve()

    if not BACKUP_NAME_RE.match(name) or not file_path.is_relative_to(output_dir):
        raise HTTPException(status_code=404, detail="backup not found")

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="backup not found")

    return FileResponse(file_path, media_type="application/zip", filename=name)


@app.get("/api/admin/backup/full", dependencies=[Depends(require_local)])
def admin_full_backup() -> StreamingResponse:
    """
    Download the whole archive: a database snapshot plus every original image.

    Built on the fly and streamed, so it needs no disk space and no waiting: the browser
    starts saving as soon as the first bytes are ready, however large the archive is.
    """
    filename = backup.build_full_backup_name(backup.utc_now())
    return StreamingResponse(
        backup.iter_full_backup_zip(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        }
    )


@app.post("/api/admin/backup", dependencies=[Depends(require_local)])
def admin_run_backup(_: None = Depends(require_csrf)):
    """
    Run the incremental backup (the same work as `python src/backup.py`).

    Returns:
        Dictionary describing the archive just written: name, size, creation time, how many
        images it contains and when the previous backup was taken.
    """
    if not BACKUP_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="a backup is already running")

    try:
        result = backup.run_backup()
    finally:
        BACKUP_LOCK.release()

    return {"status": "skipped" if result["skipped"] else "created", "backup": result}


def start_tag_worker() -> None:
    """
    Start the background tagger next to the server, unless `PINSAVER_JOBS=0`.

    One daemon thread: the queue lives in SQLite, so it survives a restart and the tests
    drive it directly without a thread touching their temporary database.
    """
    if os.getenv("PINSAVER_JOBS", "1") == "0":
        return

    # A switch that cannot work here is said once, at start, not on every saved pin
    if faces.enabled() and not faces.available():
        print(
            "PinSaver: PINSAVER_FACES=1 but the detector did not load; faces are off "
            f"(needs `pip install --no-deps {faces.PACKAGES}`)",
            flush=True,
        )

    threading.Thread(target=_tag_worker_loop, name="tag-worker", daemon=True).start()


def _tag_worker_loop() -> None:
    """
    Describe and scan queued images until the process stops.

    A locked or missing database must not kill the worker, so every failure only means the
    next poll finds nothing; a file that keeps failing is given up by `describe.run_one`.
    Once the queue is empty, the same thread re-downloads the images stored as small
    Pinterest copies, a batch per poll (`integrity.run_upgrades`).
    """
    while True:
        worked = 0
        try:
            conn = describe.open_connection()
            try:
                worked = describe.run_worker(conn, limit=10)
                if not worked:
                    worked = integrity.run_upgrades(conn)
            finally:
                conn.close()
        except Exception:
            worked = 0

        if not worked:
            time.sleep(TAG_WORKER_IDLE_SECONDS)


def _bind(host: str, port: int):
    """Bind a listening socket ourselves, so one uvicorn server can serve both ports."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    return sock


def run_servers() -> None:
    """
    Serve the site and, when it is enabled, the maintenance page on a second socket.

    One process, one app, one lifespan: the admin listener does not duplicate any state, it
    only marks the requests that arrive on it as local (`is_local_admin`).
    """
    import uvicorn

    # The database of a working copy predates this release: the migration (the new
    # `source_url` column) has to run before the first request reads a pin.
    init_db()

    # Before the first request: a pin the models never saw is queued, faces get their people.
    # It reads the tables only, so a broken archive cannot keep the site from starting.
    try:
        conn = describe.open_connection()
        try:
            integrity.check(conn)
        finally:
            conn.close()
    except Exception as error:
        print(f"PinSaver: integrity check failed: {error}", flush=True)

    # Tags and faces are filled in the background, so saving a pin never waits for a model
    start_tag_worker()

    sockets = [_bind(HOST, PORT)]
    if ADMIN_PORT and ADMIN_PORT != PORT:
        sockets.append(_bind(ADMIN_HOST, ADMIN_PORT))

    bound = [sock.getsockname()[:2] for sock in sockets]
    message = f"PinSaver: http://{bound[0][0]}:{bound[0][1]}"
    if len(bound) > 1:
        message += f" (maintenance: http://{bound[1][0]}:{bound[1][1]})"
    print(message, flush=True)

    try:
        uvicorn.Server(uvicorn.Config(app)).run(sockets=sockets)
    finally:
        for sock in sockets:
            sock.close()


if __name__ == "__main__":
    run_servers()
