import { useEffect, useState } from "react";
import { api, fmt, type IncidentRow } from "../api";
import { Kpi, Panel, SeverityBadge, StatusBadge } from "../components";

const OPEN = new Set(["open", "triaging", "investigating", "diagnosed", "awaiting_approval", "remediating", "verifying"]);

export function Incidents() {
  const [rows, setRows] = useState<IncidentRow[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState<"all" | "open">("all");

  useEffect(() => {
    let alive = true;
    const load = () => api<{ incidents: IncidentRow[] }>(`/v1/incidents?limit=100${filter === "open" ? "&status=open" : ""}`)
      .then((d) => { if (alive) { setRows(d.incidents); setError(null); } })
      .catch((e) => alive && setError(e.message));
    load();
    const timer = setInterval(load, 4000);
    return () => { alive = false; clearInterval(timer); };
  }, [filter]);

  const open = rows.filter((r) => OPEN.has(r.status)).length;
  const waiting = rows.filter((r) => r.status === "awaiting_approval").length;
  const resolved = rows.filter((r) => r.status === "resolved");
  const mttr = resolved.length
    ? fmt.dur(new Date(0).toISOString(), new Date(resolved.reduce((s, r) => s + (new Date(r.resolved_at!).getTime() - new Date(r.created_at).getTime()), 0) / resolved.length).toISOString())
    : "—";

  return (
    <div className="grid">
      <div>
        <h1>Incidents</h1>
        <div className="muted">Opened by Alertmanager webhooks or manually; investigated by the agent team.</div>
      </div>
      {error && <div className="error-banner">{error}</div>}
      <div className="kpis">
        <Kpi label="Open" value={open} />
        <Kpi label="Waiting for approval" value={waiting} hint={waiting ? "operator action needed" : undefined} />
        <Kpi label="Resolved" value={resolved.length} />
        <Kpi label="Mean time to resolve" value={mttr} />
      </div>
      <Panel tight title="All incidents" actions={
        <select value={filter} onChange={(e) => setFilter(e.target.value as "all" | "open")}>
          <option value="all">all</option><option value="open">open only</option>
        </select>}>
        {rows.length === 0 ? <div className="empty">No incidents yet. Inject a fault from the Lab page.</div> : (
          <table>
            <thead><tr><th>ID</th><th>Title</th><th>Status</th><th>Severity</th><th>Root cause</th><th>Planner</th><th>Opened</th><th>Duration</th></tr></thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.id} className="clickable" onClick={() => { window.location.hash = `#/incidents/${r.id}`; }}>
                  <td className="mono">{r.id}</td>
                  <td>{r.title}<div className="small muted">{r.source}</div></td>
                  <td><StatusBadge status={r.status} /></td>
                  <td><SeverityBadge severity={r.severity} /></td>
                  <td>{r.diagnosis ? <><b>{r.diagnosis.category}</b> @ {r.diagnosis.component}<div className="small muted">confidence {fmt.pct(r.diagnosis.confidence)}</div></> : <span className="muted">—</span>}</td>
                  <td><span className="badge">{r.planner}</span></td>
                  <td className="small">{fmt.ago(r.created_at)}</td>
                  <td className="small">{fmt.dur(r.created_at, r.resolved_at ?? (OPEN.has(r.status) ? null : r.updated_at))}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Panel>
    </div>
  );
}
