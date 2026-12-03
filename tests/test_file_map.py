"""The repository's paths, handed to a model that cannot list them.

Measured against agy 1.2.9: in headless mode `run_command` is refused (with or
without `--sandbox`) and the model is never offered `list_dir`, `find_by_name` or
`grep_search`. `view_file` works - with an exact path. A Gemini turn asked about a
repository whose code lives under `frontend/` guessed `package.json` at the root
and gave up. So the packet carries the tracked paths, from the registered root.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from pegasus import prompt as prompt_mod
from pegasus import registry
from pegasus.prompt import FileMapSettings, build_conversation_prompt, file_map_lines

NESTED = [
    "frontend/package.json",
    "frontend/src/components/estate/readiness-panel.tsx",
    "frontend/src/lib/api/privileges.ts",
    "frontend/public/logo.png",
]


def commit(repo: Path, paths: list[str]) -> None:
    for rel in paths:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "files"], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(project) -> Path:
    root = Path(project.repo_path)
    commit(root, NESTED)
    return root


@pytest.fixture
def thread(store, project):
    return store.create_thread(project.id)


def packet(store, project, thread, **kwargs) -> str:
    return build_conversation_prompt(store, project, store.thread(thread.id), **kwargs)


# ---------------------------------------------------------------------------
# What reaches the model
# ---------------------------------------------------------------------------


def test_the_registered_root_is_listed_and_named(project, repo, monkeypatch):
    import pegasus.gitutil as gitutil

    asked: list[str] = []
    real = gitutil.tracked_files
    monkeypatch.setattr(gitutil, "tracked_files", lambda p: asked.append(str(p)) or real(p))

    text = "\n".join(file_map_lines(project))

    assert asked == [str(project.repo_path)]
    assert Path(project.repo_path).as_posix() in text


def test_nested_tracked_paths_are_exposed_exactly(project, repo):
    text = "\n".join(file_map_lines(project))

    for path in NESTED:
        assert f"\n{path}\n" in text
    # Exact and relative: never a guessed root-level manifest.
    assert "\npackage.json\n" not in text


def test_only_tracked_files_are_listed(project, repo):
    (repo / "frontend" / "node_modules").mkdir()
    (repo / "frontend" / "node_modules" / "dep.js").write_text("x")
    (repo / "scratch.txt").write_text("untracked")

    text = "\n".join(file_map_lines(project))

    assert "dep.js" not in text
    assert "scratch.txt" not in text


def test_the_guidance_says_the_shell_is_unavailable_and_how_to_read_instead(
    store, project, repo, thread
):
    text = packet(store, project, thread, runtime=True, enforced=False, shell=False)
    root = Path(project.repo_path).as_posix()

    assert "`run_command` is refused" in text
    assert "do not use it to explore" in text
    assert "`view_file`" in text and "exact absolute path" in text
    # The example is a real listed path under the real root, not a made-up one.
    import re

    example = re.search(r"e\.g\. `([^`]+)`", text).group(1)
    assert example.startswith(f"{root}/")
    assert f"\n{example[len(root) + 1:]}\n" in text
    assert "Do not guess paths" in text
    assert f"Stay inside `{root}`" in text


def test_a_model_without_a_shell_is_not_told_to_run_shell_commands(store, project, repo, thread):
    """The PEGASUS-commands section says "run these with your shell". Next to
    "shell commands are refused" it would be a contradiction."""
    text = packet(store, project, thread, runtime=True, shell=False)

    assert "Run these with your shell" not in text
    assert "Run these with your shell" in packet(store, project, thread, runtime=True)


def test_a_model_with_a_shell_gets_no_file_map(store, project, repo, thread):
    """Claude Code and the API path can list the tree themselves; their packet
    is exactly what it was."""
    default = packet(store, project, thread, runtime=True)

    assert default == packet(store, project, thread, runtime=True, shell=True)
    assert "## Repository files" not in default
    assert "frontend/package.json" not in default


def test_no_repository_path_is_hardcoded(project, repo):
    source = Path(prompt_mod.__file__).read_text(encoding="utf-8")

    assert "Example Frontend" not in source
    assert "frontend/" not in source
    # The map is this repository's own: the template's file is there too.
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.split()
    text = "\n".join(file_map_lines(project))
    assert all(f"\n{path}\n" in text for path in tracked)


# ---------------------------------------------------------------------------
# Size
# ---------------------------------------------------------------------------


def test_a_small_repository_gets_every_path(project, repo):
    text = "\n".join(file_map_lines(project, FileMapSettings(max_files=500, max_chars=24_000)))

    assert "All " in text and "tracked files" in text
    assert "too many to list" not in text
    assert "frontend/public/logo.png" in text


def test_a_large_repository_gets_a_compact_map_within_budget(project, repo):
    many = [f"frontend/src/generated/mod_{i:04}.ts" for i in range(900)]
    many += [f"frontend/public/img/{i}.png" for i in range(200)]
    commit(repo, many)
    settings = FileMapSettings(max_files=500, max_chars=6_000)

    lines = file_map_lines(project, settings)
    text = "\n".join(lines)
    listing = text[text.index("## Repository files"):]

    assert "too many to list in full" in listing
    assert "Top level:" in listing and "- frontend/ (" in listing
    # Key files survive compaction, as exact paths.
    assert "Key files:" in listing and "\nfrontend/package.json" in listing
    # Assets are counted, not listed.
    assert "1.png" not in listing and "asset files" in listing
    # Not every path, and it says what it left out rather than implying completeness.
    assert listing.count("mod_") < 900
    assert "not listed" in listing
    assert len(listing) <= settings.max_chars * 1.25


def test_the_threshold_is_configurable(project, repo, monkeypatch):
    monkeypatch.setenv(prompt_mod.ENV_FILE_MAP_MAX_FILES, "2")

    text = "\n".join(file_map_lines(project))

    assert "too many to list in full" in text


# ---------------------------------------------------------------------------
# Who gets it, and failure
# ---------------------------------------------------------------------------


def test_only_the_gemini_cli_provider_declares_no_shell(store):
    registry.sync_builtin_models(store)
    by_provider = {}
    names = {row["id"]: row["name"] for row in store.conn.execute("SELECT id, name FROM provider")}
    for row in store.conn.execute("SELECT key FROM model"):
        model = store.find_model(row["key"])
        by_provider[names[model.provider_id]] = registry.shell_available(store, model)

    assert by_provider.pop("gemini_cli") is False
    assert by_provider and all(by_provider.values())


def test_a_broken_repository_leaves_the_map_out_rather_than_the_conversation(
    store, project, thread, monkeypatch
):
    import pegasus.gitutil as gitutil

    monkeypatch.setattr(
        gitutil, "tracked_files", lambda *a: (_ for _ in ()).throw(RuntimeError("mid-rebase"))
    )

    text = packet(store, project, thread, shell=False)

    assert "## Repository files" not in text
    assert project.name in text
