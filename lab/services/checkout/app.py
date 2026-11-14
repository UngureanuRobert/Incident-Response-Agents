"""Checkout service: prices -> inventory reservation -> payment -> order; order history."""

from __future__ import annotations

import hashlib
import logging
import math
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from opentelemetry import trace
from psycopg import errors as pg_errors
from psycopg_pool import PoolTimeout
from pydantic import BaseModel

from ..common.config import env_float, env_int, env_str, has_behavior
from ..common.db import Database, conninfo
from ..common.http import Upstream, UpstreamError

SERVICE = "checkout"
log = logging.getLogger(SERVICE)
tracer = trace.get_tracer("lab.checkout")

PROMOS = {"WELCOME10": 10, "BLACKFRIDAY": 25, "LOYAL5": 5}
FRAUD_FEATURES = 900


def fraud_score_v2(order_ref: str, customer_id: int, total_cents: int) -> float:
    """v2.3.0 risk model: pairwise feature crosses evaluated in pure Python for every order (about a million terms)."""
    seed = int(hashlib.sha256(f"{order_ref}:{customer_id}".encode()).hexdigest()[:8], 16) % 9973
    score = 0.0
    for i in range(FRAUD_FEATURES):
        weight = math.sin(seed + i) * 1e-3
        for j in range(FRAUD_FEATURES):
            score += weight * math.cos(i * j + total_cents % 97)
    return score


@dataclass
class Settings:
    dsn: str
    catalog_url: str
    payment_url: str
    timeout: float


def load_settings() -> Settings:
    dsn = conninfo(
        env_str("DB_HOST", "shop-db"), env_int("DB_PORT", 5432), env_str("DB_NAME", "shop"),
        env_str("DB_USER", "checkout_user"), env_str("DB_PASSWORD", required=True), "checkout-service",
        statement_timeout_ms=4000, lock_timeout_ms=2000,
    )
    return Settings(
        dsn=dsn,
        catalog_url=env_str("CATALOG_URL", required=True),
        payment_url=env_str("PAYMENT_URL", required=True),
        timeout=env_float("UPSTREAM_TIMEOUT_SECONDS", 5.0),
    )


class Item(BaseModel):
    product_id: int
    qty: int = 1


class CheckoutRequest(BaseModel):
    customer_id: int
    items: list[Item]
    currency: str = "USD"
    promo_code: str | None = None
    model_config = {"extra": "allow"}


def build(settings: Settings) -> FastAPI:
    db = Database("checkout", settings.dsn, max_size=10, timeout=2.0)
    upstreams: dict[str, Upstream] = {}
    promo_bug = has_behavior(SERVICE, "promo_none_bug")
    fraud_v2 = has_behavior(SERVICE, "fraud_score_v2")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        upstreams["catalog"] = Upstream("catalog", settings.catalog_url, settings.timeout)
        upstreams["payment"] = Upstream("payment", settings.payment_url, settings.timeout)
        await db.open()
        log.info("checkout started", extra={"payment_url": settings.payment_url})
        yield
        await db.close()
        for upstream in upstreams.values():
            await upstream.close()

    app = FastAPI(title="checkout", lifespan=lifespan)

    def discount_percent(req: CheckoutRequest) -> int:
        if promo_bug and "promo_code" in req.model_fields_set:
            code = req.promo_code.strip().upper()  # v2.2.0: explicit null promo_code crashes here
            return PROMOS.get(code, 0)
        if not req.promo_code:
            return 0
        code = req.promo_code.strip().upper()
        if code not in PROMOS:
            log.warning("unknown promo code ignored", extra={"promo_code": req.promo_code[:500]})
            return 0
        return PROMOS[code]

    @app.post("/checkout")
    async def checkout(req: CheckoutRequest):
        order_ref = str(uuid.uuid4())
        try:
            raw_prices = (await upstreams["catalog"].json("POST", "/prices", json={"product_ids": [i.product_id for i in req.items]}))["prices"]
        except UpstreamError as exc:
            log.error("price lookup failed", extra={"peer": "catalog", "error_type": exc.error_type, "error": exc.message[:300]})
            return JSONResponse({"error": "catalog unavailable", "error_type": exc.error_type}, status_code=exc.http_status if exc.error_type != "http_4xx" else 400)
        prices = {int(k): int(v) for k, v in raw_prices.items()}
        subtotal = sum(prices[i.product_id] * i.qty for i in req.items)
        total = subtotal * (100 - discount_percent(req)) // 100
        if fraud_v2:
            with tracer.start_as_current_span("fraud_score") as span:
                span.set_attribute("fraud.model", "v2")
                span.set_attribute("fraud.score", fraud_score_v2(order_ref, req.customer_id, total))

        try:
            async with db.connection() as conn:
                async with db.timed("reserve_inventory"):
                    for item in req.items:
                        cur = await conn.execute(
                            "UPDATE inventory SET stock = stock - %s, updated_at = now() WHERE product_id = %s AND stock >= %s",
                            (item.qty, item.product_id, item.qty),
                        )
                        if cur.rowcount != 1:
                            await conn.rollback()
                            raise HTTPException(status_code=409, detail=f"product {item.product_id} out of stock")
                async with db.timed("insert_order"):
                    cur = await conn.execute(
                        "INSERT INTO orders (customer_id, total_cents, currency, status, order_ref) VALUES (%s, %s, %s, 'pending', %s) RETURNING id",
                        (req.customer_id, total, req.currency, order_ref),
                    )
                    order_id = (await cur.fetchone())[0]
                await conn.commit()
        except (pg_errors.LockNotAvailable, pg_errors.QueryCanceled) as exc:
            log.error("inventory reservation failed", extra={"error_type": type(exc).__name__, "error": str(exc)[:300]})
            return JSONResponse({"error": "inventory temporarily unavailable"}, status_code=503)
        except PoolTimeout as exc:
            log.error("database pool exhausted", extra={"error_type": "PoolTimeout", "error": str(exc)})
            return JSONResponse({"error": "database unavailable"}, status_code=503)

        try:
            payment = await upstreams["payment"].json("POST", "/charge", json={
                "order_ref": order_ref, "amount_cents": total, "currency": req.currency, "customer_id": req.customer_id,
            })
            status, http_status, body = "paid", 200, {"order_id": order_id, "payment_id": payment.get("payment_id"), "total_cents": total}
        except UpstreamError as exc:
            if exc.status == 402:
                status, http_status, body = "declined", 402, {"error": "payment declined", "order_id": order_id}
            else:
                log.error("payment call failed", extra={"peer": "payment", "error_type": exc.error_type, "error": exc.message[:300]})
                status, http_status, body = "failed", exc.http_status, {"error": "payment unavailable", "error_type": exc.error_type}

        try:
            async with db.connection() as conn, db.timed("finalize_order"):
                await conn.execute("UPDATE orders SET status = %s WHERE id = %s", (status, order_id))
                if status != "paid":
                    for item in req.items:
                        await conn.execute("UPDATE inventory SET stock = stock + %s WHERE product_id = %s", (item.qty, item.product_id))
                await conn.commit()
        except Exception as exc:  # noqa: BLE001
            log.error("order finalization failed", extra={"error_type": type(exc).__name__, "error": str(exc)[:300]})
        return JSONResponse(body, status_code=http_status)

    @app.get("/orders")
    async def orders(customer_id: int):
        try:
            async with db.connection() as conn, db.timed("list_orders"):
                cur = await conn.execute(
                    "SELECT id, total_cents, currency, status, created_at FROM orders WHERE customer_id = %s ORDER BY created_at DESC LIMIT 20",
                    (customer_id,),
                )
                rows = await cur.fetchall()
                await conn.rollback()
        except pg_errors.QueryCanceled as exc:
            log.error("order history query cancelled", extra={"error_type": "QueryCanceled", "error": str(exc)[:300]})
            return JSONResponse({"error": "order history unavailable"}, status_code=503)
        return {"orders": [{"id": r[0], "total_cents": r[1], "currency": r[2], "status": r[3], "created_at": r[4].isoformat()} for r in rows]}

    return app
