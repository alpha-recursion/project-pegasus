import { useCallback, useEffect, useRef } from "react";
import { flushSync } from "react-dom";
import { DotLottieReact, type DotLottie } from "@lottiefiles/dotlottie-react";
import type { Theme } from "../../shell/layout";

const LOTTIE_URL =
  "https://lottie.host/8414fae1-c8ea-4f26-8d96-41816960659b/tZGbxcY6OF.lottie";

// Frame 0   = day/light   Frame 240 = night/dark (50% of 480-frame animation)
const FRAME_LIGHT = 0;
const FRAME_DARK = 240;
const ANIM_SPEED = 4.2; // ~0.95 s transition, matching the 750ms circular reveal

export function DayNightToggle({
  theme,
  onToggle,
  className,
}: {
  theme: Theme;
  onToggle: () => void;
  className?: string;
}) {
  const isDark = theme === "dark";
  const label = isDark ? "Switch to light theme" : "Switch to dark theme";

  const buttonRef = useRef<HTMLButtonElement | null>(null);
  const dotLottieRef = useRef<DotLottie | null>(null);
  const isAnimatingRef = useRef(false);
  // When we drive the theme change ourselves via animation, the subsequent
  // useEffect sync must be skipped — the animation already landed on the
  // correct final frame.
  const suppressNextSyncRef = useRef(false);

  // Stable callback so DotLottieReact doesn't re-call it on every render
  const handleDotLottieLoad = useCallback((dl: DotLottie | null) => {
    dotLottieRef.current = dl;
    if (!dl) return;

    const onLoad = () => {
      // Snap immediately to the right frame on first load (no animation)
      dl.setFrame(isDark ? FRAME_DARK : FRAME_LIGHT);
      dl.pause();
    };

    if (dl.isLoaded) {
      onLoad();
    } else {
      dl.addEventListener("load", onLoad);
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []); // intentionally empty — only runs on mount

  // Keep the frame in sync when the theme is changed externally
  // (e.g. from the workspace dropdown or keyboard shortcut).
  useEffect(() => {
    if (suppressNextSyncRef.current) {
      suppressNextSyncRef.current = false;
      return;
    }
    const dl = dotLottieRef.current;
    if (!dl || !dl.isLoaded || isAnimatingRef.current) return;

    dl.setFrame(isDark ? FRAME_DARK : FRAME_LIGHT);
    dl.pause();
  }, [isDark]);

  const handleClick = (e: React.MouseEvent<HTMLButtonElement>) => {
    const dl = dotLottieRef.current;
    if (isAnimatingRef.current) return;

    isAnimatingRef.current = true;

    // Center coordinates of the toggle button for circular origin
    const rect = buttonRef.current?.getBoundingClientRect();
    const x = rect ? rect.left + rect.width / 2 : e.clientX;
    const y = rect ? rect.top + rect.height / 2 : e.clientY;
    const endRadius = Math.hypot(
      Math.max(x, window.innerWidth - x),
      Math.max(y, window.innerHeight - y)
    );

    // Set CSS variables for GPU-accelerated View Transition keyframes
    document.documentElement.style.setProperty("--switch-x", `${x}px`);
    document.documentElement.style.setProperty("--switch-y", `${y}px`);
    document.documentElement.style.setProperty("--switch-r", `${endRadius}px`);

    // Play button animation
    if (dl && dl.isLoaded) {
      dl.setSegment(FRAME_LIGHT, FRAME_DARK);
      dl.setSpeed(ANIM_SPEED);

      if (isDark) {
        dl.setMode("reverse");
        dl.setFrame(FRAME_DARK);
      } else {
        dl.setMode("forward");
        dl.setFrame(FRAME_LIGHT);
      }
      dl.play();
    }

    let finished = false;
    const finish = () => {
      if (finished) return;
      finished = true;
      if (dl && dl.isLoaded) {
        dl.removeEventListener("complete", onComplete);
        dl.pause();
        dl.setFrame(isDark ? FRAME_LIGHT : FRAME_DARK);
      }
      isAnimatingRef.current = false;
    };

    const onComplete = () => {
      finish();
    };

    if (dl && dl.isLoaded) {
      dl.addEventListener("complete", onComplete);
    }

    // Fallback safety timeout (animation duration + buffer)
    const expectedMs = ((FRAME_DARK - FRAME_LIGHT) / (60 * ANIM_SPEED)) * 1000;
    setTimeout(finish, expectedMs + 250);

    // Trigger circular reveal via View Transitions API if supported
    const hasViewTransition =
      typeof document !== "undefined" &&
      "startViewTransition" in document &&
      !window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    if (hasViewTransition) {
      suppressNextSyncRef.current = true;
      const doc = document as unknown as {
        startViewTransition: (cb: () => void) => { finished: Promise<void> };
      };
      doc.startViewTransition(() => {
        flushSync(() => {
          onToggle();
        });
      });
    } else {
      suppressNextSyncRef.current = true;
      onToggle();
    }
  };

  return (
    <button
      ref={buttonRef}
      type="button"
      role="switch"
      aria-checked={isDark}
      aria-label={label}
      data-tip={label}
      data-tip-side="bottom"
      onClick={handleClick}
      className={`day-night-toggle${className ? ` ${className}` : ""}`}
    >
      <DotLottieReact
        src={LOTTIE_URL}
        autoplay={false}
        loop={false}
        dotLottieRefCallback={handleDotLottieLoad}
        style={{ width: 56, height: 32, display: "block" }}
      />
    </button>
  );
}
