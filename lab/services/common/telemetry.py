"""Tracing + metrics bootstrap shared by every lab service.

Metrics are deliberately label-light: the `service` label is attached by Prometheus
at scrape time (static target labels), so process metrics carry it too.
"""

from __future__ import annotations

import logging
import os
import time

from fastapi import FastAPI, Request, Response
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 3.0, 5.0, 10.0)

HTTP_REQUESTS = Counter("http_server_requests_total", "HTTP requests served", ["route", "method", "status"])
HTTP_DURATION = Histogram("http_server_duration_seconds", "HTTP server latency", ["route", "method"], buckets=LATENCY_BUCKETS)
HTTP_INFLIGHT = Gauge("http_server_inflight_requests", "In-flight HTTP requests")
APP_INFO = Gauge("app_info", "Static build info", ["version"])

_instrumented = False


def setup_tracing(service: str, version: str) -> None:
    global _instrumented
    if _instrumented:
        return
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://alloy:4317")
    resource = Resource.create({
        "service.name": service,
        "service.version": version,
        "deployment.environment": os.getenv("DEPLOY_ENV", "lab"),
    })
    provider = TracerProvider(resource=resource)
    if os.getenv("OTEL_SDK_DISABLED", "false").lower() != "true":
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True)))
    trace.set_tracer_provider(provider)
    HTTPXClientInstrumentor().instrument()
    PsycopgInstrumentor().instrument(enable_commenter=False)
    RedisInstrumentor().instrument()
    logging.getLogger("opentelemetry").setLevel(logging.ERROR)
    _instrumented = True


def instrument_app(app: FastAPI, service: str, version: str) -> None:
    APP_INFO.labels(version=version).set(1)
    FastAPIInstrumentor.instrument_app(app, excluded_urls="metrics,healthz,readyz")

    @app.middleware("http")
    async def _metrics_middleware(request: Request, call_next):
        if request.url.path in ("/metrics", "/healthz", "/readyz"):
            return await call_next(request)
        start = time.perf_counter()
        HTTP_INFLIGHT.inc()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            HTTP_INFLIGHT.dec()
            route = request.scope.get("route")
            path = getattr(route, "path", "unmatched")
            HTTP_REQUESTS.labels(route=path, method=request.method, status=str(status)).inc()
            HTTP_DURATION.labels(route=path, method=request.method).observe(time.perf_counter() - start)

    @app.get("/metrics", include_in_schema=False)
    async def _metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/healthz", include_in_schema=False)
    async def _healthz() -> dict:
        return {"status": "ok", "service": service, "version": version}
