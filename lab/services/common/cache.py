"""Redis wrapper with outcome metrics (hit/miss/error)."""

from __future__ import annotations

import logging

import redis.asyncio as redis
from prometheus_client import Counter
from redis.exceptions import RedisError

log = logging.getLogger("cache")

CACHE_REQUESTS = Counter("cache_requests_total", "Cache operations", ["op", "outcome"])


class Cache:
    def __init__(self, url: str) -> None:
        self.client = redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5, decode_responses=True)

    async def close(self) -> None:
        await self.client.aclose()

    async def get(self, key: str) -> str | None:
        try:
            value = await self.client.get(key)
        except (RedisError, OSError) as exc:
            CACHE_REQUESTS.labels(op="get", outcome="error").inc()
            raise CacheUnavailable(str(exc)) from exc
        CACHE_REQUESTS.labels(op="get", outcome="hit" if value is not None else "miss").inc()
        return value

    async def set(self, key: str, value: str, ttl: int) -> None:
        try:
            await self.client.set(key, value, ex=ttl)
            CACHE_REQUESTS.labels(op="set", outcome="ok").inc()
        except (RedisError, OSError) as exc:
            CACHE_REQUESTS.labels(op="set", outcome="error").inc()
            raise CacheUnavailable(str(exc)) from exc

    async def set_if_absent(self, key: str, value: str, ttl: int) -> bool:
        try:
            created = await self.client.set(key, value, ex=ttl, nx=True)
            CACHE_REQUESTS.labels(op="setnx", outcome="ok").inc()
            return bool(created)
        except (RedisError, OSError) as exc:
            CACHE_REQUESTS.labels(op="setnx", outcome="error").inc()
            raise CacheUnavailable(str(exc)) from exc


class CacheUnavailable(Exception):
    pass
