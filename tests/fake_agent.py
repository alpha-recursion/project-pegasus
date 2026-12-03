"""A stand-in coding agent, for testing the run loop without a vendor CLI.

Speaks the same stream-json shape the Claude Code adapter parses, and can be told
to fail in each of the ways the classifier has to tell apart. Real-CLI integration
tests still matter (Risk 10) - this exists so the *loop* is testable
deterministically, offline, and in under a second.

Usage:  python fake_agent.py --script <name> [ignored flags...] <prompt>
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def assistant(*content: dict) -> None:
    emit({"type": "assistant", "message": {"content": list(content), "usage": {}}})


def tool_use(name: str, **args: object) -> dict:
    return {"type": "tool_use", "name": name, "input": args}


def result(subtype: str = "success", is_error: bool = False, **extra: object) -> None:
    emit(
        {
            "type": "result",
            "subtype": subtype,
            "is_error": is_error,
            "usage": {"input_tokens": 120, "output_tokens": 40},
            "total_cost_usd": 0.0031,
            **extra,
        }
    )


def write(relative: str, content: str) -> None:
    """Write a real file into the worktree the agent was launched in."""
    target = pathlib.Path(relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--script", default="success")
    parser.add_argument("--print", action="store_true")
    parser.add_argument("--output-format", default=None)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--settings", default=None)
    parser.add_argument("--resume", default=None)
    parser.add_argument("prompt", nargs="?", default="")
    args, _unknown = parser.parse_known_args()

    emit({"type": "system", "subtype": "init", "cwd": os.getcwd()})

    match args.script:
        case "success":
            assistant({"type": "text", "text": "Editing the reports module."})
            assistant(tool_use("Read", file_path="src/reports/api.py"))
            assistant(tool_use("Edit", file_path="src/reports/api.py"))
            assistant(tool_use("Bash", command="pytest tests/reports"))
            result("success")
            return 0

        case "report":
            # A task whose deliverable is the answer itself, not a change. The
            # real CLI puts the final assistant message in the result's `result`.
            assistant({"type": "text", "text": "Reviewing."})
            result(
                "success",
                result="## Bugs\n\n| # | File | Confidence |\n|---|---|---|\n| 1 | `a.py` | 93% |\n",
            )
            return 0

        case "real_edit":
            # Actually writes to the worktree, so the lifecycle's capture step has
            # something real to commit rather than a claim in a stream.
            write("src/reports/api.py", "def total(rows):\n    return sum(rows)\n")
            assistant(tool_use("Edit", file_path="src/reports/api.py"))
            result("success")
            return 0

        case "partial_backend":
            # Leave durable, in-scope work behind, then stop as if the provider
            # ended the session. The pipeline must commit and checkpoint it before
            # the replacement agent arrives.
            write("src/backend.py", "BACKEND = 'partial'\n")
            assistant(tool_use("Edit", file_path="src/backend.py"))
            sys.stderr.write("Claude usage limit reached. Your limit will reset at 5pm.\n")
            return 1

        case "frontend":
            write("src/frontend.py", "FRONTEND = 'green'" + chr(10))
            assistant(tool_use("Edit", file_path="src/frontend.py"))
            result("success")
            return 0

        case "backend_finish":
            write("src/backend.py", "BACKEND = 'green'" + chr(10))
            assistant(tool_use("Edit", file_path="src/backend.py"))
            result("success")
            return 0

        case "integration":
            write("src/integration.py", "INTEGRATION = 'green'\n")
            assistant(tool_use("Edit", file_path="src/integration.py"))
            result("success")
            return 0

        case "half_a" | "half_b":
            # Each half is green in its own worktree. Together they are red, which
            # is the only shape that reaches the second gate: a change that fails
            # its own checks never gets there.
            name = f"src/{args.script}.py"
            write(name, f"HALF = {args.script!r}" + chr(10))
            assistant(tool_use("Edit", file_path=name))
            result("success")
            return 0

        case "plan":
            # Writes the plan file the planner contract asks for: two independent
            # tasks and one that depends on both, which is the shape Demo 2 needs.
            plan = {
                "tasks": [
                    {
                        "title": "backend totals",
                        "objective": "Fix the totals query",
                        "scope": ["src/backend.py"],
                        "read": ["src/**"],
                    },
                    {
                        "title": "frontend totals",
                        "objective": "Render the corrected totals",
                        "scope": ["src/frontend.py"],
                    },
                    {
                        "title": "integration check",
                        "objective": "Cover the two together",
                        "scope": ["src/integration.py"],
                        "depends_on": ["backend totals", "frontend totals"],
                    },
                ]
            }
            write("pegasus-plan.json", json.dumps(plan, indent=2))
            assistant(tool_use("Write", file_path="pegasus-plan.json"))
            result("success")
            return 0

        case "bad_plan":
            # A proposal with no write scope: work guaranteed to fail at its first
            # edit, so ingestion must refuse the whole plan rather than half of it.
            write("pegasus-plan.json", json.dumps({"tasks": [{"title": "vague"}]}))
            result("success")
            return 0

        case "real_edit_breaking":
            write("src/reports/api.py", "def total(rows):\n    return sum(rows)\n")
            write("src/BROKEN.txt", "this is what the project marks as broken\n")
            assistant(tool_use("Edit", file_path="src/reports/api.py"))
            result("success")
            return 0

        case "out_of_scope":
            # Writes where it was not allowed to. A real permission hook would deny
            # this; the fake writes it anyway so the capture step is what has to
            # notice, which is the case that matters if a hook is ever bypassed.
            write("src/reports/api.py", "ok\n")
            write("docs/notes.md", "written outside the declared scope\n")
            assistant(tool_use("Edit", file_path="src/reports/api.py"))
            result("success")
            return 0

        case "quota":
            assistant({"type": "text", "text": "Starting."})
            sys.stderr.write("Claude usage limit reached. Your limit will reset at 5pm.\n")
            return 1

        case "auth":
            sys.stderr.write("Invalid API key. Please run /login to authenticate.\n")
            return 1

        case "crash":
            sys.stderr.write("Traceback (most recent call last): RuntimeError: boom\n")
            return 3

        case "result_error":
            assistant(tool_use("Edit", file_path="src/reports/api.py"))
            result("error_during_execution", is_error=True)
            return 1

        case "max_turns":
            result("error_max_turns", is_error=True)
            return 1

        case "tool_error":
            emit(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "is_error": True,
                                "content": "Edit denied: outside the task's declared write scope",
                            }
                        ]
                    },
                }
            )
            result("success")
            return 0

        case "expensive":
            # Reports usage in chunks so a token budget can trip mid-run.
            for _ in range(20):
                emit(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [{"type": "text", "text": "thinking"}],
                            "usage": {"input_tokens": 500, "output_tokens": 100},
                        },
                    }
                )
                time.sleep(0.02)
            result("success")
            return 0

        case "hang":
            # Emits nothing and never exits: the case a wall-clock cap exists for.
            time.sleep(300)
            return 0

        case "work_then_hang":
            # Durable, in-scope work followed by an agent that will not stop on
            # its own. This is the shape Pause exists for: a person decides the
            # run has gone on long enough, and what it already did must survive.
            write("src/reports/api.py", "def total(rows):" + chr(10) + "    return sum(rows)" + chr(10))
            assistant(tool_use("Edit", file_path="src/reports/api.py"))
            sys.stdout.flush()
            time.sleep(300)
            return 0

        case "noise":
            sys.stdout.write("not json at all\n")
            sys.stdout.write("{ broken json\n")
            assistant({"type": "text", "text": "recovered"})
            result("success")
            return 0

        case _:
            sys.stderr.write(f"unknown script {args.script}\n")
            return 2


if __name__ == "__main__":
    sys.exit(main())
