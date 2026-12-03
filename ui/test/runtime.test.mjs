/**
 * The rules `runtimeSnapshot` has to obey.
 *
 * There is no UI test harness in this project - every one of the backend's
 * tests is Python - so the parts of the frontend that are *decisions* rather
 * than markup had nothing asserting them. This is the clearest case: six
 * states, a deliberate order between them, and a scan that has to stop at the
 * right message. All of it is pure, so it needs no browser, no renderer and no
 * new dependency; `npm test` compiles it with the TypeScript already installed
 * and runs it under node.
 *
 * The order assertions are the point. Any implementation returns *a* state; the
 * question is which one wins when two are true at once, and that is a product
 * decision - a turn in flight outranks anything the last one ended as, a person
 * pausing outranks a failure because they chose it, and a failure outranks a
 * denial because a dead turn is a bigger problem than a path it could not write.
 *
 * Anything needing a DOM is out of scope here and belongs to the browser pass,
 * which is still manual.
 */

import { runtimeSnapshot } from "../.logic-test/runtime.js";

let failed = 0;
const eq = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) {
    failed++;
    console.log(`FAIL ${name}\n     got  ${JSON.stringify(got)}\n     want ${JSON.stringify(want)}`);
  } else {
    console.log(`ok   ${name}`);
  }
};

const msg = (role, content) => ({ id: 1, thread_id: 1, seq: 1, role, content });
const denial = (tool) => ({
  kind: "TOOL_RESULT",
  tool_name: tool,
  tool_id: "t1",
  is_error: true,
  denied: true,
  content: "Denied: outside the write scope.\nAsk the person to grant it.",
});
const okResult = { kind: "TOOL_RESULT", tool_name: "read_file", tool_id: "t2", is_error: false, denied: false, content: "fine" };
const text = { kind: "TEXT", text: "hello" };

const base = { busy: false, wasPaused: false, failed: false, messages: [], liveActivity: [] };

eq("nothing has run -> idle", runtimeSnapshot(base).state, "idle");

eq(
  "a turn in flight -> running",
  runtimeSnapshot({ ...base, busy: true, messages: [msg("USER", [text])] }).state,
  "running",
);

eq(
  "running outranks a denial in the same turn",
  runtimeSnapshot({
    ...base,
    busy: true,
    messages: [msg("USER", [text]), msg("USER", [denial("write_file")])],
  }).state,
  "running",
);

eq(
  "a deliberate stop outranks a failure",
  runtimeSnapshot({ ...base, wasPaused: true, failed: true, messages: [msg("USER", [text])] }).state,
  "paused",
);

eq(
  "a failure outranks a denial",
  runtimeSnapshot({
    ...base,
    failed: true,
    messages: [msg("USER", [text]), msg("USER", [denial("write_file")])],
  }).state,
  "failed",
);

eq(
  "a denial in the last turn -> waiting",
  runtimeSnapshot({
    ...base,
    messages: [msg("USER", [text]), msg("ASSISTANT", [text]), msg("USER", [denial("edit_file")])],
  }).state,
  "waiting",
);

eq(
  "the denial is reported with its tool",
  runtimeSnapshot({
    ...base,
    messages: [msg("USER", [text]), msg("USER", [denial("edit_file")])],
  }).denials.map((d) => d.tool),
  ["edit_file"],
);

eq(
  "the detail is the first line, not the whole refusal",
  runtimeSnapshot({
    ...base,
    messages: [msg("USER", [text]), msg("USER", [denial("edit_file")])],
  }).denials[0].detail,
  "Denied: outside the write scope.",
);

// The point of scoping to the last turn: an old denial is history, not a block.
eq(
  "a denial from an earlier turn does not block the conversation",
  runtimeSnapshot({
    ...base,
    messages: [
      msg("USER", [text]),
      msg("USER", [denial("write_file")]),
      msg("ASSISTANT", [text]),
      msg("USER", [text]), // the person spoke again -> a new turn begins
      msg("ASSISTANT", [text]),
    ],
  }).state,
  "completed",
);

eq(
  "a successful tool result is not a denial",
  runtimeSnapshot({
    ...base,
    messages: [msg("USER", [text]), msg("USER", [okResult]), msg("ASSISTANT", [text])],
  }).state,
  "completed",
);

console.log(failed === 0 ? "\nall runtime-state rules hold" : `\n${failed} FAILED`);
process.exit(failed === 0 ? 0 : 1);
