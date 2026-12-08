"""
The version comes from the release tag; `__version__` is only the fallback.
"""
from __future__ import annotations

import re
from pathlib import Path

import buildinfo

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_build_argument_wins(monkeypatch) -> None:
    monkeypatch.setenv("PINSAVER_VERSION", "2.17.0")

    info = buildinfo.build_info()

    assert (info["version"], info["tag"]) == ("2.17.0", "v2.17.0")


def test_without_a_tag_it_falls_back_to_the_constant(monkeypatch) -> None:
    monkeypatch.delenv("PINSAVER_VERSION", raising=False)
    monkeypatch.setattr(buildinfo, "git", lambda *args: None)  # a copy of the code, no tags

    assert buildinfo.release_tag() == f"v{buildinfo.__version__}"


def test_a_commit_after_a_release_reports_that_release(monkeypatch) -> None:
    """
    The nearest tag, not the stale `__version__`: every push between two releases belongs to
    the release before it, and the badge must link to a release the code actually descends from.
    """
    monkeypatch.delenv("PINSAVER_VERSION", raising=False)
    calls: list[tuple[str, ...]] = []

    def fake_git(*args: str) -> str:
        calls.append(args)
        return "v3.0.0"

    monkeypatch.setattr(buildinfo, "git", fake_git)

    assert buildinfo.release_tag() == "v3.0.0"
    # --abbrev=0 is what makes it the nearest ancestor tag; --exact-match would miss it
    assert "--abbrev=0" in calls[0]


def test_dockerfile_turns_every_build_argument_into_env() -> None:
    """An ARG that never becomes ENV is invisible to build_info() in the image, which has no git."""
    text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")

    arguments = set(re.findall(r"^ARG (PINSAVER_\w+)", text, re.MULTILINE))
    exposed = set(re.findall(r"^\s*(?:ENV\s+)?(PINSAVER_\w+)=", text, re.MULTILINE))

    assert arguments - exposed == {"PINSAVER_CREATED"}  # it only labels the image
