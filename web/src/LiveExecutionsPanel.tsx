import { useEffect, useState } from "react";

type LiveExecution = {
  timestamp?: string;
  symbol?: string;
  status?: string;
  order_id?: string | null;
  error?: string;
  broker_error_message?: string | null;
};

function statusTone(status?: string) {
  return status === "submitted" || status === "dry_run"
    ? "success"
    : status === "error" || status === "broker_rejected"
      ? "error"
      : "neutral";
}

export default function LiveExecutionsPanel() {
  const [executions, setExecutions] = useState<LiveExecution[]>([]);
  const [error, setError] = useState(false);

  useEffect(() => {
    let active = true;
    async function read() {
      try {
        const response = await fetch("/trade/live-executions", { cache: "no-store", credentials: "same-origin" });
        if (!response.ok) throw new Error("live executions unavailable");
        const rows = await response.json();
        if (active) {
          setExecutions(Array.isArray(rows) ? rows : []);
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
    <section className="command-panel live-executions-panel" aria-label="External live broker executions">
      <div className="panel-top">
        <div>
          <div className="eyebrow">EXTERNAL BROKER LOG · READ ONLY</div>
          <h2>Live executions</h2>
        </div>
        <span className="live-executions-refresh">2S REFRESH</span>
      </div>
      <div className="live-executions-table-wrap">
        <table className="live-executions-table">
          <thead>
            <tr><th>Timestamp</th><th>Symbol</th><th>Status</th><th>Order / error</th></tr>
          </thead>
          <tbody>
            {executions.map((execution, index) => (
              <tr key={`${execution.timestamp ?? "unknown"}-${index}`}>
                <td>{execution.timestamp ? new Date(execution.timestamp).toLocaleString() : "—"}</td>
                <td>{execution.symbol ?? "—"}</td>
                <td><span className={`live-execution-status ${statusTone(execution.status)}`}>{execution.status ?? "unknown"}</span></td>
                <td>{execution.order_id ?? execution.broker_error_message ?? execution.error ?? "—"}</td>
              </tr>
            ))}
            {!executions.length && (
              <tr><td colSpan={4} className="live-executions-empty">{error ? "External execution log unavailable" : "No external executions recorded"}</td></tr>
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}
