"""`incident-agents` command line: run Incident Response Agents processes, manage incidents, run benchmarks."""

from __future__ import annotations

import asyncio
import json
import signal
import sys

import typer
from prometheus_client import start_http_server

from .config import get_settings

app = typer.Typer(help="Incident Response Agents: autonomous multi-agent incident investigation and remediation", no_args_is_help=True)


def arun(coro):
    """asyncio.run with a selector loop on Windows (psycopg async cannot use the Proactor loop)."""
    if sys.platform == "win32":
        import selectors

        return asyncio.run(coro, loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
    return asyncio.run(coro)
bench = typer.Typer(help="Benchmarks and evaluation", no_args_is_help=True)
app.add_typer(bench, name="bench")


def _run_service(name: str, factory) -> None:
    settings = get_settings()
    from .observability.setup import setup_observability

    setup_observability(name, settings)
    start_http_server(settings.metrics_port)

    async def main() -> None:
        from .services.context import build_context

        ctx = await build_context(settings, pool_size=12)
        service = await factory(ctx, settings)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, service.stop)
            except NotImplementedError:  # Windows
                pass
        try:
            await service.run_forever()
        finally:
            await ctx.close()

    arun(main())


@app.command()
def api(host: str = "0.0.0.0", port: int = 8000) -> None:
    """Run the control API (also serves the dashboard)."""
    import uvicorn

    uvicorn.run("incident_agents.api.app:app", host=host, port=port, log_config=None, access_log=False)


@app.command()
def orchestrator() -> None:
    """Run an orchestrator (claims and drives incident workflow runs)."""
    async def factory(ctx, settings):
        from .services.orchestrator import OrchestratorService
        return OrchestratorService(ctx)
    _run_service("incident-agents-orchestrator", factory)


@app.command()
def worker() -> None:
    """Run an agent worker (read-only tools)."""
    async def factory(ctx, settings):
        from .services.context import build_agents, live_telemetry
        from .services.worker import Worker
        return Worker(ctx, live_telemetry(settings), build_agents(settings))
    _run_service("incident-agents-worker", factory)


@app.command()
def executor() -> None:
    """Run the action executor (the only process with write credentials)."""
    async def factory(ctx, settings):
        from .actions.executor import Executor, LabActionBackend
        backend = LabActionBackend(settings.lab_url, settings.lab_write_token)
        if settings.runtime_backend == "kubernetes":
            from .tools.kubernetes import KubernetesActionBackend
            backend = KubernetesActionBackend(settings.kube_namespace, backend)
        return Executor(ctx, backend)
    _run_service("incident-agents-executor", factory)


@app.command()
def migrate() -> None:
    """Apply database migrations."""
    async def main() -> None:
        from .db import create_pool
        from .db import migrate as do_migrate

        pool = await create_pool(get_settings().database_url, max_size=2)
        applied = await do_migrate(pool)
        typer.echo(f"applied: {applied or 'nothing (up to date)'}")
        await pool.close()
    arun(main())


@app.command("incident")
def incident(title: str, severity: str = "high", service: str | None = None, planner: str | None = None) -> None:
    """Open an incident manually."""
    async def main() -> None:
        from .ingest import create_incident
        from .services.context import build_context

        ctx = await build_context(get_settings(), pool_size=2)
        state = await create_incident(ctx, title, severity, service, planner, source="cli")
        typer.echo(state.incident_id)
        await ctx.close()
    arun(main())


@bench.command("run")
def bench_run(mode: str = typer.Option("replay", help="replay | live"),
              planner: str = typer.Option("heuristic", help="heuristic | llm | hybrid"),
              cases: str = typer.Option("", help="comma-separated case ids (default: all for the mode)"),
              repeats: int = 1, output: str = typer.Option("", help="write the JSON report here"),
              resume: str = typer.Option("", help="run id of an interrupted run to continue (skips the cases it finished)"),
              suite: str = typer.Option("main", help="main (the 30 development cases) | heldout (never used to develop Incident Response Agents)")) -> None:
    """Run the benchmark (replay datasets or the live lab)."""
    from .evals.runner import run_cli

    report = arun(run_cli(mode, planner, [c for c in cases.split(",") if c], repeats, resume or None, suite))
    if output:
        with open(output, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, default=str)
    typer.echo(json.dumps(report["summary"], indent=2, default=str))
    sys.exit(0 if report["summary"].get("gate_passed", True) else 1)


@bench.command("gate")
def bench_gate(report: str, thresholds: str = "evals/baselines/thresholds.yaml") -> None:
    """Fail (exit 1) if a benchmark report regresses below the CI thresholds."""
    from .evals.scoring import check_gate

    ok, messages = check_gate(report, thresholds)
    for m in messages:
        typer.echo(m)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    app()
