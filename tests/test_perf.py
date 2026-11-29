"""
POST /api/perf: the page-load measurements behind `?perf=1`, and the header that feeds them.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import server

CSRF = {"X-PinSaver-Request": "1"}


def test_measurement_is_appended_to_the_log(client, data_dir: Path) -> None:
    page = {"nav": {"ttfb": 12}, "resources": [{"kind": "img", "srv": [3.5]}]}

    assert client.post("/api/perf", json=page, headers=CSRF).status_code == 200

    lines = (data_dir / server.PERF_LOG_NAME).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["page"] == page


def test_measurement_needs_the_csrf_header(client, data_dir: Path) -> None:
    assert client.post("/api/perf", json={"resources": []}).status_code == 403
    assert not (data_dir / server.PERF_LOG_NAME).exists()


def test_log_rotates_instead_of_growing(client, data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "PERF_LOG_LIMIT", 1)

    for _ in range(2):
        client.post("/api/perf", json={"resources": []}, headers=CSRF)

    assert (data_dir / f"{server.PERF_LOG_NAME}.old").exists()


def test_every_answer_carries_the_server_timing(client) -> None:
    header = client.get("/health").headers["Server-Timing"]

    assert header.startswith("app;dur=")
    assert float(header.removeprefix("app;dur=")) >= 0
