"""Where PEGASUS keeps its own state.

Deliberately *outside* the target repository. The orchestrator must work on any
user-selected Git repo without adding files to it, so nothing is written into the
project tree - not a state dir, not a gitignore entry, not a worktree.
"""

from __future__ import annotations

import os
from pathlib import Path

ENV_HOME = "PEGASUS_HOME"


def home() -> Path:
    """Root of PEGASUS's own state. Override with PEGASUS_HOME (tests rely on this)."""
    raw = os.environ.get(ENV_HOME)
    if raw:
        return Path(raw).expanduser().resolve()
    return Path.home() / ".pegasus"


def db_path() -> Path:
    return home() / "pegasus.db"


#: The two compartments an AI account or a project can belong to
#: (docs/PLAN-ACCOUNTS-AND-TIERS.md). Personal is the existing home; Work has
#: its own folder beneath it, so "wipe Work data" is deleting that folder.
from .tiers import TIERS  # noqa: E402  (one definition; tiers.py imports nothing)


def tier_home(tier: str) -> Path:
    """Root of one tier's state. Personal is `home()` itself, unchanged, so
    nothing existing moves; Work is `home()/work`."""
    if tier == "personal":
        return home()
    if tier == "work":
        return home() / "work"
    raise ValueError(f"unknown tier {tier!r}")


def worktrees_root() -> Path:
    """Worktrees live here, not beside the target repo, so a `git status` in the
    developer's checkout never shows the orchestrator's scratch space."""
    return home() / "worktrees"


def project_worktrees(project_name: str) -> Path:
    return worktrees_root() / project_name


def ensure_home() -> Path:
    root = home()
    root.mkdir(parents=True, exist_ok=True)
    worktrees_root().mkdir(parents=True, exist_ok=True)
    return root
