"""Auth service: login against shop-db users and JWT issue/validation."""

from __future__ import annotations

import hashlib
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import jwt
import psycopg
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..common.config import ConfigError, env_int, env_str, has_behavior
from ..common.db import Database, conninfo

SERVICE = "auth"
log = logging.getLogger(SERVICE)


@dataclass
class Settings:
    dsn: str
    signing_key: str
    token_ttl: int


def load_settings() -> Settings:
    key_path = Path(env_str("JWT_KEY_PATH", "/run/secrets/auth/jwt.key"))
    if not key_path.is_file():
        raise ConfigError(f"JWT signing key not found at {key_path} (check JWT_KEY_PATH and the secrets mount)")
    key = key_path.read_text(encoding="utf-8").strip()
    if len(key) < 32:
        raise ConfigError(f"JWT signing key at {key_path} is too short")
    dsn = conninfo(
        env_str("DB_HOST", "shop-db"), env_int("DB_PORT", 5432), env_str("DB_NAME", "shop"),
        env_str("DB_USER", "auth_user"), env_str("DB_PASSWORD", required=True), "auth-service",
    )
    return Settings(dsn=dsn, signing_key=key, token_ttl=env_int("TOKEN_TTL_SECONDS", 3600))


class LoginRequest(BaseModel):
    username: str
    password: str


class ValidateRequest(BaseModel):
    token: str


def hash_password(username: str, password: str) -> str:
    return hashlib.sha256(f"{username}:{password}".encode()).hexdigest()


def build(settings: Settings) -> FastAPI:
    db = Database("auth", settings.dsn, max_size=10, timeout=2.0)
    session_cache: dict[str, dict] = {}
    leak = has_behavior(SERVICE, "token_cache_leak")
    touch_last_seen = has_behavior(SERVICE, "touch_last_seen")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await db.open()
        log.info("auth started")
        yield
        await db.close()

    app = FastAPI(title="auth", lifespan=lifespan)

    @app.post("/login")
    async def login(req: LoginRequest):
        async with db.connection() as conn, db.timed("select_user"):
            cur = await conn.execute(
                "SELECT customer_id, password_hash FROM users WHERE username = %s", (req.username,)
            )
            row = await cur.fetchone()
            await conn.rollback()
        if not row or row[1] != hash_password(req.username, req.password):
            log.info("login rejected", extra={"username": req.username})
            raise HTTPException(status_code=401, detail="invalid credentials")
        now = int(time.time())
        token = jwt.encode({"sub": str(row[0]), "iat": now, "exp": now + settings.token_ttl}, settings.signing_key, algorithm="HS256")
        return {"token": token, "customer_id": row[0]}

    @app.post("/validate")
    async def validate(req: ValidateRequest):
        if leak:
            cached = session_cache.get(req.token)
            if cached:
                return {"customer_id": cached["customer_id"]}
        try:
            claims = jwt.decode(req.token, settings.signing_key, algorithms=["HS256"])
        except jwt.ExpiredSignatureError:
            raise HTTPException(status_code=401, detail="token expired") from None
        except jwt.InvalidTokenError:
            raise HTTPException(status_code=401, detail="invalid token") from None
        customer_id = int(claims["sub"])
        if touch_last_seen:
            # v1.6.0: records the last-seen time on every validation; the release shipped without the migration that
            # adds users.last_seen_at, so every validation fails.
            try:
                async with db.connection() as conn, db.timed("touch_last_seen"):
                    await conn.execute("UPDATE users SET last_seen_at = now() WHERE customer_id = %s", (customer_id,))
                    await conn.commit()
            except psycopg.Error as exc:
                log.error("token validation failed", extra={"error_type": type(exc).__name__, "error": str(exc)[:300]})
                return JSONResponse({"error": "token validation failed"}, status_code=500)
        if leak:
            # v1.5.0: per-validation session context is cached forever and keyed by a fresh nonce.
            session_cache[f"{req.token}:{time.monotonic_ns()}"] = {"customer_id": customer_id, "ctx": bytearray(256 * 1024)}
        return {"customer_id": customer_id}

    return app
