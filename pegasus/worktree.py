"""Worktree manager: provisioning, scoped test environments, and retention.

Where [gitutil](gitutil.py) knows how to run git, this module decides *policy*:
where a task's workspace lives, what has to be installed before an agent can do
useful work, what environment that work runs with, and when the directory may be
reclaimed.

Three things here are easy to underestimate and are the reason this is its own
build step (README sections 11.1 to 11.3):

  Provisioning is the real concurrency cap. A worktree shares `.git` and the
  tracked files, and nothing else - no node_modules, no virtualenv, no build
  cache. On a mid-sized repo that is minutes and gigabytes per task. The answer is
  two-sided: redirect package-manager caches into one shared store so a fresh
  install is mostly copying, and reuse released workspaces whose artifact dirs are
  already populated.

  Secrets never enter a worktree. `.env` is gitignored, so a fresh worktree lacks
  it, tests that need it fail, and the obvious fix - copying the developer's real
  credentials into every agent workspace - is exactly what must not happen. A
  worktree gets a generated, scoped environment; a task that genuinely needs a live
  credential is a human gate, not an automatic grant.

  Every workspace needs a defined end of life, bounded by age and by count,
  whichever binds first - and a worktree outlives its task's merge so a failure
  stays inspectable.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import config, gitutil, proc
from .db.store import Store
from .enums import WorkspaceState
from .models import Project, Task, Workspace

#: Default install timeout. A cold `npm ci` on a large repo genuinely takes minutes.
INSTALL_TIMEOUT = 1800

#: Retention defaults (section 11.3). Age and count both apply; whichever binds
#: first wins, so a burst of tasks cannot fill the disk and a quiet week cannot
#: leave stale trees around forever.
DEFAULT_MAX_AGE_DAYS = 7
DEFAULT_MAX_WORKSPACES = 20

#: Environment variable names that look like credentials. Used two ways: to strip
#: the developer's real secrets out of the environment provisioning runs with, and
#: to decide which keys in a `.env` template get a generated dummy value.
SECRET_PATTERN = re.compile(
    r"(SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE|CREDENTIAL|API_?KEY|ACCESS_?KEY|AUTH|SESSION|SALT|"
    r"CERT|SIGNING|WEBHOOK)",
    re.IGNORECASE,
)

#: Keys that are safe to leave as the template's own value: they are addresses and
#: switches, not credentials.
SAFE_KEY_PATTERN = re.compile(r"(HOST|PORT|URL|URI|ENV|MODE|DEBUG|LOG|LEVEL|TIMEOUT|REGION|NAME)", re.IGNORECASE)


class WorktreeError(Exception):
    pass


@dataclass
class StepResult:
    """One provisioning command and how it went."""

    command: str
    returncode: int
    seconds: float
    stdout_tail: str = ""
    stderr_tail: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass
class ProvisionResult:
    workspace: Workspace
    reused: bool
    seconds: float
    steps: list[StepResult] = field(default_factory=list)
    env_written: bool = False

    @property
    def ok(self) -> bool:
        return all(step.ok for step in self.steps)

    @property
    def failed_steps(self) -> list[StepResult]:
        return [s for s in self.steps if not s.ok]


def slugify(text: str, max_length: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_length].rstrip("-")


class WorktreeManager:
    """Owns the lifecycle of one project's workspaces."""

    def __init__(self, store: Store, project: Project) -> None:
        self.store = store
        self.project = project
        self.repo = Path(project.repo_path)

    # ---- naming -----------------------------------------------------------

    @property
    def branch_prefix(self) -> str:
        return self.store.get_setting("branch_prefix", "pegasus")

    def branch_name(self, task: Task) -> str:
        """Branch per task. The ref is first so branches sort in creation order and
        a human can map one back to a task without a lookup."""
        slug = slugify(task.title)
        stem = f"{task.ref.lower()}-{slug}" if slug else task.ref.lower()
        return f"{self.branch_prefix}/{stem}"

    def workspace_root(self) -> Path:
        return config.project_worktrees(self.project.name)

    def workspace_path(self, task: Task) -> Path:
        return self.workspace_root() / task.ref

    # ---- provisioning -----------------------------------------------------

    def acquire(
        self,
        task: Task,
        base: str | None = None,
        install: bool = True,
        reuse: bool = True,
    ) -> ProvisionResult:
        """Give `task` a ready workspace, reusing one when possible.

        `base` defaults to the project's default branch. It is recorded on the task
        so verification later knows which commit to judge against - a task's diff
        and its baseline must refer to the same starting point.
        """
        existing = self.store.workspace_for_task(task.id)
        if existing is not None:
            raise WorktreeError(
                f"{task.ref} already occupies {existing.path} ({existing.state.value})"
            )

        base = base or self.project.default_branch
        if not gitutil.commit_exists(self.repo, base):
            raise WorktreeError(f"base revision {base!r} does not exist in {self.repo}")
        base_sha = gitutil.rev_parse(self.repo, base)
        branch = self.branch_name(task)
        started = time.monotonic()

        candidate = self._pick_reusable() if reuse else None
        if candidate is not None:
            workspace = self._reuse(candidate, task, branch, base_sha)
            reused = True
        else:
            workspace = self._create(task, branch, base_sha)
            reused = False

        result = ProvisionResult(workspace=workspace, reused=reused, seconds=0.0)
        path = Path(workspace.path)

        # A reused workspace already has its artifact dirs, which is the whole
        # point; installing again would throw away the saving.
        if install and not reused:
            result.steps = self._run_install(path)
        result.env_written = self._write_scoped_env(path)

        result.seconds = time.monotonic() - started
        self.store.update_task_git(task.id, branch=branch, base_commit=base_sha)
        result.workspace = self.store.update_workspace(
            workspace.id,
            state=WorkspaceState.READY,
            provision_seconds=result.seconds,
            disk_bytes=self._measure_disk(path),
            touch=True,
        )
        return result

    def acquire_shared(
        self,
        name: str,
        branch: str,
        base: str | None = None,
        install: bool = True,
    ) -> ProvisionResult:
        """A long-lived workspace that belongs to no task.

        The integration gate needs one: a checkout of the integration branch that
        every task merges into, which therefore must *not* come from the task pool
        and must *not* be reset between uses - its accumulated merges are the point.
        So it is addressed by name rather than by task, and reused in place.

        A task-owned workspace is never handed out here and this one is never
        handed to a task: the two have opposite lifetimes, and sharing the pool
        between them would eventually reset the integration branch to a task's base.
        """
        path = self.workspace_root() / name
        base = base or self.project.default_branch
        if not gitutil.commit_exists(self.repo, base):
            raise WorktreeError(f"base revision {base!r} does not exist in {self.repo}")

        existing = self.store.find_workspace_by_path(path)
        started = time.monotonic()

        if existing is not None and path.exists():
            current = gitutil.current_branch(path)
            if current != branch:
                gitutil.git(path, "checkout", "-q", branch)
            result = ProvisionResult(workspace=existing, reused=True, seconds=0.0)
        else:
            if existing is not None:
                # The row outlived its directory; a fresh checkout replaces it.
                self.store.delete_workspace(existing.id)
            if not gitutil.branch_exists(self.repo, branch):
                gitutil.create_branch(self.repo, branch, base)
            workspace = self.store.create_workspace(
                self.project.id, path=path, branch=branch
            )
            try:
                gitutil.add_worktree(self.repo, path, branch, base=base)
            except gitutil.GitError:
                self.store.delete_workspace(workspace.id)
                raise
            result = ProvisionResult(workspace=workspace, reused=False, seconds=0.0)
            if install:
                result.steps = self._run_install(path)
            result.env_written = self._write_scoped_env(path)

        result.seconds = time.monotonic() - started
        result.workspace = self.store.update_workspace(
            result.workspace.id,
            state=WorkspaceState.READY,
            branch=branch,
            provision_seconds=result.seconds,
            touch=True,
        )
        return result

    def _pick_reusable(self) -> Workspace | None:
        """A released workspace is reusable if its directory is still there and holds
        no unfinished work.

        Only RELEASED workspaces are candidates, which is what keeps the shared
        integration checkout - permanently READY and owned by no task - out of the
        pool.
        """
        for candidate in self.store.reusable_workspaces(self.project.id):
            path = Path(candidate.path)
            if not path.exists():
                continue
            try:
                if self._holds_unfinished_work(path):
                    continue
            except gitutil.GitError:
                continue
            return candidate
        return None

    def _holds_unfinished_work(self, path: Path) -> bool:
        """Whether reusing this workspace would destroy something.

        Artifact dirs are untracked by definition, so the plain dirty check would
        reject every Node or Python workspace and the warm pool would never fire.
        They are exactly what reuse is trying to keep, so they do not count.
        Anything else - a modified tracked file, a stray new file - is somebody's
        work, and `reset --hard` is not the orchestrator's call to make.
        """
        st = gitutil.status(path)
        if st.tracked:
            return True
        artifacts = self._artifact_dirs()
        return any(
            not any(p == a or p.startswith(f"{a}/") for a in artifacts) for p in st.untracked
        )

    def _create(self, task: Task, branch: str, base: str) -> Workspace:
        path = self.workspace_path(task)
        workspace = self.store.create_workspace(
            self.project.id, path=path, task_id=task.id, branch=branch
        )
        try:
            gitutil.add_worktree(self.repo, path, branch, base=base)
        except gitutil.GitError:
            # Do not leave a row claiming a workspace that was never created.
            self.store.delete_workspace(workspace.id)
            raise
        return self.store.update_workspace(workspace.id, touch=True)

    def _reuse(self, workspace: Workspace, task: Task, branch: str, base: str) -> Workspace:
        """Repoint an existing checkout at a new task branch, keeping artifact dirs.

        Untracked files are cleaned *except* the artifact dirs - otherwise the
        previous task's stray files leak into the next one, which would be a far
        subtler bug than a slow install.
        """
        path = Path(workspace.path)
        keep = self._artifact_dirs()
        gitutil.git(path, "reset", "--hard", "--quiet")
        clean_args = ["clean", "-fdq"]
        for artifact in keep:
            clean_args.extend(["-e", artifact])
        gitutil.git(path, *clean_args)
        gitutil.git(path, "checkout", "-q", "-b", branch, base)
        return self.store.update_workspace(
            workspace.id,
            state=WorkspaceState.PROVISIONING,
            task_id=task.id,
            branch=branch,
            touch=True,
        )

    # ---- environment ------------------------------------------------------

    def _profile(self) -> dict[str, Any]:
        return self.project.provision_profile or {}

    def artifact_dirs(self) -> list[str]:
        """Directories provisioning creates. Untracked by definition, so anything
        deciding what "changed" has to exclude them or every workspace looks dirty."""
        return list(self._profile().get("artifact_dirs", []))

    def _artifact_dirs(self) -> list[str]:
        return self.artifact_dirs()

    def cache_dir(self, name: str) -> Path:
        path = config.home() / "caches" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def build_env(self, worktree: Path) -> dict[str, str]:
        """The environment provisioning and, later, verification run with.

        Two deliberate properties: the developer's own credentials are stripped
        rather than inherited, and package-manager caches point at one shared store
        so parallel worktrees are not each downloading the same packages.
        """
        env = {k: v for k, v in os.environ.items() if not SECRET_PATTERN.search(k)}
        for var, subdir in self._profile().get("cache_env", {}).items():
            env[var] = str(self.cache_dir(subdir))
        env["PEGASUS_WORKSPACE"] = str(worktree)
        # Signals to any tooling that reads it that this is an automated,
        # non-production context.
        env.setdefault("CI", "1")
        env.setdefault("NODE_ENV", "test")
        return env

    def _write_scoped_env(self, worktree: Path) -> bool:
        """Generate a `.env` from the repo's templates. Never copies a real one.

        Values that look like credentials get generated dummies: the goal is that
        the application boots and its tests run, not that it can reach any real
        service. A task that truly needs a live credential is a human gate.
        """
        templates = self._profile().get("env_templates", [])
        if not templates:
            return False
        target = worktree / ".env"
        if target.exists():
            return False

        lines: list[str] = [
            "# Generated by PEGASUS for an isolated task workspace.",
            "# Values are scoped test placeholders, never real credentials.",
        ]
        seen: set[str] = set()
        for template_name in templates:
            source = worktree / template_name
            if not source.exists():
                continue
            for raw in source.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                lines.append(f"{key}={self._scoped_value(key, value.strip())}")

        if len(lines) == 2:
            return False
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return True

    @staticmethod
    def _scoped_value(key: str, template_value: str) -> str:
        if SECRET_PATTERN.search(key):
            return f"pegasus-test-{secrets.token_hex(16)}"
        if template_value and SAFE_KEY_PATTERN.search(key):
            return template_value
        return template_value or "pegasus-test"

    # ---- install ----------------------------------------------------------

    def install_commands(self) -> list[str]:
        return list(self._profile().get("install_commands", []))

    def ensure_installed(self, workspace: Workspace) -> list[StepResult]:
        """Install into a workspace that was acquired without it, and only then.

        A workspace can be acquired with `install=False` when the caller needs
        the checkout *now* and the dependencies later - adopting a conversation's
        changes does, because the copy has to happen while the person is looking
        at the preview and the install can take minutes. Whether that later step
        is needed is read off the workspace rather than remembered: its artifact
        dirs are present exactly when an install (or a warm reuse) put them there.
        A profile that names no artifact dirs gives nothing to read, so it installs
        - recorded install commands are safe to repeat, skipping them is not.
        """
        commands = self.install_commands()
        if not commands:
            return []
        path = Path(workspace.path)
        artifacts = self.artifact_dirs()
        if artifacts and all((path / a).exists() for a in artifacts):
            return []
        return self._run_install(path)

    def _run_install(self, worktree: Path) -> list[StepResult]:
        """Run the project's recorded install commands in the worktree.

        Only recorded commands run - they are discovered at `init` and overridable,
        which keeps this an allowlist rather than arbitrary execution.
        """
        env = self.build_env(worktree)
        results: list[StepResult] = []
        for command in self.install_commands():
            started = time.monotonic()
            # Through `proc.run`: a package manager spawns compilers and download
            # workers, and killing only the shell leaves them writing into the
            # worktree long after the step was supposed to have been abandoned.
            completed = proc.run(
                command,
                timeout=INSTALL_TIMEOUT,
                cwd=worktree,
                shell=True,
                env=env,
            )
            if completed.timed_out:
                tail = f"timed out after {INSTALL_TIMEOUT}s"
            elif completed.error is not None:
                tail = completed.error
            else:
                tail = completed.stderr[-2000:]
            results.append(
                StepResult(
                    command=command,
                    returncode=completed.returncode,
                    seconds=time.monotonic() - started,
                    stdout_tail=completed.stdout[-2000:],
                    stderr_tail=tail,
                )
            )
        return results

    @staticmethod
    def _measure_disk(path: Path) -> int:
        total = 0
        for root, _dirs, files in os.walk(path, onerror=lambda _e: None):
            for name in files:
                try:
                    total += (Path(root) / name).stat().st_size
                except OSError:
                    continue
        return total

    # ---- lifecycle --------------------------------------------------------

    def mark_in_use(self, workspace_id: int) -> Workspace:
        return self.store.update_workspace(
            workspace_id, state=WorkspaceState.IN_USE, touch=True
        )

    def release_to_ready(self, workspace_id: int) -> Workspace:
        """A run finished; the workspace is idle but still the task's.

        Distinct from `release`, which hands it back to the pool: a task between
        runs - waiting for a handoff, say - must keep its worktree, because that is
        where its uncommitted work is.
        """
        workspace = self.store.get_workspace(workspace_id)
        if workspace.state is WorkspaceState.IN_USE:
            return self.store.update_workspace(
                workspace_id, state=WorkspaceState.READY, touch=True
            )
        return workspace

    def release(self, workspace_id: int) -> Workspace:
        """Hand a workspace back. The directory stays: a merged task's worktree is
        still where a later failure gets inspected. Releasing only says nobody is
        working in it, which also makes it a reuse candidate."""
        workspace = self.store.get_workspace(workspace_id)
        if self.store.workspace_has_live_run(workspace_id):
            raise WorktreeError(
                f"workspace {workspace.path} still backs a live run; terminate it first"
            )
        return self.store.update_workspace(
            workspace_id, state=WorkspaceState.RELEASED, touch=True, clear_task=True
        )

    def reclaim(
        self, workspace_id: int, force: bool = False, delete_branch: bool = False
    ) -> Workspace:
        """Remove the directory for good.

        The branch survives by default - Git owns the code, and discarding a task's
        commits because its scratch directory aged out would be the orchestrator
        destroying work it does not own.
        """
        workspace = self.store.get_workspace(workspace_id)
        if self.store.workspace_has_live_run(workspace_id):
            raise WorktreeError(f"workspace {workspace.path} still backs a live run")

        path = Path(workspace.path)
        if path.exists():
            try:
                gitutil.remove_worktree(self.repo, path, force=force)
            except gitutil.GitError:
                if not force:
                    raise
                shutil.rmtree(path, ignore_errors=True)
                gitutil.prune_worktrees(self.repo)
        else:
            gitutil.prune_worktrees(self.repo)

        if delete_branch and workspace.branch and gitutil.branch_exists(self.repo, workspace.branch):
            gitutil.delete_branch(self.repo, workspace.branch, force=True)

        return self.store.update_workspace(
            workspace_id, state=WorkspaceState.RECLAIMED, clear_task=True
        )

    # ---- retention --------------------------------------------------------

    def gc(
        self,
        max_age_days: int | None = None,
        max_count: int | None = None,
        force: bool = False,
    ) -> list[Workspace]:
        """Reclaim released workspaces past retention.

        Age and count both apply and the stricter one wins. Only RELEASED
        workspaces are eligible: one that is provisioning, ready or in use belongs
        to live work, whatever its age.
        """
        max_age_days = (
            max_age_days
            if max_age_days is not None
            else self.store.get_setting("retention_max_age_days", DEFAULT_MAX_AGE_DAYS)
        )
        max_count = (
            max_count
            if max_count is not None
            else self.store.get_setting("retention_max_workspaces", DEFAULT_MAX_WORKSPACES)
        )

        released = self.store.reusable_workspaces(self.project.id)  # newest first
        cutoff = datetime.now().astimezone() - timedelta(days=max_age_days)

        doomed: list[Workspace] = []
        for index, workspace in enumerate(released):
            too_many = index >= max_count
            stamp = workspace.last_used_at or workspace.created_at
            try:
                too_old = datetime.fromisoformat(stamp) < cutoff
            except ValueError:
                too_old = False
            if too_many or too_old:
                doomed.append(workspace)

        reclaimed: list[Workspace] = []
        for workspace in doomed:
            if self.store.workspace_has_live_run(workspace.id):
                continue
            reclaimed.append(self.reclaim(workspace.id, force=force))
        return reclaimed

    # ---- reconciliation ---------------------------------------------------

    def reconcile(self) -> list[str]:
        """Repair disagreements between the workspace table and the filesystem.

        Called at startup, when the database may claim workspaces that Git and the
        disk no longer have - or hold Git registrations nothing in the database
        knows about.
        """
        repairs: list[str] = []

        for workspace in self.store.list_workspaces(self.project.id):
            if workspace.state is WorkspaceState.RECLAIMED:
                continue
            path = Path(workspace.path)
            if not path.exists():
                self.store.update_workspace(
                    workspace.id, state=WorkspaceState.RECLAIMED, clear_task=True
                )
                repairs.append(f"{workspace.path}: directory gone, marked RECLAIMED")
                continue
            # Provisioning that never finished left a half-built tree behind; it is
            # not safe to hand to an agent, but the directory is real.
            if workspace.state is WorkspaceState.PROVISIONING and not self.store.workspace_has_live_run(
                workspace.id
            ):
                self.store.update_workspace(
                    workspace.id, state=WorkspaceState.RELEASED, clear_task=True
                )
                repairs.append(f"{workspace.path}: interrupted provisioning, marked RELEASED")
            elif workspace.state is WorkspaceState.IN_USE and not self.store.workspace_has_live_run(
                workspace.id
            ):
                self.store.update_workspace(workspace.id, state=WorkspaceState.READY)
                repairs.append(f"{workspace.path}: no live run, marked READY")

        known = {Path(w.path).resolve() for w in self.store.list_workspaces(self.project.id)}
        for entry in gitutil.list_worktrees(self.repo):
            if entry.path == self.repo.resolve():
                continue
            if entry.prunable or not entry.exists:
                gitutil.prune_worktrees(self.repo)
                repairs.append(f"{entry.path}: stale git registration pruned")
            elif entry.path not in known and entry.path.is_relative_to(self.workspace_root()):
                # Ours by location but absent from the database - adopt it rather
                # than orphaning a real checkout.
                self.store.create_workspace(
                    self.project.id,
                    path=entry.path,
                    branch=entry.branch,
                    state=WorkspaceState.RELEASED,
                )
                repairs.append(f"{entry.path}: untracked worktree adopted as RELEASED")
        return repairs

    # ---- reporting --------------------------------------------------------

    def usage(self) -> dict[str, Any]:
        """Provisioning cost, measured rather than guessed.

        The scheduler will need this to derive a safe concurrency cap; it is only
        recorded here, never acted on.
        """
        workspaces = [
            w
            for w in self.store.list_workspaces(self.project.id)
            if w.state is not WorkspaceState.RECLAIMED
        ]
        timings = [w.provision_seconds for w in workspaces if w.provision_seconds]
        sizes = [w.disk_bytes for w in workspaces if w.disk_bytes]
        return {
            "workspaces": len(workspaces),
            "disk_bytes": sum(sizes),
            "mean_provision_seconds": (sum(timings) / len(timings)) if timings else None,
            "max_provision_seconds": max(timings) if timings else None,
        }
