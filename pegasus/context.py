"""What the requester attached to a task, and how it reaches the agent.

This is the answer to "what exactly did I send?", and it is a service layer
rather than a pair of endpoints because three callers need the same judgement:
the dashboard's composer, the CLI's `task create`, and anything that later edits
a task's context. Duplicating the validation in any of them would let the three
disagree about what a valid attachment is.

Three things are settled here.

**An attachment is a fact about the request, not a prediction about the work.**
`task_file` says what a task is expected to *touch* and is enforced at the tool
boundary; `task_context` says what a person pointed at. They are related but not
the same, and the one that must never be overwritten is the second - a planner
widening scope must not be able to rewrite the record of what was asked for.

**Attaching in-repo material also declares read scope.** Reads are open by
default, but a project running `strict_reads` would otherwise refuse the very
files the user attached, which would be the system contradicting the person
using it. That coupling happens here, in one place, so no caller can forget it.

**Validity is reported, never assumed.** `resolve` says whether a path exists
today and what it is; nothing here silently drops an item that has gone missing,
because a missing attachment is exactly what the user needs to see before the
run rather than after it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .db.store import Store
from .enums import ContextKind, ScopeMode
from .models import Project, Task, TaskContext

#: Suffixes presented as documents rather than as source. This changes how the
#: item is *labelled* to the user and to the agent - never whether it is allowed.
DOCUMENT_SUFFIXES: frozenset[str] = frozenset(
    {".pdf", ".md", ".markdown", ".rst", ".txt", ".doc", ".docx", ".odt",
     ".csv", ".tsv", ".xlsx", ".ppt", ".pptx", ".json", ".yaml", ".yml"}
)

#: Directories never worth showing in a picker: they are machinery, and a person
#: browsing for context is looking for their own work.
HIDDEN_DIRS: frozenset[str] = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache",
     ".pytest_cache", ".ruff_cache", "dist", "build", ".next", "target", ".tox"}
)

#: How many entries one directory listing returns. A repository directory with
#: ten thousand files is a scrolling problem, not a browsing one.
MAX_ENTRIES = 500


class ContextError(Exception):
    """A refused attachment. The message names what is wrong with the path."""


@dataclass
class ResolvedItem:
    """One attachment, judged against the repository as it is right now."""

    path: str            # what gets stored: repo-relative POSIX, or absolute if outside
    display: str         # what the user sees
    kind: ContextKind
    exists: bool
    inside_repo: bool
    size_bytes: int | None = None
    reason: str = ""     # why it is invalid, when it is

    @property
    def valid(self) -> bool:
        return self.exists

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "display": self.display,
            "kind": self.kind.value,
            "exists": self.exists,
            "valid": self.valid,
            "inside_repo": self.inside_repo,
            "size_bytes": self.size_bytes,
            "reason": self.reason,
        }


def _is_document(path: Path) -> bool:
    return path.suffix.lower() in DOCUMENT_SUFFIXES


def resolve(project: Project, raw: str) -> ResolvedItem:
    """Judge one path against the project's repository.

    Accepts a repo-relative path (what the picker produces) or an absolute one
    (what an advanced user pastes for a document living outside the repository).
    Never raises for a path that simply does not exist: not-existing is a result
    the caller has to show, not an error that hides the item.
    """
    text = (raw or "").strip().replace("\\", "/").strip("/")
    if not text:
        raise ContextError("an empty path cannot be attached")

    root = Path(project.repo_path).resolve()
    candidate = Path(raw.strip())
    if candidate.is_absolute():
        target = candidate.resolve()
        try:
            rel = target.relative_to(root)
            inside, stored, display = True, rel.as_posix(), rel.as_posix()
        except ValueError:
            inside, stored, display = False, target.as_posix(), target.as_posix()
    else:
        if ".." in Path(text).parts:
            raise ContextError(
                f"{raw!r} walks out of the repository with '..'; give a direct path"
            )
        target = (root / text).resolve()
        inside, stored, display = True, text, text
        # A relative path that resolves outside the root is a traversal by
        # another spelling; refuse it rather than storing a repo-looking path
        # that points somewhere else.
        if not str(target).startswith(str(root)):
            raise ContextError(f"{raw!r} resolves outside the project repository")

    if not target.exists():
        return ResolvedItem(
            path=stored, display=display, kind=ContextKind.FILE, exists=False,
            inside_repo=inside,
            reason="no file or directory at this path",
        )

    if target.is_dir():
        return ResolvedItem(
            path=stored, display=display, kind=ContextKind.DIRECTORY,
            exists=True, inside_repo=inside,
        )

    kind = ContextKind.DOCUMENT if _is_document(target) else ContextKind.FILE
    return ResolvedItem(
        path=stored, display=display, kind=kind, exists=True, inside_repo=inside,
        size_bytes=target.stat().st_size,
    )


def scope_glob(item: ResolvedItem) -> str | None:
    """The read-scope glob an attachment implies, or None where it implies none.

    A directory becomes `dir/**`; a file is itself. Something outside the
    repository gets no scope row at all - scope globs are repo-relative, and a
    row holding an absolute path would be matched against nothing.
    """
    if not item.inside_repo or not item.exists:
        return None
    return f"{item.path}/**" if item.kind is ContextKind.DIRECTORY else item.path


def attach(
    store: Store,
    project: Project,
    task: Task,
    paths: Iterable[str],
    *,
    require_valid: bool = False,
) -> list[TaskContext]:
    """Attach items to a task, declaring read scope for the in-repo ones.

    `require_valid` refuses the whole set if any item is missing. It defaults to
    False because a task created from a plan may name a file that does not exist
    yet; the dashboard passes True, because a person picking from a browser
    should never be able to attach something that is not there.
    """
    resolved = [resolve(project, p) for p in paths]
    if require_valid:
        missing = [r for r in resolved if not r.valid]
        if missing:
            names = ", ".join(r.display for r in missing)
            raise ContextError(f"cannot attach; nothing exists at: {names}")

    attached: list[TaskContext] = []
    for item in resolved:
        attached.append(
            store.add_context(task.id, item.kind, item.path, label=item.display)
        )
        glob = scope_glob(item)
        if glob:
            store.add_scope(task.id, glob, ScopeMode.READ)
    return attached


def detach(store: Store, project: Project, task: Task, path: str) -> bool:
    """Remove one attachment and the read-scope row it implied.

    The scope row goes with it. Leaving it behind would mean removing something
    from "what I attached" while the agent still gets it, which is the exact
    mismatch this module exists to prevent. A *write* scope row is never touched:
    that is the task's own boundary, not an artefact of an attachment.
    """
    existing = {c.path: c for c in store.list_context(task.id)}
    entry = existing.get(path)
    if entry is None:
        return False
    store.remove_context(task.id, path)
    glob = f"{path}/**" if entry.kind is ContextKind.DIRECTORY else path
    store.remove_scope(task.id, glob, ScopeMode.READ)
    return True


def describe(store: Store, project: Project, task: Task) -> list[dict[str, Any]]:
    """The attachments plus how they stand right now.

    Re-resolved on every read rather than trusting what was stored: a file
    attached last week may have been deleted since, and showing it as present
    would be the UI asserting something it has not checked.
    """
    out: list[dict[str, Any]] = []
    for entry in store.list_context(task.id):
        try:
            item = resolve(project, entry.path)
            record = item.as_dict()
        except ContextError as exc:
            record = {
                "path": entry.path, "display": entry.path, "kind": entry.kind.value,
                "exists": False, "valid": False, "inside_repo": False,
                "size_bytes": None, "reason": str(exc),
            }
        record["label"] = entry.label or entry.path
        record["note"] = entry.note
        record["attached_at"] = entry.created_at
        out.append(record)
    return out


def browse(project: Project, subpath: str = "") -> dict[str, Any]:
    """One directory listing for the picker.

    Deliberately one level at a time. A whole-tree payload for a large repository
    is megabytes the browser has to hold to render twenty rows, and a picker that
    stalls is a picker people stop using and go back to typing paths into.
    """
    root = Path(project.repo_path).resolve()
    text = (subpath or "").strip().replace("\\", "/").strip("/")
    if text and ".." in Path(text).parts:
        raise ContextError("that path walks out of the repository")
    here = (root / text).resolve() if text else root
    if not str(here).startswith(str(root)):
        raise ContextError("that path is outside the project repository")
    if not here.is_dir():
        raise ContextError(f"{text or '.'} is not a directory")

    entries: list[dict[str, Any]] = []
    for child in sorted(here.iterdir(), key=lambda c: (not c.is_dir(), c.name.lower())):
        if child.name in HIDDEN_DIRS or child.name.startswith("."):
            continue
        rel = child.relative_to(root).as_posix()
        if child.is_dir():
            entries.append({"name": child.name, "path": rel,
                            "kind": ContextKind.DIRECTORY.value, "size_bytes": None})
        else:
            kind = ContextKind.DOCUMENT if _is_document(child) else ContextKind.FILE
            try:
                size = child.stat().st_size
            except OSError:
                size = None
            entries.append({"name": child.name, "path": rel, "kind": kind.value,
                            "size_bytes": size})
        if len(entries) >= MAX_ENTRIES:
            break

    parent = Path(text).parent.as_posix() if text else None
    return {
        "path": text,
        "parent": None if parent in (None, ".") else parent,
        "entries": entries,
        "truncated": len(entries) >= MAX_ENTRIES,
    }


def as_prompt_lines(entries: list[TaskContext]) -> list[str]:
    """How attachments read inside the context packet.

    Grouped by kind and labelled in the user's words, because the agent has to be
    able to tell "here is the requirements document" from "here is the directory
    to work in" - and because the person who attached them will read this section
    to check that the machine understood what they meant.
    """
    if not entries:
        return []
    lines = [
        "# Supplied context",
        "The person who asked for this work pointed at the following. Read what is",
        "relevant before you start; it is what they had in mind, not an exhaustive list.",
    ]
    labels = {
        ContextKind.DIRECTORY: "Directories",
        ContextKind.FILE: "Files",
        ContextKind.DOCUMENT: "Documents",
    }
    for kind, heading in labels.items():
        group = [e for e in entries if e.kind is kind]
        if not group:
            continue
        lines.append(f"{heading}:")
        for entry in group:
            suffix = f" - {entry.note}" if entry.note else ""
            lines.append(f"  {entry.path}{suffix}")
    lines.append("")
    return lines
