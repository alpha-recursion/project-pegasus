"""The chat's read-only file viewer: it opens only what its list shows."""

from __future__ import annotations

import os
import subprocess

import pytest

from pegasus import files
from pegasus.proc import hidden


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, **hidden())


@pytest.fixture
def repo(git_repo):
    (git_repo / ".gitignore").write_text(".env\nbuild/\n")
    (git_repo / "src").mkdir(exist_ok=True)
    (git_repo / "src" / "app.py").write_bytes(b"print('hi')\n")
    _git(git_repo, "add", ".gitignore", "src/app.py")
    _git(git_repo, "commit", "-m", "files")
    (git_repo / ".env").write_text("SECRET=1\n")
    (git_repo / "build").mkdir()
    (git_repo / "build" / "out.js").write_text("x")
    (git_repo / "notes.md").write_text("new and untracked\n")
    return git_repo


def test_lists_tracked_and_untracked_but_not_ignored(repo):
    listing = files.list_files(repo)
    assert "src/app.py" in listing.paths
    assert "notes.md" in listing.paths and listing.untracked == ["notes.md"]
    assert ".env" not in listing.paths
    assert not any(p.startswith("build/") for p in listing.paths)
    assert not any(p.startswith(".git/") for p in listing.paths)
    assert listing.truncated is False


def test_reads_a_listed_file(repo):
    body = files.read_file(repo, "src/app.py")
    assert body["text"] == "print('hi')\n"
    assert body["binary"] is False and body["truncated"] is False


def test_reads_an_untracked_file_and_accepts_backslashes(repo):
    assert files.read_file(repo, ".\\notes.md")["text"].startswith("new")


@pytest.mark.parametrize(
    "path",
    [".env", "build/out.js", "../outside.txt", "src/../../outside.txt", ".git/config", ".git", "/etc/passwd", "C:/Windows/win.ini", "", "nope.txt"],
)
def test_refuses_anything_the_list_would_not_show(repo, path):
    (repo.parent / "outside.txt").write_text("outside")
    with pytest.raises(files.FileViewError):
        files.read_file(repo, path)


def test_refuses_a_tracked_symlink_that_points_outside(repo, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("outside the repository")
    link = repo / "link.txt"
    try:
        os.symlink(secret, link)
    except (OSError, NotImplementedError):
        pytest.skip("this machine cannot create symlinks")
    _git(repo, "add", "link.txt")
    with pytest.raises(files.FileViewError):
        files.read_file(repo, "link.txt")


def test_binary_is_flagged_not_shown(repo):
    (repo / "img.bin").write_bytes(b"\x89PNG\0\0\0data")
    body = files.read_file(repo, "img.bin")
    assert body["binary"] is True and body["text"] is None


def test_large_file_is_truncated_and_says_so(repo, monkeypatch):
    monkeypatch.setattr(files, "MAX_READ_BYTES", 10)
    (repo / "big.txt").write_text("0123456789abcdef")
    body = files.read_file(repo, "big.txt")
    assert body["truncated"] is True and body["text"] == "0123456789" and body["size"] == 16


def test_a_tracked_file_deleted_from_disk_reads_as_missing(repo):
    (repo / "src" / "app.py").unlink()
    body = files.read_file(repo, "src/app.py")
    assert body["exists"] is False and body["text"] is None
