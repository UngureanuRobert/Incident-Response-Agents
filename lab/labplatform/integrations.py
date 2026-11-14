"""Clients for lab-side systems the platform drives: shop-db admin, toxiproxy, bank-gateway, loadgen."""

from __future__ import annotations

import logging
import re

import httpx
import psycopg
from psycopg import sql

log = logging.getLogger("labplatform.integrations")

_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _ident(name: str) -> sql.Identifier:
    if not _IDENT.match(name):
        raise ValueError(f"invalid identifier {name!r}")
    return sql.Identifier(name)


class ShopDbAdmin:
    """Superuser access for fault injection/reset, plus a narrow remediator role for approved actions."""

    def __init__(self, admin_dsn: str, remediator_dsn: str) -> None:
        self.admin_dsn = admin_dsn
        self.remediator_dsn = remediator_dsn

    def _admin(self) -> psycopg.Connection:
        return psycopg.connect(self.admin_dsn, autocommit=True, connect_timeout=5, application_name="lab-platform")

    def _remediator(self) -> psycopg.Connection:
        return psycopg.connect(self.remediator_dsn, autocommit=True, connect_timeout=5, application_name="incident-agents-remediation")

    def set_role_password(self, role: str, password: str) -> None:
        with self._admin() as conn:
            conn.execute(sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(_ident(role), sql.Literal(password)))

    def index_exists(self, name: str) -> bool:
        with self._admin() as conn:
            row = conn.execute("SELECT 1 FROM pg_indexes WHERE indexname = %s", (name,)).fetchone()
            return row is not None

    def drop_index(self, name: str) -> None:
        with self._admin() as conn:
            conn.execute(sql.SQL("DROP INDEX CONCURRENTLY IF EXISTS {}").format(_ident(name)))

    def record_migration(self, migration_id: int, name: str, applied_by: str) -> None:
        with self._admin() as conn:
            conn.execute(
                "INSERT INTO schema_migrations (id, name, applied_by) VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING",
                (migration_id, name, applied_by),
            )

    def delete_migrations_after(self, migration_id: int) -> None:
        with self._admin() as conn:
            conn.execute("DELETE FROM schema_migrations WHERE id > %s", (migration_id,))

    def terminate_app_sessions(self, application_name: str) -> int:
        with self._admin() as conn:
            rows = conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = %s AND pid <> pg_backend_pid()",
                (application_name,),
            ).fetchall()
            return len(rows)

    def ensure_job_grants(self) -> None:
        """Batch jobs run as inventory_job; maintenance jobs on orders (archiving) need it too. Idempotent, also applied
        to databases initialised before the grant was added to the schema script."""
        with self._admin() as conn:
            conn.execute("GRANT SELECT, UPDATE ON orders TO inventory_job")

    def accepts_connections(self) -> bool:
        try:
            with self._admin() as conn:
                conn.execute("SELECT 1")
            return True
        except psycopg.Error:
            return False

    def reset_statement_stats(self) -> None:
        with self._admin() as conn:
            conn.execute("SELECT pg_stat_statements_reset()")
            conn.execute("SELECT pg_stat_reset()")

    # ---- remediation (narrow role) ------------------------------------------------
    def session_info(self, pid: int) -> dict | None:
        with self._admin() as conn:
            row = conn.execute(
                "SELECT pid, usename, application_name, state, xact_start, query, "
                "(SELECT rolsuper FROM pg_roles WHERE rolname = usename) AS superuser "
                "FROM pg_stat_activity WHERE pid = %s", (pid,),
            ).fetchone()
        if not row:
            return None
        return {"pid": row[0], "user": row[1], "application_name": row[2], "state": row[3],
                "xact_start": row[4].isoformat() if row[4] else None, "query": (row[5] or "")[:300], "superuser": bool(row[6])}

    def terminate_session(self, pid: int) -> bool:
        with self._remediator() as conn:
            row = conn.execute("SELECT pg_terminate_backend(%s)", (pid,)).fetchone()
            return bool(row and row[0])

    def create_index(self, name: str, table: str, columns: list[str]) -> None:
        cols = []
        for col in columns:
            parts = col.split()
            ident = _ident(parts[0])
            if len(parts) == 2 and parts[1].upper() in ("ASC", "DESC"):
                cols.append(sql.SQL("{} {}").format(ident, sql.SQL(parts[1].upper())))
            elif len(parts) == 1:
                cols.append(ident)
            else:
                raise ValueError(f"invalid column spec {col!r}")
        with self._remediator() as conn:
            conn.execute(sql.SQL("CREATE INDEX CONCURRENTLY IF NOT EXISTS {} ON {} ({})").format(
                _ident(name), _ident(table), sql.SQL(", ").join(cols)))


class Toxiproxy:
    def __init__(self, url: str) -> None:
        self.client = httpx.Client(base_url=url, timeout=5.0)

    def ensure_proxy(self, name: str, listen: str, upstream: str) -> None:
        response = self.client.get(f"/proxies/{name}")
        if response.status_code == 200:
            return
        self.client.post("/proxies", json={"name": name, "listen": listen, "upstream": upstream, "enabled": True}).raise_for_status()

    def add_latency(self, proxy: str, latency_ms: int, jitter_ms: int = 0) -> None:
        self.clear(proxy)
        self.client.post(f"/proxies/{proxy}/toxics", json={
            "name": "latency_downstream", "type": "latency", "stream": "downstream", "toxicity": 1.0,
            "attributes": {"latency": latency_ms, "jitter": jitter_ms},
        }).raise_for_status()

    def clear(self, proxy: str) -> None:
        response = self.client.get(f"/proxies/{proxy}/toxics")
        if response.status_code != 200:
            return
        for toxic in response.json():
            self.client.delete(f"/proxies/{proxy}/toxics/{toxic['name']}")


class BankAdmin:
    def __init__(self, url: str, token: str) -> None:
        self.client = httpx.Client(base_url=url, timeout=5.0, headers={"X-Admin-Token": token})

    def set_state(self, **state) -> None:
        self.client.post("/admin/state", json=state).raise_for_status()


class LoadgenAdmin:
    def __init__(self, url: str) -> None:
        self.client = httpx.Client(base_url=url, timeout=5.0)

    def set_overlays(self, overlays: list[dict]) -> None:
        self.client.post("/admin/overlays", json={"overlays": overlays}).raise_for_status()

    def add_overlays(self, overlays: list[dict]) -> None:
        self.client.post("/admin/overlays/add", json={"overlays": overlays}).raise_for_status()

    def status(self) -> dict:
        return self.client.get("/admin/status").json()
