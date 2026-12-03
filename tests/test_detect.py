from __future__ import annotations

import json
from pathlib import Path

from pegasus.detect import detect
from pegasus.enums import CheckKind


def test_node_project_uses_its_own_scripts_and_runner(tmp_path: Path):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run", "lint": "eslint .", "build": "vite build"}}),
        encoding="utf-8",
    )
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")

    det = detect(tmp_path)
    assert det.stack["languages"] == ["node"]
    assert det.stack["node"]["package_manager"] == "pnpm"
    assert det.command_for(CheckKind.TEST).command == "pnpm run test"
    # No typecheck script, but a tsconfig - fall back rather than skip the check.
    assert det.command_for(CheckKind.TYPECHECK).command == "npx tsc --noEmit"
    assert "node_modules" in det.provision_profile["artifact_dirs"]


def test_python_project_detects_uv_and_tools(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.ruff]\nline-length = 100\n[tool.mypy]\nstrict = true\n", encoding="utf-8"
    )
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")

    det = detect(tmp_path)
    assert det.stack["python"]["package_manager"] == "uv"
    assert det.command_for(CheckKind.TEST).command == "uv run pytest"
    assert det.command_for(CheckKind.LINT).command == "uv run ruff check ."
    assert ".venv" in det.provision_profile["artifact_dirs"]
    assert "~/.cache/uv" in det.provision_profile["shared_caches"]


def test_polyglot_repo_reports_every_language(tmp_path: Path):
    (tmp_path / "go.mod").write_text("module x\n", encoding="utf-8")
    (tmp_path / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
    det = detect(tmp_path)
    assert set(det.stack["languages"]) == {"go", "rust"}


def test_make_only_fills_gaps(tmp_path: Path):
    (tmp_path / "go.mod").write_text("module x\n", encoding="utf-8")
    (tmp_path / "Makefile").write_text("test:\n\tgo test ./...\nlint:\n\tgolangci-lint run\n", encoding="utf-8")
    det = detect(tmp_path)
    # Go already claimed TEST; make must not override it.
    assert det.command_for(CheckKind.TEST).command == "go test ./..."


def test_secret_requirement_is_flagged_not_solved(tmp_path: Path):
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("API_KEY=\n", encoding="utf-8")
    profile = detect(tmp_path).provision_profile
    assert profile["requires_secrets"] is True
    assert profile["env_templates"] == [".env.example"]


def test_unknown_repo_detects_nothing_and_does_not_crash(tmp_path: Path):
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    det = detect(tmp_path)
    assert det.stack["languages"] == []
    assert det.commands == []
