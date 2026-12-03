import { useState } from "react";
import { AlertTriangle, ChevronDown, ChevronRight, ExternalLink, FolderSearch, LogIn, RotateCcw, Settings, X } from "lucide-react";
import { useNavigate } from "react-router-dom";
import { Button, IconButton } from "../ui/Button";
import type { ErrorInfo } from "../../api/types";
import { useFixes } from "../../shell/Fixes";
import { useProject } from "../../shell/ProjectContext";

/** Where to get each CLI, for the "isn't installed" action. */
const INSTALL_URL: Record<string, string> = {
  claude_code: "https://docs.anthropic.com/en/docs/claude-code/setup",
};

/**
 * A failure as a person reads it: what happened, in a sentence, and the one
 * thing to do next as a button. The raw error is kept under "Show details" -
 * it is still evidence, but it is never the headline. The meaning comes from
 * the backend (pegasus/userfacing.py); this only draws it.
 */
export function ErrorCard({
  info,
  onRetry,
  onDismiss,
  compact,
}: {
  info: ErrorInfo;
  onRetry?: () => void;
  onDismiss?: () => void;
  compact?: boolean;
}) {
  const [details, setDetails] = useState(false);
  const fixes = useFixes();
  const { current, project } = useProject();
  const navigate = useNavigate();
  const action = info.action;

  const button = (() => {
    if (!action) return null;
    switch (action.kind) {
      case "sign_in":
        return action.provider ? (
          <Button size="sm" variant="primary" icon={LogIn} onClick={() => fixes.signIn(action.account ?? action.provider!)}>
            Sign in
          </Button>
        ) : null;
      case "locate_folder":
        return current ? (
          <Button size="sm" variant="primary" icon={FolderSearch} onClick={() => fixes.locateFolder(current)}>
            Locate folder…
          </Button>
        ) : null;
      case "install": {
        const url = action.provider ? INSTALL_URL[action.provider] : undefined;
        return url ? (
          <a className="btn btn-primary btn-sm" href={url} target="_blank" rel="noreferrer">
            <span className="btn-label">How to install</span>
            <ExternalLink size={14} aria-hidden />
          </a>
        ) : null;
      }
      case "settings":
        return (
          <Button size="sm" icon={Settings} onClick={() => navigate(`/p/${encodeURIComponent(project)}/settings/ai-accounts`)}>
            Open settings
          </Button>
        );
      case "retry":
        return onRetry ? (
          <Button size="sm" icon={RotateCcw} onClick={onRetry}>
            Try again
          </Button>
        ) : null;
      default:
        return null;
    }
  })();

  return (
    <div className={`error-card${compact ? " is-compact" : ""}`} role="alert">
      <AlertTriangle size={18} aria-hidden className="error-card-icon" />
      <div className="grow error-card-body">
        <div className="error-card-title">{info.title}</div>
        <div className="error-card-message">{info.message}</div>
        {(button || info.technical) && (
          <div className="error-card-actions">
            {button}
            {info.technical && (
              <button type="button" className="linkish" onClick={() => setDetails((d) => !d)} aria-expanded={details}>
                {details ? <ChevronDown size={13} aria-hidden /> : <ChevronRight size={13} aria-hidden />} Show details
              </button>
            )}
          </div>
        )}
        {details && <pre className="error-card-technical">{info.technical}</pre>}
      </div>
      {onDismiss && <IconButton icon={X} size="sm" label="Dismiss" onClick={onDismiss} />}
    </div>
  );
}
