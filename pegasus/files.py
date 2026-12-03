"""The chat's read-only file viewer (docs/PLAN-CHAT-FIRST.md §6, the Files pane).

Two questions only: which files does this repository have, and what is in one
of them. Nothing here writes, and nothing here is offered to a model - this is
what the *person* sees beside the conversation.

The viewer opens only what the list shows. The list is `git ls-files` plus
untracked files git does not ignore, so `.env`, `node_modules` and build output
(ignored by the project's own rules) are neither listed nor readable, `.git/`
never appears, and a path that escapes the repository - `..`, an absolute
path, a symlink pointing outside - is refused rather than resolved.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import gitutil

#: More paths than this and the list is cut, and says so. Large monorepos have
#: hundreds of thousands; a browser list does not need them to answer a search.
MAX_LISTED = 50_000
#: A file larger than this is shown truncated, and says so.
MAX_READ_BYTES = 512 * 1024
#: Bytes examined for a NUL to call a file binary - the same test git uses.
BINARY_SNIFF = 8192


class FileViewError(Exception):
    """A path the viewer will not open, with the reason a person can read."""


@dataclass(frozen=True)
class FileList:
    paths: list[str]
    untracked: list[str]
    truncated: bool

    def as_dict(self) -> dict[str, Any]:
        return {"paths": self.paths, "untracked": self.untracked, "truncated": self.truncated}


def list_files(repo: Path | str) -> FileList:
    """Tracked files plus untracked ones git does not ignore, sorted.

    Untracked files are included because a chat creates them: a file the model
    just wrote is exactly the one a person wants to open.
    """
    tracked = gitutil._git_z(repo, "ls-files", "-z")
    untracked = gitutil._git_z(repo, "ls-files", "-z", "--others", "--exclude-standard")
    every = sorted(set(tracked) | set(untracked))
    truncated = len(every) > MAX_LISTED
    if truncated:
        every = every[:MAX_LISTED]
    shown = set(every)
    return FileList(paths=every, untracked=sorted(p for p in untracked if p in shown), truncated=truncated)


def _clean(raw: str) -> str:
    path = raw.replace("\\", "/").strip()
    while path.startswith("./"):
        path = path[2:]
    if not path or path.startswith("/") or (len(path) > 1 and path[1] == ":"):
        raise FileViewError("Give a path relative to the repository.")
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise FileViewError("That path is not inside the repository.")
    if path == ".git" or path.startswith(".git/"):
        raise FileViewError("Git's own files are not shown.")
    return path


def read_file(repo: Path | str, raw_path: str) -> dict[str, Any]:
    """One file's text, bounded, for display.

    Refused unless the path is one `list_files` would show. A binary file comes
    back with no text and `binary: true`; a large one with its first
    `MAX_READ_BYTES` and `truncated: true`, because a viewer that silently shows
    half a file reads as the whole of it.
    """
    root = Path(repo).resolve()
    path = _clean(raw_path)
    listed = gitutil._git_z(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", path)
    if path not in listed:
        raise FileViewError("Only files in the repository's file list can be opened (ignored files are not shown).")
    target = (root / path).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise FileViewError("That path leads outside the repository.") from exc
    if not target.is_file():
        # Tracked but deleted from the working tree: nothing on disk to show.
        return {"path": path, "exists": False, "size": None, "binary": False, "truncated": False, "text": None}
    size = target.stat().st_size
    with target.open("rb") as fh:
        data = fh.read(MAX_READ_BYTES + 1)
    if b"\0" in data[:BINARY_SNIFF]:
        return {"path": path, "exists": True, "size": size, "binary": True, "truncated": False, "text": None}
    truncated = len(data) > MAX_READ_BYTES
    text = data[:MAX_READ_BYTES].decode("utf-8", errors="replace")
    return {"path": path, "exists": True, "size": size, "binary": False, "truncated": truncated, "text": text}
