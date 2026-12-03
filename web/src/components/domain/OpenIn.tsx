import { useEffect, useState } from "react";
import { Code2, ExternalLink, FolderOpen, SquareTerminal } from "lucide-react";
import { Popover, MenuItem, MenuLabel } from "../ui/Popover";
import { IconButton } from "../ui/Button";
import { useToast } from "../ui/Toast";
import { desktop, type OpenApp, type OpenRequest } from "../../lib/desktop";

/** "VS Code" when installed; asked once per page load. */
let editorName: Promise<string | null> | null = null;
function useEditorName(): string | null {
  const [name, setName] = useState<string | null>(null);
  useEffect(() => {
    if (!desktop?.editorName) return;
    editorName ??= desktop.editorName().catch(() => null);
    let live = true;
    void editorName.then((n) => live && setName(n));
    return () => {
      live = false;
    };
  }, []);
  return name;
}

/** Open a target with another app, and say what happened. */
export function useOpenIn() {
  const toast = useToast();
  return async (target: OpenRequest, app: OpenApp) => {
    if (!desktop?.open) return;
    const result = await desktop.open(target, app);
    if (!result.ok) toast.error("Couldn't open it", result.error ?? "");
  };
}

/**
 * "Open in VS Code / Show in Explorer / Open terminal here" for a project, a
 * task's worktree, or a file in either (docs/DESKTOP-PLAN.md, phase 5).
 *
 * Renders nothing outside the desktop app: a browser cannot open local apps,
 * and a menu whose every item fails is worse than no menu.
 */
export function OpenInMenu({
  target,
  label = "Open in…",
  size = "sm",
}: {
  target: OpenRequest;
  label?: string;
  size?: "sm" | "md";
}) {
  const editor = useEditorName();
  const open = useOpenIn();
  if (!desktop?.open) return null;
  const isFile = !!target.path;
  return (
    <Popover align="end" width={220} trigger={<IconButton icon={ExternalLink} label={label} size={size} />}>
      <MenuLabel>{label.replace(/…$/, "")}</MenuLabel>
      <MenuItem icon={Code2} onSelect={() => void open(target, "editor")}>
        {editor ? `Open in ${editor}` : "Open with default app"}
      </MenuItem>
      <MenuItem icon={FolderOpen} onSelect={() => void open(target, "folder")}>
        {isFile ? "Show in Explorer" : "Open folder"}
      </MenuItem>
      <MenuItem icon={SquareTerminal} onSelect={() => void open(target, "terminal")}>
        Open terminal here
      </MenuItem>
    </Popover>
  );
}
