"""Payment service: idempotency in Redis, payment rows in shop-db, charges via the external bank gateway.

The DB transaction is held open while the provider call is in flight (a common real-world
anti-pattern), which makes the connection pool sensitive to pool size, leaks and provider latency.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass

import psycopg
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from pydantic import BaseModel

from ..common.cache import Cache, CacheUnavailable
from ..common.config import ConfigError, env_float, env_int, env_str, has_behavior
from ..common.db import Database, conninfo
from ..common.http import Upstream, UpstreamError

SERVICE = "payment"
log = logging.getLogger(SERVICE)

FX_RATES = {"USD": 1.0, "EUR": 1.08, "GBP": 1.27}
FX_RATES_V240 = {"USD": 1.0, "GBP": 1.27}  # v2.4.0 shipped without EUR


@dataclass
class Settings:
    dsn: str
    pool_size: int
    pool_timeout: float
    pool_max_lifetime: float
    redis_url: str
    bank_url: str
    bank_api_key: str
    provider_timeout: int
    bank_verify: bool | str


def load_settings() -> Settings:
    raw_timeout = env_str("PROVIDER_TIMEOUT_SECONDS", "4")
    try:
        provider_timeout = int(raw_timeout)
    except ValueError as exc:
        raise ConfigError(f"PROVIDER_TIMEOUT_SECONDS must be an integer number of seconds, got {raw_timeout!r}") from exc
    pool_size = env_int("DB_POOL_SIZE", 20)
    if pool_size < 1:
        raise ConfigError("DB_POOL_SIZE must be >= 1")
    dsn = conninfo(
        env_str("DB_HOST", "shop-db"), env_int("DB_PORT", 5432), env_str("DB_NAME", "shop"),
        env_str("DB_USER", "payment_user"), env_str("DB_PASSWORD", required=True), "payment-service",
    )
    ca_file = env_str("BANK_CA_FILE", "")
    return Settings(
        dsn=dsn,
        pool_size=pool_size,
        pool_timeout=env_float("DB_POOL_TIMEOUT_SECONDS", 2.0),
        pool_max_lifetime=env_float("DB_POOL_MAX_LIFETIME_SECONDS", 40.0),
        redis_url=env_str("REDIS_URL", "redis://redis:6379/0"),
        bank_url=env_str("BANK_URL", required=True),
        bank_api_key=env_str("BANK_API_KEY", required=True),
        provider_timeout=provider_timeout,
        bank_verify=ca_file or True,
    )


class ChargeRequest(BaseModel):
    order_ref: str
    amount_cents: int
    currency: str = "USD"
    customer_id: int


def build(settings: Settings) -> FastAPI:
    db = Database("payment", settings.dsn, max_size=settings.pool_size, timeout=settings.pool_timeout,
                  max_lifetime=settings.pool_max_lifetime)
    cache = Cache(settings.redis_url)
    bank = Upstream("bank-gateway", settings.bank_url, timeout=settings.provider_timeout, verify=settings.bank_verify)
    fx_regression = has_behavior(SERVICE, "eur_fx_keyerror")
    leak_on_decline = has_behavior(SERVICE, "leak_conn_on_decline")
    reconciliation = has_behavior(SERVICE, "reconciliation_buffer")
    reconciliation_buffer: list[bytearray] = []

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await db.open()
        log.info("payment started", extra={"db_pool_size": settings.pool_size, "provider_timeout_s": settings.provider_timeout})
        yield
        await db.close()
        await cache.close()
        await bank.close()

    app = FastAPI(title="payment", lifespan=lifespan)

    def settlement_amount(req: ChargeRequest) -> int:
        rates = FX_RATES_V240 if fx_regression else FX_RATES
        fee = 0.029 if req.currency == "USD" else 0.034
        return round(req.amount_cents * rates[req.currency] * (1 + fee))

    @app.post("/charge")
    async def charge(req: ChargeRequest):
        try:
            fresh = await cache.set_if_absent(f"idem:{req.order_ref}", "1", 3600)
        except CacheUnavailable as exc:
            log.error("idempotency store unavailable", extra={"error_type": "CacheUnavailable", "error": str(exc)[:200]})
            return JSONResponse({"error": "idempotency store unavailable"}, status_code=503)
        if not fresh:
            return JSONResponse({"error": "duplicate charge"}, status_code=409)

        amount = settlement_amount(req)

        try:
            conn = await db.acquire()
        except PoolTimeout as exc:
            log.error("database pool exhausted", extra={"error_type": "PoolTimeout", "error": str(exc), "pool_size": settings.pool_size})
            return JSONResponse({"error": "database unavailable"}, status_code=503)

        released = False
        try:
            async with db.timed("insert_payment"):
                cur = await conn.execute(
                    "INSERT INTO payments (order_ref, amount_cents, currency, status) VALUES (%s, %s, %s, 'pending') RETURNING id",
                    (req.order_ref, amount, req.currency),
                )
                payment_id = (await cur.fetchone())[0]
            try:
                response = await bank.request(
                    "POST", "/v1/charges",
                    json={"reference": req.order_ref, "amount_cents": amount, "currency": req.currency},
                    headers={"Authorization": f"Bearer {settings.bank_api_key}"},
                )
            except UpstreamError as exc:
                await conn.rollback()
                log.error("payment provider call failed", extra={"peer": "bank-gateway", "error_type": exc.error_type, "error": exc.message[:300]})
                return JSONResponse({"error": "payment provider unavailable", "error_type": exc.error_type}, status_code=502)

            if reconciliation:
                # v2.6.0: provider responses (with the raw exchange) are kept in process for the end-of-day
                # reconciliation job, which reads them from storage instead, so nothing ever drains this buffer.
                reconciliation_buffer.append(bytearray(256 * 1024))

            if response.status_code == 402:
                if leak_on_decline:
                    # v2.5.0 regression: early return skips commit and release on declines.
                    released = True
                    log.info("charge declined", extra={"order_ref": req.order_ref})
                    return JSONResponse({"error": "declined"}, status_code=402)
                async with db.timed("update_payment"):
                    await conn.execute("UPDATE payments SET status = 'declined' WHERE id = %s", (payment_id,))
                await conn.commit()
                log.info("charge declined", extra={"order_ref": req.order_ref})
                return JSONResponse({"error": "declined"}, status_code=402)

            if response.status_code != 200:
                await conn.rollback()
                detail = response.text[:200]
                level = logging.ERROR
                log.log(level, "payment provider rejected charge", extra={
                    "peer": "bank-gateway", "status": response.status_code, "provider_error": detail,
                    "error_type": {401: "ProviderAuthError", 429: "ProviderRateLimited"}.get(response.status_code, "ProviderError"),
                })
                return JSONResponse({"error": "payment provider error", "provider_status": response.status_code}, status_code=502)

            provider_ref = response.json().get("charge_id")
            async with db.timed("update_payment"):
                await conn.execute("UPDATE payments SET status = 'captured', provider_ref = %s WHERE id = %s", (provider_ref, payment_id))
            await conn.commit()
            return {"payment_id": payment_id, "provider_ref": provider_ref, "amount_cents": amount}
        except psycopg.Error as exc:
            log.error("payment database error", extra={"error_type": type(exc).__name__, "error": str(exc)[:300]})
            try:
                await conn.rollback()
            except psycopg.Error:
                pass
            return JSONResponse({"error": "database error"}, status_code=503)
        finally:
            if not released:
                await db.release(conn)

    return app
