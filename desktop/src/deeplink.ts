/**
 * `pegasus://` links (docs/DESKTOP-PLAN.md, phase 6).
 *
 * A link is an instruction from *outside* the app - a document, a chat
 * message, a web page - so it is translated, never followed: only these shapes
 * are understood, each becomes a dashboard path built here, and anything else
 * opens the app's home and does nothing more. A link can show a person a task;
 * it can never act on one.
 *
 *   pegasus://open                       the app
 *   pegasus://project/<project>          a project's home
 *   pegasus://task/<project>/<T-001>     a task
 *   pegasus://chat/<project>/<C-001>     a conversation
 */

export const SCHEME = "pegasus";

const REF = /^[A-Z]{1,4}-\d{1,6}$/;
const NAME = /^[^/\\?#\u0000-\u001f]{1,200}$/;

/** The dashboard path a link points at, "/" for a bare or unknown link, null if it is not ours. */
export function pathForLink(raw: string): string | null {
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if (url.protocol !== `${SCHEME}:`) return null;
  // `pegasus://task/a/T-1` parses with host "task" and pathname "/a/T-1".
  const parts = [url.hostname, ...url.pathname.split("/")]
    .filter(Boolean)
    .map((p) => {
      try {
        return decodeURIComponent(p);
      } catch {
        return "";
      }
    });
  const [kind, project, ref] = parts;
  const enc = encodeURIComponent;
  if (!project || !NAME.test(project)) return "/";
  if (kind === "project" && parts.length === 2) return `/p/${enc(project)}/home`;
  if (kind === "task" && parts.length === 3 && REF.test(ref)) return `/p/${enc(project)}/tasks/${enc(ref)}`;
  if (kind === "chat" && parts.length === 3 && REF.test(ref)) return `/p/${enc(project)}/chat/${enc(ref)}`;
  return "/";
}

/** The first of our links in a command line (Windows passes it as an argument). */
export function linkInArgv(argv: string[]): string | null {
  return argv.find((a) => a.toLowerCase().startsWith(`${SCHEME}://`)) ?? null;
}
