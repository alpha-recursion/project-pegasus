"""Adopting a conversation's working-tree changes as a task.

A conversation edits the working tree the person is looking at (docs/PIVOT-
ARCHITECTURE.md §E). That is what makes it feel like a coding assistant, and it is
also why none of its edits have been through a gate: no baseline comparison, no
risk routing, no review, no integration check. This module is how a person sends
such a change through all of them without asking an agent to redo it.

It adds no gate of its own. The selected files are copied into an ordinary task
worktree, committed on an ordinary task branch, and handed to
`TaskPipeline.settle`, which is the same verify -> review -> integrate every task
takes. What this module owns is only the *entry*: which changes may be taken, what
scope the task gets, and where it branches from.

Rules it settles, each of which is easy to get wrong:

  * **The person's working tree is read, never written.** Files are copied *out*.
    Nothing here stages, resets, stashes or deletes anything in the repository,
    because an edit a person has not committed is the one copy of their work.
  * **Any changed file may be taken, and taking one outside the conversation's
    grants widens the task's scope by exactly that path and forces a human
    review.** The widening is a decision somebody made in this dialog; the review
    is what makes it visible as one.
  * **The branch starts at the person's HEAD, not the default branch.** The diff
    was measured against HEAD, and copying files onto any other base would
    silently include every difference between the two. When HEAD carries commits
    the default branch does not, the merge would carry them too; the preview
    names them and review is forced (`TaskPipeline._riders`).
  * **Refused as a whole or applied as a whole**, like a plan. Every check that
    can refuse runs before a task row exists. A failure after that leaves a
    CANCELLED task that says why, never a half-adopted one.
  * **The commit claims no author it cannot know.** A working-tree diff cannot
    say which edits the model made and which the person made, so the commit is
    attributed to a neutral identity and its message says so.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import gitutil, locks, obslog
from .db.store import Store
from .enums import Intent, MessageRole, RiskTier, ScopeMode, TaskState
from .graph import TaskGraph
from .integrate import RiskAssessment, assess_paths
from .models import Project, Task, Thread
from .scope import Rule, ScopePolicy
from .verify import VerificationRunner
from .worktree import WorktreeError, WorktreeManager

log = obslog.get_logger("adopt")

#: Who an adopted commit is attributed to. Not the developer and not a model:
#: the diff cannot tell which of them wrote any given line.
ADOPT_AUTHOR = "pegasus-adopt"

#: More files than this is not a conversation's change; it is generated output
#: or a dependency directory that is missing from .gitignore.
MAX_ADOPT_FILES = 200

#: How many of the commits HEAD carries beyond the default branch are listed.
MAX_RIDERS_SHOWN = 20

#: Files larger than this are not line-counted for the preview's churn.
_COUNT_LIMIT_BYTES = 2_000_000

#: Tasks in these states no longer hold their files, so a later adoption of the
#: same paths is not a duplicate of them.
CLOSED_STATES: frozenset[TaskState] = frozenset(
    {TaskState.COMPLETED, TaskState.CANCELLED, TaskState.SUPERSEDED, TaskState.FAILED}
)


class AdoptError(Exception):
    """A refusal, worded for the person who asked. Carries a status for the API."""

    def __init__(self, message: str, status: int = 409, task_ref: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.task_ref = task_ref


# ---------------------------------------------------------------------------
# What changed
# ---------------------------------------------------------------------------


@dataclass
class Change:
    """One path that differs between HEAD and the working tree."""

    path: str
    change: str  # A, M, D, R, C, T, U
    orig_path: str | None = None
    insertions: int = 0
    deletions: int = 0
    untracked: bool = False
    #: Inside the conversation's write grants (both sides of a rename).
    in_scope: bool = False
    #: "size:mtime_ns" of the working-tree file; None when the path is gone.
    fingerprint: str | None = None
    #: Why this path can never be adopted, whatever is selected.
    refused: str | None = None

    @property
    def paths(self) -> list[str]:
        """Every path adopting this change writes: a rename deletes its origin."""
        return [self.path, self.orig_path] if self.orig_path and self.change == "R" else [self.path]

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "change": self.change,
            "orig_path": self.orig_path,
            "insertions": self.insertions,
            "deletions": self.deletions,
            "untracked": self.untracked,
            "in_scope": self.in_scope,
            "fingerprint": self.fingerprint,
            "refused": self.refused,
        }


@dataclass
class WorkingTree:
    """HEAD against the working tree, as git reports it."""

    head: str | None
    files: list[Change] = field(default_factory=list)

    @property
    def insertions(self) -> int:
        return sum(c.insertions for c in self.files)

    @property
    def deletions(self) -> int:
        return sum(c.deletions for c in self.files)

    @property
    def churn(self) -> int:
        return self.insertions + self.deletions


def thread_policy(store: Store, thread: Thread) -> ScopePolicy:
    """What the conversation may write: the same rows the tool gateway enforces."""
    return ScopePolicy.from_scope(store.list_thread_scope(thread.id))


def working_tree_changes(
    repo: Path,
    policy: ScopePolicy,
    artifact_dirs: list[str] | None = None,
    untracked_under: str | None = None,
) -> WorkingTree:
    """Every change between HEAD and the working tree, tracked and untracked.

    Tracked changes come from `git diff HEAD`, which covers staged and unstaged
    work alike. A new file is invisible to that - git has never heard of it - so
    untracked files are added from `status`, rather than by staging them with
    `--intent-to-add`, which would change somebody's index as a side effect of
    looking. Raises `gitutil.GitError` on a repository with no commits.

    `untracked_under` narrows only the untracked list, which is what the diff
    view's per-file request has always done.
    """
    artifacts = list(artifact_dirs or [])
    summary = gitutil.diff_summary(repo, "HEAD")
    status = gitutil.status(repo)
    unmerged = {f.path for f in status.tracked if f.unmerged}

    def is_artifact(path: str) -> bool:
        return any(path == a or path.startswith(f"{a}/") for a in artifacts)

    files: list[Change] = []
    for entry in summary.files:
        if is_artifact(entry.path):
            continue
        files.append(
            Change(
                path=entry.path,
                change="U" if entry.path in unmerged else entry.change,
                orig_path=entry.orig_path,
                insertions=entry.insertions,
                deletions=entry.deletions,
            )
        )
    # Counting reads each file, and this listing also backs the diff view. Past
    # the adoption limit nothing here can be adopted anyway, and a size that
    # large is past every risk threshold, so the bytes are not worth reading.
    count_lines = len(status.untracked) <= MAX_ADOPT_FILES
    for path in status.untracked:
        if is_artifact(path):
            continue
        if untracked_under and not (path == untracked_under or path.startswith(f"{untracked_under}/")):
            continue
        change = Change(path=path, change="A", untracked=True)
        # Counted so the preview's size matches what the gate will measure once
        # the file is committed; `git diff` never saw it.
        change.insertions = _count_lines(repo / path) if count_lines else 0
        files.append(change)

    for change in files:
        change.in_scope = all(
            policy.decide(p, Intent.WRITE).allowed for p in change.paths
        )
        change.fingerprint = _fingerprint(repo / change.path)
        change.refused = _refusal(repo, change)
    return WorkingTree(head=gitutil.head_sha(repo), files=files)


def _refusal(repo: Path, change: Change) -> str | None:
    """Why this change can never be adopted, or None.

    Checked per path rather than per selection, so the preview can show each
    refused row with its reason instead of refusing the whole dialog.
    """
    if change.change == "U":
        return "conflicted - finish the merge first"
    for path in change.paths:
        if any(ch in path for ch in "*?"):
            return "the name contains * or ?, which a scope rule cannot name exactly"
        floor = ScopePolicy([Rule(path, ScopeMode.WRITE)]).decide(path, Intent.WRITE)
        if not floor.allowed:
            return "a protected path - secrets and git's own files are never adopted"
    target = repo / change.path
    if target.is_symlink():
        return "a symbolic link - its target cannot be copied safely"
    if change.change != "D" and target.exists() and not target.is_file():
        return "not a regular file (a submodule or directory)"
    return None


def _fingerprint(path: Path) -> str | None:
    try:
        stat = path.lstat()
    except OSError:
        return None
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def _count_lines(path: Path) -> int:
    """Lines in a new text file, as `git diff --numstat` will count them; 0 for
    a binary or oversized one, which numstat reports without line counts."""
    try:
        if path.stat().st_size > _COUNT_LIMIT_BYTES:
            return 0
        data = path.read_bytes()
    except OSError:
        return 0
    if b"\0" in data[:8192]:
        return 0
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


# ---------------------------------------------------------------------------
# The preview
# ---------------------------------------------------------------------------


@dataclass
class Preview:
    """What adopting a selection would do, computed by the rules that will apply.

    The dashboard shows this and nothing it computed itself: the tier, the reasons
    a review is forced and the commits that would ride along all come from the
    same functions the gates use, so the preview cannot disagree with the outcome.
    """

    available: bool
    reason: str
    head: str | None
    branch: str | None
    default_branch: str
    files: list[Change]
    selected: list[str]
    write_scope: list[str]
    widened: list[str]
    riders: list[gitutil.Commit]
    riders_total: int
    risk: RiskAssessment
    approval_reasons: list[str]
    no_checks: bool
    baseline: str  # exact | fallback | none
    baseline_commit: str | None
    open_tasks: list[Task]

    @property
    def needs_approval(self) -> bool:
        return bool(self.approval_reasons)

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "reason": self.reason,
            "head": self.head,
            "branch": self.branch,
            "default_branch": self.default_branch,
            "files": [c.as_dict() for c in self.files],
            "selected": self.selected,
            "write_scope": self.write_scope,
            "widened": self.widened,
            "riders": [
                {"sha": c.sha, "short_sha": c.short_sha, "subject": c.subject}
                for c in self.riders
            ],
            "riders_total": self.riders_total,
            "risk": self.risk.as_dict(),
            "needs_approval": self.needs_approval,
            "approval_reasons": self.approval_reasons,
            "no_checks": self.no_checks,
            "baseline": self.baseline,
            "baseline_commit": self.baseline_commit,
            "open_tasks": [
                {"ref": t.ref, "title": t.title, "state": t.state.value} for t in self.open_tasks
            ],
            "max_files": MAX_ADOPT_FILES,
        }


def preview(
    store: Store, project: Project, thread: Thread, selection: list[str] | None = None
) -> Preview:
    """Everything the adopt dialog shows, for a selection or the default one.

    The default selection is every adoptable change inside the conversation's
    grants: what the conversation was allowed to write is the likeliest thing
    the person means, and anything wider is a choice they make on purpose.
    """
    repo = Path(project.repo_path)
    policy = thread_policy(store, thread)
    write_scope = [r.path_glob for r in store.list_thread_scope(thread.id) if r.mode is ScopeMode.WRITE]
    open_tasks = [t for t in store.tasks_for_thread(thread.id) if t.state not in CLOSED_STATES]
    empty_risk = assess_paths(RiskTier.LOW, [], 0)

    def blocked(reason: str, head: str | None = None, files: list[Change] | None = None) -> Preview:
        return Preview(
            available=False, reason=reason, head=head, branch=None,
            default_branch=project.default_branch, files=files or [], selected=[],
            write_scope=write_scope, widened=[], riders=[], riders_total=0,
            risk=empty_risk, approval_reasons=[], no_checks=False, baseline="none",
            baseline_commit=None, open_tasks=open_tasks,
        )

    if not repo.exists():
        return blocked(f"the repository at {repo} is not there any more")
    head = gitutil.head_sha(repo)
    if head is None:
        return blocked("the repository has no commits yet, so there is nothing to branch from")
    try:
        tree = working_tree_changes(repo, policy, WorktreeManager(store, project).artifact_dirs())
    except gitutil.GitError as exc:
        return blocked(f"git could not read the working tree: {exc}", head=head)

    operation = gitutil.operation_in_progress(repo)
    if operation:
        return blocked(f"a {operation} is in progress - finish it first", head=head, files=tree.files)
    if not tree.files:
        return blocked("the working tree is clean - nothing has changed since the last commit", head=head)

    adoptable = {c.path: c for c in tree.files if not c.refused}
    if selection is None:
        chosen = [c for c in tree.files if not c.refused and c.in_scope]
    else:
        chosen = [adoptable[p] for p in dict.fromkeys(selection) if p in adoptable]

    consequences = _consequences(repo, project, chosen)
    runner = VerificationRunner(store, project)
    baseline, baseline_commit = _baseline_state(store, project, head)
    try:
        branch = gitutil.current_branch(repo)
    except gitutil.GitError:
        branch = None

    reason = ""
    if not adoptable:
        reason = "none of the changed files can be adopted"
    return Preview(
        available=bool(adoptable),
        reason=reason,
        head=head,
        branch=None if branch == "HEAD" else branch,
        default_branch=project.default_branch,
        files=tree.files,
        selected=[c.path for c in chosen],
        write_scope=write_scope,
        widened=consequences.widened,
        riders=consequences.riders[:MAX_RIDERS_SHOWN],
        riders_total=len(consequences.riders),
        risk=consequences.risk,
        approval_reasons=consequences.approval_reasons,
        no_checks=not runner.commands(),
        baseline=baseline,
        baseline_commit=baseline_commit,
        open_tasks=open_tasks,
    )


@dataclass
class _Consequences:
    widened: list[str]
    riders: list[gitutil.Commit]
    declared: RiskTier
    risk: RiskAssessment
    approval_reasons: list[str]


def _consequences(repo: Path, project: Project, chosen: list[Change]) -> _Consequences:
    """What a selection commits the task to, by the rules the gates will apply."""
    widened = sorted({p for c in chosen if not c.in_scope for p in c.paths})
    riders = _riders(repo, project.default_branch)
    declared = RiskTier.MEDIUM if (widened or riders) else RiskTier.LOW
    risk = assess_paths(declared, [c.path for c in chosen], sum(c.insertions + c.deletions for c in chosen))

    reasons: list[str] = []
    if widened:
        reasons.append(
            f"scope widened beyond this conversation's grants: {', '.join(widened[:5])}"
            + (f" (+{len(widened) - 5} more)" if len(widened) > 5 else "")
        )
    if riders:
        reasons.append(
            f"your branch has {len(riders)} commit(s) not on {project.default_branch}; "
            "merging would bring them too"
        )
    reasons += [r for r in risk.reasons]
    if risk.requires_human and not reasons:
        reasons.append(f"risk tier {risk.tier.value}")
    return _Consequences(widened, riders, declared, risk, reasons)


def _riders(repo: Path, default_branch: str) -> list[gitutil.Commit]:
    """Commits HEAD has that the default branch does not - the same test the review
    gate applies (`TaskPipeline._riders`), so the preview and the gate agree."""
    try:
        if not gitutil.commit_exists(repo, default_branch):
            return []
        if gitutil.is_ancestor(repo, "HEAD", default_branch):
            return []
        return gitutil.commits_between(repo, default_branch, "HEAD")
    except gitutil.GitError:
        return []


def _baseline_state(store: Store, project: Project, head: str) -> tuple[str, str | None]:
    """Which baseline an adopted task would be judged against (`baseline_for`)."""
    if store.has_baseline(project.id, head):
        return "exact", head
    latest = store.latest_baseline(project.id)
    if latest is not None:
        return "fallback", latest.commit_sha
    return "none", None


# ---------------------------------------------------------------------------
# Adopting
# ---------------------------------------------------------------------------


@dataclass
class Pick:
    """One selected path, with the fingerprint the person was shown.

    `fingerprint` is compared only when `checked`: the dashboard always sends what
    its preview said, so a file edited after the person looked is refused; the CLI
    has no preview to be stale against.
    """

    path: str
    fingerprint: str | None = None
    checked: bool = False


@dataclass
class Adopted:
    task: Task
    commit: str
    files: list[str]
    widened: list[str]
    riders: int


def adopt(
    store: Store,
    project: Project,
    thread: Thread,
    title: str,
    picks: list[Pick],
    objective: str = "",
    by: str = "",
    expected_head: str | None = None,
) -> Adopted:
    """Create a task holding exactly the selected working-tree changes.

    Leaves the task in VERIFYING with its commit on its branch; running the gates
    is `TaskPipeline.settle`, in its own process, because the checks take minutes.
    """
    title = title.strip()
    if not title:
        raise AdoptError("a title is required", status=400)
    if not picks:
        raise AdoptError("select at least one changed file", status=400)
    if len(picks) > MAX_ADOPT_FILES:
        raise AdoptError(
            f"{len(picks)} files is more than a conversation's change (the limit is "
            f"{MAX_ADOPT_FILES}) - this looks like generated output; add it to "
            ".gitignore, or commit it yourself",
            status=400,
        )

    guard = locks.adopt_lock(project.name, thread.ref)
    try:
        guard.acquire(timeout=0, holder={"thread": thread.ref})
    except locks.LockBusy:
        raise AdoptError(f"changes from {thread.ref} are already being adopted") from None
    try:
        return _adopt_locked(
            store, project, thread, title, picks, objective, by, expected_head
        )
    finally:
        guard.release()


def _adopt_locked(
    store: Store,
    project: Project,
    thread: Thread,
    title: str,
    picks: list[Pick],
    objective: str,
    by: str,
    expected_head: str | None,
) -> Adopted:
    repo = Path(project.repo_path)
    if not repo.exists():
        raise AdoptError(f"the repository at {repo} is not there any more")
    head = gitutil.head_sha(repo)
    if head is None:
        raise AdoptError("the repository has no commits yet, so there is nothing to branch from")
    if expected_head is not None and expected_head != head:
        raise AdoptError(
            "the repository's HEAD moved since these changes were shown - reload them"
        )
    operation = gitutil.operation_in_progress(repo)
    if operation:
        raise AdoptError(f"a {operation} is in progress - finish it first")

    policy = thread_policy(store, thread)
    manager = WorktreeManager(store, project)
    tree = working_tree_changes(repo, policy, manager.artifact_dirs())
    by_path = {c.path: c for c in tree.files}

    chosen: list[Change] = []
    for pick in dict((p.path, p) for p in picks).values():
        change = by_path.get(pick.path)
        if change is None:
            # From a preview, the file did change when the person looked.
            raise AdoptError(
                f"{pick.path} has no uncommitted change"
                + (" any more - reload the changes" if pick.checked else "")
            )
        if change.refused:
            raise AdoptError(f"{pick.path} cannot be adopted: {change.refused}")
        if pick.checked and pick.fingerprint != change.fingerprint:
            raise AdoptError(f"{pick.path} changed since you reviewed it - reload the changes")
        chosen.append(change)

    for other in store.tasks_for_thread(thread.id):
        if other.state in CLOSED_STATES:
            continue
        held = _committed_paths(repo, other)
        clash = [p for c in chosen for p in c.paths if p in held]
        if clash:
            raise AdoptError(
                f"{other.ref} from this conversation is still open and already holds "
                f"{clash[0]} - open it, or cancel it before adopting that file again",
                task_ref=other.ref,
            )

    consequences = _consequences(repo, project, chosen)
    grants = store.list_thread_scope(thread.id)
    scope: list[tuple[str, ScopeMode]] = [(g.path_glob, g.mode) for g in grants]
    scope += [(p, ScopeMode.WRITE) for p in consequences.widened]

    # Every refusal is behind us. From here a failure cancels the task it made.
    task = store.create_task(
        project.id,
        title,
        objective=objective.strip() or _default_objective(thread, chosen),
        risk_tier=consequences.declared,
        scope=scope,
        origin_thread_id=thread.id,
    )
    workspace_path: str | None = None
    try:
        store.set_task_state(task.id, TaskState.PLANNED)
        TaskGraph(store, project).refresh_conflicts()
        provisioned = manager.acquire(task, base=head, install=False)
        workspace_path = provisioned.workspace.path
        written = _materialize(repo, Path(workspace_path), chosen)

        # Imported here: pipeline imports the adapters, which this module's other
        # callers (the diff view) have no reason to load.
        from .pipeline import TaskPipeline

        capture = TaskPipeline(store, project).capture_changes(
            store.get_task_by_id(task.id),
            author=ADOPT_AUTHOR,
            message=_commit_message(store, task, thread, by, consequences, head),
        )
        if not capture.commit:
            raise AdoptError(
                "nothing in the selection differs from HEAD once copied "
                "(a line-ending or permission-only change?)"
            )
        missing = sorted(set(written) - set(capture.committed))
        if missing:
            raise AdoptError(f"these paths could not be committed: {', '.join(missing[:5])}")
        store.set_task_state(task.id, TaskState.VERIFYING)
    except (AdoptError, WorktreeError, gitutil.GitError, OSError) as exc:
        _abandon(store, task, exc, workspace_path)
        raise AdoptError(
            f"could not adopt the changes: {exc}. {task.ref} was cancelled"
            + (f"; its worktree is kept at {workspace_path} for inspection" if workspace_path else ""),
            task_ref=task.ref,
        ) from exc

    log.info(
        "TASK_ADOPTED_FROM_CHAT",
        f"{thread.ref} adopted {len(chosen)} change(s) as {task.ref}",
        project_id=project.id,
        task_id=task.id,
        task_ref=task.ref,
        thread_ref=thread.ref,
        files=len(chosen),
        widened=len(consequences.widened),
        riders=len(consequences.riders),
        commit=capture.commit,
        by=by or None,
    )
    return Adopted(
        task=store.get_task_by_id(task.id),
        commit=capture.commit,
        files=[c.path for c in chosen],
        widened=consequences.widened,
        riders=len(consequences.riders),
    )


def _committed_paths(repo: Path, task: Task) -> set[str]:
    """The files an open task has actually changed on its branch.

    What a duplicate is judged against - not the task's scope. A conversation
    granted `src/**` hands that whole grant to every task adopted from it, so
    comparing scopes would refuse a second adoption of entirely different files;
    comparing what was committed refuses only the same file twice, which is what
    a double click or a stale second attempt looks like.
    """
    if not task.branch or not task.base_commit:
        return set()
    try:
        summary = gitutil.diff_summary(repo, task.base_commit, task.branch)
    except gitutil.GitError:
        return set()
    return {f.path for f in summary.files} | {
        f.orig_path for f in summary.files if f.orig_path
    }


def _materialize(repo: Path, worktree: Path, chosen: list[Change]) -> list[str]:
    """Make the worktree's copy of each chosen path match the working tree's.

    Bytes and the permission bits, nothing else. Every path is resolved and
    checked to stay inside both roots, so a name git reported cannot be turned
    into a write somewhere else.
    """
    written: list[str] = []
    for change in chosen:
        if change.change == "R" and change.orig_path:
            origin = _inside(worktree, change.orig_path)
            if origin.exists():
                origin.unlink()
            written.append(change.orig_path)
        target = _inside(worktree, change.path)
        if change.change == "D":
            if target.exists():
                target.unlink()
            written.append(change.path)
            continue
        source = _inside(repo, change.path)
        if not source.is_file():
            raise AdoptError(f"{change.path} is no longer on disk - reload the changes")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        shutil.copymode(source, target)
        written.append(change.path)
    return written


def _inside(root: Path, relative: str) -> Path:
    base = root.resolve()
    target = (base / relative).resolve()
    if target != base and base not in target.parents:
        raise AdoptError(f"{relative} resolves outside {root}")
    return target


def _default_objective(thread: Thread, chosen: list[Change]) -> str:
    shown = ", ".join(c.path for c in chosen[:5])
    more = f" and {len(chosen) - 5} more" if len(chosen) > 5 else ""
    return (
        f"Land the changes adopted from conversation {thread.ref} ({shown}{more}). "
        "They must pass the project's checks and review; fix what they break "
        "without widening them."
    )


def _commit_message(
    store: Store,
    task: Task,
    thread: Thread,
    by: str,
    consequences: _Consequences,
    head: str,
) -> str:
    """The truth about where this change came from, in the history itself."""
    models: list[str] = []
    for message in store.list_messages(thread.id):
        if message.role is MessageRole.ASSISTANT and message.model_key and message.model_key not in models:
            models.append(message.model_key)
    lines = [f"{task.ref}: {task.title}", ""]
    lines.append(f"Adopted from conversation {thread.ref}" + (f" by {by}." if by else "."))
    if models:
        lines.append(f"Models that answered in it: {', '.join(models)}.")
    lines.append(
        "Working-tree changes are not attributable: this may include edits made "
        "outside the conversation."
    )
    if consequences.widened:
        lines.append(
            "Scope widened beyond the conversation's grants, so this waits for a "
            f"human review: {', '.join(consequences.widened[:10])}"
            + (f" (+{len(consequences.widened) - 10} more)" if len(consequences.widened) > 10 else "")
            + "."
        )
    if consequences.riders:
        lines.append(
            f"Based on {head[:12]}, which carries {len(consequences.riders)} commit(s) "
            "not on the default branch."
        )
    return "\n".join(lines)


def _abandon(store: Store, task: Task, exc: BaseException, workspace_path: str | None) -> None:
    """Cancel a task whose adoption failed part way, and say why."""
    current = store.get_task_by_id(task.id).state
    if current is not TaskState.CANCELLED:
        try:
            store.set_task_state(task.id, TaskState.CANCELLED)
        except Exception:  # an illegal move is reported below, not forced
            pass
    log.warning(
        "TASK_ADOPT_FAILED",
        f"{task.ref} was cancelled: adopting its changes failed: {exc}",
        project_id=task.project_id,
        task_id=task.id,
        task_ref=task.ref,
        error_type=type(exc).__name__,
        workspace=workspace_path,
    )
