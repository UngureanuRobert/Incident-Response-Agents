"""Instrumented HTTP client for service-to-service calls with error classification."""

from __future__ import annotations

import logging
import ssl
import time

import httpx
from prometheus_client import Counter, Histogram

from .telemetry import LATENCY_BUCKETS

log = logging.getLogger("upstream")

CLIENT_REQUESTS = Counter(
    "http_client_requests_total", "Outbound HTTP requests", ["peer", "status", "error_type"]
)
CLIENT_DURATION = Histogram(
    "http_client_duration_seconds", "Outbound HTTP latency", ["peer"], buckets=LATENCY_BUCKETS
)


class UpstreamError(Exception):
    def __init__(self, peer: str, error_type: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{peer}: {error_type}: {message}")
        self.peer = peer
        self.error_type = error_type
        self.message = message
        self.status = status

    @property
    def http_status(self) -> int:
        if self.error_type == "timeout":
            return 504
        if self.status and self.status >= 500:
            return self.status
        if self.status and self.status in (401, 403, 429):
            return 502
        return 502


def classify_connect_error(exc: Exception) -> str:
    text = str(exc)
    cause = exc.__cause__ or exc.__context__
    if isinstance(cause, ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in text or "SSL" in text:
        return "tls"
    lowered = text.lower()
    if "name or service not known" in lowered or "temporary failure in name resolution" in lowered or "nodename nor servname" in lowered or "no address associated" in lowered:
        return "dns"
    return "connect"


class Upstream:
    def __init__(self, peer: str, base_url: str, timeout: float = 5.0, verify: bool | str = True) -> None:
        self.peer = peer
        self.client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout, connect=2.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
            verify=verify,
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        start = time.perf_counter()
        status_label = "error"
        error_type = "none"
        try:
            response = await self.client.request(method, path, **kwargs)
            status_label = str(response.status_code)
            if response.status_code >= 500:
                error_type = "http_5xx"
            elif response.status_code >= 400:
                error_type = "http_4xx"
            return response
        except httpx.TimeoutException as exc:
            error_type = "timeout"
            raise UpstreamError(self.peer, "timeout", f"request to {self.peer} timed out ({type(exc).__name__})") from exc
        except httpx.ConnectError as exc:
            error_type = classify_connect_error(exc)
            raise UpstreamError(self.peer, error_type, str(exc) or type(exc).__name__) from exc
        except httpx.HTTPError as exc:
            error_type = "protocol"
            raise UpstreamError(self.peer, "protocol", str(exc) or type(exc).__name__) from exc
        finally:
            CLIENT_REQUESTS.labels(peer=self.peer, status=status_label, error_type=error_type).inc()
            CLIENT_DURATION.labels(peer=self.peer).observe(time.perf_counter() - start)

    async def json(self, method: str, path: str, **kwargs) -> dict:
        response = await self.request(method, path, **kwargs)
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail") or response.json().get("error")
            except Exception:  # noqa: BLE001
                detail = response.text[:200]
            raise UpstreamError(self.peer, "http_5xx" if response.status_code >= 500 else "http_4xx",
                                f"HTTP {response.status_code}: {detail}", status=response.status_code)
        return response.json()
