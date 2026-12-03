"""A long-lived CLI that takes one turn per stdin line, in either dialect.

The sibling of `fake_agent.py` for the persistent chat path: it reads NDJSON turns
from stdin and answers each in the shape the real binary uses, so tests exercise
the production parsers, usage diffing and lifecycle rather than a mock of them.
Shapes were taken from the real CLIs (Claude Code 2.1.267, agy 1.2.9):

    claude  in:  {"type":"user","message":{"role":"user","content":"..."}}
            out: system/init, stream_event text_delta, assistant, result
                 usage per turn, total_cost_usd a running total
            interrupt: {"type":"control_request",...,"request":{"subtype":"interrupt"}}
                 -> control_response, then result error_during_execution
    agy     in:  {"event":"user","message":{"role":"user","content":"..."}}
            out: init (first turn only), step_update..., result
                 result.usage a running total, result.response per turn

The native session is real enough to test resume: its transcript lives in
FAKE_RUNTIME_SESSIONS/<id>.json, so a restarted process resumed by id still
counts the turns it heard before.

Environment:
    FAKE_RUNTIME_LOG        append one JSON line per event (start, turn)
    FAKE_RUNTIME_SESSIONS   where native sessions are kept
    FAKE_RUNTIME_CRASH_ON   exit 3 on receiving this turn number (per process)
A turn whose text contains HANG streams one delta and then waits: for an
interrupt (claude) or to be killed (agy).
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def log(record: dict) -> None:
    path = os.environ.get("FAKE_RUNTIME_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"pid": os.getpid(), **record}) + "\n")


def arg(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


def main() -> int:
    argv = sys.argv[1:]
    dialect = arg(argv, "--dialect") or "claude"
    resumed = arg(argv, "--resume") or arg(argv, "--conversation")
    session = resumed or str(uuid.uuid4())
    model = arg(argv, "--model") or ""
    store = Path(os.environ.get("FAKE_RUNTIME_SESSIONS", "."))
    store.mkdir(parents=True, exist_ok=True)
    sfile = store / f"{session}.json"
    heard: list[str] = json.loads(sfile.read_text()) if sfile.exists() else []
    crash_on = int(os.environ.get("FAKE_RUNTIME_CRASH_ON") or 0)
    log({"event": "start", "session": session, "resumed": resumed, "model": model,
         "effort": arg(argv, "--effort"), "argv": argv})

    turns = 0
    cost = 0.0
    while True:
        raw = sys.stdin.readline()
        if not raw:
            return 0
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if line.get("type") == "control_request":
            emit({"type": "control_response", "response": {"subtype": "success",
                  "request_id": line.get("request_id")}})
            continue
        key = "event" if dialect == "agy" else "type"
        if line.get(key) != "user":
            if dialect == "agy":
                emit({"event": "result", "result": {"status": "ERROR", "response": "",
                      "error": 'stream input message is missing the "event" field'}})
                return 1
            continue
        text = (line.get("message") or {}).get("content") or ""
        # Only the newest line: a catch-up quoting an earlier HANG must not hang.
        hang = "HANG" in (text.strip().splitlines() or [""])[-1]
        turns += 1
        if crash_on and turns == crash_on:
            log({"event": "crash", "session": session})
            return 3
        heard.append(text)
        sfile.write_text(json.dumps(heard))
        log({"event": "turn", "session": session, "model": model, "turn": turns,
             "input": text})
        reply = f"[{session[:8]}#{len(heard)}] heard: {text[-40:]}"

        if dialect == "claude":
            emit({"type": "system", "subtype": "init", "session_id": session,
                  "model": model, "cwd": os.getcwd()})
            if hang:
                emit({"type": "stream_event", "session_id": session, "event": {
                      "type": "content_block_delta", "delta": {"type": "text_delta", "text": "partial"}}})
                while True:
                    more = sys.stdin.readline()
                    if not more:
                        return 0
                    try:
                        req = json.loads(more)
                    except ValueError:
                        continue
                    if req.get("type") == "control_request":
                        emit({"type": "control_response", "response": {"subtype": "success",
                              "request_id": req.get("request_id")}})
                        emit({"type": "result", "subtype": "error_during_execution",
                              "is_error": True, "session_id": session,
                              "usage": {"input_tokens": 0, "output_tokens": 0},
                              "total_cost_usd": cost})
                        break
                continue
            emit({"type": "stream_event", "session_id": session, "event": {
                  "type": "content_block_delta", "delta": {"type": "text_delta", "text": reply}}})
            emit({"type": "assistant", "session_id": session, "message": {
                  "content": [{"type": "text", "text": reply}]}})
            cost += 0.01
            emit({"type": "result", "subtype": "success", "session_id": session,
                  "stop_reason": "end_turn",
                  "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100},
                  "total_cost_usd": round(cost, 6)})
        else:
            if turns == 1:
                emit({"event": "init", "conversation_id": session,
                      "init": {"model": model, "cwd": os.getcwd()}})
            emit({"event": "step_update", "step_update": {"conversation_id": session,
                  "step_index": turns * 2, "state": "DONE", "step_type": "user_input"}})
            emit({"event": "step_update", "step_update": {"conversation_id": session,
                  "step_index": turns * 2 + 1, "state": "ACTIVE", "step_type": "agent_response",
                  "text_delta": reply}})
            if hang:
                while sys.stdin.readline():
                    pass
                return 0
            emit({"event": "step_update", "step_update": {"conversation_id": session,
                  "step_index": turns * 2 + 1, "state": "DONE", "step_type": "agent_response",
                  "text_delta": "\n", "usage": {"input_tokens": 100, "output_tokens": 5}}})
            # Like the real agy: a running total for the whole conversation,
            # carried across processes, not this turn's.
            emit({"event": "result", "result": {"conversation_id": session, "status": "SUCCESS",
                  "response": reply + "\n", "num_turns": turns,
                  "usage": {"input_tokens": 100 * len(heard), "output_tokens": 5 * len(heard),
                            "cache_read_tokens": 0}}})


if __name__ == "__main__":
    sys.exit(main())
