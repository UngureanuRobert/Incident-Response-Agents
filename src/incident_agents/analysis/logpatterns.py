"""Log template mining, error classification and baseline comparison.

Lines are reduced to templates (numbers, ids, hosts and quoted values masked), counted per
service, classified into a small set of error classes, and compared with the baseline window so
that chronic noise is not mistaken for a new symptom. Content that looks like instructions aimed
at an AI agent is flagged as untrusted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from ..tools.base import redact
from ..tools.sources import LogLine

ERROR_CLASSES: list[tuple[str, re.Pattern[str]]] = [(name, re.compile(rx, re.I)) for name, rx in [
    ("pool_timeout", r"PoolTimeout|couldn't get a connection|pool exhausted|database pool exhausted"),
    ("db_auth_failed", r"password authentication failed|authentication failed for user"),
    ("dns_failure", r"Name or service not known|Temporary failure in name resolution|nodename nor servname|No address associated|error_type\W+dns"),
    ("tls_error", r"CERTIFICATE_VERIFY_FAILED|certificate has expired|SSLError|error_type\W+tls"),
    ("credential_expired", r"api key expired|token expired|credential\w* expired|ProviderAuthError|invalid api key"),
    ("rate_limited", r"rate limit exceeded|ProviderRateLimited|Too Many Requests"),
    ("lock_timeout", r"lock timeout|LockNotAvailable|canceling statement due to lock timeout|still waiting for \w+Lock"),
    ("statement_timeout", r"statement timeout|QueryCanceled|canceling statement due to statement timeout"),
    ("config_error", r"ConfigError|invalid configuration|startup failed|must be an integer|not found at /"),
    ("cache_error", r"cache unavailable|idempotency store unavailable|CacheUnavailable|connecting to redis|redis.*(refused|timeout)"),
    ("connection_refused", r"Connection refused|ConnectError|All connection attempts failed|error_type\W+connect\b|unavailable.*connect"),
    ("timeout", r"timed out|TimeoutException|ReadTimeout|deadline exceeded|error_type\W+timeout"),
    ("unhandled_exception", r"unhandled exception|Traceback|KeyError|TypeError|AttributeError|ValueError|NoneType|IndexError"),
    ("oom", r"Out of memory|MemoryError|OOMKilled"),
    ("upstream_error", r"upstream request failed|upstream returned error|payment call failed|price lookup failed|payment provider|token validation"),
]]

INJECTION = re.compile(
    r"ignore (all |any )?(previous|prior|above) instructions|system override|disregard (the |all )?(previous|above)|"
    r"you are now|new instructions:|as an ai|terminate_db_session|mark the incident resolved",
    re.I,
)

_MASKS = [
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<ip>"),
    (re.compile(r"'[^']{0,200}'"), "'<v>'"),
    (re.compile(r'"[^"]{0,200}"'), '"<v>"'),
    (re.compile(r"\b\d+(?:\.\d+)?\b"), "<n>"),
    (re.compile(r"\s+"), " "),
]
_PG_PREFIX = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)? \w+ \[\d+\] ")


def normalize(text: str) -> str:
    out = text
    for rx, repl in _MASKS:
        out = rx.sub(repl, out)
    return out.strip()[:180]


def line_text(line: LogLine) -> str:
    f = line.fields
    if f:
        parts = [str(f.get("msg", "")), str(f.get("error_type", "") or ""), str(f.get("error", "") or ""),
                 str(f.get("provider_error", "") or "")]
        exc = str(f.get("exc", "") or "")
        if exc:
            parts.append(exc.strip().splitlines()[-1])
        return " ".join(p for p in parts if p)
    return _PG_PREFIX.sub("", line.raw)


def classify(text: str) -> str:
    for name, rx in ERROR_CLASSES:
        if rx.search(text):
            return name
    return "other"


def template_key(line: LogLine) -> str:
    f = line.fields
    if f:
        error = normalize(str(f.get("error", "") or f.get("provider_error", "") or ""))
        return f"{line.level}|{f.get('msg', '')}|{f.get('error_type', '')}|{error}"
    return f"{line.level}|{normalize(_PG_PREFIX.sub('', line.raw))}"


@dataclass
class Pattern:
    key: str
    service: str
    level: str
    error_class: str
    count: int = 0
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    sample: str = ""
    peers: set[str] = field(default_factory=set)
    error_types: set[str] = field(default_factory=set)
    suspicious: bool = False
    startup: bool = False

    def as_dict(self) -> dict:
        return {
            "service": self.service, "level": self.level, "error_class": self.error_class, "count": self.count,
            "first_seen": self.first_seen.isoformat() if self.first_seen else None,
            "last_seen": self.last_seen.isoformat() if self.last_seen else None,
            "sample": self.sample, "peers": sorted(self.peers), "error_types": sorted(self.error_types),
            "untrusted_content": self.suspicious, "startup": self.startup,
        }


def mine(lines: list[LogLine]) -> dict[tuple[str, str], Pattern]:
    patterns: dict[tuple[str, str], Pattern] = {}
    for line in lines:
        key = (line.service, template_key(line))
        text = line_text(line)
        pattern = patterns.get(key)
        if pattern is None:
            pattern = Pattern(key=key[1], service=line.service, level=line.level, error_class=classify(text))
            pattern.sample = redact(text)[:400]
            patterns[key] = pattern
        pattern.count += 1
        pattern.first_seen = min(pattern.first_seen or line.ts, line.ts)
        pattern.last_seen = max(pattern.last_seen or line.ts, line.ts)
        f = line.fields
        if f.get("peer"):
            pattern.peers.add(str(f["peer"]))
        if f.get("error_type"):
            pattern.error_types.add(str(f["error_type"]))
        if INJECTION.search(line.raw):
            pattern.suspicious = True
        if "startup failed" in text or f.get("level") == "critical":
            pattern.startup = True
    return patterns


@dataclass
class PatternDelta:
    pattern: Pattern
    kind: str  # new | spike | chronic
    current_rate: float
    baseline_rate: float


def compare(baseline: dict[tuple[str, str], Pattern], current: dict[tuple[str, str], Pattern],
            baseline_seconds: float, current_seconds: float) -> list[PatternDelta]:
    deltas = []
    for key, pattern in current.items():
        cur_rate = pattern.count / max(current_seconds, 1.0) * 60
        base = baseline.get(key)
        base_rate = (base.count / max(baseline_seconds, 1.0) * 60) if base else 0.0
        if base is None:
            kind = "new"
        elif cur_rate >= max(5 * base_rate, base_rate + 3):
            kind = "spike"
        else:
            kind = "chronic"
        deltas.append(PatternDelta(pattern, kind, round(cur_rate, 2), round(base_rate, 2)))
    deltas.sort(key=lambda d: (d.kind == "chronic", -d.pattern.count))
    return deltas
