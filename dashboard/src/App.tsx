import { useEffect, useState } from "react";
import { api, apiKey } from "./api";
import { Incidents } from "./pages/Incidents";
import { IncidentView } from "./pages/IncidentView";
import { Lab } from "./pages/Lab";
import { Benchmarks } from "./pages/Benchmarks";

function useHashRoute(): string[] {
  const [hash, setHash] = useState(window.location.hash || "#/incidents");
  useEffect(() => {
    const onChange = () => setHash(window.location.hash || "#/incidents");
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return hash.replace(/^#\/?/, "").split("/").filter(Boolean);
}

interface WhoAmI { identity: { name: string; role: string }; planner: string; llm_provider: string; commander_model: string; auto_approve_max_risk: string }

export function App() {
  const route = useHashRoute();
  const [who, setWho] = useState<WhoAmI | null>(null);
  const [authError, setAuthError] = useState<string | null>(null);
  const [keyDraft, setKeyDraft] = useState(apiKey.get());

  const loadWho = () => api<WhoAmI>("/v1/whoami").then((w) => { setWho(w); setAuthError(null); }).catch((e) => setAuthError(e.message));
  useEffect(() => { loadWho(); }, []);

  const section = route[0] || "incidents";
  const link = (name: string, label: string) => (
    <a href={`#/${name}`} className={section === name ? "active" : ""}>{label}</a>
  );

  return (
    <>
      <header className="topbar">
        <div className="brand"><span className="dot" /> Incident Response Agents <span className="muted small">autonomous investigation and remediation</span></div>
        <nav className="nav">{link("incidents", "Incidents")}{link("lab", "Lab")}{link("benchmarks", "Benchmarks")}</nav>
        <div className="spacer" />
        {who && (
          <div className="row small muted">
            <span className="badge accent">planner: {who.planner}</span>
            <span className="badge">LLM: {who.planner === "heuristic" || who.llm_provider === "none" ? "off" : "on"}</span>
            <span className="badge">{who.identity.role}</span>
          </div>
        )}
      </header>
      <main className="page">
        {authError && (
          <div className="panel" style={{ marginBottom: 16 }}>
            <h2>API key required</h2>
            <p className="muted">The control API rejected the request ({authError}). Paste a viewer, operator or admin key from <code>.env</code>.</p>
            <div className="row">
              <input type="password" placeholder="INCIDENT_AGENTS_OPERATOR_KEY" value={keyDraft} onChange={(e) => setKeyDraft(e.target.value)} style={{ width: 360 }} />
              <button className="primary" onClick={() => { apiKey.set(keyDraft); loadWho(); }}>Save</button>
            </div>
          </div>
        )}
        {section === "incidents" && !route[1] && <Incidents />}
        {section === "incidents" && route[1] && <IncidentView id={route[1]} role={who?.identity.role ?? "viewer"} />}
        {section === "lab" && <Lab role={who?.identity.role ?? "viewer"} />}
        {section === "benchmarks" && <Benchmarks runId={route[1]} />}
      </main>
    </>
  );
}
