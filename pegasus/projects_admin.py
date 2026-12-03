"""Removing a project, with a backup first, and restoring one from that backup.

Why this exists: a project could only be hidden or relocated, and guardrail 8
(docs/PLAN-ACCOUNTS-AND-TIERS.md §4.1: one folder, one tier, hidden projects
included) meant a repository opened as Personal before tiers existed could
never be registered in Work. Removal is what frees the folder. Guardrail 1
still holds: there is no "change tier". A removed project comes back only into
the tier it left, and a project wanted in the other tier is registered fresh,
with no history carried across.

The rules, each stated by a test in `tests/test_project_removal.py`:

- **A backup is written and verified before anything is deleted.** If the zip
  cannot be written, or reading it back does not give the rows that were
  collected, nothing is removed.
- **A backup never crosses tiers.** It is written under its own tier's home
  (`<tier home>/backups`), its manifest records the tier, and a restore into
  any other tier's database is refused.
- **Only Pegasus's own records and files go.** The project's rows (everything
  that cascades from it, plus its `setting` rows), its attachment caches, and
  worktrees under `PEGASUS_HOME/worktrees/<project>` that hold no uncommitted
  work. Never the repository folder, its branches or its commits.
- **Refused while anything is live**: a chat turn running, or a run whose agent
  is still beating.
- **A restore is refused as a whole** when the name or the folder is already a
  project in either tier, when the backup was written by a newer schema, or
  when its manifest names another tier. Original ids are kept when they are
  free; otherwise every row of that table gets a new id and every reference to
  it is rewritten the same way.

Which tables belong to a project is read from the database's own foreign keys
(`PRAGMA foreign_key_list`), not listed by hand, so a table added later is
backed up and restored without anybody remembering to add it here.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sqlite3
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import attachments, config, gitutil, obslog
from .checkpoint import agent_is_gone
from .db.store import SCHEMA_VERSION, Store
from .models import Project, utcnow

log = obslog.get_logger("projects_admin")

#: Bumped when the zip layout (not the database schema) changes.
FORMAT = 1

#: Tables a project's rows refer to but do not own. Their rows are copied into
#: the backup so a restore can find (or recreate) them, and are never deleted.
#: Only the frozen task layer reaches them (`run.agent_id`).
SHARED_TABLES = ("agent", "provider")

#: Never backed up or deleted with a project: diagnostics outlive what they
#: describe (schema.sql, `log`), and FTS shadow tables follow `memory` through
#: its triggers.
_SKIP = re.compile(r"^(log|sqlite_.*|memory_fts.*)$")


class RemovalRefused(Exception):
    """Nothing was removed; the message says why, for a person."""


class RestoreRefused(Exception):
    """Nothing was restored; the message says why, for a person."""


def backups_dir(tier: str) -> Path:
    """Where `tier`'s backups live. Under that tier's own home, so a Work backup
    is deleted with the rest of Work by a wipe, and never sits in Personal."""
    return config.tier_home(tier) / "backups"


# ---------------------------------------------------------------------------
# Which rows belong to a project
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Fk:
    column: str
    target: str
    cascade: bool
    nullable: bool


def _tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows if not _SKIP.match(r[0])]


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, bool]:
    """Column name -> whether it may be NULL."""
    return {
        r[1]: not r[3] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _fks(conn: sqlite3.Connection, table: str) -> list[_Fk]:
    nullable = _columns(conn, table)
    return [
        _Fk(column=r[3], target=r[2], cascade=str(r[6]).upper() == "CASCADE", nullable=nullable.get(r[3], True))
        for r in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
    ]


def _owned_tables(conn: sqlite3.Connection) -> list[str]:
    """Every table whose rows are owned, through a chain of ON DELETE CASCADE
    keys, by a project - in an order where a table comes after its owners."""
    tables = _tables(conn)
    fks = {t: _fks(conn, t) for t in tables}
    owned: list[str] = ["project"]
    changed = True
    while changed:
        changed = False
        for table in tables:
            if table in owned:
                continue
            if any(fk.cascade and fk.target in owned for fk in fks[table]):
                owned.append(table)
                changed = True
    return owned


def _collect(conn: sqlite3.Connection, project_id: int) -> dict[str, list[dict[str, Any]]]:
    """Every row the project owns, table by table."""
    order = _owned_tables(conn)
    ids: dict[str, set[int]] = {"project": {project_id}}
    rows: dict[str, list[dict[str, Any]]] = {
        "project": [dict(r) for r in conn.execute("SELECT * FROM project WHERE id = ?", (project_id,))]
    }
    for table in order[1:]:
        owners = [fk for fk in _fks(conn, table) if fk.cascade and fk.target in ids]
        found: dict[int, dict[str, Any]] = {}
        for fk in owners:
            parents = sorted(ids[fk.target])
            for chunk in _chunks(parents, 500):
                marks = ",".join("?" * len(chunk))
                for r in conn.execute(
                    f"SELECT * FROM {table} WHERE {fk.column} IN ({marks})", chunk
                ):
                    found[r["id"]] = dict(r)
        rows[table] = [found[k] for k in sorted(found)]
        ids[table] = set(found)
    return rows


def _chunks(items: list[int], size: int) -> Iterable[list[int]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _setting_keys(project_id: int) -> str:
    """Project-scoped settings are keyed `<name>:<project id>` (budget.py)."""
    return f"%:{project_id}"


def _settings(conn: sqlite3.Connection, project_id: int) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM setting WHERE key LIKE ?", (_setting_keys(project_id),)
        )
        if str(r["key"]).rsplit(":", 1)[-1] == str(project_id)
    ]


def _shared(conn: sqlite3.Connection, rows: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """The agent and provider rows this project's runs name, for a restore."""
    agent_ids = sorted({r["agent_id"] for r in rows.get("run", []) if r.get("agent_id") is not None})
    if not agent_ids:
        return {}
    marks = ",".join("?" * len(agent_ids))
    agents = [dict(r) for r in conn.execute(f"SELECT * FROM agent WHERE id IN ({marks})", agent_ids)]
    provider_ids = sorted({a["provider_id"] for a in agents})
    providers: list[dict[str, Any]] = []
    if provider_ids:
        marks = ",".join("?" * len(provider_ids))
        providers = [dict(r) for r in conn.execute(f"SELECT * FROM provider WHERE id IN ({marks})", provider_ids)]
    return {"agent": agents, "provider": providers}


# ---------------------------------------------------------------------------
# The zip
# ---------------------------------------------------------------------------


def _encode(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__bytes__": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def _decode(value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"__bytes__"}:
        return base64.b64decode(value["__bytes__"])
    return value


def _dump(rows: list[dict[str, Any]]) -> bytes:
    return json.dumps(
        [{k: _encode(v) for k, v in r.items()} for r in rows], ensure_ascii=False, indent=1
    ).encode("utf-8")


def _load(raw: bytes) -> list[dict[str, Any]]:
    return [{k: _decode(v) for k, v in r.items()} for r in json.loads(raw.decode("utf-8"))]


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "project"


def _attachment_files(tier: str, thread_ids: Iterable[int]) -> list[tuple[int, Path]]:
    out: list[tuple[int, Path]] = []
    for thread_id in thread_ids:
        root = attachments.thread_dir(thread_id, tier)
        if root.is_dir():
            out.extend((thread_id, p) for p in sorted(root.iterdir()) if p.is_file())
    return out


@dataclass
class Backup:
    path: Path
    manifest: dict[str, Any]

    def view(self) -> dict[str, Any]:
        m = self.manifest
        try:
            size = self.path.stat().st_size
        except OSError:
            size = 0
        return {
            "file": self.path.name,
            "project": m.get("project_name"),
            "tier": m.get("tier"),
            "repo_path": m.get("repo_path"),
            "created_at": m.get("created_at"),
            "schema_version": m.get("schema_version"),
            "size": size,
            "counts": m.get("counts", {}),
            "attachments": m.get("attachments", 0),
        }


def write_backup(store: Store, project: Project) -> Backup:
    """Write and verify a zip of everything `project` owns. Raises on any
    failure, having left no partial file behind."""
    conn = store.conn
    rows = _collect(conn, project.id)
    settings = _settings(conn, project.id)
    shared = _shared(conn, rows)
    files = _attachment_files(store.tier, (r["id"] for r in rows.get("thread", [])))
    manifest = {
        "format": FORMAT,
        "schema_version": int(conn.execute("PRAGMA user_version").fetchone()[0]),
        "tier": store.tier,
        "project_name": project.name,
        "project_id": project.id,
        "repo_path": project.repo_path,
        "created_at": utcnow(),
        "tables": list(rows),
        "counts": {t: len(r) for t, r in rows.items()},
        "settings": len(settings),
        "attachments": len(files),
    }

    folder = backups_dir(store.tier)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = folder / f"{_safe_name(project.name)}-{stamp}.zip"
    n = 1
    while target.exists():
        n += 1
        target = folder / f"{_safe_name(project.name)}-{stamp}-{n}.zip"
    partial = target.with_suffix(".zip.part")
    try:
        with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
            for table, table_rows in rows.items():
                zf.writestr(f"tables/{table}.json", _dump(table_rows))
            zf.writestr("settings.json", _dump(settings))
            for table, table_rows in shared.items():
                zf.writestr(f"shared/{table}.json", _dump(table_rows))
            for thread_id, path in files:
                zf.write(path, f"attachments/{thread_id}/{path.name}")
        _verify(partial, manifest, rows, len(files))
        os.replace(partial, target)
    except Exception:
        partial.unlink(missing_ok=True)
        raise
    log.info("PROJECT_BACKED_UP", f"{project.name} -> {target}", project_id=project.id)
    return Backup(target, manifest)


def _verify(path: Path, manifest: dict[str, Any], rows: dict[str, list[dict[str, Any]]], files: int) -> None:
    """Read the zip back and compare it with what was collected."""
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        if bad is not None:
            raise OSError(f"backup is corrupt at {bad}")
        if json.loads(zf.read("manifest.json")) != manifest:
            raise OSError("backup manifest did not read back as written")
        for table, table_rows in rows.items():
            back = _load(zf.read(f"tables/{table}.json"))
            if [r.get("id") for r in back] != [r.get("id") for r in table_rows]:
                raise OSError(f"backup of {table} did not read back as written")
        stored = [n for n in zf.namelist() if n.startswith("attachments/")]
        if len(stored) != files:
            raise OSError("backup is missing attachment files")


def read_backup(path: Path) -> Backup:
    with zipfile.ZipFile(path) as zf:
        manifest = json.loads(zf.read("manifest.json"))
    if not isinstance(manifest, dict) or "tier" not in manifest:
        raise RestoreRefused(f"{path.name} is not a Pegasus project backup.")
    return Backup(path, manifest)


def list_backups(tier: str) -> list[Backup]:
    """`tier`'s backups, newest first. A file that is not a readable backup is
    skipped rather than breaking the list."""
    folder = backups_dir(tier)
    if not folder.is_dir():
        return []
    out: list[Backup] = []
    for path in folder.glob("*.zip"):
        try:
            out.append(read_backup(path))
        except (OSError, ValueError, KeyError, zipfile.BadZipFile, RestoreRefused):
            continue
    out.sort(key=lambda b: (str(b.manifest.get("created_at") or ""), b.path.name), reverse=True)
    return out


def backup_path(tier: str, file: str) -> Path:
    """A backup named by a request, confined to `tier`'s backups folder."""
    if not file or file != Path(file).name or not file.endswith(".zip"):
        raise RestoreRefused("That is not a backup file name.")
    path = backups_dir(tier) / file
    if not path.is_file():
        raise RestoreRefused(f"No backup named {file}.")
    return path


def delete_backup(tier: str, file: str) -> None:
    path = backup_path(tier, file)
    path.unlink()
    log.info("PROJECT_BACKUP_DELETED", str(path))


# ---------------------------------------------------------------------------
# Remove
# ---------------------------------------------------------------------------


@dataclass
class RemovalResult:
    project: str
    tier: str
    backup: Backup
    counts: dict[str, int]
    removed_files: list[str] = field(default_factory=list)
    #: Pegasus-owned paths left in place, each with why (uncommitted work in a
    #: worktree, a file Windows still holds open). Reported, never hidden.
    kept: list[str] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "tier": self.tier,
            "backup": self.backup.view(),
            "backup_path": str(self.backup.path),
            "counts": self.counts,
            "removed_files": self.removed_files,
            "kept": self.kept,
        }


def live_reason(store: Store, project: Project, thread_busy: Callable[[int], bool]) -> str | None:
    """Why `project` cannot be removed right now, or None."""
    for run in store.live_runs(project.id):
        if not agent_is_gone(run):
            return "A task in this project is still running. Pause or cancel it, then remove the project."
    for row in store.conn.execute("SELECT id FROM thread WHERE project_id = ?", (project.id,)):
        if thread_busy(int(row[0])):
            return "A chat in this project is still answering. Stop it, then remove the project."
    return None


def remove_project(
    store: Store,
    project: Project,
    thread_busy: Callable[[int], bool] = lambda _id: False,
    *,
    backup: Callable[[Store, Project], Backup] = write_backup,
) -> RemovalResult:
    """Back up, then delete, everything Pegasus holds for `project`.

    `thread_busy` is asked with a thread id of this store's tier. `backup` is a
    parameter so a test can make it fail; nothing else should pass one.
    """
    reason = live_reason(store, project, thread_busy)
    if reason:
        raise RemovalRefused(reason)
    conn = store.conn
    before = _collect(conn, project.id)
    try:
        made = backup(store, project)
    except Exception as exc:
        log.warning("PROJECT_BACKUP_FAILED", f"{project.name}: {exc}", project_id=project.id)
        raise RemovalRefused(
            f"The backup could not be written ({exc}), so nothing was removed."
        ) from exc

    thread_ids = [r["id"] for r in before.get("thread", [])]
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = _collect(conn, project.id)
        if {t: len(r) for t, r in now.items()} != {t: len(r) for t, r in before.items()}:
            raise RemovalRefused(
                "The project changed while it was being backed up, so nothing was removed. Try again."
            )
        for row in _settings(conn, project.id):
            conn.execute("DELETE FROM setting WHERE key = ?", (row["key"],))
        conn.execute("DELETE FROM project WHERE id = ?", (project.id,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise

    result = RemovalResult(
        project=project.name,
        tier=store.tier,
        backup=made,
        counts={t: len(r) for t, r in before.items()},
    )
    for thread_id in thread_ids:
        _remove_tree(attachments.thread_dir(thread_id, store.tier), result)
    _remove_worktrees(project, result)
    log.info(
        "PROJECT_REMOVED",
        f"{project.name} ({store.tier}); backup {made.path.name}",
        project_id=project.id,
    )
    return result


def _remove_tree(path: Path, result: RemovalResult) -> None:
    if not path.exists():
        return
    shutil.rmtree(path, ignore_errors=True)
    if path.exists():
        result.kept.append(f"{path} (in use; delete it by hand)")
    else:
        result.removed_files.append(str(path))


def _remove_worktrees(project: Project, result: RemovalResult) -> None:
    """Task worktrees under Pegasus's home. One holding uncommitted work is
    kept: the branch is git's, but uncommitted files exist nowhere else."""
    root = config.project_worktrees(project.name)
    if not root.is_dir():
        return
    repo_gone = not Path(project.repo_path).is_dir()
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        if not repo_gone:
            try:
                dirty = bool(gitutil.git(child, "status", "--porcelain").strip())
            except gitutil.GitError:
                dirty = True  # cannot tell; keeping is the safe direction
            if dirty:
                result.kept.append(f"{child} (uncommitted work)")
                continue
        _remove_tree(child, result)
    try:
        root.rmdir()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


def restore_backup(
    store: Store,
    path: Path,
    other_tier_projects: Iterable[Project] = (),
) -> Project:
    """Bring a removed project back into `store`, which must be the tier its
    backup was written in. All or nothing."""
    made = read_backup(path)
    m = made.manifest
    if m.get("tier") != store.tier:
        raise RestoreRefused(
            f"This backup is from a {str(m.get('tier')).title()} project. A project can only be "
            f"restored into the tier it was removed from."
        )
    conn = store.conn
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if int(m.get("schema_version") or 0) > current:
        raise RestoreRefused(
            f"This backup was written by a newer Pegasus (schema v{m.get('schema_version')}, "
            f"this one is v{current}). Update Pegasus, then restore."
        )
    if int(m.get("format") or 0) > FORMAT:
        raise RestoreRefused("This backup was written by a newer Pegasus. Update Pegasus, then restore.")

    name = str(m.get("project_name") or "")
    repo = str(Path(str(m.get("repo_path") or "")).resolve())
    for p in [*store.list_projects(), *other_tier_projects]:
        if p.name == name or str(Path(p.repo_path).resolve()) == repo:
            raise RestoreRefused(
                f"“{p.name}” ({p.repo_path}) is already a {(p.tier or store.tier).title()} project, "
                "so this backup cannot be restored. A name and a folder belong to one project."
            )

    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        tables = [t for t in m.get("tables", []) if f"tables/{t}.json" in names]
        rows = {t: _load(zf.read(f"tables/{t}.json")) for t in tables}
        settings = _load(zf.read("settings.json")) if "settings.json" in names else []
        shared = {
            t: _load(zf.read(f"shared/{t}.json")) for t in SHARED_TABLES if f"shared/{t}.json" in names
        }
        images = {
            n: zf.read(n) for n in names if n.startswith("attachments/") and not n.endswith("/")
        }

    existing_tables = set(_tables(conn))
    unknown = [t for t in rows if t not in existing_tables]
    if unknown:
        raise RestoreRefused(f"This backup has tables this Pegasus does not know: {', '.join(unknown)}.")

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("PRAGMA defer_foreign_keys = ON")
        ids = _allocate(conn, rows)
        ids.update(_shared_ids(conn, shared))
        order = [t for t in _owned_tables(conn) if t in rows]
        for table in order:
            fks = _fks(conn, table)
            columns = _columns(conn, table)
            for row in rows[table]:
                values = {k: v for k, v in row.items() if k in columns}
                values["id"] = ids[table][row["id"]]
                for fk in fks:
                    old = values.get(fk.column)
                    if old is None or fk.column == "id":
                        continue
                    mapping = ids.get(fk.target)
                    if mapping is not None and old in mapping:
                        values[fk.column] = mapping[old]
                    elif fk.target in rows:
                        # A reference to a row of an owned table that was not in
                        # the project: it was outside the backup, so it cannot
                        # be honoured.
                        if not fk.nullable:
                            raise RestoreRefused(f"{table}.{fk.column} points outside the backup.")
                        values[fk.column] = None
                cols = list(values)
                conn.execute(
                    f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                    [values[c] for c in cols],
                )
        new_project_id = ids["project"][int(m["project_id"])]
        for row in settings:
            key = str(row["key"]).rsplit(":", 1)[0] + f":{new_project_id}"
            conn.execute(
                "INSERT OR REPLACE INTO setting (key, value, updated_at) VALUES (?, ?, ?)",
                (key, row["value"], row.get("updated_at") or utcnow()),
            )
        problems = [
            p for table in order for p in conn.execute(f"PRAGMA foreign_key_check({table})").fetchall()
        ]
        if problems:
            raise RestoreRefused(f"The backup's rows do not fit together ({problems[0][0]}).")
        conn.execute("COMMIT")
    except sqlite3.IntegrityError as exc:
        conn.execute("ROLLBACK")
        raise RestoreRefused(f"The backup could not be restored here ({exc}). Nothing was changed.") from exc
    except BaseException:
        conn.execute("ROLLBACK")
        raise

    thread_map = ids.get("thread", {})
    for member, raw in images.items():
        parts = member.split("/")
        if len(parts) != 3 or not parts[1].isdigit() or parts[2] != Path(parts[2]).name:
            continue
        new_thread = thread_map.get(int(parts[1]))
        if new_thread is None:
            continue
        folder = attachments.thread_dir(new_thread, store.tier)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / parts[2]).write_bytes(raw)

    restored = store.get_project_by_id(new_project_id)
    log.info("PROJECT_RESTORED", f"{restored.name} ({store.tier}) from {path.name}", project_id=restored.id)
    return restored


def _allocate(conn: sqlite3.Connection, rows: dict[str, list[dict[str, Any]]]) -> dict[str, dict[int, int]]:
    """Old id -> new id for every row. The original id when it is free."""
    out: dict[str, dict[int, int]] = {}
    for table, table_rows in rows.items():
        taken = {r[0] for r in conn.execute(f"SELECT id FROM {table}")}
        top = max([0, *taken, *(r["id"] for r in table_rows)])
        mapping: dict[int, int] = {}
        for row in table_rows:
            old = int(row["id"])
            if old in taken:
                top += 1
                mapping[old] = top
            else:
                mapping[old] = old
            taken.add(mapping[old])
        out[table] = mapping
    return out


def _shared_ids(conn: sqlite3.Connection, shared: dict[str, list[dict[str, Any]]]) -> dict[str, dict[int, int]]:
    """Map the backup's agents (and their providers) onto this database's,
    by name; recreate any that are gone."""
    providers: dict[int, int] = {}
    for p in shared.get("provider", []):
        found = conn.execute(
            "SELECT id FROM provider WHERE name = ? AND account_label IS ?",
            (p.get("name"), p.get("account_label")),
        ).fetchone()
        if found:
            providers[p["id"]] = found[0]
        else:
            providers[p["id"]] = _insert_copy(conn, "provider", p, {})
    agents: dict[int, int] = {}
    for a in shared.get("agent", []):
        found = conn.execute("SELECT id FROM agent WHERE name = ?", (a.get("name"),)).fetchone()
        if found:
            agents[a["id"]] = found[0]
        else:
            agents[a["id"]] = _insert_copy(conn, "agent", a, {"provider_id": providers.get(a.get("provider_id"))})
    return {"provider": providers, "agent": agents}


def _insert_copy(conn: sqlite3.Connection, table: str, row: dict[str, Any], overrides: dict[str, Any]) -> int:
    columns = _columns(conn, table)
    values = {k: v for k, v in row.items() if k in columns and k != "id"}
    values.update(overrides)
    cols = list(values)
    cur = conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [values[c] for c in cols],
    )
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# HTTP routes
# ---------------------------------------------------------------------------


def install_routes(
    app: Any,
    *,
    opened: Callable[..., Store],
    tier_paths: dict[str, Path],
    runtimes: Any,
    project_view: Callable[[Project], dict[str, Any]],
) -> None:
    """Remove, Remove all missing, and the backups list, on the dashboard's app.

    Kept here rather than in `api.py` so the routes sit next to the rules they
    apply. Every store is opened inside the worker thread that uses it (SQLite
    connections belong to one thread), with the tier named explicitly.
    """
    import asyncio

    from fastapi import Body, HTTPException

    from . import tiers
    from .db.store import NotFound, StoreError
    from .runtime import thread_key

    def busy(tier: str) -> Callable[[int], bool]:
        return lambda thread_id: runtimes.thread_busy(thread_key(thread_id, tier))

    def other_projects(tier: str) -> list[Project]:
        out: list[Project] = []
        for other in tiers.TIERS:
            if other == tier or not tier_paths[other].exists():
                continue
            store = opened(other)
            try:
                out.extend(store.list_projects())
            finally:
                store.close()
        return out

    def remove_one(tier: str, name: str, require_missing: bool) -> dict[str, Any]:
        store = opened(tier)
        try:
            try:
                project = store.get_project(name)
            except (NotFound, StoreError) as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            if require_missing and Path(project.repo_path).is_dir():
                raise HTTPException(
                    status_code=409,
                    detail=f"“{name}”'s folder is there after all, so it was not removed with the missing ones.",
                )
            threads = [int(r[0]) for r in store.conn.execute(
                "SELECT id FROM thread WHERE project_id = ?", (project.id,)
            )]
            try:
                result = remove_project(store, project, busy(tier))
            except RemovalRefused as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            view = result.view()
            view["thread_keys"] = [thread_key(t, tier) for t in threads]
            return view
        finally:
            store.close()

    async def stop(view: dict[str, Any]) -> dict[str, Any]:
        keys = view.pop("thread_keys", [])
        if keys:
            await runtimes.stop_threads(keys)
        return view

    @app.get("/api/project-backups")
    def project_backups() -> dict[str, Any]:
        """The active tier's removed-project backups, newest first."""
        tier = tiers.current.get()
        return {
            "tier": tier,
            "dir": str(backups_dir(tier)),
            "backups": [b.view() for b in list_backups(tier)],
        }

    @app.post("/api/projects/{name}/remove")
    async def remove_project_route(name: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Back up, then remove, one project. `{"confirm": "<project name>"}`
        is required, so no stray or replayed request removes anything."""
        if str(body.get("confirm") or "") != name:
            raise HTTPException(status_code=422, detail="confirm with the project's name")
        tier = tiers.current.get()
        return await stop(await asyncio.to_thread(remove_one, tier, name, False))

    @app.post("/api/project-removals/missing")
    async def remove_missing(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Remove exactly the projects named, each only if its folder is
        missing. The list is what the person confirmed; nothing else goes."""
        names = body.get("names")
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise HTTPException(status_code=422, detail="names must be a non-empty list of project names")
        tier = tiers.current.get()
        removed: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        for name in names:
            try:
                removed.append(await stop(await asyncio.to_thread(remove_one, tier, name, True)))
            except HTTPException as exc:
                failed.append({"project": name, "detail": str(exc.detail)})
        return {"removed": removed, "failed": failed}

    def restore_one(tier: str, file: str) -> dict[str, Any]:
        try:
            path = backup_path(tier, file)
        except RestoreRefused as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        others = other_projects(tier)
        store = opened(tier)
        try:
            try:
                project = restore_backup(store, path, others)
            except (RestoreRefused, zipfile.BadZipFile, KeyError, ValueError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"ok": True, "project": project_view(project)}
        finally:
            store.close()

    @app.post("/api/project-backups/{file}/restore")
    async def restore_route(file: str) -> dict[str, Any]:
        """Restore a removed project into the tier its backup records (and only
        that one). The backup is kept; delete it separately."""
        return await asyncio.to_thread(restore_one, tiers.current.get(), file)

    @app.post("/api/project-backups/{file}/delete")
    def delete_backup_route(file: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Permanently delete one backup. `{"confirm": "<file name>"}` required."""
        if str(body.get("confirm") or "") != file:
            raise HTTPException(status_code=422, detail="confirm with the backup's file name")
        try:
            delete_backup(tiers.current.get(), file)
        except RestoreRefused as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": True}
