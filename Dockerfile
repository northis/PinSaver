# PinSaver in a container: the site on 0.0.0.0:8000.
# The archive (database, originals, backups) is not baked in - docker-compose.yml mounts it.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    PINSAVER_ADMIN_HOST=0.0.0.0 \
    PINSAVER_ADMIN_PORT=8001 \
    PINSAVER_DATA_DIR=/data

WORKDIR /app

# Runtime dependencies only: Playwright and BeautifulSoup live in
# src/requirements-tools.txt and belong to the host scripts, never to the image.
# Pillow and pillow-heif are runtime now: HEIC originals are converted to JPEG
# (src/images.py), and pillow-heif carries libheif in its own manylinux wheel.
# numpy and fastembed have no wheel for the Python that the floating tag moved to, so the
# base image is pinned by version and not by `slim` alone (see AGENTS.md).
COPY src/requirements.txt ./
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt

# Faces (src/faces.py): detected in the same pass that describes a saved pin, so the
# detector lives in the image. InsightFace's sdist builds a Cython extension for a 3D face
# module this code never imports, and that build wants g++, so the package is never installed:
# the wheels come from the `PACKAGES` line of src/faces.py, and the library itself is copied
# as plain sources from its tarball. The models are not baked in either: they download into
# the archive's models/ on the first save.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
COPY src/faces.py /tmp/faces.py
COPY tools/strip_onnx_graph.py /tmp/strip_onnx_graph.py
COPY tools/mini_skimage_transform.py /tmp/mini_skimage_transform.py
ARG INSIGHTFACE=0.7.3
RUN packages=$(tr -d '\r' < /tmp/faces.py | grep -m1 'PACKAGES = "' \
        | sed -e 's/^PACKAGES = "//' | sed 's/"$//' | tr ' ' '\n') \
    && echo "face packages: [$(echo $packages)]" \
    && ! echo "$packages" | grep -q insightface \
    && echo "$packages" > /tmp/packages.txt \
    && python -m pip install --no-deps --no-cache-dir -r /tmp/packages.txt
RUN python -c "import urllib.request; urllib.request.urlretrieve('https://files.pythonhosted.org/packages/0b/8d/0f4af90999ca96cf8cb846eb5ae27c5ef5b390f9c090dd19e4fa76364c13/insightface-$INSIGHTFACE.tar.gz', '/tmp/insightface.tar.gz')" \
    && mkdir -p /tmp/insightface \
    && tar xzf /tmp/insightface.tar.gz -C /tmp/insightface --strip-components=1 \
    && rm -rf /tmp/insightface.tar.gz
# Copied, not installed: its setup.py builds the extension and its console script is unused.
# Every import of onnx, scikit-image and albumentations in the library sits in code the
# detector never runs (`insightface/__init__.py` re-exports the model zoo, the utils and the
# mask renderer; a few model-zoo and utils modules import onnx or skimage for 3D/mask
# helpers). So the re-exporting `__init__`s are emptied, the detector is imported by name,
# and the library's own `import` lines for those packages are dropped. The packages
# themselves stay installed; only the imports go.
RUN site=$(python -c "import sysconfig; print(sysconfig.get_paths()['purelib'])") \
    && cp -r /tmp/insightface/insightface "$site/insightface" \
    && printf '__version__ = "0.7.3"\n' > "$site/insightface/__init__.py" \
    && : > "$site/insightface/app/__init__.py" \
    && printf 'from .model_zoo import get_model\n' > "$site/insightface/model_zoo/__init__.py" \
    && sed -i \
        -e '/^from \.storage import download, ensure_available, download_onnx$/d' \
        -e '/^from \.filesystem import get_model_dir$/d' \
        -e '/^from \.filesystem import makedirs, try_import_dali$/d' \
        "$site/insightface/utils/__init__.py" \
    && printf 'from .storage import ensure_available\nfrom .constant import *\n' \
        >> "$site/insightface/utils/__init__.py" \
    && sed -i \
        -e '/^import onnx$/d' \
        -e '/^from onnx import/d' \
        -e '/^from albumentations/d' \
        -e '/^from \.inswapper import INSwapper$/d' \
        -e '/^from \.\.utils import download_onnx$/d' \
        "$site"/insightface/model_zoo/*.py "$site"/insightface/utils/*.py \
    && python /tmp/mini_skimage_transform.py "$site/insightface" \
    && python /tmp/strip_onnx_graph.py "$site/insightface" \
    && python -c "from insightface.app.face_analysis import FaceAnalysis; import onnxruntime, cv2; print('faces ready', onnxruntime.__version__)" \
    && rm -rf /tmp/insightface /tmp/faces.py /tmp/strip_onnx_graph.py /tmp/mini_skimage_transform.py

COPY . .

# Build metadata: declared after the dependency layer so a new commit does not invalidate
# the pip layer. deploy/windows/update.ps1 passes these as --build-arg; when they are empty
# - a plain `docker compose up -d --build` after `git pull` - the commit is read from the
# trimmed .git that COPY brings in (see .dockerignore and src/buildinfo.py).
ARG PINSAVER_COMMIT=""
ARG PINSAVER_COMMIT_DATE=""
ARG PINSAVER_VERSION=""
ARG PINSAVER_CREATED=""
# Every value src/buildinfo.py can read must reach it as ENV: an ARG alone lives only in the
# build steps, and the image has no git to fall back on (the badge would show __version__).
ENV PINSAVER_COMMIT=${PINSAVER_COMMIT} \
    PINSAVER_COMMIT_DATE=${PINSAVER_COMMIT_DATE} \
    PINSAVER_VERSION=${PINSAVER_VERSION}
LABEL org.opencontainers.image.source="https://github.com/northis/PinSaver" \
      org.opencontainers.image.revision="${PINSAVER_COMMIT}" \
      org.opencontainers.image.version="${PINSAVER_VERSION}" \
      org.opencontainers.image.created="${PINSAVER_CREATED}"

# Mount point used by docker-compose.yml: the archive lives on the host.
RUN mkdir -p /data

# 8000 - site. 8001 - maintenance page (the admin listener; published on local addresses only).
EXPOSE 8000 8001

# Liveness probe (GET /api/version): every 5 minutes, it is only for docker ps status.
HEALTHCHECK --interval=5m --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/version', timeout=3)"

CMD ["python", "src/server.py"]
