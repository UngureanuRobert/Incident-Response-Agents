# ADR-014: Dashboards answer one question first

**Status:** accepted

## Context
The first dashboards showed every panel at once, so a healthy system and a broken one took the same effort to read. Counts
appeared with decimals (27.3 incidents), because Prometheus `increase()` extrapolates. A ratio panel drew an axis up to
10000% on all-zero data, and declined cards, an ordinary answer, drew a permanent "error" line.

## Decision
- Each dashboard opens on one section: the four golden signals for the lab, the last 24 hours for the agents. All the other
  panels are kept in collapsed rows.
- **Counts are whole numbers.** Stat panels read gauges computed from the event store when Prometheus scrapes the API, and
  event time series use `round(increase(...))`.
- Ratio axes are fixed to 0-100%, and the outbound failure panel excludes 4xx answers.
- **Refusals are visible:** actions blocked by the policy and API requests refused (missing key, invalid key, role too low,
  bad webhook token) have their own panels, so the security controls can be seen working.

## Consequences
No signal was removed. The event-store gauges add three small read-only queries per scrape of the API.
