"""Git inspection and worktree plumbing.

Git is the source of truth for code, so everything here reads or manipulates real
repository state - nothing is cached in SQLite that Git can answer directly.

Scope boundary: this module is the *plumbing*. It knows how to run git and parse
its output. It does not decide where worktrees live, what they need installed, how
long they are kept, or which task owns one - that is the worktree manager, and it
is the next build step. Keeping the split means the manager can be tested against
a fake repo without reimplementing porcelain parsing.

Parsing notes: every command that can emit a path uses `-z` and NUL-separated
output. Paths containing spaces, quotes or non-ASCII characters are common in real
repositories, and git's default output quotes them in a way that is lossy to undo.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from .proc import hidden

#: Most inspection commands are near-instant; a hung git is a bug, not slow work.
DEFAULT_TIMEOUT = 60
#: Worktree creation checks out a full tree, which is legitimately slow on a large repo.
WORKTREE_TIMEOUT = 600


class GitError(Exception):
    """A git command failed. Carries enough to diagnose without re-running it."""

    def __init__(self, args: Sequence[str], returncode: int, stderr: str) -> None:
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {stderr.strip()}")
        self.args_run = list(args)
        self.returncode = returncode
        self.stderr = stderr.strip()


def git(
    repo: Path | str,
    *args: str,
    check: bool = True,
    timeout: int = DEFAULT_TIMEOUT,
) -> str:
    """Run one git command in `repo` and return its stdout.

    Text is decoded as UTF-8 with replacement rather than the platform default:
    commit messages and paths are UTF-8 in practice, and a decode error here would
    surface as an unrelated failure much later.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **hidden(),
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(args, -1, f"timed out after {timeout}s") from exc
    if check and result.returncode != 0:
        raise GitError(args, result.returncode, result.stderr)
    return result.stdout.strip()


def _git_z(repo: Path | str, *args: str, timeout: int = DEFAULT_TIMEOUT) -> list[str]:
    """Run a `-z` command and split its NUL-separated records."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **hidden(),
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(args, -1, f"timed out after {timeout}s") from exc
    if result.returncode != 0:
        raise GitError(args, result.returncode, result.stderr)
    return [token for token in result.stdout.split("\0") if token]


# ---------------------------------------------------------------------------
# Repository identity
# ---------------------------------------------------------------------------


def is_repo(path: Path | str) -> bool:
    try:
        return git(path, "rev-parse", "--is-inside-work-tree", check=False) == "true"
    except (GitError, FileNotFoundError, OSError):
        return False


def tracked_files(path: Path | str) -> list[str]:
    """Every tracked path, repository-relative with forward slashes, sorted.

    Tracked rather than walked: what is committed is the project, and a walk
    would drag in node_modules, build output and whatever else .gitignore
    already says is not.
    """
    return sorted(_git_z(path, "ls-files", "-z"))


def repo_root(path: Path | str) -> Path:
    """Top level of the working tree containing `path`.

    Note this resolves to the *worktree's* root, not the main checkout - which is
    what a task running inside a worktree needs.
    """
    return Path(git(path, "rev-parse", "--show-toplevel")).resolve()


def common_dir(path: Path | str) -> Path:
    """The shared `.git` directory. Identical for the main checkout and every
    worktree, so it is how two paths are recognised as the same repository."""
    raw = Path(git(path, "rev-parse", "--git-common-dir"))
    return raw.resolve() if raw.is_absolute() else (Path(path) / raw).resolve()


def is_same_repo(a: Path | str, b: Path | str) -> bool:
    try:
        return common_dir(a) == common_dir(b)
    except GitError:
        return False


def has_commits(path: Path | str) -> bool:
    return bool(git(path, "rev-parse", "--verify", "--quiet", "HEAD", check=False))


def current_branch(path: Path | str) -> str:
    """Branch name, or 'HEAD' when detached."""
    return git(path, "rev-parse", "--abbrev-ref", "HEAD")


def is_detached(path: Path | str) -> bool:
    return current_branch(path) == "HEAD"


def head_sha(path: Path | str) -> str | None:
    """None on a repository with no commits yet.

    `--verify --quiet` rather than a bare `rev-parse HEAD`: the latter echoes the
    literal string "HEAD" on stdout when the ref cannot be resolved, which would
    read as a sha to every caller.
    """
    return git(path, "rev-parse", "--verify", "--quiet", "HEAD", check=False) or None


def current_commit(path: Path | str) -> str | None:
    """Alias for head_sha, named for how the orchestrator talks about it: the commit
    a task branched from, verified against, or checkpointed at."""
    return head_sha(path)


def default_branch(path: Path | str) -> str:
    """Prefer the remote's HEAD, fall back to a conventional name, then to whatever
    is checked out."""
    ref = git(path, "symbolic-ref", "refs/remotes/origin/HEAD", check=False)
    if ref:
        return ref.rsplit("/", 1)[-1]
    for name in ("main", "master"):
        if branch_exists(path, name):
            return name
    return current_branch(path)


def branch_exists(path: Path | str, branch: str) -> bool:
    return bool(
        git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    )


def commit_exists(path: Path | str, rev: str) -> bool:
    return bool(git(path, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False))


def rev_parse(path: Path | str, rev: str) -> str:
    """Resolve any revision expression to a full sha."""
    return git(path, "rev-parse", f"{rev}^{{commit}}")


def merge_base(path: Path | str, a: str, b: str) -> str | None:
    """The commit two branches diverged from - the base a task's diff should be read
    against, and what integration verification rebases onto."""
    return git(path, "merge-base", a, b, check=False) or None


def is_ancestor(path: Path | str, ancestor: str, descendant: str) -> bool:
    """True when `descendant` already contains `ancestor`. This is how the merge
    gate asks 'has this task's base moved on?' without diffing."""
    result = subprocess.run(
        ["git", "-C", str(path), "merge-base", "--is-ancestor", ancestor, descendant],
        capture_output=True,
        text=True,
        timeout=DEFAULT_TIMEOUT,
        **hidden(),
    )
    if result.returncode not in (0, 1):
        raise GitError(("merge-base", "--is-ancestor"), result.returncode, result.stderr)
    return result.returncode == 0


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


@dataclass
class FileStatus:
    """One entry from `git status --porcelain=v2`.

    `index` and `worktree` are the raw XY codes: '.' unmodified, 'M' modified,
    'A' added, 'D' deleted, 'R' renamed, 'U' unmerged.
    """

    path: str
    index: str
    worktree: str
    orig_path: str | None = None
    unmerged: bool = False

    @property
    def staged(self) -> bool:
        return self.index not in (".", "?", "!")

    @property
    def unstaged(self) -> bool:
        return self.worktree not in (".", "?", "!")


@dataclass
class RepoStatus:
    """A snapshot of working-tree state.

    This is what a checkpoint records as `git_state` and what startup
    reconciliation compares against, so it deliberately captures divergence
    (ahead/behind) as well as dirtiness.
    """

    branch: str | None
    head: str | None
    upstream: str | None = None
    ahead: int = 0
    behind: int = 0
    detached: bool = False
    tracked: list[FileStatus] = field(default_factory=list)
    untracked: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)

    @property
    def staged(self) -> list[str]:
        return [f.path for f in self.tracked if f.staged]

    @property
    def unstaged(self) -> list[str]:
        return [f.path for f in self.tracked if f.unstaged]

    @property
    def conflicted(self) -> list[str]:
        return [f.path for f in self.tracked if f.unmerged]

    @property
    def is_dirty(self) -> bool:
        """Untracked files count. An agent that created a file but never staged it
        has still changed the workspace, and a handoff that ignored that would
        silently lose work."""
        return bool(self.tracked or self.untracked)

    @property
    def changed_paths(self) -> list[str]:
        return sorted({f.path for f in self.tracked} | set(self.untracked))

    def as_dict(self) -> dict[str, Any]:
        """The shape stored in `checkpoint.git_state`. Kept flat and JSON-safe."""
        return {
            "branch": self.branch,
            "head": self.head,
            "upstream": self.upstream,
            "ahead": self.ahead,
            "behind": self.behind,
            "detached": self.detached,
            "dirty": self.is_dirty,
            "staged": self.staged,
            "unstaged": self.unstaged,
            "untracked": list(self.untracked),
            "conflicted": self.conflicted,
        }


def status(path: Path | str, include_ignored: bool = False) -> RepoStatus:
    """Full working-tree status via porcelain v2.

    Porcelain v2 rather than v1: it reports the branch, upstream and ahead/behind
    counts in the same call, which v1 cannot, and its format is documented as
    stable for scripts.
    """
    args = ["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all"]
    if include_ignored:
        args.append("--ignored=matching")
    tokens = _git_z(path, *args)

    result = RepoStatus(branch=None, head=None)
    pending_rename: FileStatus | None = None

    for token in tokens:
        # A rename entry is followed by its original path as a separate record.
        if pending_rename is not None:
            pending_rename.orig_path = token
            pending_rename = None
            continue

        if token.startswith("# "):
            key, _, value = token[2:].partition(" ")
            if key == "branch.oid":
                result.head = None if value == "(initial)" else value
            elif key == "branch.head":
                if value == "(detached)":
                    result.detached = True
                else:
                    result.branch = value
            elif key == "branch.upstream":
                result.upstream = value
            elif key == "branch.ab":
                ahead, _, behind = value.partition(" ")
                result.ahead = int(ahead.lstrip("+") or 0)
                result.behind = int(behind.lstrip("-") or 0)
            continue

        kind, _, rest = token.partition(" ")
        if kind == "1":  # ordinary change: 8 fields then the path
            fields = rest.split(" ", 7)
            xy = fields[0]
            result.tracked.append(FileStatus(path=fields[7], index=xy[0], worktree=xy[1]))
        elif kind == "2":  # rename/copy: 9 fields then the path, orig path follows
            fields = rest.split(" ", 8)
            xy = fields[0]
            entry = FileStatus(path=fields[8], index=xy[0], worktree=xy[1])
            result.tracked.append(entry)
            pending_rename = entry
        elif kind == "u":  # unmerged: 10 fields then the path
            fields = rest.split(" ", 9)
            xy = fields[0]
            result.tracked.append(
                FileStatus(path=fields[9], index=xy[0], worktree=xy[1], unmerged=True)
            )
        elif kind == "?":
            result.untracked.append(rest)
        elif kind == "!":
            result.ignored.append(rest)

    return result


def is_clean(path: Path | str) -> bool:
    return not status(path).is_dirty


#: Files git leaves in its directory while a multi-step operation is stopped half
#: way. HEAD is then an intermediate commit - a rebase's detached step, a merge
#: not yet made - and nothing should be built on top of it.
_IN_PROGRESS: tuple[tuple[str, str], ...] = (
    ("MERGE_HEAD", "merge"),
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
)


def operation_in_progress(path: Path | str) -> str | None:
    """The git operation stopped half way in this checkout, if any.

    Conflicted files are not the only sign: a rebase paused at an `edit` step,
    or a merge whose conflicts are resolved but not yet committed, shows a clean
    `status`. The git dir is asked for rather than assumed to be `.git`, because
    in a linked worktree these files live in that worktree's own git dir.
    """
    raw = git(path, "rev-parse", "--git-dir", check=False)
    if not raw:
        return None
    git_dir = Path(raw)
    if not git_dir.is_absolute():
        git_dir = Path(path) / git_dir
    for marker, name in _IN_PROGRESS:
        if (git_dir / marker).exists():
            return name
    return None


# ---------------------------------------------------------------------------
# Commits
# ---------------------------------------------------------------------------


@dataclass
class Commit:
    sha: str
    short_sha: str
    author_name: str
    author_email: str
    committed_at: str
    subject: str

    @property
    def summary(self) -> str:
        return f"{self.short_sha} {self.subject}"


#: Fields joined by a NUL inside each record, records separated by a NUL. Using
#: %x00 rather than a printable delimiter keeps subjects containing '|' intact.
_LOG_FORMAT = "%H%x00%h%x00%an%x00%ae%x00%cI%x00%s"
_LOG_FIELDS = 6


def _parse_log(tokens: Iterable[str]) -> list[Commit]:
    fields = list(tokens)
    commits: list[Commit] = []
    for i in range(0, len(fields) - _LOG_FIELDS + 1, _LOG_FIELDS):
        sha, short, name, email, when, subject = fields[i : i + _LOG_FIELDS]
        commits.append(
            Commit(
                sha=sha,
                short_sha=short,
                author_name=name,
                author_email=email,
                committed_at=when,
                subject=subject,
            )
        )
    return commits


def recent_commits(
    path: Path | str, limit: int = 10, rev: str | None = None, paths: Sequence[str] = ()
) -> list[Commit]:
    """Recent history, optionally scoped to a revision range or paths.

    Path scoping is what makes this useful for a context packet: a task working on
    `src/reports/**` wants that subtree's recent changes, not the whole repo's.
    """
    if not has_commits(path):
        return []
    args = ["log", f"--max-count={limit}", f"--format={_LOG_FORMAT}", "-z"]
    if rev:
        args.append(rev)
    if paths:
        args.extend(["--", *paths])
    return _parse_log(_git_z(path, *args))


def commits_between(path: Path | str, base: str, head: str = "HEAD") -> list[Commit]:
    """Commits in `head` that are not in `base` - a task branch's own work."""
    return _parse_log(_git_z(path, "log", f"--format={_LOG_FORMAT}", "-z", f"{base}..{head}"))


def commit_count(path: Path | str, base: str, head: str = "HEAD") -> int:
    return int(git(path, "rev-list", "--count", f"{base}..{head}") or 0)


# ---------------------------------------------------------------------------
# Diff
# ---------------------------------------------------------------------------


@dataclass
class FileChange:
    path: str
    change: str  # A, M, D, R, C, T
    orig_path: str | None = None
    insertions: int = 0
    deletions: int = 0

    @property
    def churn(self) -> int:
        return self.insertions + self.deletions


@dataclass
class DiffSummary:
    """Which files changed and by how much.

    The merge router needs the size and shape of a change, not its text, so this is
    deliberately separate from `diff_text` - reading a full diff into memory to
    count lines would be wasteful on the large changes that matter most.
    """

    files: list[FileChange] = field(default_factory=list)

    @property
    def paths(self) -> list[str]:
        return [f.path for f in self.files]

    @property
    def insertions(self) -> int:
        return sum(f.insertions for f in self.files)

    @property
    def deletions(self) -> int:
        return sum(f.deletions for f in self.files)

    @property
    def churn(self) -> int:
        return self.insertions + self.deletions

    def as_dict(self) -> dict[str, Any]:
        return {
            "files": [
                {
                    "path": f.path,
                    "change": f.change,
                    "orig_path": f.orig_path,
                    "insertions": f.insertions,
                    "deletions": f.deletions,
                }
                for f in self.files
            ],
            "insertions": self.insertions,
            "deletions": self.deletions,
            "churn": self.churn,
        }


def _diff_range(base: str | None, head: str | None) -> list[str]:
    """Build the revision arguments for a diff.

    `base...head` (three dots) compares against the merge base rather than the tip,
    which is what "what did this task change" means once the base branch has moved
    on underneath it.
    """
    if base and head:
        return [f"{base}...{head}"]
    if base:
        return [base]
    return []


def changed_files(
    path: Path | str,
    base: str | None = None,
    head: str | None = None,
    staged: bool = False,
) -> list[FileChange]:
    """Paths changed, with their change type. No line counts - use diff_summary."""
    args = ["diff", "--name-status", "-z", "--find-renames"]
    if staged:
        args.append("--cached")
    args.extend(_diff_range(base, head))
    tokens = _git_z(path, *args)

    changes: list[FileChange] = []
    i = 0
    while i < len(tokens):
        code = tokens[i]
        # Rename and copy entries carry a similarity score and two paths.
        if code[0] in ("R", "C"):
            changes.append(FileChange(path=tokens[i + 2], change=code[0], orig_path=tokens[i + 1]))
            i += 3
        else:
            changes.append(FileChange(path=tokens[i + 1], change=code[0]))
            i += 2
    return changes


def diff_summary(
    path: Path | str,
    base: str | None = None,
    head: str | None = None,
    staged: bool = False,
) -> DiffSummary:
    """Changed files plus per-file insertion/deletion counts."""
    changes = {c.path: c for c in changed_files(path, base, head, staged)}

    args = ["diff", "--numstat", "-z", "--find-renames"]
    if staged:
        args.append("--cached")
    args.extend(_diff_range(base, head))
    tokens = _git_z(path, *args)

    i = 0
    while i < len(tokens):
        token = tokens[i]
        parts = token.split("\t")
        if len(parts) < 3:
            i += 1
            continue
        added, removed, name = parts[0], parts[1], parts[2]
        if name == "":
            # Rename: numstat emits an empty name then orig and new as two records.
            name = tokens[i + 2] if i + 2 < len(tokens) else ""
            i += 3
        else:
            i += 1
        change = changes.get(name)
        if change is None:
            change = FileChange(path=name, change="M")
            changes[name] = change
        # '-' marks a binary file; it has no line counts, only a presence.
        change.insertions = 0 if added == "-" else int(added or 0)
        change.deletions = 0 if removed == "-" else int(removed or 0)

    return DiffSummary(files=sorted(changes.values(), key=lambda c: c.path))


def diff_text(
    path: Path | str,
    base: str | None = None,
    head: str | None = None,
    paths: Sequence[str] = (),
    context: int = 3,
    max_bytes: int | None = 200_000,
    staged: bool = False,
) -> str:
    """The unified diff itself.

    Truncated by default. This text is destined for an agent's context packet, and
    an unbounded diff is exactly the whole-repository dump the design exists to
    avoid; the caller gets a marker rather than a silent cut.
    """
    args = ["diff", f"--unified={context}", "--find-renames"]
    if staged:
        args.append("--cached")
    args.extend(_diff_range(base, head))
    if paths:
        args.extend(["--", *paths])
    text = git(path, *args)
    if max_bytes is not None and len(text) > max_bytes:
        return text[:max_bytes] + f"\n... diff truncated at {max_bytes} bytes ...\n"
    return text


# ---------------------------------------------------------------------------
# Branches
# ---------------------------------------------------------------------------


def create_branch(path: Path | str, branch: str, base: str = "HEAD") -> str:
    """Create a branch without checking it out. Returns the sha it points at."""
    git(path, "branch", branch, base)
    return rev_parse(path, branch)


def stage(path: Path | str, paths: Sequence[str]) -> None:
    """Stage exactly these paths and nothing else.

    `--` separates them from revisions, so a file named like a branch cannot be
    read as one. Given no paths this is a no-op rather than an implicit `add -A`:
    staging everything when the caller asked for nothing is how provisioning
    artifacts end up in a commit.
    """
    if not paths:
        return
    git(path, "add", "--", *paths)


def commit(
    path: Path | str,
    message: str,
    author: str | None = None,
    allow_empty: bool = False,
) -> str | None:
    """Commit what is staged. Returns the new sha, or None if there was nothing.

    Identity is passed per-command rather than written into the repository's
    config: nothing is written into the target repo, and a worktree shares its
    config with the repo it came from.
    """
    args = ["commit", "-m", message]
    if allow_empty:
        args.append("--allow-empty")
    identity: list[str] = []
    if author:
        identity = ["-c", f"user.name={author}", "-c", f"user.email={author}@pegasus.local"]
    try:
        git(path, *identity, *args)
    except GitError as exc:
        if "nothing to commit" in str(exc).lower():
            return None
        raise
    return head_sha(path)


@dataclass
class MergeResult:
    """What `merge` did, without raising for the one failure that is expected.

    A textual conflict is not an error in the orchestrator's sense - it is
    information the integration gate acts on (README section 11.4) - so it comes
    back as data. Anything genuinely broken still raises.
    """

    merged: bool
    commit: str | None = None
    conflicts: list[str] = field(default_factory=list)
    already_up_to_date: bool = False
    detail: str = ""

    @property
    def conflicted(self) -> bool:
        return bool(self.conflicts)


def merge(
    path: Path | str,
    branch: str,
    message: str,
    author: str | None = None,
    no_ff: bool = True,
) -> MergeResult:
    """Merge `branch` into whatever is checked out here.

    `--no-ff` by default so each task's integration is one identifiable commit even
    when it happens to fast-forward; the merge commit is the record that the gate
    ran. On conflict the merge is aborted before returning, because leaving a
    half-merged index behind would poison the next task's gate with a failure that
    has nothing to do with it.
    """
    before = head_sha(path)
    identity: list[str] = []
    if author:
        identity = ["-c", f"user.name={author}", "-c", f"user.email={author}@pegasus.local"]

    args = ["merge", "--no-edit", "-m", message]
    if no_ff:
        args.append("--no-ff")
    try:
        output = git(path, *identity, *args, branch)
    except GitError as exc:
        conflicts = status(path).conflicted
        abort_merge(path)
        if conflicts:
            return MergeResult(False, conflicts=conflicts, detail=exc.stderr or str(exc))
        # Not a conflict: a bad ref, a dirty tree, a broken repository. The caller
        # cannot act on those, so they stay exceptions.
        raise
    after = head_sha(path)
    if "Already up to date" in output or after == before:
        return MergeResult(True, commit=after, already_up_to_date=True, detail=output.strip())
    return MergeResult(True, commit=after, detail=output.strip())


def abort_merge(path: Path | str) -> None:
    """Undo an in-progress merge. Safe to call when there is none."""
    git(path, "merge", "--abort", check=False)


def reset_hard(path: Path | str, rev: str) -> str:
    """Move the current branch back to `rev`, discarding the working tree.

    Used by the integration gate to take back its *own* merge commit when the
    integrated suite fails. Never pointed at a task branch: a task's commits are
    the work, and discarding them is not the orchestrator's call.
    """
    git(path, "reset", "--hard", "--quiet", rev)
    return head_sha(path) or rev


def delete_branch(path: Path | str, branch: str, force: bool = False) -> None:
    git(path, "branch", "-D" if force else "-d", branch)


def list_branches(path: Path | str) -> list[str]:
    out = git(path, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return [line for line in out.splitlines() if line]


# ---------------------------------------------------------------------------
# Worktrees
# ---------------------------------------------------------------------------


@dataclass
class Worktree:
    """One entry from `git worktree list --porcelain`.

    `prunable` means git considers the registration stale - typically the directory
    was deleted out from under it. Startup reconciliation looks for exactly this.
    """

    path: Path
    head: str | None = None
    branch: str | None = None
    bare: bool = False
    detached: bool = False
    locked: bool = False
    lock_reason: str | None = None
    prunable: bool = False
    prune_reason: str | None = None

    @property
    def exists(self) -> bool:
        return self.path.exists()


def list_worktrees(path: Path | str) -> list[Worktree]:
    """Every worktree registered against this repository, including the main one."""
    out = git(path, "worktree", "list", "--porcelain")
    worktrees: list[Worktree] = []
    current: Worktree | None = None

    for line in out.splitlines():
        if not line:
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current = Worktree(path=Path(value).resolve())
            worktrees.append(current)
        elif current is None:
            continue
        elif key == "HEAD":
            current.head = value
        elif key == "branch":
            current.branch = value.removeprefix("refs/heads/")
        elif key == "bare":
            current.bare = True
        elif key == "detached":
            current.detached = True
        elif key == "locked":
            current.locked = True
            current.lock_reason = value or None
        elif key == "prunable":
            current.prunable = True
            current.prune_reason = value or None
    return worktrees


def find_worktree(path: Path | str, target: Path | str) -> Worktree | None:
    resolved = Path(target).resolve()
    return next((w for w in list_worktrees(path) if w.path == resolved), None)


def add_worktree(
    path: Path | str,
    target: Path | str,
    branch: str,
    base: str = "HEAD",
    create_branch_if_missing: bool = True,
) -> Worktree:
    """Check out `branch` into a new worktree at `target`.

    The default is branch-per-worktree because every autonomous task gets its own
    branch. Reusing an existing branch is allowed but never creates a second
    checkout of one - git refuses that, and the refusal is correct: two agents
    committing to one branch is the collision worktrees exist to prevent.
    """
    target = Path(target)
    if target.exists() and any(target.iterdir()):
        raise GitError(("worktree", "add"), 1, f"{target} already exists and is not empty")
    target.parent.mkdir(parents=True, exist_ok=True)

    args = ["worktree", "add"]
    if create_branch_if_missing and not branch_exists(path, branch):
        args.extend(["-b", branch, str(target), base])
    else:
        args.extend([str(target), branch])
    git(path, *args, timeout=WORKTREE_TIMEOUT)

    created = find_worktree(path, target)
    if created is None:
        raise GitError(("worktree", "add"), 1, f"worktree at {target} was not registered")
    return created


def remove_worktree(path: Path | str, target: Path | str, force: bool = False) -> None:
    """Remove a worktree's directory and its registration.

    `force` is required when the worktree has uncommitted changes. Callers should
    not reach for it casually: an agent's uncommitted work is exactly what a
    checkpoint is supposed to preserve first.
    """
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(Path(target)))
    git(path, *args, timeout=WORKTREE_TIMEOUT)


def prune_worktrees(path: Path | str) -> None:
    """Drop registrations whose directories are gone. Safe: it never deletes a
    worktree that still exists on disk."""
    git(path, "worktree", "prune")


# ---------------------------------------------------------------------------
# Composite snapshot
# ---------------------------------------------------------------------------


def capture_state(path: Path | str, base: str | None = None) -> dict[str, Any]:
    """Everything a checkpoint or reconciliation pass needs about Git, in one call.

    This is the seam the checkpoint fold writes into `checkpoint.git_state`: the
    fold owns the event log, this owns the repository, and neither has to know how
    the other works.
    """
    st = status(path)
    state = st.as_dict()
    state["base_commit"] = base
    if base and st.head and commit_exists(path, base):
        summary = diff_summary(path, base, "HEAD")
        state["diff"] = summary.as_dict()
        state["commits_since_base"] = [c.summary for c in commits_between(path, base)]
    return state
