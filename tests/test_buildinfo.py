"""
The version comes from the release tag; `__version__` is only the fallback.
"""
from __future__ import annotations

import re
from pathlib import Path

import buildinfo

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_the_release_of_the_code_wins_over_a_stale_argument(monkeypatch) -> None:
    """`git describe` names the release the running commit descends from; the argument may lag."""
    monkeypatch.setenv("PINSAVER_VERSION", "2.17.0")
    monkeypatch.setattr(buildinfo, "git", lambda *args: "v3.6.0")

    assert buildinfo.release_tag() == "v3.6.0"


def test_a_stale_image_reports_the_tag_of_its_commit(monkeypatch) -> None:
    """
    `docker compose up` can reuse an image built from an older commit: its PINSAVER_VERSION
    names a release the running commit does not belong to, and the badge would then link a
    tag and a commit that are different code.
    """
    monkeypatch.setenv("PINSAVER_VERSION", "3.0.0")
    monkeypatch.setenv("PINSAVER_COMMIT", "b" * 40)
    monkeypatch.setattr(buildinfo, "head_commit", lambda: "c" * 40)
    monkeypatch.setattr(
        buildinfo, "git",
        lambda *args: "v3.6.0" if args[:2] == ("describe", "--tags") else None,
    )

    assert buildinfo.release_tag() == "v3.6.0"


def test_the_image_reports_the_newest_shipped_tag(monkeypatch) -> None:
    """
    The image has no git binary; its `.git` still carries the refs. The newest tag there is
    the release, and a tag fetched on the host after the build is simply not in the image.
    """
    monkeypatch.setattr(buildinfo, "git", lambda *args: None)
    monkeypatch.setattr(buildinfo, "tags", lambda: ["v3.29.0", "v3.28.0"])
    monkeypatch.setenv("PINSAVER_VERSION", "3.0.0")

    assert buildinfo.release_tag() == "v3.29.0"


def test_without_a_tag_it_falls_back_to_the_constant(monkeypatch) -> None:
    monkeypatch.delenv("PINSAVER_VERSION", raising=False)
    monkeypatch.setattr(buildinfo, "git", lambda *args: None)  # a copy of the code, no tags
    monkeypatch.setattr(buildinfo, "tags", lambda: [])

    assert buildinfo.release_tag() == f"v{buildinfo.__version__}"


def test_tags_are_ordered_by_number() -> None:
    """v3.9.0 is older than v3.10.0: a string sort would get that backwards."""
    assert buildinfo._tag_order(("v3.10.0", "a")) > buildinfo._tag_order(("v3.9.0", "b"))


def test_tags_reads_both_files_and_packed_refs(tmp_path: Path, monkeypatch) -> None:
    """A tag is either a file under refs/tags or a line of packed-refs; both are refs."""
    git_dir = tmp_path / ".git"
    (git_dir / "refs" / "tags").mkdir(parents=True)
    (git_dir / "refs" / "tags" / "v3.10.0").write_text("a" * 40 + "\n", encoding="utf-8")
    (git_dir / "packed-refs").write_text(
        "# pack-refs with: peeled fully-peeled sorted\n"
        f"{'b' * 40} refs/tags/v3.9.0\n"
        f"^{'c' * 40}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(buildinfo, "REPO_ROOT", tmp_path)

    assert buildinfo.tags() == ["v3.10.0", "v3.9.0"]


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
