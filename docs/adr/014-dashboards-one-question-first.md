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

## Addendum: no false alarm at startup (2026-11-23)
Prometheus starts about 30 seconds before the services it watches. Those seconds looked like an outage, and the 1-minute
rates kept the failed requests for another minute, so `docker compose up` could open a false incident.

The availability, latency and datastore alerts now wait for the first 3 minutes after a Prometheus start. Three minutes
covers the measured startup with margin and stays below the 225-second warm-up of the benchmark, so scored runs are not
affected. A longer `for:` was rejected because it would delay detection of every real outage.

The cost is that a fault in those 3 minutes is reported late, but it is not lost. The condition uses `unless`, so the alerts
stay on if the Prometheus start time is ever missing. On the live stack, a full restart raised no alert and no incident, and a
service stopped afterwards opened an incident in about 35 seconds.
