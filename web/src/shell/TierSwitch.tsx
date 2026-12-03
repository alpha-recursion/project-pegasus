import { useNavigate } from "react-router-dom";
import { Briefcase, User } from "lucide-react";
import { forgetAll } from "../api/resource";
import { TIER_LABEL, setActiveTier, useActiveTier, type Tier } from "../lib/tier";

const ICON = { personal: User, work: Briefcase } as const;

/** Switch the window between tiers: nothing of the other one stays on screen. */
export function useSwitchTier() {
  const navigate = useNavigate();
  return (tier: Tier) => {
    setActiveTier(tier);
    forgetAll();
    navigate("/");
  };
}

/**
 * Personal | Work, at the top of the sidebar. In Work the shell takes the Work
 * accent (tokens.css, `[data-tier="work"]`), so the two cannot be confused.
 */
export function TierSwitch({ rail }: { rail: boolean }) {
  const tier = useActiveTier();
  const switchTo = useSwitchTier();
  const other: Tier = tier === "work" ? "personal" : "work";

  if (rail) {
    const Icon = ICON[tier];
    return (
      <button
        type="button"
        className={`nav-item tier-rail is-${tier}`}
        onClick={() => switchTo(other)}
        data-tip={`${TIER_LABEL[tier]} - switch to ${TIER_LABEL[other]}`}
        data-tip-side="right"
        aria-label={`${TIER_LABEL[tier]}. Switch to ${TIER_LABEL[other]}`}
      >
        <Icon size={17} strokeWidth={1.7} aria-hidden className="nav-icon" />
      </button>
    );
  }
  return (
    <div className="tier-switch" role="radiogroup" aria-label="Personal or Work">
      {(["personal", "work"] as const).map((t) => {
        const Icon = ICON[t];
        return (
          <button
            key={t}
            type="button"
            role="radio"
            aria-checked={t === tier}
            className={`tier-option${t === tier ? " is-active" : ""}`}
            onClick={() => t !== tier && switchTo(t)}
          >
            <Icon size={14} strokeWidth={1.8} aria-hidden />
            {TIER_LABEL[t]}
          </button>
        );
      })}
    </div>
  );
}
