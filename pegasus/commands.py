"""A project's own slash commands: `.claude/commands/**/*.md` in the repository.

The same files Claude Code reads, so a command a person already wrote for
Claude Code works in Pegasus's composer too. The composer expands the command
itself (`expandCommand` in web/src/screens/chat/Slash.tsx: the file's text with
`$ARGUMENTS` replaced) and sends the result as an ordinary message, which is why
the same command also works on Gemini.

Read-only and bounded: only `.md` files under that one folder, at most
`MAX_COMMANDS` of them and `MAX_BYTES` each, and never a path outside the
repository (a symlink pointing out is skipped).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

MAX_COMMANDS = 200
MAX_BYTES = 20_000
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _frontmatter(text: str) -> tuple[dict[str, str], str]:
    """`---\\nkey: value\\n---\\nbody` -> ({key: value}, body). Lenient."""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end < 0:
        return {}, text
    meta: dict[str, str] = {}
    for line in text[3:end].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip().strip("\"'")
    return meta, text[end + 4 :].lstrip("\r\n")


def project_commands(repo_path: str | Path) -> list[dict[str, Any]]:
    """`[{name, description, body}]`, sorted by name. Empty when there are none."""
    root = Path(repo_path).resolve()
    folder = root / ".claude" / "commands"
    if not folder.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(folder.rglob("*.md")):
        if len(out) >= MAX_COMMANDS:
            break
        try:
            real = path.resolve()
            real.relative_to(root)  # a link pointing out of the repository is not this project's
            if not real.is_file() or real.stat().st_size > MAX_BYTES:
                continue
            text = real.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        parts = path.relative_to(folder).with_suffix("").parts
        if not all(_NAME.match(p) for p in parts):
            continue
        meta, body = _frontmatter(text)
        first = next((ln.strip("# ").strip() for ln in body.splitlines() if ln.strip()), "")
        out.append(
            {
                # Claude Code names a command in a subfolder `folder:name`.
                "name": ":".join(parts),
                "description": (meta.get("description") or first)[:160],
                "argument_hint": meta.get("argument-hint", "")[:80],
                "body": body,
            }
        )
    return out

