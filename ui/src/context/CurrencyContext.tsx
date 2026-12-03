/**
 * Display currency for cost figures.
 *
 * Every cost value in the store and over the wire is USD — that is the
 * currency providers actually bill in, and §"Cost is priced from the model
 * that answered" means nothing here is ever re-priced. This is a formatting
 * preference only: it converts USD to INR for display using a fixed rate,
 * the same way `developerMode` is a client-only preference in `App.tsx`
 * rather than a setting the backend reads.
 */

import {
  createContext,
  useContext,
  useMemo,
  useState,
  type ReactNode,
} from "react";

export type Currency = "USD" | "INR";

// No live FX feed exists in this build, so the rate is fixed rather than
// fetched. It is a display convenience, not a priced amount.
const USD_TO_INR = 88;

const SYMBOL: Record<Currency, string> = { USD: "$", INR: "₹" };
const DECIMALS: Record<Currency, number> = { USD: 4, INR: 2 };

interface CurrencyContextValue {
  currency: Currency;
  setCurrency: (c: Currency) => void;
  formatCost: (usd: number) => string;
}

const CurrencyContext = createContext<CurrencyContextValue | null>(null);

export function CurrencyProvider({ children }: { children: ReactNode }) {
  const [currency, setCurrencyState] = useState<Currency>(() => {
    try {
      return window.localStorage.getItem("pegasus.currency") === "INR"
        ? "INR"
        : "USD";
    } catch {
      return "USD";
    }
  });

  const setCurrency = (c: Currency) => {
    setCurrencyState(c);
    try {
      window.localStorage.setItem("pegasus.currency", c);
    } catch {
      // A private window or blocked storage just won't remember the choice.
    }
  };

  const value = useMemo<CurrencyContextValue>(() => {
    const formatCost = (usd: number) => {
      const shown = currency === "INR" ? usd * USD_TO_INR : usd;
      return `${SYMBOL[currency]}${shown.toFixed(DECIMALS[currency])}`;
    };
    return { currency, setCurrency, formatCost };
  }, [currency]);

  return (
    <CurrencyContext.Provider value={value}>
      {children}
    </CurrencyContext.Provider>
  );
}

export function useCurrency(): CurrencyContextValue {
  const ctx = useContext(CurrencyContext);
  if (!ctx) {
    throw new Error("useCurrency must be used within a CurrencyProvider");
  }
  return ctx;
}

