// A pegasus:// link comes from outside the app, so it is translated, never followed.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { pathForLink, linkInArgv } = require("../dist/deeplink.js");

test("the known shapes become dashboard paths", () => {
  assert.equal(pathForLink("pegasus://open"), "/");
  assert.equal(pathForLink("pegasus://project/AT"), "/p/AT/home");
  assert.equal(pathForLink("pegasus://task/AT/T-004"), "/p/AT/tasks/T-004");
  assert.equal(pathForLink("pegasus://chat/AT/C-012"), "/p/AT/chat/C-012");
});

test("names are re-encoded, so a project with spaces still lands", () => {
  assert.equal(pathForLink("pegasus://project/My%20App"), "/p/My%20App/home");
});

test("anything else opens home and does nothing more", () => {
  for (const link of [
    "pegasus://task/AT/../../settings",
    "pegasus://task/AT/T-004/approve",
    "pegasus://task/AT/not-a-ref",
    "pegasus://approve/AT/T-004",
    "pegasus://task/AT%2F..%2Fx/T-1",
    "pegasus://project/" + "x".repeat(300),
    "pegasus://chat/AT",
  ]) {
    assert.equal(pathForLink(link), "/", link);
  }
});

test("a link that is not ours is ignored entirely", () => {
  assert.equal(pathForLink("https://example.com/p/AT/home"), null);
  assert.equal(pathForLink("file:///C:/Windows"), null);
  assert.equal(pathForLink("not a url"), null);
});

test("the link is found among Windows' launch arguments", () => {
  const argv = ["electron.exe", "D:\\app", "--flag", "pegasus://task/AT/T-1"];
  assert.equal(linkInArgv(argv), "pegasus://task/AT/T-1");
  assert.equal(linkInArgv(["electron.exe", "--hidden"]), null);
});
