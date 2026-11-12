"""Catalog service: products and prices from shop-db with a Redis read-through cache."""

from __future__ import annotations

import json
import logging
import math
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI, HTTPException
from opentelemetry import trace
from pydantic import BaseModel

from ..common.cache import Cache, CacheUnavailable
from ..common.config import env_int, env_str, has_behavior
from ..common.db import Database, conninfo

SERVICE = "catalog"
log = logging.getLogger(SERVICE)
tracer = trace.get_tracer("lab.catalog")


@dataclass
class Settings:
    dsn: str
    redis_url: str
    cache_ttl: int


def load_settings() -> Settings:
    dsn = conninfo(
        env_str("DB_HOST", "shop-db"), env_int("DB_PORT", 5432), env_str("DB_NAME", "shop"),
        env_str("DB_USER", "catalog_user"), env_str("DB_PASSWORD", required=True), "catalog-service",
    )
    return Settings(dsn=dsn, redis_url=env_str("REDIS_URL", "redis://redis:6379/0"), cache_ttl=env_int("CACHE_TTL_SECONDS", 20))


class PricesRequest(BaseModel):
    product_ids: list[int]


def personalized_rank(products: list[dict], query: str) -> list[dict]:
    """v3.3.0 ranking: pairwise similarity across the candidate set (quadratic in n)."""
    scores = []
    for a in products:
        score = 0.0
        for b in products:
            delta = (a["price_cents"] - b["price_cents"]) / 1000.0
            score += math.exp(-delta * delta) * (1.0 + math.sin(a["id"] * 0.01) * math.cos(b["id"] * 0.01))
        scores.append(score)
    return [p for _, p in sorted(zip(scores, products, strict=True), key=lambda t: -t[0])]


def build(settings: Settings) -> FastAPI:
    db = Database("catalog", settings.dsn, max_size=10, timeout=2.0)
    cache = Cache(settings.redis_url)
    response_cache: list[bytearray] = []
    leak = has_behavior(SERVICE, "unbounded_response_cache")
    quadratic = has_behavior(SERVICE, "quadratic_ranking")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await db.open()
        log.info("catalog started", extra={"ranking": "personalized-v2" if quadratic else "default"})
        yield
        await db.close()
        await cache.close()

    app = FastAPI(title="catalog", lifespan=lifespan)

    async def query_products(search: str, limit: int) -> list[dict]:
        async with db.connection() as conn, db.timed("search_products"):
            if quadratic:
                # v3.3.0: the candidate set is the search results plus recommended items, always 500 products
                cur = await conn.execute(
                    "SELECT id, name, category, price_cents FROM products ORDER BY (name ILIKE %s) DESC, id LIMIT 500",
                    (f"%{search}%",),
                )
            else:
                cur = await conn.execute(
                    "SELECT id, name, category, price_cents FROM products WHERE name ILIKE %s ORDER BY id LIMIT %s",
                    (f"%{search}%", limit),
                )
            rows = await cur.fetchall()
            await conn.rollback()
        products = [{"id": r[0], "name": r[1], "category": r[2], "price_cents": r[3]} for r in rows]
        if quadratic:
            with tracer.start_as_current_span("rank_products") as span:
                span.set_attribute("ranking.candidates", len(products))
                products = personalized_rank(products, search)
        return products[:limit]

    @app.get("/products")
    async def products(search: str = "", limit: int = 20):
        if leak:
            # v3.2.0: every rendered response is kept in an in-process cache that is never evicted
            response_cache.append(bytearray(512 * 1024))
        key = f"products:{search}:{limit}"
        if quadratic:
            # v3.3.0: results are personalized, so the shared cache is bypassed and every request is ranked
            return {"items": await query_products(search, limit), "cache": "bypass"}
        try:
            cached = await cache.get(key)
            if cached is not None:
                return {"items": json.loads(cached), "cache": "hit"}
        except CacheUnavailable as exc:
            log.warning("cache unavailable, falling back to database", extra={"error": str(exc)[:200]})
        items = await query_products(search, limit)
        try:
            await cache.set(key, json.dumps(items), settings.cache_ttl)
        except CacheUnavailable:
            pass
        return {"items": items, "cache": "miss"}

    @app.get("/products/{product_id}")
    async def product(product_id: int):
        async with db.connection() as conn, db.timed("get_product"):
            cur = await conn.execute("SELECT id, name, category, price_cents, description FROM products WHERE id = %s", (product_id,))
            row = await cur.fetchone()
            await conn.rollback()
        if not row:
            raise HTTPException(status_code=404, detail="product not found")
        return {"id": row[0], "name": row[1], "category": row[2], "price_cents": row[3], "description": row[4]}

    @app.post("/prices")
    async def prices(req: PricesRequest):
        async with db.connection() as conn, db.timed("get_prices"):
            cur = await conn.execute("SELECT id, price_cents FROM products WHERE id = ANY(%s)", (req.product_ids,))
            rows = await cur.fetchall()
            await conn.rollback()
        found = {r[0]: r[1] for r in rows}
        missing = [pid for pid in req.product_ids if pid not in found]
        if missing:
            raise HTTPException(status_code=404, detail=f"unknown products {missing}")
        return {"prices": found}

    return app
