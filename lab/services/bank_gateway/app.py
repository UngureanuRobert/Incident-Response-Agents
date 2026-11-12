"""Simulated external payment provider ("third party").

Agents cannot see its logs or metrics directly, only the client-side view from payment.
Its behaviour (latency, rate limiting, key expiry) is driven by the lab platform through
an admin endpoint protected by a token.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from dataclasses import dataclass, field

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..common.config import env_str

SERVICE = "bank-gateway"
log = logging.getLogger(SERVICE)


@dataclass
class ProviderState:
    keys: dict[str, float] = field(default_factory=dict)  # api key -> expires_at epoch
    latency_ms: tuple[int, int] = (250, 650)
    decline_rate: float = 0.10
    rate_limit_rps: float = 0.0
    window_start: float = field(default_factory=time.monotonic)
    window_count: int = 0


@dataclass
class Settings:
    admin_token: str
    initial_keys: dict[str, float]


def load_settings() -> Settings:
    keys: dict[str, float] = {}
    for part in filter(None, env_str("BANK_API_KEYS", "").split(",")):
        key, _, expiry = part.partition(":")
        keys[key.strip()] = float(expiry) if expiry else time.time() + 10 * 365 * 86400
    return Settings(admin_token=env_str("BANK_ADMIN_TOKEN", required=True), initial_keys=keys)


class ChargeIn(BaseModel):
    reference: str
    amount_cents: int
    currency: str


class AdminState(BaseModel):
    latency_ms_min: int | None = None
    latency_ms_max: int | None = None
    decline_rate: float | None = None
    rate_limit_rps: float | None = None
    keys: dict[str, float] | None = None
    expire_key: str | None = None
    add_key: str | None = None


def build(settings: Settings) -> FastAPI:
    state = ProviderState(keys=dict(settings.initial_keys))
    app = FastAPI(title="bank-gateway")
    random.seed()

    def check_admin(token: str | None) -> None:
        if token != settings.admin_token:
            raise HTTPException(status_code=403, detail="forbidden")

    @app.post("/v1/charges")
    async def charges(body: ChargeIn, request: Request):
        auth = request.headers.get("authorization", "")
        key = auth[7:] if auth.lower().startswith("bearer ") else ""
        expires_at = state.keys.get(key)
        if expires_at is None:
            return JSONResponse({"error": "invalid api key"}, status_code=401)
        if expires_at < time.time():
            return JSONResponse({"error": "api key expired", "expired_at": int(expires_at)}, status_code=401)
        if state.rate_limit_rps > 0:
            now = time.monotonic()
            if now - state.window_start >= 1.0:
                state.window_start, state.window_count = now, 0
            state.window_count += 1
            if state.window_count > state.rate_limit_rps:
                return JSONResponse({"error": "rate limit exceeded", "retry_after_s": 1}, status_code=429, headers={"Retry-After": "1"})
        await asyncio.sleep(random.uniform(*state.latency_ms) / 1000.0)
        if random.random() < state.decline_rate:
            return JSONResponse({"error": "insufficient funds", "reference": body.reference}, status_code=402)
        return {"charge_id": f"ch_{uuid.uuid4().hex[:16]}", "status": "captured"}

    @app.get("/admin/state")
    async def get_state(x_admin_token: str | None = Header(default=None)):
        check_admin(x_admin_token)
        return {"keys": {k[:6] + "…": v for k, v in state.keys.items()}, "latency_ms": state.latency_ms,
                "decline_rate": state.decline_rate, "rate_limit_rps": state.rate_limit_rps}

    @app.post("/admin/state")
    async def set_state(update: AdminState, x_admin_token: str | None = Header(default=None)):
        check_admin(x_admin_token)
        if update.latency_ms_min is not None or update.latency_ms_max is not None:
            lo = update.latency_ms_min if update.latency_ms_min is not None else state.latency_ms[0]
            hi = update.latency_ms_max if update.latency_ms_max is not None else state.latency_ms[1]
            state.latency_ms = (lo, max(lo, hi))
        if update.decline_rate is not None:
            state.decline_rate = update.decline_rate
        if update.rate_limit_rps is not None:
            state.rate_limit_rps = update.rate_limit_rps
        if update.keys is not None:
            state.keys = dict(update.keys)
        if update.expire_key:
            if update.expire_key in state.keys:
                state.keys[update.expire_key] = time.time() - 1
        if update.add_key:
            state.keys[update.add_key] = time.time() + 365 * 86400
        log.info("provider state changed", extra={"latency_ms": state.latency_ms, "rate_limit_rps": state.rate_limit_rps})
        return {"ok": True}

    return app
