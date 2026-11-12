"""PostgreSQL connection pool with saturation metrics and acquire spans.

Pool saturation is the signal several incidents revolve around, so the pool exposes
max/open/in-use/waiting gauges, an acquire-latency histogram, a `db.pool.acquire`
span and a timeout counter.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from prometheus_client import REGISTRY, Counter, Histogram
from prometheus_client.core import GaugeMetricFamily
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool, PoolTimeout

log = logging.getLogger("db")
tracer = trace.get_tracer("lab.db")

POOL_ACQUIRE = Histogram(
    "db_pool_acquire_seconds", "Time spent waiting for a pooled connection", ["pool"],
    buckets=(0.001, 0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0),
)
POOL_TIMEOUTS = Counter("db_pool_timeouts_total", "Pool acquire timeouts", ["pool"])
DB_ERRORS = Counter("db_errors_total", "Database errors by type", ["pool", "error_type"])
QUERY_DURATION = Histogram(
    "db_query_duration_seconds", "Query latency by logical statement", ["pool", "statement"],
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)


class _PoolCollector:
    def __init__(self) -> None:
        self.pools: dict[str, AsyncConnectionPool] = {}

    def collect(self):
        max_c = GaugeMetricFamily("db_pool_max_connections", "Configured pool max size", labels=["pool"])
        size = GaugeMetricFamily("db_pool_open_connections", "Open connections in pool", labels=["pool"])
        in_use = GaugeMetricFamily("db_pool_in_use_connections", "Connections checked out", labels=["pool"])
        waiting = GaugeMetricFamily("db_pool_waiting_requests", "Requests waiting for a connection", labels=["pool"])
        for name, pool in self.pools.items():
            stats = pool.get_stats()
            open_conns = stats.get("pool_size", 0)
            available = stats.get("pool_available", 0)
            max_c.add_metric([name], pool.max_size)
            size.add_metric([name], open_conns)
            in_use.add_metric([name], max(open_conns - available, 0))
            waiting.add_metric([name], stats.get("requests_waiting", 0))
        yield from (max_c, size, in_use, waiting)


_collector = _PoolCollector()
REGISTRY.register(_collector)


def conninfo(host: str, port: int, dbname: str, user: str, password: str, app: str,
             statement_timeout_ms: int = 5000, lock_timeout_ms: int = 3000) -> str:
    return (
        f"host={host} port={port} dbname={dbname} user={user} password={password} "
        f"application_name={app} connect_timeout=3 "
        f"options='-c statement_timeout={statement_timeout_ms} -c lock_timeout={lock_timeout_ms}'"
    )


class Database:
    def __init__(self, name: str, dsn: str, max_size: int, timeout: float, max_lifetime: float = 300.0) -> None:
        self.name = name
        self.pool = AsyncConnectionPool(
            dsn,
            min_size=min(2, max_size),
            max_size=max_size,
            timeout=timeout,
            max_lifetime=max_lifetime,
            max_idle=60.0,
            reconnect_timeout=10.0,
            open=False,
            name=name,
        )
        _collector.pools[name] = self.pool

    async def open(self) -> None:
        await self.pool.open(wait=False)

    async def close(self) -> None:
        await self.pool.close()

    async def acquire(self) -> AsyncConnection:
        """Check out a connection; caller must release it (used to model leaks)."""
        with tracer.start_as_current_span("db.pool.acquire") as span:
            span.set_attribute("db.pool.name", self.name)
            start = time.perf_counter()
            try:
                return await self.pool.getconn()
            except PoolTimeout as exc:
                POOL_TIMEOUTS.labels(pool=self.name).inc()
                DB_ERRORS.labels(pool=self.name, error_type="PoolTimeout").inc()
                span.set_status(Status(StatusCode.ERROR, "PoolTimeout"))
                span.record_exception(exc)
                raise
            finally:
                POOL_ACQUIRE.labels(pool=self.name).observe(time.perf_counter() - start)

    async def release(self, conn: AsyncConnection) -> None:
        await self.pool.putconn(conn)

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[AsyncConnection]:
        conn = await self.acquire()
        try:
            yield conn
        finally:
            await self.release(conn)

    @asynccontextmanager
    async def timed(self, statement: str):
        start = time.perf_counter()
        try:
            yield
        except Exception as exc:
            DB_ERRORS.labels(pool=self.name, error_type=type(exc).__name__).inc()
            raise
        finally:
            QUERY_DURATION.labels(pool=self.name, statement=statement).observe(time.perf_counter() - start)
