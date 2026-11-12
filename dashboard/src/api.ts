export type Status =
  | "open" | "triaging" | "investigating" | "diagnosed" | "awaiting_approval"
  | "remediating" | "verifying" | "resolved" | "escalated" | "cancelled" | "failed";

export interface Evidence {
  id: string; source: string; agent: string; task_id: string | null; signal: string; service: string | null;
  summary: string; polarity: "anomaly" | "normal"; strength: number; value: number | null; baseline: number | null;
  unit: string | null; observed_at: string; attributes: Record<string, unknown>; query: Record<string, unknown>;
}
export interface Hypothesis {
  id: string; category: string; component: string; statement: string; status: "active" | "confirmed" | "rejected";
  confidence: number; evidence_for: string[]; evidence_against: string[]; rationale: string; trigger: string | null; round: number;
}
export interface TaskRecord {
  id: string; round: number; spec: { agent: string; focus: string; service: string | null; reason: string | null };
  status: string; attempt: number; worker: string | null; created_at: string; finished_at: string | null;
  duration_ms: number | null; error: string | null; summary: string | null; evidence_ids: string[]; tool_calls: number;
  delay_s?: number;
}
export interface Action {
  id: string; type: string; target: string; params: Record<string, unknown>; risk: string; rationale: string;
  dry_run: Record<string, unknown> | null; preconditions: { check: string; ok: boolean; detail: unknown }[];
  policy: { decision: string; risk: string; reasons: string[] } | null; status: string; decided_by: string | null;
  decision_reason: string | null; result: Record<string, unknown> | null; created_at: string;
}
export interface Diagnosis {
  category: string; component: string; trigger: string | null; summary: string; confidence: number;
  evidence_ids: string[]; planner: string; concluded_at: string;
}
export interface Incident {
  incident_id: string; title: string; severity: string; service: string | null; status: Status; planner: string;
  created_at: string; updated_at: string; start_time: string; resolved_at: string | null;
  alerts: Record<string, { name: string; status: string; severity: string; annotations: Record<string, string>; starts_at: string }>;
  evidence: Record<string, Evidence>; hypotheses: Record<string, Hypothesis>; tasks: Record<string, TaskRecord>;
  actions: Record<string, Action>; decisions: Record<string, any>[]; round: number; diagnosis: Diagnosis | null;
  verification: { passed: boolean; checks: { check: string; ok: boolean; detail: unknown }[]; summary: string } | null;
  budget: Record<string, number | string | null>; escalation_reason: string | null; last_seq: number;
}
export interface IncidentRow {
  id: string; title: string; severity: string; service: string | null; status: Status; planner: string; source: string;
  created_at: string; updated_at: string; resolved_at: string | null; diagnosis: Diagnosis | null;
}

const KEY = "incident-agents.apiKey";
export const apiKey = {
  get: () => { try { return localStorage.getItem(KEY) || ""; } catch { return ""; } },
  set: (v: string) => { try { localStorage.setItem(KEY, v); } catch { /* storage unavailable */ } },
};

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const key = apiKey.get();
  if (key) headers["X-API-Key"] = key;
  const res = await fetch(path, { ...init, headers: { ...headers, ...(init.headers as Record<string, string> || {}) } });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail ?? detail; } catch { /* not json */ }
    throw new ApiError(res.status, typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  const type = res.headers.get("content-type") || "";
  return (type.includes("application/json") ? res.json() : res.text()) as Promise<T>;
}

export const post = <T,>(path: string, body: unknown = {}) => api<T>(path, { method: "POST", body: JSON.stringify(body) });

export function streamEvents(incidentId: string, after: number, onEvent: (e: { seq: number; type: string; actor: string; payload: any; created_at: string }) => void) {
  const url = `/v1/incidents/${incidentId}/stream?after=${after}`;
  // EventSource cannot send headers; the API accepts anonymous viewers locally, otherwise we fall back to polling.
  const source = new EventSource(url);
  const handler = (msg: MessageEvent) => { try { onEvent(JSON.parse(msg.data)); } catch { /* ignore */ } };
  source.onmessage = handler;
  const types = ["incident.created", "alert.attached", "alert.resolved", "status.changed", "round.started", "phase.started",
    "task.dispatched", "task.started", "task.retrying", "task.completed", "evidence.added", "tool.called", "budget.used",
    "llm.called", "decision.made", "diagnosis.concluded", "action.proposed", "action.approved", "action.rejected",
    "action.executing", "action.completed", "action.expired", "remediation.attempted", "verification.completed", "note.added"];
  types.forEach((t) => source.addEventListener(t, handler as EventListener));
  return () => source.close();
}

export const fmt = {
  ago(iso: string | null | undefined) {
    if (!iso) return "—";
    const s = (Date.now() - new Date(iso).getTime()) / 1000;
    if (s < 60) return `${Math.max(0, Math.round(s))}s ago`;
    if (s < 3600) return `${Math.round(s / 60)}m ago`;
    if (s < 86400) return `${Math.round(s / 3600)}h ago`;
    return new Date(iso).toLocaleString();
  },
  dur(a: string | null | undefined, b?: string | null) {
    if (!a) return "—";
    const s = ((b ? new Date(b).getTime() : Date.now()) - new Date(a).getTime()) / 1000;
    if (s < 60) return `${Math.round(s)}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`;
    return `${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m`;
  },
  time(iso: string | null | undefined) { return iso ? new Date(iso).toLocaleTimeString() : "—"; },
  pct(v: number | null | undefined) { return v == null ? "—" : `${Math.round(v * 100)}%`; },
};
