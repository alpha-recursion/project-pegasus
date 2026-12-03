"""Wipe Work data (phase 3.5d, docs/PLAN-ACCOUNTS-AND-TIERS.md §6).

The reason Work is a separate Pegasus home rather than a column: leaving an
employer means deleting one folder, with nothing of it left mixed into Personal.
This is that deletion, made safe.

What it removes: Pegasus's own Work state - the Work database (projects, chats,
memory, settings), every Work account's login folder, attachments, the Work
usage cache. What it never touches: the repositories themselves (a person's
code is not Pegasus's to delete), and anything Personal.

The order matters. Work accounts are signed out first, so a login is ended
rather than only forgotten; then the folder goes. A folder that holds a
repository, or that is not a `work` folder at all, is refused outright - a
wrong path here destroys work nobody can recover.
"""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import config, obslog

log = obslog.get_logger("wipe")

#: Typed by the person to confirm, and required by the API: a stray request, a
#: replayed call or a mis-click cannot wipe anything.
CONFIRM_PHRASE = "wipe work data"


class WipeRefused(Exception):
    """Nothing was deleted; the message says why."""


@dataclass
class WipeResult:
    #: The folders the wipe was asked to delete, for a person to finish by hand.
    folders: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    signed_out: list[str] = field(default_factory=list)
    #: Paths that could not be deleted (Windows keeps a file open a moment
    #: after its process exits). Reported, never hidden: "wiped" must be true.
    leftover: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.leftover

    def as_dict(self) -> dict:
        return {
            "folders": self.folders,
            "removed": self.removed,
            "signed_out": self.signed_out,
            "leftover": self.leftover,
            "complete": self.complete,
        }


def work_roots(work_db: Path | None = None) -> list[Path]:
    """Every folder that holds Work state: the tier home, and the folder of the
    Work database when it lives elsewhere (only in tests)."""
    roots = [config.tier_home("work")]
    if work_db is not None and work_db.parent not in roots:
        roots.append(work_db.parent)
    return roots


def _check_root(root: Path, repo_paths: list[str]) -> None:
    resolved = root.resolve()
    if resolved.name != "work":
        raise WipeRefused(f"{root} is not a Work data folder; nothing was deleted.")
    if resolved == config.home().resolve() or resolved in config.home().resolve().parents:
        raise WipeRefused(f"{root} contains all of Pegasus's data; nothing was deleted.")
    for repo in repo_paths:
        repo_path = Path(repo).resolve()
        if repo_path == resolved or resolved in repo_path.parents:
            raise WipeRefused(
                f"The Work project folder {repo} is inside {root}. "
                "Pegasus never deletes a repository; move it out first. Nothing was deleted."
            )


def wipe_work(work_db: Path | None = None, repo_paths: list[str] | None = None) -> WipeResult:
    """Sign every Work account out, then delete the Work folders.

    The caller stops Work's CLI processes and refuses while a Work turn runs;
    this function owns only the accounts and the files.
    """
    from . import accounts

    roots = work_roots(work_db)
    for root in roots:
        _check_root(root, repo_paths or [])

    result = WipeResult(folders=[str(r) for r in roots])
    try:
        work_accounts = accounts.list_accounts("work")
    except RuntimeError:
        work_accounts = []  # an unreadable registry is about to be deleted anyway
    for account in work_accounts:
        try:
            accounts.cancel_login(account.key)
        except Exception:  # noqa: BLE001 - a sign-in that cannot be cancelled is deleted below
            pass
        if account.provider == "claude_code" and account.folder is not None and account.folder.exists():
            try:
                accounts._logout(account)
                result.signed_out.append(account.name)
            except Exception as exc:  # noqa: BLE001 - deleting the folder still ends the login locally
                log.warning("WIPE_SIGN_OUT_FAILED", f"{account.key}: {exc}", error_type=type(exc).__name__)
        accounts.forget(account.key)

    for root in roots:
        if not root.exists():
            continue
        for attempt in range(3):
            shutil.rmtree(root, ignore_errors=True)
            if not root.exists():
                break
            time.sleep(0.5)  # a just-stopped process may still hold a file on Windows
        if root.exists():
            result.leftover += [str(p) for p in sorted(root.rglob("*"))[:20]] or [str(root)]
        else:
            result.removed.append(str(root))
    log.info(
        "WORK_DATA_WIPED",
        f"removed {len(result.removed)} folder(s), signed out {len(result.signed_out)} account(s)",
        complete=result.complete,
    )
    return result
