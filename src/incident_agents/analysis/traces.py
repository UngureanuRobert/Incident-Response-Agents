"""Distributed-trace analysis: error origins, unreachable peers and self-time hotspots."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from urllib.parse import urlparse

from ..domain.taxonomy import COMPONENTS
from ..tools.sources import Span


def _peer(span: Span) -> str | None:
    a = span.attributes
    for key in ("server.address", "net.peer.name", "peer.service", "db.system"):
        if a.get(key):
            return str(a[key])
    url = a.get("url.full") or a.get("http.url")
    if url and span.kind == "client":
        return urlparse(str(url)).hostname
    return None


@dataclass
class Origin:
    service: str
    operation: str
    peer: str | None
    message: str
    count: int = 0
    traces: list[str] = field(default_factory=list)


def _failed(span: Span) -> bool:
    status = span.attributes.get("http.response.status_code") or span.attributes.get("http.status_code")
    try:
        return span.error or (status is not None and int(status) >= 500)
    except (TypeError, ValueError):
        return span.error


def error_origins(traces: dict[str, list[Span]]) -> list[Origin]:
    """The deepest failing span of each failing trace: where the error chain starts (gateway -> checkout -> payment
    yields payment, not every hop)."""
    origins: dict[tuple[str, str, str | None], Origin] = {}
    for trace_id, spans in traces.items():
        by_id = {s.span_id: s for s in spans}

        def depth(span: Span, by_id: dict[str, Span] = by_id) -> int:
            d, seen = 0, set()
            while span.parent_id and span.parent_id in by_id and span.parent_id not in seen:
                seen.add(span.parent_id)
                span = by_id[span.parent_id]
                d += 1
            return d

        failing = [s for s in spans if _failed(s)]
        if not failing:
            continue
        deepest = max(depth(s) for s in failing)
        for s in failing:
            if depth(s) != deepest:
                continue
            key = (s.service, s.name, _peer(s))
            origin = origins.setdefault(key, Origin(s.service, s.name, _peer(s), s.status_message[:300]))
            origin.count += 1
            if len(origin.traces) < 3:
                origin.traces.append(trace_id)
    return sorted(origins.values(), key=lambda o: -o.count)


def unreachable_peers(traces: dict[str, list[Span]]) -> Counter[tuple[str, str]]:
    """Client spans to internal services that failed without any server span (DNS/connect failures)."""
    out: Counter[tuple[str, str]] = Counter()
    for spans in traces.values():
        children: dict[str, list[Span]] = defaultdict(list)
        for s in spans:
            if s.parent_id:
                children[s.parent_id].append(s)
        for s in spans:
            if s.kind != "client" or not s.error:
                continue
            peer = _peer(s)
            if not peer or peer in ("postgresql", "redis"):
                continue
            server_children = [c for c in children.get(s.span_id, []) if c.kind == "server"]
            if not server_children:
                out[(s.service, peer)] += 1
    return out


# Host names that legitimately appear in client spans: the components of the system plus infrastructure aliases and the
# instrumentation's generic peer names (db.system values).
KNOWN_HOSTS = set(COMPONENTS) | {"db-proxy", "postgresql", "redis", "localhost"}


def _service_name(host: str) -> str:
    """payment.incident-agents-lab.svc.cluster.local -> payment (Kubernetes service DNS); other names unchanged."""
    host = host.lower().rstrip(".")
    return host.split(".", 1)[0] if ".svc" in host else host


def unknown_hosts(traces: dict[str, list[Span]]) -> dict[str, tuple[str, int]]:
    """Failing client calls to hosts that are not part of the system (typo'd or renamed service names)."""
    found: dict[str, tuple[str, int]] = {}
    for spans in traces.values():
        for s in spans:
            if s.kind != "client" or not s.error:
                continue
            host = _peer(s)
            if not host or host.replace(".", "").isdigit() or ":" in host:  # IP literals are not names to resolve
                continue
            if _service_name(host) not in KNOWN_HOSTS:
                client, count = found.get(host, (s.service, 0))
                found[host] = (client, count + 1)
    return found


def self_time(traces: dict[str, list[Span]]) -> dict[tuple[str, str], list[float]]:
    """Per (service, operation) self time in ms (duration minus direct children)."""
    out: dict[tuple[str, str], list[float]] = defaultdict(list)
    for spans in traces.values():
        child_total: dict[str, float] = defaultdict(float)
        for s in spans:
            if s.parent_id:
                child_total[s.parent_id] += s.duration_ms
        for s in spans:
            out[(s.service, s.name)].append(max(0.0, s.duration_ms - child_total.get(s.span_id, 0.0)))
    return out
