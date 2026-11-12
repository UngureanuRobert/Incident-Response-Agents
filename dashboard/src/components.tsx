import type { ReactNode } from "react";
import type { Status } from "./api";

const STATUS_TONE: Record<string, string> = {
  open: "info", triaging: "info", investigating: "info", diagnosed: "violet", awaiting_approval: "warn",
  remediating: "accent", verifying: "accent", resolved: "ok", escalated: "warn", cancelled: "", failed: "bad",
};
const LIVE = new Set(["open", "triaging", "investigating", "remediating", "verifying"]);

export function StatusBadge({ status }: { status: Status | string }) {
  return <span className={`badge ${STATUS_TONE[status] ?? ""} ${LIVE.has(status) ? "pulse" : ""}`}>{status.replace("_", " ")}</span>;
}

export function SeverityBadge({ severity }: { severity: string }) {
  const tone = severity === "critical" ? "bad" : severity === "high" ? "warn" : "info";
  return <span className={`badge ${tone}`}>{severity}</span>;
}

export function TaskStatus({ status }: { status: string }) {
  const tone = { succeeded: "ok", failed: "bad", timed_out: "bad", cancelled: "", running: "info", queued: "" }[status] ?? "";
  return <span className={`badge ${tone} ${status === "running" ? "pulse" : ""}`}>{status}</span>;
}

export function Kpi({ label, value, hint }: { label: string; value: ReactNode; hint?: ReactNode }) {
  return (
    <div className="kpi">
      <div className="label">{label}</div>
      <div className="value">{value}</div>
      {hint && <div className="small muted">{hint}</div>}
    </div>
  );
}

export function Panel({ title, actions, children, tight }: { title?: ReactNode; actions?: ReactNode; children: ReactNode; tight?: boolean }) {
  return (
    <section className={`panel ${tight ? "tight" : ""}`}>
      {title && (tight ? <div className="panel-head"><h2>{title}</h2><div className="spacer" />{actions}</div>
        : <div className="row" style={{ marginBottom: 10 }}><h2 style={{ margin: 0 }}>{title}</h2><div className="spacer" />{actions}</div>)}
      {children}
    </section>
  );
}

/** Minimal Markdown renderer for the postmortem (headings, lists, tables, bold, code). */
export function Markdown({ text }: { text: string }) {
  const lines = text.split("\n");
  const out: ReactNode[] = [];
  const inline = (s: string, key: number): ReactNode => {
    const parts = s.split(/(\*\*[^*]+\*\*|`[^`]+`|_\([^)]*\)_)/g);
    return <span key={key}>{parts.map((p, i) => p.startsWith("**") ? <b key={i}>{p.slice(2, -2)}</b>
      : p.startsWith("`") ? <code key={i}>{p.slice(1, -1)}</code> : p.startsWith("_(") ? <i key={i}>{p.slice(1, -1)}</i> : p)}</span>;
  };
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.startsWith("|")) {
      const rows: string[][] = [];
      while (i < lines.length && lines[i].startsWith("|")) {
        if (!/^\|[-| ]+\|$/.test(lines[i])) rows.push(lines[i].split("|").slice(1, -1).map((c) => c.trim()));
        i++;
      }
      out.push(<table key={`t${i}`}><thead><tr>{rows[0].map((c, j) => <th key={j}>{c}</th>)}</tr></thead>
        <tbody>{rows.slice(1).map((r, k) => <tr key={k}>{r.map((c, j) => <td key={j}>{inline(c, j)}</td>)}</tr>)}</tbody></table>);
      continue;
    }
    if (line.startsWith("- ")) {
      const items: string[] = [];
      while (i < lines.length && lines[i].startsWith("- ")) { items.push(lines[i].slice(2)); i++; }
      out.push(<ul key={`u${i}`}>{items.map((it, k) => <li key={k}>{inline(it, k)}</li>)}</ul>);
      continue;
    }
    if (line.startsWith("### ")) out.push(<h3 key={i}>{line.slice(4)}</h3>);
    else if (line.startsWith("## ")) out.push(<h2 key={i}>{line.slice(3)}</h2>);
    else if (line.startsWith("# ")) out.push(<h1 key={i}>{line.slice(2)}</h1>);
    else if (line.trim()) out.push(<p key={i}>{inline(line, i)}</p>);
    i++;
  }
  return <div className="md">{out}</div>;
}
