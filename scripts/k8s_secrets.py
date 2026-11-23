"""Split the repository .env into per-component secret env files for the local Kubernetes overlay.

Each control-plane component gets only what it needs (separation of duties carries over to Kubernetes).
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "infra" / "kubernetes" / "overlays" / "local" / "secrets"


def main() -> None:
    env = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip()
    jwt = env.get("JWT_SIGNING_KEY") or env["LAB_ADMIN_TOKEN"] + env["BANK_ADMIN_TOKEN"]
    lab_keys = ["POSTGRES_PASSWORD", "AUTH_DB_PASSWORD", "CATALOG_DB_PASSWORD", "CHECKOUT_DB_PASSWORD", "PAYMENT_DB_PASSWORD",
                "INVENTORY_JOB_DB_PASSWORD", "MONITOR_DB_PASSWORD", "REMEDIATOR_DB_PASSWORD", "BANK_API_KEY", "BANK_ADMIN_TOKEN",
                "LAB_READ_TOKEN", "LAB_WRITE_TOKEN", "LAB_ADMIN_TOKEN"]
    monitor_dsn = f"host=shop-db.incident-agents-lab.svc dbname=shop user=incident_agents_monitor password={env['MONITOR_DB_PASSWORD']}"
    files = {
        "lab.env": {**{k: env[k] for k in lab_keys}, "JWT_SIGNING_KEY": jwt},
        "observability.env": {"INCIDENT_AGENTS_WEBHOOK_TOKEN": env["INCIDENT_AGENTS_WEBHOOK_TOKEN"]},
        "incident-agents-common.env": {
            "INCIDENT_AGENTS_DB_PASSWORD": env["INCIDENT_AGENTS_DB_PASSWORD"],
            "INCIDENT_AGENTS_DATABASE_URL": f"postgresql://incident_agents:{env['INCIDENT_AGENTS_DB_PASSWORD']}@incident-agents-db.incident-agents.svc:5432/incident_agents",
            "LLM_API_KEY": env.get("LLM_API_KEY", ""),
            "OPENAI_API_KEY": env.get("OPENAI_API_KEY", ""),
        },
        "incident-agents-api.env": {k: env[k] for k in ("INCIDENT_AGENTS_WEBHOOK_TOKEN", "INCIDENT_AGENTS_VIEWER_KEY", "INCIDENT_AGENTS_OPERATOR_KEY", "INCIDENT_AGENTS_ADMIN_KEY", "LAB_ADMIN_TOKEN",
                                             "LAB_READ_TOKEN")} | {"INCIDENT_AGENTS_SHOP_DB_MONITOR_DSN": monitor_dsn},
        "incident-agents-worker.env": {"LAB_READ_TOKEN": env["LAB_READ_TOKEN"], "INCIDENT_AGENTS_SHOP_DB_MONITOR_DSN": monitor_dsn},
        "incident-agents-executor.env": {"LAB_WRITE_TOKEN": env["LAB_WRITE_TOKEN"]},
    }
    OUT.mkdir(parents=True, exist_ok=True)
    for name, values in files.items():
        (OUT / name).write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8", newline="\n")
    print(f"wrote {len(files)} secret env files to {OUT}")


if __name__ == "__main__":
    main()
