"""
The version comes from the release tag; `__version__` is only the fallback.
"""
from __future__ import annotations

import buildinfo


def test_build_argument_wins(monkeypatch) -> None:
    monkeypatch.setenv("PINSAVER_VERSION", "2.17.0")

    info = buildinfo.build_info()

    assert (info["version"], info["tag"]) == ("2.17.0", "v2.17.0")


def test_without_a_tag_it_falls_back_to_the_constant(monkeypatch) -> None:
    monkeypatch.delenv("PINSAVER_VERSION", raising=False)
    monkeypatch.setattr(buildinfo, "git", lambda *args: None)  # a copy of the code, no tags

    assert buildinfo.release_tag() == f"v{buildinfo.__version__}"
