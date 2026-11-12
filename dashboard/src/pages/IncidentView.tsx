import { useEffect, useMemo, useRef, useState } from "react";
import { api, apiKey, fmt, post, streamEvents, type Action, type Evidence, type Incident } from "../api";
import { Kpi, Markdown, Panel, SeverityBadge, StatusBadge, TaskStatus } from "../components";

interface EventRow { seq: number; type: string; actor: string; payload: any; created_at: string }

const ROLE_RANK: Record<string, number> = { viewer: 0, operator: 1, admin: 2 };

function describe(e: EventRow): string {
  const p = e.payload;
  switch (e.type) {
    case "incident.created": return `incident opened: ${p.title}`;
    case "alert.attached": return `alert ${p.alert?.name}: ${p.alert?.annotations?.summary ?? ""}`;
    case "alert.resolved": return `alert resolved (${p.fingerprint?.slice(0, 8)})`;
    case "status.changed": return `→ ${p.to}${p.escalation_reason ? ` (${p.escalation_reason})` : ""}`;
    case "round.started": return `round ${p.round} started`;
    case "phase.started": return `phase ${p.round} started`;
    case "task.dispatched": return `${p.task.spec.agent}.${p.task.spec.focus}(${p.task.spec.service ?? "*"}) dispatched`;
    case "task.started": return `${p.task_id} picked up by ${p.worker} (attempt ${p.attempt})`;
    case "task.retrying": return `${p.task_id} retry in ${p.retry_in_s}s: ${p.error}`;
    case "task.completed": return `${p.task_id} ${p.status}${p.summary ? ` — ${p.summary}` : ""}${p.error ? ` — ${p.error}` : ""}`;
    case "evidence.added": return `${p.evidence.signal} @ ${p.evidence.service ?? "-"}: ${p.evidence.summary}`;
    case "tool.called": return `${p.tool}.${p.operation} ${p.status} ${p.duration_ms}ms ${JSON.stringify(p.summary ?? {})}`;
    case "llm.called": return `${p.model} ${p.purpose}: ${p.input_tokens}→${p.output_tokens} tok, $${Number(p.cost_usd ?? 0).toFixed(4)}${p.ok ? "" : " (rejected)"}`;
    case "decision.made": return `${p.planner}: ${p.decision} — ${p.assessment}${p.fallback_reason ? ` [fallback: ${p.fallback_reason}]` : ""}`;
    case "diagnosis.concluded": return `ROOT CAUSE ${p.diagnosis.category} @ ${p.diagnosis.component} (${fmt.pct(p.diagnosis.confidence)})`;
    case "action.proposed": return `proposed ${p.action.type}(${p.action.target}) — policy ${p.action.policy?.decision}`;
    case "action.approved": return `${p.action_id} approved by ${p.by}`;
    case "action.rejected": return `${p.action_id} rejected by ${p.by}: ${p.reason}`;
    case "action.completed": return `${p.action_id} ${p.status}`;
    case "verification.completed": return `verification ${p.verification.passed ? "passed" : "failed"}: ${p.verification.summary}`;
    default: return JSON.stringify(p).slice(0, 200);
  }
}

function ActionCard({ action, incidentId, canDecide, onDone }: { action: Action; incidentId: string; canDecide: boolean; onDone: () => void }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const decide = async (verb: "approve" | "reject") => {
    setBusy(true); setError(null);
    try { await post(`/v1/incidents/${incidentId}/actions/${action.id}/${verb}`, { reason }); onDone(); }
    catch (e: any) { setError(e.message); } finally { setBusy(false); }
  };
  const tone = action.status === "succeeded" ? "ok" : action.status === "failed" || action.status === "blocked" ? "bad" : action.status === "proposed" ? "warn" : "info";
  return (
    <div className={`action ${action.status}`}>
      <div className="row">
        <b className="mono">{action.id}</b>
        <b>{action.type}</b><span className="muted">→</span><span className="mono">{action.target}</span>
        <span className={`badge ${action.risk === "high" ? "bad" : action.risk === "medium" ? "warn" : "ok"}`}>risk {action.risk}</span>
        <span className="badge">{action.policy?.decision ?? "?"}</span>
        <div className="spacer" />
        <span className={`badge ${tone}`}>{action.status}</span>
      </div>
      <p style={{ margin: "8px 0" }}>{action.rationale}</p>
      {action.policy?.reasons?.length ? <div className="small muted">Policy: {action.policy.reasons.join("; ")}</div> : null}
      {action.preconditions.length > 0 && (
        <ul className="small" style={{ margin: "6px 0", paddingLeft: 18 }}>
          {action.preconditions.map((p, i) => <li key={i}>{p.ok ? "✔" : "✘"} {p.check}{p.detail ? <span className="muted"> — {typeof p.detail === "string" ? p.detail : JSON.stringify(p.detail)}</span> : null}</li>)}
        </ul>
      )}
      {action.dry_run && <details><summary className="small">dry-run</summary><pre>{JSON.stringify(action.dry_run, null, 2)}</pre></details>}
      {action.decided_by && <div className="small muted">decided by {action.decided_by}{action.decision_reason ? `: ${action.decision_reason}` : ""}</div>}
      {action.result && <details><summary className="small">result</summary><pre>{JSON.stringify(action.result, null, 2)}</pre></details>}
      {action.status === "proposed" && canDecide && (
        <div className="row" style={{ marginTop: 10 }}>
          <input placeholder="reason (optional)" value={reason} onChange={(e) => setReason(e.target.value)} style={{ flex: 1, minWidth: 200 }} />
          <button className="ok" disabled={busy} onClick={() => decide("approve")}>Approve</button>
          <button className="danger" disabled={busy} onClick={() => decide("reject")}>Reject</button>
        </div>
      )}
      {error && <div className="error-banner" style={{ marginTop: 8 }}>{error}</div>}
    </div>
  );
}

export function IncidentView({ id, role }: { id: string; role: string }) {
  const [incident, setIncident] = useState<Incident | null>(null);
  const [events, setEvents] = useState<EventRow[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<"evidence" | "timeline" | "tools" | "report" | "alerts">("evidence");
  const [highlight, setHighlight] = useState<string | null>(null);
  const [report, setReport] = useState<string>("");
  const [trace, setTrace] = useState<any>(null);
  const lastSeq = useRef(0);

  const load = () => api<Incident>(`/v1/incidents/${id}`).then((d) => { setIncident(d); setError(null); }).catch((e) => setError(e.message));

  useEffect(() => {
    lastSeq.current = 0;
    setEvents([]);
    load();
    let stop: (() => void) | null = null;
    let timer: ReturnType<typeof setInterval> | null = null;
    const push = (rows: EventRow[]) => {
      const fresh = rows.filter((r) => r.seq > lastSeq.current);
      if (!fresh.length) return;
      lastSeq.current = fresh[fresh.length - 1].seq;
      setEvents((prev) => [...prev, ...fresh]);
      load();
    };
    if (!apiKey.get()) {
      stop = streamEvents(id, 0, (e) => push([e]));  // server-sent events (anonymous local mode)
    }
    timer = setInterval(() => {
      api<{ events: EventRow[] }>(`/v1/incidents/${id}/events?after=${lastSeq.current}`).then((d) => push(d.events)).catch(() => undefined);
    }, apiKey.get() ? 2000 : 8000);
    return () => { stop?.(); if (timer) clearInterval(timer); };
  }, [id]);

  useEffect(() => {
    if (tab === "report") api<string>(`/v1/incidents/${id}/report`).then(setReport).catch((e) => setReport(`error: ${e.message}`));
    if (tab === "tools") api<any>(`/v1/incidents/${id}/trace`).then(setTrace).catch(() => undefined);
  }, [tab, id, incident?.last_seq]);

  const evidence = useMemo(() => incident ? Object.values(incident.evidence).sort((a, b) => Number(a.id.slice(1)) - Number(b.id.slice(1))) : [], [incident]);
  const rounds = useMemo(() => {
    if (!incident) return [];
    const byRound = new Map<number, typeof incident.tasks[string][]>();
    Object.values(incident.tasks).forEach((t) => byRound.set(t.round, [...(byRound.get(t.round) ?? []), t]));
    return [...byRound.entries()].sort((a, b) => a[0] - b[0]);
  }, [incident]);
  // Same rule as IncidentState.superseded_tasks(): a re-observed check replaces its earlier evidence.
  const staleTasks = useMemo(() => {
    const out = new Set<string>();
    if (!incident) return out;
    const latest = new Map<string, { id: string; round: number }>();
    const key = (t: { spec: { agent: string; focus: string; service: string | null } }) => `${t.spec.agent}.${t.spec.focus}:${t.spec.service ?? "*"}`;
    Object.values(incident.tasks).forEach((t) => {
      if (t.status !== "succeeded" || t.round >= 100) return;
      const prev = latest.get(key(t));
      if (!prev || t.round > prev.round) latest.set(key(t), { id: t.id, round: t.round });
    });
    const current = new Set([...latest.values()].map((v) => v.id));
    Object.values(incident.tasks).forEach((t) => { if (t.status === "succeeded" && t.round < 100 && !current.has(t.id)) out.add(t.id); });
    return out;
  }, [incident]);
  const staleEvidence = useMemo(() => new Set(evidence.filter((e) => e.task_id && staleTasks.has(e.task_id)).map((e) => e.id)), [evidence, staleTasks]);

  if (error && !incident) return <div className="error-banner">{error}</div>;
  if (!incident) return <div className="empty">Loading…</div>;
  const d = incident.diagnosis;
  const hyps = Object.values(incident.hypotheses).sort((a, b) => (a.status === "rejected" ? 1 : 0) - (b.status === "rejected" ? 1 : 0) || b.confidence - a.confidence);
  const actions = Object.values(incident.actions);
  const terminal = ["resolved", "escalated", "cancelled", "failed"].includes(incident.status);
  const canOperate = (ROLE_RANK[role] ?? 0) >= 1;
  const b = incident.budget;

  const chip = (eid: string, kind: "for" | "against" | "") => (
    <span key={eid} className={`chip ${kind} ${highlight === eid ? "hl" : ""}`} onClick={() => { setHighlight(eid); setTab("evidence"); }}>{eid}</span>
  );

  return (
    <div className="grid">
      <div className="row">
        <a href="#/incidents" className="small">← incidents</a>
      </div>
      <div className="row" style={{ alignItems: "flex-start" }}>
        <div style={{ flex: 1 }}>
          <div className="row"><span className="mono muted">{incident.incident_id}</span><StatusBadge status={incident.status} /><SeverityBadge severity={incident.severity} /><span className="badge">planner: {incident.planner}</span></div>
          <h1 style={{ marginTop: 6 }}>{incident.title}</h1>
          <div className="small muted">opened {fmt.time(incident.created_at)} · estimated onset {fmt.time(incident.start_time)} · {terminal ? "took" : "running for"} {fmt.dur(incident.created_at, terminal ? (incident.resolved_at ?? incident.updated_at) : null)}</div>
        </div>
        {!terminal && canOperate && <button className="danger" onClick={() => post(`/v1/incidents/${id}/cancel`, { reason: "cancelled from dashboard" }).then(load)}>Cancel</button>}
      </div>

      <div className="grid cols-2">
        <section className={`panel diagnosis ${incident.status === "escalated" ? "escalated" : ""}`}>
          <h3>Root cause</h3>
          {d ? (
            <>
              <div style={{ fontSize: 18, fontWeight: 700 }}>{d.category} <span className="muted">@</span> {d.component}</div>
              <div className="bar" style={{ maxWidth: 320 }}><span style={{ width: `${d.confidence * 100}%` }} /></div>
              <div className="small muted">confidence {fmt.pct(d.confidence)} · {d.planner} planner{d.trigger ? ` · trigger: ${d.trigger}` : ""}</div>
              <p style={{ marginBottom: 6 }}>{d.summary.split(" Evidence — ")[0]}</p>
              <div className="chips">{d.evidence_ids.map((e) => chip(e, "for"))}</div>
            </>
          ) : terminal ? <div className="muted">No root cause concluded.</div> : <div className="muted">Investigating — round {incident.round}…</div>}
          {incident.escalation_reason && <p className="small" style={{ color: "var(--warn)" }}>Escalated: {incident.escalation_reason}</p>}
          {incident.verification && (
            <div className="small" style={{ marginTop: 8 }}>
              <b style={{ color: incident.verification.passed ? "var(--ok)" : "var(--bad)" }}>Verification {incident.verification.passed ? "passed" : "failed"}</b> — {incident.verification.summary}
            </div>
          )}
        </section>
        <div className="kpis">
          <Kpi label="Rounds" value={`${b.used_rounds}/${b.max_rounds}`} />
          <Kpi label="Tool calls" value={`${b.used_tool_calls}/${b.max_tool_calls}`} />
          <Kpi label="LLM calls" value={b.used_llm_calls} hint={`$${Number(b.used_cost_usd ?? 0).toFixed(4)}`} />
          <Kpi label="Evidence" value={evidence.length} hint={`${evidence.filter((e) => e.polarity === "anomaly").length} anomalies`} />
        </div>
      </div>

      {actions.length > 0 && (
        <Panel title="Remediation" actions={incident.status === "awaiting_approval" ? <span className="badge warn pulse">waiting for approval</span> : undefined}>
          {actions.map((a) => <ActionCard key={a.id} action={a} incidentId={id} canDecide={canOperate} onDone={load} />)}
        </Panel>
      )}

      <div className="grid cols-2">
        <Panel title="Investigation rounds">
          {rounds.map(([round, tasks]) => {
            const decision = incident.decisions.find((x) => x.round === round);
            const wait = Math.max(0, ...tasks.map((t) => t.delay_s ?? 0));
            const label = round >= 200 ? "verification" : round >= 100 ? "remediation planning" : round === 1 ? "round 1 · triage fan-out"
              : wait > 0 ? `round ${round} · re-observation after ${wait.toFixed(0)} s` : `round ${round}`;
            return (
              <div className="round" key={round}>
                <div className="round-head">{label}<div className="spacer" /><span className="small muted">{tasks.length} task(s)</span></div>
                <div className="round-body">
                  {tasks.map((t) => (
                    <div className="task" key={t.id}>
                      <span className="name">{t.spec.agent}.{t.spec.focus}<span className="muted">({t.spec.service ?? "*"})</span></span>
                      <TaskStatus status={t.status} />{staleTasks.has(t.id) && <span className="badge" title="re-observed later; this evidence is no longer used">superseded</span>}
                      <span className="small muted">{t.duration_ms != null ? `${t.duration_ms} ms` : ""}</span>
                      <span className="small">{t.summary ?? t.error ?? t.spec.reason ?? ""} <span className="chips" style={{ display: "inline-flex" }}>{t.evidence_ids.slice(0, 8).map((e) => chip(e, ""))}</span></span>
                    </div>
                  ))}
                  {decision && <div className="assessment"><b>{decision.planner} → {decision.decision}</b>: {decision.assessment}{decision.fallback_reason ? <div style={{ color: "var(--warn)" }}>fallback: {decision.fallback_reason}</div> : null}</div>}
                </div>
              </div>
            );
          })}
        </Panel>
        <Panel title="Hypotheses">
          {hyps.length === 0 && <div className="muted">No hypotheses yet.</div>}
          {hyps.map((h) => (
            <div className={`hyp ${h.status}`} key={h.id}>
              <div className="row"><b>{h.category}</b><span className="muted">@ {h.component}</span><div className="spacer" /><span className="badge">{h.status}</span><b>{fmt.pct(h.confidence)}</b></div>
              <div className="bar"><span style={{ width: `${Math.min(100, h.confidence * 100)}%` }} /></div>
              <div className="small">{h.statement}</div>
              <div className="chips" style={{ marginTop: 4 }}>{h.evidence_for.map((e) => chip(e, "for"))}{h.evidence_against.map((e) => chip(e, "against"))}</div>
              {h.rationale && <div className="small muted" style={{ marginTop: 3 }}>{h.rationale}</div>}
            </div>
          ))}
        </Panel>
      </div>

      <section className="panel">
        <div className="tabs">
          {(["evidence", "timeline", "tools", "alerts", "report"] as const).map((t) => (
            <button key={t} className={tab === t ? "active" : ""} onClick={() => setTab(t)}>{t === "tools" ? "tool calls" : t === "report" ? "postmortem" : t}</button>
          ))}
        </div>
        {tab === "evidence" && <EvidenceTable evidence={evidence} highlight={highlight} stale={staleEvidence} />}
        {tab === "timeline" && (
          <div className="timeline">
            {events.length === 0 && <div className="empty">Waiting for events…</div>}
            {events.filter((e) => e.type !== "budget.used").map((e) => (
              <div key={e.seq} className={`tl ${e.type === "tool.called" ? "tool" : ""} ${e.type === "status.changed" || e.type === "diagnosis.concluded" ? "status" : ""}`}>
                <span className="muted">{fmt.time(e.created_at)}</span><span className="type">{e.type}</span><span>{describe(e)}</span>
              </div>
            ))}
          </div>
        )}
        {tab === "tools" && (trace ? <ToolCalls trace={trace} /> : <div className="empty">Loading…</div>)}
        {tab === "alerts" && (
          <table><thead><tr><th>Alert</th><th>Status</th><th>Severity</th><th>Summary</th><th>Since</th></tr></thead>
            <tbody>{Object.values(incident.alerts).map((a, i) => (
              <tr key={i}><td className="mono">{a.name}</td><td><span className={`badge ${a.status === "firing" ? "bad" : "ok"}`}>{a.status}</span></td>
                <td><SeverityBadge severity={a.severity} /></td><td>{a.annotations?.summary}</td><td className="small">{fmt.time(a.starts_at)}</td></tr>))}
            </tbody></table>
        )}
        {tab === "report" && <Markdown text={report} />}
      </section>
    </div>
  );
}

function EvidenceTable({ evidence, highlight, stale }: { evidence: Evidence[]; highlight: string | null; stale: Set<string> }) {
  const [filter, setFilter] = useState("");
  const rows = evidence.filter((e) => !filter || `${e.id} ${e.source} ${e.signal} ${e.service} ${e.summary}`.toLowerCase().includes(filter.toLowerCase()));
  useEffect(() => { if (highlight) document.getElementById(`ev-${highlight}`)?.scrollIntoView({ block: "center" }); }, [highlight]);
  return (
    <>
      <input placeholder="filter evidence…" value={filter} onChange={(e) => setFilter(e.target.value)} style={{ marginBottom: 10, width: 300 }} />
      <table>
        <thead><tr><th>ID</th><th>Source</th><th>Signal</th><th>Service</th><th>Strength</th><th>Summary</th></tr></thead>
        <tbody>
          {rows.map((e) => (
            <tr key={e.id} id={`ev-${e.id}`} style={{ ...(highlight === e.id ? { outline: "2px solid var(--accent)" } : {}), ...(stale.has(e.id) ? { opacity: 0.5 } : {}) }}
                title={stale.has(e.id) ? "superseded by a later observation of the same check" : undefined}>
              <td className="mono">{e.id}{stale.has(e.id) && <div className="small muted">superseded</div>}</td>
              <td><span className="badge">{e.source}</span></td>
              <td><span className={`badge ${e.polarity === "anomaly" ? "warn" : "ok"}`}>{e.signal}</span></td>
              <td className="mono">{e.service ?? "—"}</td>
              <td>{e.strength.toFixed(2)}</td>
              <td>{e.summary}{e.query?.tool ? <div className="small muted mono">{String(e.query.tool)}.{String(e.query.operation)}</div> : null}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

function ToolCalls({ trace }: { trace: any }) {
  const rows: any[] = trace.rounds.flatMap((r: any) => r.tasks.flatMap((t: any) => t.tool_calls.map((c: any) => ({ ...c, round: r.round, task: `${t.spec.agent}.${t.spec.focus}` }))));
  return (
    <>
      {trace.llm_calls?.length > 0 && (
        <>
          <h3>LLM calls</h3>
          <table style={{ marginBottom: 16 }}><thead><tr><th>Purpose</th><th>Model</th><th>Tokens in/out</th><th>Cache read</th><th>Cost</th><th>Latency</th><th>OK</th></tr></thead>
            <tbody>{trace.llm_calls.map((c: any) => (
              <tr key={c.id}><td>{c.purpose}</td><td className="mono">{c.model}</td><td>{c.input_tokens}/{c.output_tokens}</td><td>{c.cache_read_tokens}</td>
                <td>${Number(c.cost_usd).toFixed(4)}</td><td>{c.latency_ms} ms</td><td>{c.ok ? "✔" : <span title={c.error}>✘</span>}</td></tr>))}</tbody></table>
        </>
      )}
      <h3>Tool calls ({rows.length})</h3>
      <table><thead><tr><th>Round</th><th>Agent task</th><th>Tool</th><th>Params</th><th>Status</th><th>ms</th><th>Result</th></tr></thead>
        <tbody>{rows.map((c) => (
          <tr key={c.id}><td>{c.round}</td><td className="mono small">{c.task}</td><td className="mono">{c.tool}.{c.operation}</td>
            <td className="mono small">{JSON.stringify(c.params).slice(0, 120)}</td>
            <td><span className={`badge ${c.status === "ok" ? "ok" : "bad"}`}>{c.status}</span></td><td>{c.duration_ms}</td>
            <td className="mono small">{c.error ?? JSON.stringify(c.result_summary)}</td></tr>))}</tbody></table>
    </>
  );
}
