/** Risk tier chip. */

export function RiskChip({ risk }: { risk: string }) {
  return (
    <span className="risk-chip">
      {risk}
    </span>
  );
}
