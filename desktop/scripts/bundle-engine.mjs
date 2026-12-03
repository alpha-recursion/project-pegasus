// Build the engine the installer ships (docs/DESKTOP-PLAN.md, phase 7):
//
//   build/engine/python/     a standalone CPython with Pegasus installed into it
//   build/engine/web-dist/   the built dashboard
//
// A *real* interpreter, not a frozen exe and not a venv (plan, finding 2):
// PEGASUS starts its scope hook and every detached run as
// `sys.executable -m pegasus`, which a frozen exe cannot do, and a venv's
// python.exe on Windows is a launcher that runs the real interpreter as a child.
// So: copy the python-build-standalone runtime uv already manages, install the
// package into it, and prove the hook launches before calling it done.
//
// usage: node scripts/bundle-engine.mjs        (from desktop/)

import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const PYTHON_VERSION = "3.14";
const desktop = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const repo = path.resolve(desktop, "..");
const out = path.join(desktop, "build", "engine");
const pythonOut = path.join(out, "python");
const webOut = path.join(out, "web-dist");

function step(message) {
  console.log(`\n== ${message}`);
}

function run(command, args, options = {}) {
  const result = spawnSync(command, args, { stdio: "inherit", ...options });
  if (result.status !== 0) throw new Error(`${command} ${args.join(" ")} exited ${result.status}`);
}

// uv answers "which Python" relative to the current project, and inside this
// repository that is the dev .venv. Ask from somewhere neutral.
const neutralEnv = { ...process.env };
delete neutralEnv.VIRTUAL_ENV;

step(`standalone Python ${PYTHON_VERSION}`);
run("uv", ["python", "install", PYTHON_VERSION], { cwd: os.tmpdir(), env: neutralEnv });
const found = execFileSync("uv", ["python", "find", "--managed-python", "--no-project", PYTHON_VERSION], {
  cwd: os.tmpdir(), env: neutralEnv, encoding: "utf8",
}).trim();
const runtime = fs.realpathSync(path.dirname(found));
console.log(`runtime: ${runtime}`);

step("copy the runtime");
fs.rmSync(out, { recursive: true, force: true });
fs.cpSync(runtime, pythonOut, { recursive: true });
// uv marks its runtimes externally managed so nobody pip-installs into the
// shared copy by accident. This copy is ours alone.
for (const marker of [path.join(pythonOut, "Lib", "EXTERNALLY-MANAGED"), path.join(pythonOut, "lib", "EXTERNALLY-MANAGED")]) {
  fs.rmSync(marker, { force: true });
}
const python = process.platform === "win32" ? path.join(pythonOut, "python.exe") : path.join(pythonOut, "bin", "python3");

step("install Pegasus with the dashboard and chat extras");
// PEGASUS_BUNDLE_OFFLINE=1 installs from uv's local cache instead of PyPI, for
// a network too slow to fetch the index (seen: pydantic-core's index page took
// over 30 s and timed out five times). `--link-mode=copy` keeps the bundle
// self-contained rather than hard-linked into this machine's cache. The
// default stays a clean download, so a release build never depends on what a
// developer's cache happens to hold.
const offline = process.env.PEGASUS_BUNDLE_OFFLINE === "1";
if (offline) {
  // Even the cache can be missing a wheel the dev .venv has installed (seen:
  // pydantic-core 2.46.5 - "needs to be downloaded from a registry"), so the
  // cache is not a complete offline source. The dev .venv is: it was built for
  // the same CPython (asserted below) on this platform. Copy its installed
  // packages, skipping editable installs (Pegasus itself, and anything else
  // linked from another checkout) and the venv's own shims, then install Pegasus
  // from the repository with no dependencies to resolve.
  const devSite = process.platform === "win32" ? path.join(repo, ".venv", "Lib", "site-packages") : null;
  if (!devSite || !fs.existsSync(devSite)) throw new Error("offline bundling needs the dev .venv (run `uv sync --extra ui --extra chat` first)");
  const devPython = path.join(repo, ".venv", "Scripts", "python.exe");
  const version = (exe) => execFileSync(exe, ["-c", "import sys; print(sys.version)"], { encoding: "utf8" }).trim();
  if (version(devPython) !== version(python)) {
    throw new Error(`offline bundling copies the dev .venv, but it runs ${version(devPython)} and the bundle ${version(python)}`);
  }
  const skip = new Set();
  for (const entry of fs.readdirSync(devSite)) {
    if (/^_virtualenv/.test(entry) || /^_?_?editable/i.test(entry) || /^_editable_impl_/.test(entry)) skip.add(entry);
    if (entry.endsWith(".dist-info")) {
      const direct = path.join(devSite, entry, "direct_url.json");
      if (fs.existsSync(direct) && /"editable"\s*:\s*true/.test(fs.readFileSync(direct, "utf8"))) skip.add(entry);
    }
  }
  const site = path.join(pythonOut, "Lib", "site-packages");
  let copied = 0;
  for (const entry of fs.readdirSync(devSite)) {
    if (skip.has(entry) || entry === "__pycache__") continue;
    fs.cpSync(path.join(devSite, entry), path.join(site, entry), { recursive: true });
    copied += 1;
  }
  console.log(`offline: copied ${copied} entries from the dev .venv, skipped ${[...skip].join(", ") || "nothing"}`);
  // Relative paths: an absolute repository path with spaces plus an extras
  // suffix was misread by uv as "File not found: D:\Projects".
  run("uv", ["pip", "install", "--python", path.relative(repo, python), "--offline", "--no-deps", "--link-mode=copy", "."], { cwd: repo, env: neutralEnv });
} else {
  run("uv", ["pip", "install", "--python", python, "--no-cache", `${repo}[ui,chat]`], { cwd: repo, env: neutralEnv });
}

// Install time is paid per *file*: the installer writes each one and the
// antivirus scans each one. The first build had 10,957 files and took over nine
// minutes to install. Two things bring that down without changing behaviour.
step("prune what the engine never runs");
const site = process.platform === "win32" ? path.join(pythonOut, "Lib", "site-packages") : null;
const prune = [
  ["Lib", "ensurepip"], ["Lib", "idlelib"], ["Lib", "tkinter"], ["Lib", "turtledemo"], ["tcl"], ["include"],
  ["DLLs", "_tkinter.pyd"], ["DLLs", "tcl86t.dll"], ["DLLs", "tk86t.dll"],
];
for (const parts of prune) fs.rmSync(path.join(pythonOut, ...parts), { recursive: true, force: true });
if (site) {
  for (const entry of fs.readdirSync(site)) {
    // pip is how packages got in; nothing at runtime installs anything.
    if (entry === "pip" || /^pip-.*\.dist-info$/.test(entry)) fs.rmSync(path.join(site, entry), { recursive: true, force: true });
  }
}

// The provider SDKs are thousands of small pure-Python files. Python imports a
// pure-Python package from a zip on sys.path, so each SDK with no compiled
// module in it goes into one archive, precompiled beside its sources (zipimport
// reads `mod.pyc` next to `mod.py`, and cannot write a cache). An SDK holding a
// .pyd/.so stays on disk: a compiled module cannot load from a zip.
step("pack the pure-Python provider SDKs into one zip");
const ZIP_CANDIDATES = ["anthropic", "openai", "google"];
const packed = execFileSync(python, ["-I", "-c", `
import compileall, json, os, shutil, sys, tempfile, zipfile
site, names = sys.argv[1], sys.argv[2:]
stage = tempfile.mkdtemp()
packed, kept = [], []
for name in names:
    src = os.path.join(site, name)
    if not os.path.isdir(src):
        continue
    compiled = [f for _, _, fs in os.walk(src) for f in fs if f.endswith((".pyd", ".so", ".dll"))]
    if compiled:
        kept.append(name)
        continue
    shutil.copytree(src, os.path.join(stage, name), ignore=shutil.ignore_patterns("__pycache__"))
    packed.append(name)
compileall.compile_dir(stage, quiet=1, legacy=True)
archive = os.path.join(site, "_pegasus_bundled.zip")
with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
    for root, _, files in os.walk(stage):
        for f in files:
            full = os.path.join(root, f)
            z.write(full, os.path.relpath(full, stage))
for name in packed:
    shutil.rmtree(os.path.join(site, name))
with open(os.path.join(site, "_pegasus_bundled.pth"), "w") as pth:
    pth.write("_pegasus_bundled.zip\\n")
print(json.dumps({"packed": packed, "kept_on_disk": kept}))
`, site, ...ZIP_CANDIDATES], { encoding: "utf8" });
console.log(packed.trim());

step("the SDKs still import, and build clients, from the zip");
run(python, ["-c", [
  "import anthropic, openai",
  "from google import genai",
  "anthropic.Anthropic(api_key='x'); openai.OpenAI(api_key='x'); genai.Client(api_key='x')",
  "print('sdk imports ok:', anthropic.__file__)",
].join("; ")], { cwd: os.tmpdir(), env: neutralEnv });

step("copy the dashboard");
const dist = path.join(repo, "web", "dist");
if (!fs.existsSync(path.join(dist, "index.html"))) throw new Error("web/dist is missing: run `npm run build` in web/ first");
fs.cpSync(dist, webOut, { recursive: true });

step("prove it: pegasus doctor, with this interpreter");
// A required check failing here fails the build. Above all the hook: an
// installer whose hook cannot launch would ship a write boundary that allows
// everything.
const doctor = spawnSync(python, ["-m", "pegasus", "doctor"], {
  cwd: os.tmpdir(),
  env: { ...neutralEnv, PEGASUS_UI_DIST: webOut, PEGASUS_HOME: fs.mkdtempSync(path.join(os.tmpdir(), "pegasus-bundle-")) },
  stdio: "inherit",
});
if (doctor.status !== 0) throw new Error("pegasus doctor failed with the bundled interpreter");

const bytes = (dir) => fs.readdirSync(dir, { withFileTypes: true, recursive: true })
  .filter((e) => e.isFile())
  .reduce((sum, e) => sum + fs.statSync(path.join(e.parentPath ?? e.path, e.name)).size, 0);
const files = fs.readdirSync(out, { recursive: true, withFileTypes: true }).filter((e) => e.isFile()).length;
console.log(`\nengine ready: ${(bytes(out) / 1024 / 1024).toFixed(0)} MB, ${files} files in ${out}`);
