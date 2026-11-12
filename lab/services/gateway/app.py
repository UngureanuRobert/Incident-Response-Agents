"""API gateway: public entry point, token validation, routing, per-client rate limits."""

from __future__ import annotations

import logging
import random
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from prometheus_client import Counter

from ..common.config import ConfigError, env_float, env_str
from ..common.http import Upstream, UpstreamError

SERVICE = "gateway"
log = logging.getLogger(SERVICE)
access = logging.getLogger("access")

RATE_LIMITED = Counter("gateway_rate_limited_total", "Requests rejected by per-client rate limits")


@dataclass
class Settings:
    auth_url: str
    catalog_url: str
    checkout_url: str
    timeout: float
    rate_limits: dict[str, float]
    access_log_sample: float


def parse_rate_limits(raw: str) -> dict[str, float]:
    limits: dict[str, float] = {}
    for part in filter(None, (p.strip() for p in raw.split(","))):
        if "=" not in part:
            raise ConfigError(f"invalid RATE_LIMITS entry {part!r}; expected client=rps")
        client, rps = part.split("=", 1)
        try:
            limits[client.strip()] = float(rps)
        except ValueError as exc:
            raise ConfigError(f"invalid rps in RATE_LIMITS entry {part!r}") from exc
    return limits


def load_settings() -> Settings:
    return Settings(
        auth_url=env_str("AUTH_URL", required=True),
        catalog_url=env_str("CATALOG_URL", required=True),
        checkout_url=env_str("CHECKOUT_URL", required=True),
        timeout=env_float("UPSTREAM_TIMEOUT_SECONDS", 6.0),
        rate_limits=parse_rate_limits(env_str("RATE_LIMITS", "")),
        access_log_sample=env_float("ACCESS_LOG_SAMPLE", 0.1),
    )


class TokenBucket:
    def __init__(self, rate: float) -> None:
        self.rate = rate
        self.tokens = rate
        self.updated = time.monotonic()

    def allow(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.rate, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False


def build(settings: Settings) -> FastAPI:
    upstreams: dict[str, Upstream] = {}
    buckets = {client: TokenBucket(rps) for client, rps in settings.rate_limits.items()}

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        upstreams["auth"] = Upstream("auth", settings.auth_url, settings.timeout)
        upstreams["catalog"] = Upstream("catalog", settings.catalog_url, settings.timeout)
        upstreams["checkout"] = Upstream("checkout", settings.checkout_url, settings.timeout)
        log.info("gateway started", extra={"rate_limited_clients": sorted(buckets)})
        yield
        for upstream in upstreams.values():
            await upstream.close()

    app = FastAPI(title="gateway", lifespan=lifespan)

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        start = time.perf_counter()
        client_id = request.headers.get("x-client-id", "anonymous")
        bucket = buckets.get(client_id)
        if bucket and not bucket.allow():
            RATE_LIMITED.inc()
            response = JSONResponse({"error": "rate limit exceeded"}, status_code=429)
        else:
            response = await call_next(request)
        sampled = response.status_code >= 400 or random.random() < settings.access_log_sample
        if request.url.path.startswith("/api/") and sampled:
            access.info("request completed", extra={
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                "client_id": client_id,
                "user_agent": request.headers.get("user-agent", "")[:300],
            })
        return response

    async def forward(peer: str, method: str, path: str, **kwargs) -> JSONResponse:
        try:
            response = await upstreams[peer].request(method, path, **kwargs)
        except UpstreamError as exc:
            log.warning("upstream request failed", extra={"peer": peer, "error_type": exc.error_type, "error": exc.message[:300]})
            return JSONResponse({"error": f"{peer} unavailable", "error_type": exc.error_type}, status_code=exc.http_status)
        try:
            body = response.json()
        except ValueError:
            body = {"error": response.text[:200]}
        if response.status_code >= 500:
            log.warning("upstream returned error", extra={"peer": peer, "status": response.status_code})
        return JSONResponse(body, status_code=response.status_code)

    async def authenticate(request: Request) -> tuple[dict | None, JSONResponse | None]:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            return None, JSONResponse({"error": "missing bearer token"}, status_code=401)
        try:
            response = await upstreams["auth"].request("POST", "/validate", json={"token": header[7:]})
        except UpstreamError as exc:
            log.warning("token validation failed", extra={"peer": "auth", "error_type": exc.error_type, "error": exc.message[:300]})
            return None, JSONResponse({"error": "auth unavailable", "error_type": exc.error_type}, status_code=exc.http_status)
        if response.status_code != 200:
            if response.status_code >= 500:
                log.warning("token validation error", extra={"peer": "auth", "status": response.status_code})
            return None, JSONResponse({"error": "unauthorized"}, status_code=401 if response.status_code < 500 else 502)
        return response.json(), None

    @app.get("/api/products")
    async def products(search: str = "", limit: int = 20):
        return await forward("catalog", "GET", "/products", params={"search": search, "limit": limit})

    @app.get("/api/products/{product_id}")
    async def product(product_id: int):
        return await forward("catalog", "GET", f"/products/{product_id}")

    @app.post("/api/login")
    async def login(request: Request):
        return await forward("auth", "POST", "/login", json=await request.json())

    @app.post("/api/checkout")
    async def checkout(request: Request):
        identity, error = await authenticate(request)
        if error:
            return error
        body = await request.json()
        body["customer_id"] = identity["customer_id"]
        return await forward("checkout", "POST", "/checkout", json=body)

    @app.get("/api/orders")
    async def orders(request: Request):
        identity, error = await authenticate(request)
        if error:
            return error
        return await forward("checkout", "GET", "/orders", params={"customer_id": identity["customer_id"]})

    return app
