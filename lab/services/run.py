"""Entry point for every lab service: `SERVICE=payment python -m services.run`."""

from __future__ import annotations

import importlib
import os
import sys

import uvicorn
from fastapi import Request
from fastapi.responses import JSONResponse

from .common.config import ConfigError, app_version
from .common.logging_json import configure_logging
from .common.telemetry import instrument_app, setup_tracing

MODULES = {
    "gateway": "services.gateway.app",
    "auth": "services.auth.app",
    "catalog": "services.catalog.app",
    "checkout": "services.checkout.app",
    "payment": "services.payment.app",
    "bank-gateway": "services.bank_gateway.app",
}


def main() -> None:
    service = os.environ.get("SERVICE", "")
    if service not in MODULES:
        print(f"unknown SERVICE {service!r}; expected one of {sorted(MODULES)}", file=sys.stderr)
        sys.exit(2)
    version = app_version()
    log = configure_logging(service, version, os.getenv("LOG_LEVEL", "INFO"))
    module = importlib.import_module(MODULES[service])
    try:
        settings = module.load_settings()
    except ConfigError as exc:
        log.critical("startup failed: invalid configuration", extra={"error_type": "ConfigError", "error": str(exc)})
        sys.exit(1)

    setup_tracing(service, version)
    app = module.build(settings)

    @app.middleware("http")
    async def unhandled(request: Request, call_next):
        try:
            return await call_next(request)
        except Exception as exc:
            log.error("unhandled exception while processing request", exc_info=exc,
                      extra={"path": request.url.path, "error": f"{type(exc).__name__}: {exc}"[:300]})
            return JSONResponse({"error": "internal server error"}, status_code=500)

    instrument_app(app, service, version)
    log.info("starting service", extra={"port": int(os.getenv("PORT", "8000"))})
    ssl_kwargs = {}
    if os.getenv("TLS_CERT_FILE") and os.getenv("TLS_KEY_FILE"):
        ssl_kwargs = {"ssl_certfile": os.environ["TLS_CERT_FILE"], "ssl_keyfile": os.environ["TLS_KEY_FILE"]}
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")), log_config=None,
                access_log=False, timeout_graceful_shutdown=3, **ssl_kwargs)


if __name__ == "__main__":
    main()
