"""The guard in front of a release: which merges publish, and which refuse."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "new-release.sh"


@pytest.fixture
def repo(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
             "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
            cwd=tmp_path, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def push(**files):
        """Commit `files` (name -> text) and run the script over that push."""
        before = git("rev-parse", "HEAD")
        for name, text in files.items():
            path = tmp_path / "releases" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
        git("add", "-A")
        git("commit", "-qm", "change")
        return subprocess.run(
            [str(SCRIPT), before, git("rev-parse", "HEAD")],
            cwd=tmp_path, capture_output=True, text=True,
        )

    git("init", "-q")
    git("commit", "-qm", "start", "--allow-empty")
    git("tag", "v1.9.0")
    git("tag", "v1.12.0")
    push.git = git
    return push


def test_new_notes_publish_that_version(repo):
    result = repo(**{"v1.12.1.md": "notes"})
    assert (result.returncode, result.stdout) == (0, "v1.12.1\n")


def test_editing_old_notes_publishes_nothing(repo):
    repo(**{"v1.12.1.md": "notes"})
    result = repo(**{"v1.12.1.md": "typo fixed"})
    assert (result.returncode, result.stdout) == (0, "")


def test_readme_publishes_nothing(repo):
    result = repo(**{"README.md": "how"})
    assert (result.returncode, result.stdout) == (0, "")


def test_rerun_after_the_tag_exists_still_names_the_version(repo):
    repo.git("tag", "v1.12.1")
    assert repo(**{"v1.12.1.md": "notes"}).stdout == "v1.12.1\n"


@pytest.mark.parametrize("files", [
    {"v1.10.0.md": "older than v1.12.0"},
    {"v1.13.0-rc1.md": "prerelease"},
    {"v1.13.md": "short"},
    {"v1.13.0.md": "two", "v1.14.0.md": "at once"},
])
def test_refuses(repo, files):
    result = repo(**files)
    assert result.returncode != 0
    assert result.stdout == ""
