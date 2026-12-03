# Pegasus

A local-first desktop app for coding with AI. You chat with Claude (through the Claude Code CLI)
and Gemini (through the `agy` CLI) in one conversation, on a repository on your own machine.

## Features

- **Chat with tool calls.** Sessions sidebar, streamed answers, and tool calls shown as they run.
- **Two models, one conversation.** Switch between Claude and Gemini mid-chat without losing
  context. Optionally fall back to the other model automatically when one hits a usage limit.
- **Prompt coach.** Gemini can ask a few multiple-choice questions to sharpen a prompt before it
  goes to Claude. You can always skip it.
- **Changes, files, terminal and preview panes** beside the chat.
- **Permission prompts and plan mode.** Ask before a tool runs, allow automatically, or plan
  without writing.
- **Personal and Work accounts kept apart.** Several Claude accounts, each tied to Personal or
  Work, and a Work project can never be answered by a Personal account (or the reverse).
- **Insights.** A private summary of your own chat and prompt-coach usage.
- **Everything stays local.** State lives under `~/.pegasus` (or `PEGASUS_HOME`), never inside
  your repository. No API key is needed: Pegasus drives the CLIs you are already signed in to.

> **Gemini's write boundary is advisory.** Pegasus can block Claude Code's writes through a hook,
> but it cannot block writes made by `agy`. Gemini is told which paths it may edit; nothing
> enforces that.

## Requirements

- Python 3.12 or newer and [uv](https://docs.astral.sh/uv/)
- Node.js 20 or newer (for the web UI and the desktop app)
- Git
- [Claude Code](https://docs.claude.com/en/docs/claude-code) installed (you can sign in from the app)
- Optional: the `agy` CLI, for Gemini and the prompt coach

Pegasus is developed and tested on Windows, and the desktop installer is Windows-only. Other
platforms are untested.

## Getting started

```bash
uv sync --extra dev            # Python engine and test dependencies
cd web && npm install && npm run build && cd ..
uv run pegasus doctor          # checks this machine can run Pegasus
```

Then either open the desktop app:

```bash
cd desktop && npm install && npm start
```

or run the engine and open the link it prints in your browser:

```bash
uv run pegasus dashboard
```

The dashboard listens on localhost only and needs the one-time link it prints, so other pages
open in your browser cannot reach it.

Optional extras: `uv sync --extra voice` adds local speech-to-text for the composer's microphone.

## Building the Windows installer

```bash
cd desktop && npm run dist
```

This bundles a Python runtime with Pegasus and writes `desktop/release/Pegasus Setup *.exe`. The
build fails if `pegasus doctor` does not pass with the bundled runtime.

## Tests

```bash
uv run pytest                      # the whole suite (slow: it drives real git)
uv run pytest tests/test_scope.py  # one module
cd desktop && npm test             # the desktop shell's own tests
```

## Project layout

| Folder     | What it holds                                         |
|------------|-------------------------------------------------------|
| `pegasus/` | The Python engine: API, chat engine, providers, CLI   |
| `web/`     | The React + TypeScript UI                             |
| `desktop/` | The Electron shell and the Windows installer build    |
| `tests/`   | The Python test suite                                 |
| `ui/`      | An older UI, no longer served                         |

## Licence and credit

GNU AGPL-3.0 (see [LICENSE](LICENSE)) with one extra term in [NOTICE](NOTICE): if you use this
code, keep the NOTICE file and credit Pegasus in your docs and your app with

> Based on Pegasus

and share your changes under the same licence.
