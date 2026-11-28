import { useEffect, useState } from "react";

type MlDiagnostic = {
  timestamp?: string;
  symbol?: string;
  predicted_direction?: string;
  expected_gross_return?: number | null;
};

function directionTone(direction?: string) {
  return direction === "BUY" ? "buy" : direction === "SELL" ? "sell" : "neutral";
}

export default function MLDiagnosticsPanel() {
  const [diagnostics, setDiagnostics] = useState<MlDiagnostic[]>([]);
  const [error, setError] = useState(false);

  useEffect(() => {
    let active = true;
    async function read() {
      try {
        const response = await fetch("/trade/ml-diagnostics", {
          cache: "no-store",
          credentials: "same-origin",
        });
        if (!response.ok) throw new Error("ML diagnostics unavailable");
        const rows = await response.json();
        if (active) {
          setDiagnostics(Array.isArray(rows) ? rows : []);
          setError(false);
        }
      } catch {
        if (active) setError(true);
      }
    }
    void read();
    const timer = window.setInterval(() => void read(), 2_000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, []);

  return (
    <section className="command-panel ml-diagnostics-panel" aria-label="ML diagnostic predictions">
      <div className="panel-top">
        <div>
          <div className="eyebrow">NEURAL FORECASTS · DIAGNOSTIC ONLY</div>
          <h2>ML diagnostics</h2>
        </div>
        <span className="ml-diagnostics-refresh">2S REFRESH</span>
      </div>
      <div className="ml-diagnostics-table-wrap">
        <table className="ml-diagnostics-table">
          <thead>
            <tr><th>Timestamp</th><th>Symbol</th><th>Direction</th><th>Expected gross return</th></tr>
          </thead>
          <tbody>
            {diagnostics.map((diagnostic, index) => (
              <tr key={`${diagnostic.timestamp ?? "unknown"}-${index}`}>
                <td>{diagnostic.timestamp ? new Date(diagnostic.timestamp).toLocaleString() : "—"}</td>
                <td>{diagnostic.symbol ?? "—"}</td>
                <td><span className={`ml-diagnostic-direction ${directionTone(diagnostic.predicted_direction)}`}>{diagnostic.predicted_direction ?? "—"}</span></td>
                <td>{diagnostic.expected_gross_return == null ? "N/A" : `${diagnostic.expected_gross_return} bps`}</td>
              </tr>
            ))}
            {!diagnostics.length && (
              <tr><td colSpan={4} className="ml-diagnostics-empty">{error ? "ML diagnostics log unavailable" : "No ML diagnostics recorded"}</td></tr>
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}
