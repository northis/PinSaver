# AGENTS.md — PinSaver

PinSaver is a personal Pinterest archive: a FastAPI + SQLite server that serves a vanilla-JS web UI
(masonry gallery, carousel, delete) plus a Chrome MV3 extension that saves pins from Pinterest,
marks already-archived pins in favorites and pushes the archive back to Pinterest.

## Layout

| Path | What is there |
| --- | --- |
| `src/` | FastAPI server and hand-run scripts (`server.py`, `models.py`, `archive.py`, `images.py`, `pinterest.py`, `importer.py`, `updateDelete.py`, `backup.py`, `convert_heic.py`, `buildinfo.py`, plus the tag pipeline `vision.py`, `embedder.py`, `embeds.py`, `faces.py`, `describe.py`, `integrity.py`, `similar.py`) |
| `src/static/` | web UI served as-is, no build step (HTML/CSS/JS, PWA manifest, icons, service worker, maintenance page `admin.*`) |
| `extension/` | Chrome MV3 extension (content script, service worker, options page, icons) |
| `tools/` | scripts run by hand whose output is committed (`make_extension_icons.py`, `make_pwa_icons.py`, `bump_version.py`) |
| `tests/` | offline pytest suite (`PINSAVER_DATA_DIR` points it at a temporary directory) |
| `Dockerfile`, `docker-compose.yml` | the image (runtime only) and how it runs: the archive is bind-mounted |
| `deploy/` | host-side update script (`windows/update.ps1`) and the sitehub fragment (`sitehub/pinsaver.yml`) |
| `data/` | the archive: `pinterest_archive.db`, `originals/`, `backups/`, `perf.jsonl` — never
  committed; it is the directory the container mounts as `/data` |

## Commands

```bash
python -m pip install -r src/requirements.txt -r src/requirements-tools.txt   # server + host tools
python -m pip install -r src/requirements-dev.txt                             # pytest
python src/models.py                            # create the database and originals/
python src/server.py                            # site on HOST:PORT from .env (default 0.0.0.0:8000)
python src/backup.py                            # incremental backup into backups/
python src/updateDelete.py                      # mark pins deleted from Pinterest (needs chromium)
python src/importer.py                          # rebuild the database from a Pinterest HTML export
python src/migrate_duplicates.py                # merge duplicates by file_id
python src/migrate_data_dir.py                  # move the archive from the repo root into data/
python src/convert_heic.py                      # convert stored HEIC originals to JPEG
python src/repair_images.py                     # re-download originals missing from originals/
python src/describe.py                          # queue every image that has no tags yet (--status, --run, --retry)
python tools/bump_version.py X.Y.Z              # bump the version everywhere
python tools/bump_version.py --check            # verify every copy of the version matches
python tools/make_extension_icons.py            # regenerate extension PNGs from extension/icon.svg
python tools/make_pwa_icons.py                  # regenerate the PWA icons from the header emoji
python -m pytest -q                             # the offline test suite
docker compose up -d --build                    # build and run the site in a container
docker compose ps                               # healthy means the healthcheck passed
powershell -ExecutionPolicy Bypass -File deploy\windows\update.ps1   # host-side update with rollback
```

`requirements.txt` is the runtime (the container installs exactly that); `requirements-tools.txt` adds
what only the host scripts and `tools/` need, so the image never pulls Playwright.

Tests are offline — no Docker, no network, no real archive: `PINSAVER_DATA_DIR` points every path at a
temporary directory. There is no CI, so also run `node --check` on the JS files you touch.

## Versioning

- The version **is** the release tag: the shared workflow in `northis/.github` bumps `pyproject.toml`
  if there is one, tags the default branch and edits no file of ours, so `buildinfo.release_tag()`
  reports `PINSAVER_VERSION` (the build argument `update.ps1` passes, because the image has no git),
  else the exact tag at HEAD. `__version__` in `src/buildinfo.py` is only the fallback for a copy of
  the code without git and without that argument; `tools/bump_version.py X.Y.Z` still writes it
  together with `extension/manifest.json` (Chrome needs a version of its own), and `--check` fails
  when those two drift apart. The badge shows the tag, never the file.
- Do not bump or tag by hand: CI releases on push to the default branch (see Releases below).
- `src/buildinfo.py` resolves version, commit, commit date, dirty state and repository URLs, with
  `PINSAVER_COMMIT`, `PINSAVER_COMMIT_DATE` and `PINSAVER_REPO_URL` as environment overrides and a
  `.git`-reading fallback for checkouts without git.
- `GET /api/version` exposes that dict; the site header (`app.js`) and the extension options page
  (`options.js`) render it as `vX.Y.Z` (release tag link) and short commit (commit link), with `*`
  when the working copy has uncommitted changes. The extension takes its version from the manifest and
  the commit from the server, so the badge is never stale.
- The extension icons are generated from `extension/icon.svg` by `tools/make_extension_icons.py`
  (Chrome does not accept SVG icons); never edit the PNGs by hand.
- The PWA icons in `src/static/icons/` and `src/static/favicon.svg` are the header emoji (📌),
  rendered by `tools/make_pwa_icons.py`; never edit those PNGs by hand either. The manifest is an
  explicit route at the root (`/manifest.webmanifest`, served as `application/manifest+json`),
  because `.webmanifest` is missing from some mimetype tables, and `/favicon.ico` redirects to
  `/static/favicon.svg`.

## Deployment

- The site runs in a container **on the owner's PC**, next to the archive; sitehub (Traefik on the
  Ubuntu host) reaches it over the SoftEther VPN at `${PINSAVER_BIND_ADDR}` (default `10.77.77.21`),
  and Cloudflare Access is the only gate in front of it. Nothing inside the app authenticates.
- The maintenance page is a **second listener of the same process** (`PINSAVER_ADMIN_HOST` /
  `PINSAVER_ADMIN_PORT`, default `127.0.0.1:8001`; `0` disables it, and it must differ from `PORT`).
  It reads the database and hands out the whole archive, so every admin route takes
  `Depends(require_local)`: the guard compares the port of the socket that accepted the request
  (`scope["server"]`) — never a header — and answers 404 everywhere else. It is published on local
  addresses only (`PINSAVER_ADMIN_BIND_ADDR`, default `127.0.0.1`), never on the site's VPN address.
- **Exactly three paths are public** — `/manifest.webmanifest`, `/static/favicon.svg` and
  `/static/icons/*` — in two independent layers: a Bypass policy in Cloudflare Access and the
  `pinsaver-pwa` router in sitehub (`deploy/sitehub/pinsaver.yml`). Google's WebAPK builder fetches
  them without a session; without them Android cannot install the app. Everything else, including
  `/api/*`, `/images/*` and `/share`, stays behind the JWT check.
- The archive is never baked into the image: `docker-compose.yml` mounts the archive directory `data/`
  as `/data` and the image sets `PINSAVER_DATA_DIR=/data`. The container has no git and no `docker.sock`; the
  commit it reports comes from `.git/HEAD` and `refs/`, which `.dockerignore` keeps in the build
  context, or from the `PINSAVER_COMMIT` build arg that `update.ps1` passes.
- Mutating endpoints require `X-PinSaver-Request: 1` and reject foreign `http(s)` origins. Any new
  mutating route must take `Depends(require_csrf)`, and every client must send the header
  (`background.js` for the extension, `app.js` for the site, `admin.js` for the maintenance page,
  the service worker for the share flow).
- `GET /share` renders from the URL parameters only and must never read the database or write:
  anyone can open it with any parameters. Saving happens in `POST /api/pins/resolve`.
- `src/static/sw.js` intercepts exactly one request (`POST /share`) and caches nothing; it is served
  from the root by an explicit route so it can control `/share`. Keep it that way: the old
  `/static/sw.js` registration is unregistered and its caches dropped by `app.js`.
- `src/pinterest.py` resolves a link anonymously (no cookies). Its parser is a pure function and
  `tests/fixtures/pin_page.html` drives it: refresh the fixture with
  `python tools/resolve_pin.py <pin link> --save-fixture` when Pinterest changes its markup.
- Tags, faces and "similar pins" live in **their own tables** (`pin_tags`, `face`, `face_person`,
  `jobs`), never in `pins`: `init_db` creates them with `IF NOT EXISTS`, so an older server keeps
  reading `pins` while they fill. `pin_tags` is keyed by `file_id`, not by a pin, so two pins with
  the same image are described once.
- Saving a pin only **queues** the description (`describe.enqueue`): the background thread in
  `server.py` calls `describe.run_queue`, the same code `src/describe.py --run` calls. `PINSAVER_JOBS=0`
  disables the thread (the tests do that). A pin must never fail or wait because the vision model is
  slow, missing or the key is empty.
- A value the vision model invents never reaches the archive: `vision.normalize` keeps only the
  allowed values and turns everything else into `''`/`0`.
- The tag pipeline is optional all the way down: no key → no tags; no `fastembed` → no embeddings;
  no `PINSAVER_FACES=1` or no InsightFace → no faces. Each step degrades to the next-best ranking,
  and none of them may break a save.
- Faces are detected **before** the vision call in `describe.describe_file`, so a model that is
  down never costs a face. InsightFace is in the image (`Dockerfile` installs it `--no-deps` from
  `faces.PACKAGES`, so a version lives in one place); its models download into `data/models` on
  first use, never into the image. A saved pin's faces join the people at once
  (`faces.Clusterer`), the whole archive is re-grouped by the start-up check.
- `src/integrity.py` runs at start, before the site answers: a pin missing from `pin_tags` is
  queued as a `describe` job, a pin with no faces as a `faces` job, and a face with no person is
  grouped. Nothing else is stored — the ranking is computed per request — so there is no ranking
  to rebuild. A failure there is logged and the site still starts.
- "Similar pins" (`src/similar.py`) compares the archive as matrices (`embeds.py`): faces first
  (the best face pair, so a group picture counts), then the embedding, then exact categories. The
  order is computed per request over the whole archive, and the pin page pages through it by
  `offset`, so it never reshuffles between two pages.

## Conventions

- Python 3.10+; modules in `src/` are not a package and import each other by bare name
  (`from models import ...`), so scripts are started as `python src/<script>.py`.
- The image is pinned to `python:3.12-slim` on purpose: numpy and fastembed ship manylinux
  wheels for 3.12, and the floating `python:slim` tag runs ahead of them (3.15 tried to build
  numpy from source with no compiler). Bump the pin only when every wheel exists for the new
  version.
- Frontend is vanilla JS/CSS/HTML with no bundler and no npm; `src/static/` is served as-is and CSS/JS
  URLs are cache-busted with `?v=<version>` by the `/` route in `server.py`.
- New API routes go into `src/server.py` with a docstring, and the README API table gets a row.
- The gallery's filter lives in the URL (`?tag=<word>`), like its sort: the page never keeps
  filter state of its own that a reload would lose, and the pin page's free words are the way
  into it. One tag at a time; `/api/pins` filters on it and `/api/tags` lists the words.
- Deleting a pin removes the image's rows (`pin_tags`, `face`, `face_person`, `jobs`) only
  with its **last** pin: two pins share one file id, and the description is keyed by it.
- `src/images.py` decides what a downloaded image is stored as: the format comes from the bytes, never
  from the extension of the link, and every picture is stored as JPEG at `JPEG_QUALITY` (95) with the
  original kept next to it and no resizing — HEIC because no browser shows it, PNG/WebP/AVIF for one
  format across the archive (`JPEG_TARGET_FORMATS`); GIF is left alone, a JPEG would flatten it.
  `convert_heic.py` applies the same rule to the whole existing archive (its name is history:
  `update.ps1` calls it). `original_url` is never rewritten.
- The archive keeps the largest copy Pinterest has. `pinterest.parse_pin_page` only learns the file id
  from the page (its `og:image` is a 736x thumbnail chosen for the layout) and hands back an
  `/originals/` URL; `archive.candidates` then tries `originals`, `1200x`, `736x`, `564x`, `474x`,
  `236x`, in that order, and never the URL a page or the extension sent. Pinterest serves almost no
  `originals` any more, so `1200x` is what a picture really comes from; `pins.size` records which copy
  is stored (`orig`, `1200x`…; `web` for another site; empty means a row from before the column, and
  its `original_url` says). A file smaller than `DEFAULT_SIZE` (736x) is downloaded again — on a repeat
  save, by the background worker (`integrity.run_upgrades`, once the tag queue is empty) and by
  `repair_images.py` — and replaced only when a bigger copy exists. Only a row with a
  `pinterest_url` is ever asked for: an image from another site has no file on i.pinimg.com, and
  its file id would hand back a stranger's picture (`archive.is_pinterest_pin`). `--originals-only`
  skips a row whose link is already an `/originals/` one — nothing bigger exists.
- A non-empty `pins.source_url` marks an image saved from another site (the extension's context menu,
  `POST /api/pins/web` for a link the archive downloads, `POST /api/pins/web/upload` for bytes the
  browser already has, `archive.add_web_image` / `add_web_image_bytes`). Everything that assumes a
  Pinterest pin must skip those rows: `GET /api/pins/sync` (the repin list) and `updateDelete.py`
  already filter on `source_url = ''`; keep it that way, or such a pin gets "repinned" with an id
  Pinterest never issued.
- The extension talks to the server only through `background.js` (`API_REQUEST` messages) to bypass
  Chrome Private Network Access; `server.py` answers Pinterest origins with CORS/PNA headers. A
  message carries only `path` and fetch `options`: `content.js` never knows the server address,
  while `background.js` holds `serverUrl`, matches the exact `${method} ${path}` pairs of its
  allowlist and checks the host permission granted at runtime. The archive address is granted per
  origin and stored nowhere in the repository; `server.py` needs no changes for it.
- README is Russian; code, comments and docstrings are English.

## Data safety

- The working copy **is** production: never run `git reset`, `git clean`, `git stash` or
  `git checkout` here unless the user explicitly asks.
- Never commit `data/` (the archive), `testPages/` or `.env`.
- `data/pinterest_archive.db` is a live SQLite file next to the running server: don't rewrite or delete
  it from scripts, and run `python src/backup.py` before risky operations.
- The server has no authentication and binds `0.0.0.0` by default — keep it on a trusted network and
  never expose it to the internet.

## Releases

Do not edit versions or tags: CI releases on push to the default branch. When
work is finished, write `RELEASE_NOTES.md` (3-6 user-facing bullets), commit and
push without asking; the release uses the file as its body and deletes it.
