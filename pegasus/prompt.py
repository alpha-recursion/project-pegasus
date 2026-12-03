"""What an agent is told when a run starts.

This is the task-scoped context packet (README section 7): the objective, the
declared file scope, the Git state, the durable project memory that bears on this
work, and - when the task has been worked on before - the checkpoint a previous
agent left behind.

It deliberately does **not** carry the whole repository or a conversation history.
What the *requester* attached (``pegasus/context.py``) is carried, and is carried
first: it is the one section a person wrote themselves, and the one they will
check to see whether the machine understood what they asked for.
Each section exists only because its source does; adding one before that would mean
inventing content, which is worse than omitting it.

The memory section carries a rule with it, in as many words: **current code
outranks memory** (Risk 7). An agent handed a remembered constraint and a file that
disagree has to know which wins, and leaving that implicit is how a stale entry
becomes a bug.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from . import context as context_mod
from . import memory as memory_mod
from .checkpoint import verification_state
from .db.store import Store
from .enums import ScopeMode, VerificationKind, WorkspaceState
from .models import Checkpoint, Project, Task, Thread, Verification, Workspace

#: How many entries of any one checkpoint list reach the prompt.
#:
#: Lower than the checkpoint's own cap on purpose. The checkpoint is a record and
#: can afford to be complete; the prompt is a budget, and a resuming agent spends
#: it reading. Forty file paths orient it; four hundred bury the objective they
#: were supposed to support.
MAX_RESUME_ITEMS = 15


def build_task_prompt(
    store: Store,
    task: Task,
    workspace: Workspace,
    checkpoint: Checkpoint | None = None,
    project: Project | None = None,
) -> str:
    """Compose the instruction for one run."""
    lines: list[str] = [
        f"You are working on task {task.ref} in an isolated Git worktree.",
        "",
        f"# Objective",
        task.objective or task.title,
        "",
    ]

    # What the requester pointed at, before the machinery. A person who attached a
    # requirements document expects the agent to have read it, and a packet that
    # carried the scope globs but not the attachments would be describing the
    # boundary of the work without describing the work.
    lines += context_mod.as_prompt_lines(store.list_context(task.id))

    scope = store.list_scope(task.id)
    writable = [s.path_glob for s in scope if s.mode is ScopeMode.WRITE]
    readable = [s.path_glob for s in scope if s.mode is ScopeMode.READ]
    if writable:
        lines += [
            "# File scope",
            "You may edit only these paths:",
            *(f"  {glob}" for glob in writable),
        ]
        if readable:
            lines += ["Additional read-only context:", *(f"  {glob}" for glob in readable)]
        # Say why, so a denial reads as a boundary rather than a malfunction.
        lines += [
            "",
            "Edits outside this scope are refused at the tool boundary because another",
            "task owns those files and is running in parallel. If the work genuinely",
            "requires a file outside your scope, stop and say so rather than working",
            "around the restriction.",
            "",
        ]

    lines += [
        "# Workspace",
        f"Branch: {task.branch or '(unset)'}",
        f"Base commit: {task.base_commit or '(unset)'}",
        f"Directory: {workspace.path}",
        "",
    ]

    if project is None:
        try:
            project = store.get_project_by_id(task.project_id)
        except Exception:
            project = None
    if project is not None:
        lines += _memory_section(store, project, task)

    if checkpoint is not None:
        lines += _resume_section(checkpoint)
    else:
        lines += _unfolded_failure_section(
            store.latest_verification(task.id, VerificationKind.TASK)
        )

    lines += [
        "# Recording why",
        "When you choose an approach over an alternative, or rule something out, record",
        "it as you go:",
        "",
        '    pegasus task decide "<what you chose>" --why "<why>" --rejected "<what you did not>"',
        "",
        "The files you change and the commit are recoverable afterwards; the reasoning",
        "is not, and nobody will ask you for it later - the next agent on this code",
        "inherits a checkpoint, not a conversation. What you record here becomes the",
        "project's durable memory once this task completes and its checks pass, so a",
        "later task does not re-litigate a question you already settled.",
        "",
        "Record the non-obvious ones: a constraint you discovered, an approach that",
        "looked right and was not, a reason a simpler option does not work here. Do not",
        "record what the diff already says.",
        "",
        "# Finishing",
        "Leave your work uncommitted in the working tree. The orchestrator commits the",
        "paths inside your write scope; committing yourself is denied by the .git floor",
        "and would skip the gate that decides what this task actually changed.",
        "Do not commit, merge, rebase onto other branches, push, or modify Git history -",
        "integration is the orchestrator's job.",
    ]
    return "\n".join(lines)


def _memory_section(store: Store, project: Project, task: Task) -> list[str]:
    """What the project has learned that bears on this task.

    Only what the repository cannot answer (section 12.1) - why an approach was
    chosen, what was tried and rejected, a constraint invisible in the source. The
    files and signatures an agent needs are in the worktree it is standing in, and
    a remembered version of those would be a stale copy competing with the truth.
    """
    entries = memory_mod.relevant(store, project, task)
    if not entries:
        return []
    return [
        "# Project memory",
        "Durable notes from earlier work on this repository. Each was recorded by a",
        "verified task and carries where to check it. **Current code outranks all of",
        "it**: where a note and the repository disagree, the repository is right and",
        "the note is stale.",
        *(f"  - {line}" for line in memory_mod.as_lines(entries)),
        "",
    ]


def _bounded(items: list[str]) -> list[str]:
    """The first `MAX_RESUME_ITEMS`, with the remainder acknowledged.

    Saying how many were dropped matters: an agent that knows a list is truncated
    goes and looks at the branch, whereas one shown a short list silently assumes
    it is the whole story.
    """
    if len(items) <= MAX_RESUME_ITEMS:
        return items
    return [*items[:MAX_RESUME_ITEMS], f"({len(items) - MAX_RESUME_ITEMS} more - read the branch)"]


def _resume_section(checkpoint: Checkpoint) -> list[str]:
    """The handoff, stated as a hint rather than as fact.

    A resuming agent verifies before it trusts (README section 19.2): the narrative
    orients it, but the branch and the tests are the evidence.

    What is *not* here is the point of the design. There is no conversation, no
    transcript, no prior prompt - a checkpoint never carried any, so none can leak
    into the next run. The agent is given what was done and what is in the way, and
    is told to confirm both against the repository.
    """
    lines = [
        "# Previous work on this task",
        "Another agent worked on this task and stopped. Treat the summary below as a",
        "hint, not as fact - read the branch and confirm before building on it.",
        "",
    ]
    if checkpoint.phase:
        lines.append(f"Phase reached: {checkpoint.phase}")
    if checkpoint.summary:
        lines.append(f"Summary: {checkpoint.summary}")
    for label, items in (
        ("Done", checkpoint.done),
        ("Not done", checkpoint.undone),
        ("Files changed", checkpoint.files_changed),
        ("Blockers", checkpoint.blockers),
    ):
        if items:
            lines += [f"{label}:", *(f"  - {item}" for item in _bounded(items))]

    lines += _git_lines(checkpoint.git_state)
    lines += _test_lines(checkpoint.test_state)
    lines.append("")
    return lines


def _unfolded_failure_section(verification: Verification | None) -> list[str]:
    """What the checks said about a branch no checkpoint describes.

    A task can reach its first agent already carrying work and a failed
    verification - changes adopted from a conversation are the common case - and
    with no checkpoint the resume section above has nothing to fold. Without this
    the agent handed a failing task would not be told what failed, which is the
    one thing it is there to fix. Only a real failure is carried: a project with
    no checks configured has not said anything is wrong.
    """
    if verification is None or verification.passed is not False:
        return []
    if (verification.detail or {}).get("no_checks"):
        return []
    lines = [
        "# Where this task stands",
        "This task's branch already carries a change that no agent made in this task",
        "(for example one adopted from a conversation), and the project's checks have",
        "judged it. Treat this as a claim to confirm against the branch, not as fact.",
        "",
    ]
    lines += _test_lines({"verification": verification_state(verification)})
    lines.append("")
    return lines


def _git_lines(git_state: dict[str, Any]) -> list[str]:
    """Where the previous agent left the repository.

    Named fields rather than the stored blob: the blob is a record for the
    orchestrator, and pasting it into a prompt spends context on keys the agent
    cannot use.
    """
    if not git_state:
        return []
    lines = ["Git left at:"]
    if git_state.get("head"):
        lines.append(f"  - head {str(git_state['head'])[:12]} on {git_state.get('branch') or '(detached)'}")
    commits = git_state.get("commits_since_base") or []
    if commits:
        lines += [f"  - commit: {subject}" for subject in _bounded(list(commits))]
    diff = git_state.get("diff") or {}
    if diff.get("churn"):
        lines.append(
            f"  - {len(diff.get('files') or [])} file(s) changed since the base commit, "
            f"{diff['churn']} lines"
        )
    if git_state.get("tracked") or git_state.get("untracked"):
        lines.append("  - the worktree still has uncommitted changes")
    return lines


def _test_lines(test_state: dict[str, Any]) -> list[str]:
    """What the checks last said, as a claim the agent can check."""
    verification = (test_state or {}).get("verification")
    if not verification:
        return []
    verdict = "passed" if verification.get("passed") else "failed"
    lines = [f"Verification last {verdict}."]
    for label, key in (
        ("still failing", "still_failing"),
        ("newly failing", "newly_failing"),
    ):
        names = verification.get(key) or []
        if names:
            lines += [f"  - {label}: {name}" for name in _bounded(list(names))]
    if not verification.get("compared_to_baseline"):
        lines.append("  - no baseline existed, so this was judged against absolute green")
    return lines


#: What the workspace section says before a run has provisioned one. The prompt is
#: rendered for inspection long before an agent exists to receive it, and a screen
#: that showed a fabricated path would be teaching the reader something untrue
#: about their own task.
UNPROVISIONED = "(a worktree is allocated when the run starts)"


def preview_task_prompt(
    store: Store,
    project: Project,
    task: Task,
    checkpoint: Checkpoint | None = None,
) -> dict[str, Any]:
    """The execution instructions as they stand, for a person to read.

    The same function the runner calls builds the text - not a second renderer.
    A preview computed anywhere else would drift from what is actually sent, and
    a prompt preview that drifts is worse than none: it answers "what did I send?"
    confidently and wrongly.

    Returns the objective and the instructions separately, because they are two
    different things and the user is entitled to see that the system did not
    quietly rewrite their request. `provisioned` says whether the workspace lines
    describe a real directory or a placeholder.
    """
    workspace = store.workspace_for_task(task.id)
    provisioned = workspace is not None
    if workspace is None:
        workspace = Workspace(
            id=0,
            project_id=project.id,
            path=UNPROVISIONED,
            branch=task.branch,
            state=WorkspaceState.PROVISIONING,
            created_at=task.created_at,
        )
    if checkpoint is None:
        checkpoint = store.latest_checkpoint(task.id)
    return {
        "objective": task.objective or task.title,
        "objective_is_title": not task.objective,
        "instructions": build_task_prompt(store, task, workspace, checkpoint, project),
        "provisioned": provisioned,
        "resumes_from_checkpoint": checkpoint is not None,
        "note": (
            "Composed by the orchestrator from your objective, the context you "
            "attached, the task's file scope and what earlier runs recorded. Your "
            "words are carried unchanged under '# Objective'. No conversation from "
            "an earlier run is included - a checkpoint never carries one."
        ),
    }


# ---------------------------------------------------------------------------
# The conversation context packet
#
# The same section-7 idea applied to a thread. It exists for the reason the task
# packet does: a model given the project's durable knowledge, what the person
# attached, and the state of the working tree answers about *this* repository
# rather than about software in general.
#
# What differs from the task packet is what a conversation has. There is no
# objective, no branch and no checkpoint; there is a transcript, an attachment
# list and a write boundary. So this reads those instead, rather than inventing
# task-shaped values to feed a shared builder.
# ---------------------------------------------------------------------------

#: How many attachments reach the packet. The same budget reasoning as
#: MAX_RESUME_ITEMS: a list long enough to bury the question is not context.
MAX_CONTEXT_ITEMS = 20


#: Said wherever a model's writes are not blocked by anything PEGASUS controls.
ADVISORY_BOUNDARY = (
    "PEGASUS cannot block file writes made by this runtime, so this is a rule you must "
    "follow yourself, not a limit a tool will enforce."
)


def _write_scope(store: Store, thread: Thread) -> list[str]:
    return [f.path_glob for f in store.list_thread_scope(thread.id) if f.mode is ScopeMode.WRITE]


def _plan_lines(enforced: bool) -> list[str]:
    lines = [
        "## Plan mode",
        "",
        "The person has put this conversation in plan mode. Do not create, edit, move "
        "or delete any file, and do not run commands that change anything.",
    ]
    if enforced:
        lines.append("PEGASUS refuses changes to the repository while plan mode is on.")
    else:
        lines.append(ADVISORY_BOUNDARY)
    lines += [
        "",
        "Read what you need, then answer with a concrete plan as your reply, in Markdown: "
        "what you would change, in which files, in what order, and how you would check it. "
        "Your answer *is* the plan - there is no ExitPlanMode tool here, so do not look for "
        "one. The person approves the plan in PEGASUS, and you will then be told to carry it out.",
    ]
    return lines


def _write_policy_lines(
    scope: list[str], can_write: bool, enforced: bool, mode: str = "auto"
) -> list[str]:
    if mode == "plan":
        return _plan_lines(enforced)
    # Only an enforced boundary can pause for the person; an advisory model's
    # writes cannot be held, so "ask" there reads as the grants alone.
    if mode == "ask" and enforced:
        return _ask_lines(scope)
    lines = ["## What you may change", ""]
    if not can_write:
        if enforced:
            lines.append(
                "Nothing yet. You can read the project and answer questions. If a change "
                "is needed, say which paths you would need and let the person grant them."
            )
        else:
            lines.append(
                "Nothing. You can read the project and answer questions, but do not "
                f"create, edit, move or delete any file. {ADVISORY_BOUNDARY} If a change "
                "is needed, say which paths you would need and let the person grant them."
            )
    elif scope:
        lines.append("You may edit these paths, and only these:")
        lines.append("")
        lines += [f"- {glob}" for glob in scope]
        lines.append("")
        if enforced:
            lines.append(
                "An edit outside them is refused by PEGASUS, not by you - if that happens, "
                "say which path you need rather than working around it."
            )
        else:
            lines.append(
                f"{ADVISORY_BOUNDARY} Do not create, edit, move or delete anything outside "
                "these paths, even if a tool would let you. If you need another path, say "
                "which one and let the person grant it."
            )
    else:
        lines.append(
            "Nothing yet. Ask the person to grant the paths you need before editing."
        )
        if not enforced:
            lines.append(ADVISORY_BOUNDARY)
    return lines


def _ask_lines(scope: list[str]) -> list[str]:
    lines = ["## What you may change", ""]
    if scope:
        lines.append("You may edit these paths without asking:")
        lines.append("")
        lines += [f"- {glob}" for glob in scope]
        lines.append("")
        lines.append(
            "Anything else is not refused outright: PEGASUS pauses the edit or command "
            "and asks the person, who may allow it once, allow the path, or refuse."
        )
    else:
        lines.append(
            "Nothing is granted in advance, but you may still edit: PEGASUS pauses each "
            "edit, and each command that writes, and asks the person first."
        )
    # Still stated as PEGASUS's refusal, not the model's judgement: a model that
    # thinks it declined on its own will look for another way round.
    lines.append(
        "When something is refused by PEGASUS - the person said no, or it is a protected "
        "path (.git, .env) that is never asked about - do not work around it; say what "
        "you need and why."
    )
    return lines


def write_policy(store: Store, thread: Thread, enforced: bool) -> str:
    """The write-boundary section alone, for a runtime that is only sent the newest message."""
    scope = _write_scope(store, thread)
    mode = getattr(thread, "permission_mode", "auto") or "auto"
    return "\n".join(_write_policy_lines(scope, bool(scope), enforced, mode))


def build_conversation_prompt(
    store: Store,
    project: Project,
    thread: Thread,
    can_write: bool = True,
    runtime: bool = False,
    enforced: bool = True,
    shell: bool = True,
) -> str:
    """What the model is told about this project, before it sees the transcript.

    Stable across the turns of a conversation on purpose. It is sent as the
    system prompt, which is the cached prefix on every provider that caches at
    all - rebuilding it per turn from volatile values would invalidate that cache
    on every message and pay full price for the whole history each time.

    Every section is omitted when its source is empty. A heading with nothing
    under it tells the model there was nothing to say, which is not the same as
    not raising the subject.
    """
    lines: list[str] = [
        f"You are working in {project.name}, a Git repository at {project.repo_path}.",
        "",
    ]

    attached = store.list_thread_context(thread.id)
    if attached:
        lines += [
            "## What the person attached",
            "",
            "They chose these specifically. Read them before looking elsewhere.",
            "",
        ]
        lines += [f"- {row.kind.value.lower()}: {row.path}" for row in attached[:MAX_CONTEXT_ITEMS]]
        if len(attached) > MAX_CONTEXT_ITEMS:
            lines.append(f"- ({len(attached) - MAX_CONTEXT_ITEMS} more)")
        lines.append("")

    remembered = memory_mod.relevant_to_thread(store, project, thread)
    if remembered:
        lines += [
            "## What this project has learned",
            "",
            # Risk 7, stated rather than implied. An agent handed a remembered
            # constraint and a file that disagree has to know which wins, and
            # leaving it implicit is how a stale entry becomes a bug.
            "These are durable notes from work that was verified and merged. "
            "**The current code always outranks them** - if a file disagrees with "
            "anything here, the file is right and the note is stale.",
            "",
        ]
        lines += [f"- {line}" for line in memory_mod.as_lines(remembered)]
        lines.append("")

    lines += _repo_lines(project)

    if not shell:
        # A model with no shell cannot list or search the tree, and guessing a
        # layout is how it asked for a manifest at the root of a repository whose
        # code lives one directory down. The paths are handed over instead.
        lines += file_map_lines(project)

    lines += _write_policy_lines(
        _write_scope(store, thread),
        can_write,
        enforced,
        getattr(thread, "permission_mode", "auto") or "auto",
    )
    lines.append("")

    # These are reached through a shell; without one the section would tell the
    # model to run commands it has just been told are refused.
    if runtime and shell:
        # A runtime provider brings its own fixed tool set and cannot be handed
        # PEGASUS's, so the route that works is the one it already has: its shell.
        # Without this section these capabilities are unreachable - which is how
        # a sixteen-turn conversation left the memory layer empty.
        lines += [
            "## PEGASUS commands available to you",
            "",
            "Run these with your shell. They are how you reach the parts of PEGASUS",
            "your own tools do not cover.",
            "",
            "**Propose something durable about this project**, when you learn "
            "something the code itself cannot tell you - why an approach was "
            "chosen, a constraint with a reason outside the source, something "
            "tried and rejected:",
            "",
            f'    pegasus memory propose "<the fact>" --why "<why>" --thread {thread.ref}',
            "",
            "It is shown to the person for confirmation and used nowhere until "
            "they agree, so say what you proposed. Do not propose anything a "
            "reader could get from the repository itself.",
            "",
            "**Delegate work too large for this conversation** to an autonomous "
            "agent, which gets its own worktree and must pass verification:",
            "",
            '    pegasus task create "<title>" --objective "<what done looks like>" \\',
            '        --scope "src/whatever/**"',
            "",
            "",
        ]

    return "\n".join(lines).strip()


def _repo_lines(project: Project) -> list[str]:
    """The working tree as it stands right now.

    Read live rather than stored: a conversation spans minutes to hours and the
    person is editing in the same tree, so a snapshot taken when the thread was
    created would be describing a repository that no longer exists.
    """
    from . import gitutil

    try:
        status = gitutil.status(project.repo_path)
    except Exception:
        # Git state is useful, not essential. A packet that fails to build
        # because a repository is mid-rebase would take the conversation with it.
        return []

    lines = ["## Git state", "", f"- branch: {status.branch or 'detached HEAD'}"]
    if status.head:
        lines.append(f"- head: {status.head[:12]}")
    changed = len(status.tracked) + len(status.untracked)
    if changed:
        lines.append(f"- {changed} uncommitted change(s) in the working tree")
    else:
        lines.append("- working tree is clean")
    lines.append("")
    return lines


# ---------------------------------------------------------------------------
# The repository's paths, for a model that cannot list them itself
# ---------------------------------------------------------------------------

ENV_FILE_MAP_MAX_FILES = "PEGASUS_FILE_MAP_MAX_FILES"
ENV_FILE_MAP_MAX_CHARS = "PEGASUS_FILE_MAP_MAX_CHARS"

#: Build and project files, by exact name: where a reader starts.
KEY_FILE_NAMES = frozenset({
    "package.json", "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt",
    "Cargo.toml", "go.mod", "pom.xml", "build.gradle", "build.gradle.kts", "Gemfile",
    "composer.json", "Makefile", "Dockerfile", "docker-compose.yml",
    "docker-compose.yaml", "README.md", "AGENTS.md", "CLAUDE.md", ".env.example",
})
#: ...and by prefix, for the config files that carry a variable suffix.
KEY_FILE_PREFIXES = (
    "tsconfig", "vite.config.", "next.config.", "vitest.config.", "jest.config.",
    "webpack.config.", "tailwind.config.", "eslint.config.", ".eslintrc",
)
#: Counted in the compact map, not listed: nobody reads a font to fix a bug.
ASSET_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".bmp", ".woff",
    ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".webm", ".pdf", ".zip",
})
MAX_KEY_FILES = 80


@dataclass(frozen=True)
class FileMapSettings:
    #: At or under both limits the whole tracked list is given, path per line.
    max_files: int = 500
    #: Also the character budget for the compact map above them.
    max_chars: int = 24_000

    @classmethod
    def from_env(cls) -> FileMapSettings:
        base = cls()

        def read(name: str, default: int) -> int:
            try:
                return max(1, int(os.environ.get(name) or default))
            except ValueError:
                return default

        return cls(
            max_files=read(ENV_FILE_MAP_MAX_FILES, base.max_files),
            max_chars=read(ENV_FILE_MAP_MAX_CHARS, base.max_chars),
        )


def file_map_lines(project: Project, settings: FileMapSettings | None = None) -> list[str]:
    """How a model without a shell finds its way: where the code is, and how to open it.

    Paths only - never contents. Read live from `git ls-files`, like the Git
    state, and survivable in the same way: a map that cannot be built is left
    out rather than taking the conversation with it.
    """
    from . import gitutil

    settings = settings or FileMapSettings.from_env()
    try:
        files = gitutil.tracked_files(project.repo_path)
    except Exception:
        return []
    if not files:
        return []

    root = Path(project.repo_path).as_posix().rstrip("/")
    example = next((f for f in files if PurePosixPath(f).name in KEY_FILE_NAMES), files[0])
    lines = [
        "## How to read this repository",
        "",
        "Shell commands are unavailable in this session: `run_command` is refused, "
        "so do not use it to explore. You also have no directory-listing or search "
        "tool here.",
        "",
        "- Find the paths you need in the file list below, and open them with `view_file`.",
        f"- `view_file` takes an exact absolute path: the repository root `{root}` "
        f"joined with a listed path, e.g. `{root}/{example}`.",
        "- Do not guess paths. If a path is listed, use it exactly; if what you "
        "need is not listed, say so rather than guessing.",
        f"- Stay inside `{root}`.",
        "",
    ]

    listing = "\n".join(files)
    if len(files) <= settings.max_files and len(listing) <= settings.max_chars:
        lines += [
            "## Repository files",
            "",
            f"All {len(files)} tracked files, relative to the repository root:",
            "",
            "```text",
            *files,
            "```",
            "",
        ]
    else:
        lines += _compact_file_map(files, settings.max_chars)
    return lines


def _compact_file_map(files: list[str], budget: int) -> list[str]:
    """A map of a repository too large to list: where things are, then as many
    exact paths as fit, shallowest directories first. What is left out is said."""
    by_dir: dict[str, list[str]] = {}
    for path in files:
        parent = str(PurePosixPath(path).parent)
        by_dir.setdefault("" if parent == "." else parent, []).append(PurePosixPath(path).name)

    top: dict[str, int] = {}
    for path in files:
        head, sep, _ = path.partition("/")
        key = f"{head}/" if sep else head
        top[key] = top.get(key, 0) + 1

    lines = [
        "## Repository files",
        "",
        f"{len(files)} tracked files - too many to list in full, so this is a map. "
        "Every path shown is exact; directories are relative to the repository root.",
        "",
        "Top level:",
    ]
    lines += [
        f"- {name} ({count} files)" if name.endswith("/") else f"- {name}"
        for name, count in sorted(top.items())
    ]

    key_files = [
        f for f in files
        if PurePosixPath(f).name in KEY_FILE_NAMES
        or PurePosixPath(f).name.startswith(KEY_FILE_PREFIXES)
    ][:MAX_KEY_FILES]
    if key_files:
        lines += ["", "Key files:", *key_files]

    lines += ["", "Files by directory (asset files are counted, not listed):"]
    used = sum(len(line) + 1 for line in lines)
    ordered = sorted(by_dir, key=lambda d: (d.count("/") + (1 if d else 0), d))
    shown = 0
    omitted_dirs: list[str] = []
    for directory in ordered:
        names = [n for n in by_dir[directory] if PurePosixPath(n).suffix.lower() not in ASSET_EXTENSIONS]
        assets = len(by_dir[directory]) - len(names)
        label = f"{directory}/" if directory else "(root)"
        line = f"{label}: {', '.join(names)}" if names else f"{label}:"
        if assets:
            line += f" (+{assets} asset files)"
        if used + len(line) + 1 > budget:
            omitted_dirs.append(directory)
            continue
        lines.append(line)
        used += len(line) + 1
        shown += len(by_dir[directory])

    if omitted_dirs:
        lines += [
            "",
            f"{len(files) - shown} more files in {len(omitted_dirs)} directories are not "
            "listed. Their directories:",
        ]
        for directory in omitted_dirs:
            entry = f"- {directory}/ ({len(by_dir[directory])} files)"
            if used + len(entry) + 1 > budget * 1.1:
                lines.append("- (more directories not shown)")
                break
            lines.append(entry)
            used += len(entry) + 1
        lines.append(
            "Paths inside those are not known to you. Ask the person for one rather "
            "than guessing."
        )
    lines.append("")
    return lines
