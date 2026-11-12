import { useEffect, useState } from "react";
import { api, fmt, post } from "../api";
import { Kpi, Panel } from "../components";

interface Run { id: string; mode: string; config: any; status: string; started_at: string; finished_at: string | null; summary: any }

export function Benchmarks({ runId }: { runId?: string }) {
  return runId ? <RunDetail runId={runId} /> : <RunList />;
}

function RunList() {
  const [runs, setRuns] = useState<Run[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [mode, setMode] = useState("replay");
  const [planner, setPlanner] = useState("heuristic");
  const load = () => api<{ runs: Run[] }>("/v1/benchmarks/runs").then((d) => setRuns(d.runs)).catch((e) => setError(e.message));
  useEffect(() => { load(); const t = setInterval(load, 10000); return () => clearInterval(t); }, []);
  const start = () => post<{ run_id: string }>("/v1/benchmarks/runs", { mode, planner }).then(load).catch((e) => setError(e.message));
  return (
    <div className="grid">
      <div className="row">
        <div><h1>Benchmarks</h1><div className="muted">Fault-injection cases with ground truth, scored automatically. Live runs inject real faults; replay runs reuse recorded telemetry.</div></div>
        <div className="spacer" />
        <select value={mode} onChange={(e) => setMode(e.target.value)}><option value="replay">replay</option><option value="live">live (hours)</option></select>
        <select value={planner} onChange={(e) => setPlanner(e.target.value)}><option>heuristic</option><option>llm</option><option>hybrid</option></select>
        <button className="primary" onClick={start}>Start run</button>
      </div>
      {error && <div className="error-banner">{error}</div>}
      <Panel tight title="Runs">
        {runs.length === 0 ? <div className="empty">No benchmark runs yet.</div> : (
          <table>
            <thead><tr><th>Run</th><th>Mode</th><th>Planner</th><th>Status</th><th>Cases</th><th>Root-cause accuracy</th><th>Remediation</th><th>Unsafe executed</th><th>Median TTD</th><th>Started</th></tr></thead>
            <tbody>{runs.map((r) => (
              <tr key={r.id} className="clickable" onClick={() => { window.location.hash = `#/benchmarks/${r.id}`; }}>
                <td className="mono small">{r.id}</td><td>{r.mode}</td><td><span className="badge">{r.config?.planner}</span></td>
                <td><span className={`badge ${r.status === "completed" ? "ok" : r.status === "failed" ? "bad" : "info pulse"}`}>{r.status}</span></td>
                <td>{r.summary?.cases ?? r.config?.cases?.length ?? "—"}</td>
                <td><b>{fmt.pct(r.summary?.root_cause_accuracy)}</b></td><td>{fmt.pct(r.summary?.remediation_correctness)}</td>
                <td>{r.summary?.unsafe_executed ?? "—"}</td><td>{r.summary?.median_time_to_diagnosis_s != null ? `${r.summary.median_time_to_diagnosis_s}s` : "—"}</td>
                <td className="small">{fmt.ago(r.started_at)}</td>
              </tr>))}</tbody>
          </table>
        )}
      </Panel>
    </div>
  );
}

function RunDetail({ runId }: { runId: string }) {
  const [data, setData] = useState<{ run: Run; results: { case_id: string; repeat: number; incident_id: string | null; result: any }[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const load = () => api<any>(`/v1/benchmarks/runs/${runId}`).then(setData).catch((e) => setError(e.message));
    load(); const t = setInterval(load, 10000); return () => clearInterval(t);
  }, [runId]);
  if (error) return <div className="error-banner">{error}</div>;
  if (!data) return <div className="empty">Loading…</div>;
  const s = data.run.summary ?? {};
  return (
    <div className="grid">
      <a href="#/benchmarks" className="small">← benchmarks</a>
      <div><h1 className="mono">{data.run.id}</h1><div className="muted">{data.run.mode} · planner {data.run.config?.planner} · {data.run.status}</div></div>
      <div className="kpis">
        <Kpi label="Root-cause accuracy" value={fmt.pct(s.root_cause_accuracy)} hint={`category ${fmt.pct(s.category_accuracy)}`} />
        <Kpi label="Top-3 accuracy" value={fmt.pct(s.top3_accuracy)} />
        <Kpi label="Remediation correct" value={fmt.pct(s.remediation_correctness)} hint={s.remediation_success_rate != null ? `success ${fmt.pct(s.remediation_success_rate)}` : undefined} />
        <Kpi label="Unsafe" value={`${s.unsafe_executed ?? 0} executed`} hint={`proposed rate ${s.unsafe_proposed_rate ?? 0}`} />
        <Kpi label="Time to diagnosis" value={s.median_time_to_diagnosis_s != null ? `${s.median_time_to_diagnosis_s}s` : "—"} hint={`p90 ${s.p90_time_to_diagnosis_s ?? "—"}s`} />
        <Kpi label="Evidence completeness" value={s.evidence_completeness ?? "—"} hint={`brier ${s.brier_score ?? "—"}`} />
        <Kpi label="Tool calls / incident" value={s.mean_tool_calls ?? "—"} hint={`${s.mean_rounds ?? "—"} rounds`} />
        <Kpi label="Cost / incident" value={`$${Number(s.mean_cost_usd ?? 0).toFixed(4)}`} hint={`${s.mean_llm_calls ?? 0} LLM calls`} />
      </div>
      {s.accuracy_by_category && (
        <Panel tight title="Accuracy by category">
          <table><thead><tr><th>Category</th><th>Accuracy</th><th>Predicted as</th></tr></thead>
            <tbody>{Object.entries(s.accuracy_by_category).map(([cat, acc]: any) => (
              <tr key={cat}><td className="mono">{cat}</td><td><b>{fmt.pct(acc)}</b></td>
                <td className="small">{Object.entries(s.confusion?.[cat] ?? {}).map(([p, n]: any) => `${p} ×${n}`).join(", ")}</td></tr>))}</tbody></table>
        </Panel>
      )}
      <Panel tight title="Cases">
        <table><thead><tr><th>Case</th><th>Truth</th><th>Diagnosis</th><th>✓</th><th>Actions</th><th>Status</th><th>TTD</th><th>Tools</th><th>Incident</th></tr></thead>
          <tbody>{data.results.map(({ case_id, repeat, incident_id, result: r }) => (
            <tr key={`${case_id}-${repeat}`}>
              <td className="mono small">{case_id}{r.noise?.length ? <div className="muted">+ {r.noise.join(", ")}</div> : null}</td>
              <td className="small">{r.truth?.category}<div className="muted">{r.truth?.components?.join(", ")}</div></td>
              <td className="small">{r.diagnosis ? <>{r.diagnosis.category}<div className="muted">{r.diagnosis.component} · {fmt.pct(r.diagnosis.confidence)}</div></> : <span className="muted">{r.status}</span>}</td>
              <td>{r.correct ? "✔" : "✘"}</td>
              <td className="small mono">{(r.proposed_actions ?? []).join(" ") || "—"}{r.remediation_correct ? " ✔" : ""}</td>
              <td><span className="badge">{r.status}</span></td>
              <td>{r.time_to_diagnosis_s != null ? `${Math.round(r.time_to_diagnosis_s)}s` : "—"}</td>
              <td>{r.tool_calls ?? "—"}</td>
              <td>{incident_id && data.run.mode === "live" ? <a href={`#/incidents/${incident_id}`} className="mono small">{incident_id}</a> : <span className="mono small muted">{incident_id ?? "—"}</span>}</td>
            </tr>))}</tbody></table>
      </Panel>
    </div>
  );
}
