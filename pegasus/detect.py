"""Repository discovery.

The orchestrator targets *any* Git repository, so it must ask the repo what it is
rather than assume a stack. Detection produces three things, all of which the rest
of the system treats as defaults the developer can override:

  stack               what languages and package managers are present
  verification        candidate test/lint/typecheck/build/e2e commands (section 11.6)
  provision profile   what a fresh worktree needs beyond tracked files (section 11.1)

Detection is a suggestion, never an assumption: everything it returns is recorded
with source=DETECTED and loses to a CONFIGURED value.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .enums import CheckKind

#: Untracked paths that a worktree does not inherit from the main checkout. These
#: are what makes worktree provisioning cost real time and disk.
ARTIFACT_DIRS: dict[str, list[str]] = {
    "node": ["node_modules"],
    "python": [".venv", "venv", ".tox"],
    "rust": ["target"],
    "go": [],
    "java-maven": ["target"],
    "java-gradle": ["build", ".gradle"],
    "ruby": ["vendor/bundle"],
    "php": ["vendor"],
    "dotnet": ["bin", "obj"],
}

#: Package-manager caches that can be shared between worktrees instead of rebuilt
#: per task. Sharing these is what keeps concurrency affordable.
SHARED_CACHES: dict[str, list[str]] = {
    "node": ["~/.npm", "~/.cache/yarn", "~/.local/share/pnpm/store"],
    "python": ["~/.cache/pip", "~/.cache/uv"],
    "rust": ["~/.cargo/registry"],
    "go": ["~/go/pkg/mod"],
    "java-maven": ["~/.m2/repository"],
    "java-gradle": ["~/.gradle/caches"],
    "ruby": ["~/.bundle/cache"],
    "php": ["~/.composer/cache"],
    "dotnet": ["~/.nuget/packages"],
}

#: Environment variables that redirect a package manager's cache. Setting these
#: per worktree is what makes a shared cache work without symlinking anything into
#: the tree - linking `node_modules` between worktrees would have concurrent
#: installs writing to one directory, which is the collision worktrees exist to
#: prevent. Values are subdirectory names under PEGASUS_HOME/caches.
CACHE_ENV: dict[str, dict[str, str]] = {
    "node": {"npm_config_cache": "npm", "YARN_CACHE_FOLDER": "yarn", "npm_config_store_dir": "pnpm"},
    "python": {"PIP_CACHE_DIR": "pip", "UV_CACHE_DIR": "uv"},
    "rust": {"CARGO_HOME": "cargo"},
    "go": {"GOMODCACHE": "gomod"},
    "java-gradle": {"GRADLE_USER_HOME": "gradle"},
    "ruby": {"BUNDLE_PATH__SYSTEM": "bundle"},
    "php": {"COMPOSER_CACHE_DIR": "composer"},
    "dotnet": {"NUGET_PACKAGES": "nuget"},
}

#: package.json script names worth mapping onto each check kind, best match first.
NPM_SCRIPTS: dict[CheckKind, tuple[str, ...]] = {
    CheckKind.TEST: ("test", "test:unit", "jest", "vitest"),
    CheckKind.LINT: ("lint", "eslint"),
    CheckKind.TYPECHECK: ("typecheck", "type-check", "tsc"),
    CheckKind.BUILD: ("build", "compile"),
    CheckKind.E2E: ("test:e2e", "e2e", "cypress", "playwright"),
}


@dataclass
class DetectedCommand:
    kind: CheckKind
    command: str
    working_dir: str | None = None


@dataclass
class Detection:
    stack: dict[str, Any] = field(default_factory=dict)
    commands: list[DetectedCommand] = field(default_factory=list)
    provision_profile: dict[str, Any] = field(default_factory=dict)
    install_commands: list[str] = field(default_factory=list)

    def command_for(self, kind: CheckKind) -> DetectedCommand | None:
        return next((c for c in self.commands if c.kind is kind), None)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except (OSError, ValueError):
        return {}


def _node_runner(root: Path) -> str:
    """Lockfile decides the runner; guessing wrong wastes a full install per worktree."""
    if (root / "pnpm-lock.yaml").exists():
        return "pnpm"
    if (root / "yarn.lock").exists():
        return "yarn"
    if (root / "bun.lockb").exists() or (root / "bun.lock").exists():
        return "bun"
    return "npm"


def _make_targets(root: Path) -> set[str]:
    makefile = next((root / n for n in ("Makefile", "makefile", "GNUmakefile") if (root / n).exists()), None)
    if makefile is None:
        return set()
    try:
        text = makefile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    return set(re.findall(r"^([A-Za-z0-9_.-]+):(?!=)", text, re.MULTILINE))


def detect(repo_path: Path | str) -> Detection:
    """Inspect a repository root and report what it is and what it needs."""
    root = Path(repo_path).resolve()
    det = Detection()
    languages: list[str] = []
    artifacts: list[str] = []
    caches: list[str] = []
    services: list[str] = []

    def add(language: str) -> None:
        languages.append(language)
        artifacts.extend(ARTIFACT_DIRS.get(language, []))
        caches.extend(SHARED_CACHES.get(language, []))

    # --- Node / TypeScript ---
    pkg_path = root / "package.json"
    if pkg_path.exists():
        add("node")
        pkg = _read_json(pkg_path)
        scripts = pkg.get("scripts") or {}
        runner = _node_runner(root)
        det.stack["node"] = {
            "package_manager": runner,
            "scripts": sorted(scripts),
            "typescript": (root / "tsconfig.json").exists(),
        }
        # Prefer the reproducible install: a worktree should get the locked tree,
        # not whatever resolves today.
        det.install_commands.append(
            {
                "npm": "npm ci" if (root / "package-lock.json").exists() else "npm install",
                "pnpm": "pnpm install --frozen-lockfile",
                "yarn": "yarn install --frozen-lockfile",
                "bun": "bun install",
            }[runner]
        )
        exec_prefix = "npm run" if runner == "npm" else f"{runner} run"
        for kind, candidates in NPM_SCRIPTS.items():
            script = next((s for s in candidates if s in scripts), None)
            if script:
                det.commands.append(DetectedCommand(kind, f"{exec_prefix} {script}"))
        if not det.command_for(CheckKind.TYPECHECK) and (root / "tsconfig.json").exists():
            det.commands.append(DetectedCommand(CheckKind.TYPECHECK, "npx tsc --noEmit"))

    # --- Python ---
    pyproject = root / "pyproject.toml"
    if pyproject.exists() or (root / "requirements.txt").exists() or (root / "setup.py").exists():
        add("python")
        data = _read_toml(pyproject) if pyproject.exists() else {}
        has_uv = (root / "uv.lock").exists()
        det.stack["python"] = {
            "package_manager": "uv" if has_uv else ("poetry" if "tool" in data and "poetry" in data.get("tool", {}) else "pip"),
            "pyproject": pyproject.exists(),
        }
        if has_uv:
            det.install_commands.append("uv sync")
        elif (root / "requirements.txt").exists():
            det.install_commands.append("pip install -r requirements.txt")
        elif pyproject.exists():
            det.install_commands.append("pip install -e .")
        prefix = "uv run " if has_uv else ""
        if not det.command_for(CheckKind.TEST):
            det.commands.append(DetectedCommand(CheckKind.TEST, f"{prefix}pytest"))
        tool = data.get("tool", {}) if isinstance(data.get("tool"), dict) else {}
        if "ruff" in tool:
            det.commands.append(DetectedCommand(CheckKind.LINT, f"{prefix}ruff check ."))
        if "mypy" in tool:
            det.commands.append(DetectedCommand(CheckKind.TYPECHECK, f"{prefix}mypy ."))

    # --- Go ---
    if (root / "go.mod").exists():
        add("go")
        det.stack["go"] = {"modules": True}
        det.install_commands.append("go mod download")
        det.commands.append(DetectedCommand(CheckKind.TEST, "go test ./..."))
        det.commands.append(DetectedCommand(CheckKind.BUILD, "go build ./..."))
        det.commands.append(DetectedCommand(CheckKind.LINT, "go vet ./..."))

    # --- Rust ---
    if (root / "Cargo.toml").exists():
        add("rust")
        det.stack["rust"] = {"cargo": True}
        det.install_commands.append("cargo fetch")
        det.commands.append(DetectedCommand(CheckKind.TEST, "cargo test"))
        det.commands.append(DetectedCommand(CheckKind.LINT, "cargo clippy -- -D warnings"))
        det.commands.append(DetectedCommand(CheckKind.BUILD, "cargo build"))

    # --- JVM ---
    if (root / "pom.xml").exists():
        add("java-maven")
        det.stack["java"] = {"build_tool": "maven"}
        det.install_commands.append("mvn -q -B dependency:go-offline")
        det.commands.append(DetectedCommand(CheckKind.TEST, "mvn -q test"))
        det.commands.append(DetectedCommand(CheckKind.BUILD, "mvn -q -DskipTests package"))
    elif (root / "build.gradle").exists() or (root / "build.gradle.kts").exists():
        add("java-gradle")
        wrapper = "./gradlew" if (root / "gradlew").exists() else "gradle"
        det.stack["java"] = {"build_tool": "gradle", "wrapper": wrapper}
        det.commands.append(DetectedCommand(CheckKind.TEST, f"{wrapper} test"))
        det.commands.append(DetectedCommand(CheckKind.BUILD, f"{wrapper} build -x test"))

    # --- Ruby / PHP / .NET ---
    if (root / "Gemfile").exists():
        add("ruby")
        det.stack["ruby"] = {"bundler": True}
        det.install_commands.append("bundle install")
        det.commands.append(DetectedCommand(CheckKind.TEST, "bundle exec rspec"))
    if (root / "composer.json").exists():
        add("php")
        det.stack["php"] = {"composer": True}
        det.install_commands.append("composer install --no-interaction")
        det.commands.append(DetectedCommand(CheckKind.TEST, "vendor/bin/phpunit"))
    if any(root.glob("*.sln")) or any(root.glob("*.csproj")):
        add("dotnet")
        det.stack["dotnet"] = {"sdk": True}
        det.install_commands.append("dotnet restore")
        det.commands.append(DetectedCommand(CheckKind.TEST, "dotnet test"))
        det.commands.append(DetectedCommand(CheckKind.BUILD, "dotnet build"))

    # --- Make, as a fallback only where nothing else claimed the kind ---
    targets = _make_targets(root)
    if targets:
        det.stack["make"] = {"targets": sorted(targets)}
        for kind, target in (
            (CheckKind.TEST, "test"),
            (CheckKind.LINT, "lint"),
            (CheckKind.BUILD, "build"),
        ):
            if target in targets and not det.command_for(kind):
                det.commands.append(DetectedCommand(kind, f"make {target}"))

    # --- Services and secrets ---
    for name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        if (root / name).exists():
            services.append(name)
    # .env is gitignored, so a fresh worktree lacks it. The answer is a generated
    # scoped test environment, never a copy of the developer's real credentials
    # (section 11.2).
    env_templates = [
        p.name for p in root.iterdir() if p.is_file() and p.name.startswith(".env") and p.name != ".env"
    ] if root.exists() else []

    # Prefer the artifact dirs this checkout actually has - a Python repo using
    # .venv should not be told its worktrees need venv and .tox as well. On a fresh
    # clone none exist yet, so fall back to the full candidate list.
    present = sorted({d for d in set(artifacts) if (root / d).exists()})

    cache_env: dict[str, str] = {}
    for language in set(languages):
        cache_env.update(CACHE_ENV.get(language, {}))

    det.provision_profile = {
        "languages": sorted(set(languages)),
        # Rebuilt per worktree unless a shared cache covers them.
        "artifact_dirs": present or sorted(set(artifacts)),
        "shared_caches": sorted(set(caches)),
        # Redirect package-manager caches into one shared store instead of
        # re-downloading per worktree.
        "cache_env": cache_env,
        # What has to run in a fresh worktree before an agent can do useful work.
        "install_commands": det.install_commands,
        "compose_files": services,
        "env_templates": sorted(env_templates),
        "requires_secrets": bool(env_templates) or bool(services),
    }
    det.stack["languages"] = sorted(set(languages))
    return det
