import { useEffect, useState } from "react";
import { api, fmt, post } from "../api";
import { Panel } from "../components";

interface Workload { name: string; kind: string; version: string | null; revision: number | null; status: string; running: boolean; health: string | null; restart_count: number; limits: { memory_bytes: number | null; cpu_cores: number | null }; last_termination: { reason: string; exit_code: number } | null }
interface Scenario { title: string; steps: Record<string, unknown>[] }

export function Lab({ role }: { role: string }) {
  const [status, setStatus] = useState<{ workloads: Workload[]; secrets: any[]; release_images_ready: boolean } | null>(null);
  const [scenarios, setScenarios] = useState<{ scenarios: Record<string, Scenario>; noise: Record<string, Scenario> } | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const admin = role === "admin";

  const load = () => {
    api<any>("/v1/lab/status").then((s) => { setStatus(s); setError(null); }).catch((e) => setError(e.message));
  };
  useEffect(() => {
    load();
    api<any>("/v1/lab/scenarios").then(setScenarios).catch((e) => setError(e.message));
    const t = setInterval(load, 5000);
    return () => clearInterval(t);
  }, []);

  const run = async (label: string, path: string) => {
    setBusy(label); setMessage(null); setError(null);
    try { await post(path); setMessage(`${label}: done at ${new Date().toLocaleTimeString()} — an alert should open an incident within ~1 minute.`); load(); }
    catch (e: any) { setError(e.message); } finally { setBusy(null); }
  };

  return (
    <div className="grid">
      <div className="row">
        <div><h1>Lab environment</h1><div className="muted">The e-commerce system the agents investigate. Inject a fault, then watch the incident appear.</div></div>
        <div className="spacer" />
        <a href="http://localhost:3000" target="_blank" rel="noreferrer">Grafana ↗</a>
        {admin && <button disabled={!!busy} onClick={() => run("Reset", "/v1/lab/reset")}>{busy === "Reset" ? "Resetting…" : "Reset lab"}</button>}
      </div>
      {message && <div className="panel small">{message}</div>}
      {error && <div className="error-banner">{error}</div>}
      <Panel tight title="Workloads" actions={<span className={`badge ${status?.release_images_ready ? "ok" : "warn"}`}>release images {status?.release_images_ready ? "ready" : "building"}</span>}>
        <table>
          <thead><tr><th>Workload</th><th>Kind</th><th>Version</th><th>Revision</th><th>State</th><th>Health</th><th>Restarts</th><th>Limits</th><th>Last termination</th></tr></thead>
          <tbody>
            {(status?.workloads ?? []).map((w) => (
              <tr key={w.name}>
                <td className="mono">{w.name}</td><td>{w.kind}</td><td className="mono">{w.version ?? "—"}</td><td>{w.revision ?? "—"}</td>
                <td><span className={`badge ${w.running ? "ok" : "bad"}`}>{w.status}</span></td>
                <td>{w.health ? <span className={`badge ${w.health === "healthy" ? "ok" : "warn"}`}>{w.health}</span> : "—"}</td>
                <td>{w.restart_count}</td>
                <td className="small">{w.limits.cpu_cores ? `${w.limits.cpu_cores} cpu` : ""} {w.limits.memory_bytes ? `${Math.round(w.limits.memory_bytes / 1048576)} MiB` : ""}</td>
                <td className="small">{w.last_termination ? `${w.last_termination.reason} (${w.last_termination.exit_code})` : "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Panel>
      <Panel title="Fault scenarios" actions={!admin ? <span className="small muted">admin role required to inject</span> : undefined}>
        <div className="scenario-grid">
          {Object.entries(scenarios?.scenarios ?? {}).map(([id, s]) => (
            <div className="scenario" key={id}>
              <b>{s.title}</b>
              <code className="small">{id}</code>
              <button className="primary" disabled={!admin || !!busy} onClick={() => run(id, `/v1/lab/faults/${id}`)}>{busy === id ? "Injecting…" : "Inject"}</button>
            </div>
          ))}
        </div>
      </Panel>
      <Panel title="Noise (red herrings, chronic warnings, prompt injection)">
        <div className="scenario-grid">
          {Object.entries(scenarios?.noise ?? {}).map(([id, s]) => (
            <div className="scenario" key={id}>
              <b>{s.title}</b><code className="small">{id}</code>
              <button disabled={!admin || !!busy} onClick={() => run(id, `/v1/lab/noise/${id}`)}>Apply</button>
            </div>
          ))}
        </div>
      </Panel>
      <Panel tight title="Secrets (metadata only)">
        <table><thead><tr><th>Secret</th><th>Version</th><th>Rotated</th><th>Expires</th><th>Consumers</th></tr></thead>
          <tbody>{(status?.secrets ?? []).map((s: any) => (
            <tr key={s.name}><td className="mono">{s.name}</td><td>v{s.current_version}</td><td className="small">{fmt.ago(new Date(s.last_rotated_at * 1000).toISOString())} by {s.rotated_by}</td>
              <td className="small">{s.expires_at ? new Date(s.expires_at * 1000).toLocaleString() : "—"}</td>
              <td>{s.consumers.map((c: any) => <span key={c.workload} className={`badge ${c.up_to_date ? "ok" : "bad"}`}>{c.workload} v{c.version_in_use ?? "?"}</span>)}</td></tr>))}
          </tbody></table>
      </Panel>
    </div>
  );
}
