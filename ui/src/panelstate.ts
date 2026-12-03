/**
 * A collapsed/expanded panel state that survives a reload.
 *
 * Extracted from ChatScreen, which had the only copy, once a second surface
 * needed the same thing. A guarded `localStorage` accessor duplicated per
 * component is one that eventually gets copied without its try/catch.
 *
 * Every accessor is guarded: a private window, blocked site data or a cleared
 * origin makes `localStorage` throw rather than return null, and a panel is not
 * worth taking the screen down for.
 *
 * Absent means collapsed. That is the useful default for a disclosure - a panel
 * nobody has opened yet should not be occupying the screen - and it means a
 * first visit and a deliberate collapse read the same, which is correct here
 * because neither is a request to see the contents.
 */

import { useCallback, useState } from "react";

export function usePanelState(key: string): [boolean, (next: boolean) => void] {
  const [value, setValue] = useState(() => {
    try {
      return window.localStorage.getItem(key) === "1";
    } catch {
      return false;
    }
  });
  const set = useCallback(
    (next: boolean) => {
      setValue(next);
      try {
        window.localStorage.setItem(key, next ? "1" : "0");
      } catch {
        // Not remembering the choice is survivable; failing to render is not.
      }
    },
    [key],
  );
  return [value, set];
}
