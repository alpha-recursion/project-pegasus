"""A stand-in for the Antigravity CLI, for testing the run loop offline.

The sibling of tests/fake_agent.py, speaking `agy`'s NDJSON shape instead of
Claude Code's: events keyed on `event`, steps reported twice (ACTIVE then DONE),
and a terminal envelope carrying a `status` enum. Having two fakes with genuinely
different shapes is what proves the shared loop is not Claude-shaped.

Usage:  python fake_antigravity.py --script <name> [flags...] --print <prompt>
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import time

CONVERSATION = "conv-fake-0001"


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def step(index: int, step_type: str, **fields: object) -> None:
    """One step, reported the way the real CLI reports it: ACTIVE, then DONE.

    The duplication is the point. An adapter that counted both would double every
    edit in the log and halve every token budget.
    """
    for state in ("ACTIVE", "DONE"):
        emit(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": CONVERSATION,
                    "step_index": index,
                    "state": state,
                    "step_type": step_type,
                    **fields,
                },
            }
        )


def tool(index: int, name: str, parameters: dict, error: dict | None = None) -> None:
    info: dict = {"name": name, "parameters": parameters, "output": ""}
    if error:
        info["error"] = error
    step(index, "tool", tool_name=name, tool_info=info)


def result(status: str = "SUCCESS", error: str = "", **extra: object) -> None:
    emit(
        {
            "event": "result",
            "result": {
                "conversation_id": CONVERSATION,
                "status": status,
                "response": "done",
                "error": error,
                "duration_seconds": 0.1,
                "num_turns": 1,
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 40,
                    "thinking_tokens": 0,
                    "cache_read_tokens": 0,
                    "total_tokens": 160,
                },
                **extra,
            },
        }
    )


def write(relative: str, content: str) -> None:
    target = pathlib.Path(relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--script", default="success")
    parser.add_argument("--output-format", default=None)
    parser.add_argument("--conversation", default=None)
    parser.add_argument("--print-timeout", default=None)
    parser.add_argument("--print", dest="prompt", default="")
    args, _unknown = parser.parse_known_args()

    emit(
        {
            "event": "init",
            "conversation_id": CONVERSATION,
            "init": {"cwd": os.getcwd(), "tools": ["read_file", "write_file"], "permission_mode": "default"},
        }
    )

    match args.script:
        case "success":
            step(0, "agent_response", text_delta="Editing the reports module.")
            tool(1, "read_file", {"path": "src/reports/api.py"})
            tool(2, "write_file", {"path": "src/reports/api.py", "content": "..."})
            tool(3, "run_command", {"command": "pytest tests/reports"})
            result("SUCCESS")
            return 0

        case "frontend":
            write("src/frontend.py", "FRONTEND = 'green'\n")
            tool(1, "write_file", {"path": "src/frontend.py", "content": "..."})
            result("SUCCESS")
            return 0

        case "partial_backend":
            # Durable in-scope work, then the provider ends the session. The
            # sibling of fake_agent.py's script of the same name, so a demo can be
            # interrupted whichever vendor the scheduler assigned.
            write("src/backend.py", "BACKEND = 'partial'" + chr(10))
            tool(1, "write_file", {"path": "src/backend.py", "content": "..."})
            result("ERROR", error="RESOURCE_EXHAUSTED: quota exceeded for this project")
            return 1

        case "integration":
            write("src/integration.py", "INTEGRATION = 'green'" + chr(10))
            tool(1, "write_file", {"path": "src/integration.py", "content": "..."})
            result("SUCCESS")
            return 0

        case "backend_finish":
            write("src/backend.py", "BACKEND = 'green'\n")
            tool(1, "write_file", {"path": "src/backend.py", "content": "..."})
            result("SUCCESS")
            return 0

        case "quota":
            step(0, "agent_response", text_delta="Starting.")
            result("ERROR", error="RESOURCE_EXHAUSTED: quota exceeded for this project")
            return 1

        case "auth":
            result("ERROR", error="UNAUTHENTICATED: API key not valid. Set GEMINI_API_KEY.")
            return 1

        case "crash":
            sys.stderr.write("panic: runtime error: index out of range\n")
            return 1

        case "canceled":
            result("CANCELED")
            return 1

        case "waiting":
            # Ended asking for input that headless mode can never supply.
            result("WAITING")
            return 0

        case "soft_denied":
            # The trap this vendor sets: the write is refused, the run continues,
            # and it still exits 0 reporting SUCCESS.
            tool(
                1,
                "write_file",
                {"path": "src/other/api.py"},
                error={"type": "PermissionDenied", "message": "write_file not permitted"},
            )
            result("SUCCESS")
            return 0

        case "expensive":
            # Usage in chunks, so a token budget can trip mid-run.
            for index in range(20):
                step(
                    index,
                    "agent_response",
                    text_delta="thinking",
                    usage={
                        "input_tokens": 500,
                        "output_tokens": 50,
                        "thinking_tokens": 50,
                        "cache_read_tokens": 0,
                        "total_tokens": 600,
                    },
                )
                time.sleep(0.02)
            result("SUCCESS")
            return 0

        case "hang":
            time.sleep(300)
            return 0

        case "noise":
            sys.stdout.write("not json at all\n")
            sys.stdout.write("{ broken json\n")
            emit({"event": "something_new_in_v9", "payload": {}})
            step(0, "agent_response", text_delta="recovered")
            result("SUCCESS")
            return 0

        case _:
            sys.stderr.write(f"unknown script {args.script}\n")
            return 2


if __name__ == "__main__":
    sys.exit(main())
