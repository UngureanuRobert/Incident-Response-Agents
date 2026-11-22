"""Process configuration (environment variables, prefix INCIDENT_AGENTS_ unless noted)."""

from __future__ import annotations

from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INCIDENT_AGENTS_", env_file=".env", extra="ignore")

    database_url: str = "postgresql://incident_agents:incident_agents@localhost:5433/incident_agents"
    process_name: str = "incident-agents"
    metrics_port: int = 9100

    # telemetry backends of the investigated environment
    prometheus_url: str = "http://prometheus:9090"
    loki_url: str = "http://loki:3100"
    tempo_url: str = "http://tempo:3200"
    lab_url: str = "http://lab-platform:8090"
    lab_read_token: str = Field(default="", validation_alias="LAB_READ_TOKEN")
    lab_write_token: str = Field(default="", validation_alias="LAB_WRITE_TOKEN")
    lab_admin_token: str = Field(default="", validation_alias="LAB_ADMIN_TOKEN")
    shop_db_monitor_dsn: str = ""
    runtime_backend: str = "lab"  # lab (docker) | kubernetes
    kube_namespace: str = "incident-agents-lab"
    telemetry_backend: str = "live"  # live | replay
    replay_dataset: str = ""

    # orchestration
    planner: str = "hybrid"  # heuristic | llm | hybrid
    specialist_mode: str = "playbook"  # playbook | react
    max_concurrent_incidents: int = 4
    worker_concurrency: int = 4
    task_deadline_seconds: int = 75
    round_deadline_seconds: int = 120
    investigation_deadline_seconds: int = 900
    approval_timeout_seconds: int = 3600
    max_rounds: int = 8
    max_observations: int = 2  # watchful-waiting rounds before a partial conclusion or escalation
    observe_after_seconds: int = 45
    virtual_time: bool = False  # replay: delays are simulated by the replay clock instead of waited for
    max_tool_calls: int = 250
    max_llm_calls: int = 30
    max_cost_usd: float = 2.0
    conclude_confidence: float = 0.75
    escalate_confidence: float = 0.45
    min_independent_sources: int = 2
    auto_approve_max_risk: str = "none"  # none | low | medium
    correlation_window_seconds: int = 900
    onset_lead_seconds: int = 75
    baseline_minutes: int = 3
    verification_window_seconds: int = 150

    # LLM
    llm_provider: str = "hosted"  # hosted | openai_compat | fake | none
    commander_model: str = "claude-opus-5-5"
    specialist_model: str = "claude-sonnet-5-5"
    commander_effort: str = "medium"
    llm_timeout_seconds: float = 120.0
    # Replay pacing for slow local models (Ollama on a laptop GPU): a longer per-case limit, one case at a time
    replay_case_timeout_seconds: float = 240.0
    replay_concurrency: int = 3
    llm_fallbacks: bool = True  # server-side refusal fallbacks on hosted models that support them
    llm_max_attempts: int = 3
    react_max_steps: int = 6
    azure_openai_endpoint: str = ""
    azure_openai_api_version: str = "2024-10-21"
    openai_reasoning_effort: str = ""  # openai_compat only, sent when set; "none" turns thinking off on Ollama (Qwen 3.5)
    openai_base_url: str = Field(default="", validation_alias="OPENAI_BASE_URL")
    openai_api_key: str = Field(default="", validation_alias="OPENAI_API_KEY")
    llm_api_key: str = Field(default="", validation_alias=AliasChoices("LLM_API_KEY", "ANTHROPIC_API_KEY"))

    # API
    webhook_token: str = ""
    viewer_key: str = ""
    operator_key: str = ""
    admin_key: str = ""
    anonymous_role: str = "none"  # none | viewer | operator | admin (local demo only)
    dashboard_dir: str = "dashboard/dist"

    # observability of Incident Response Agents itself
    otel_endpoint: str = Field(default="", validation_alias="OTEL_EXPORTER_OTLP_ENDPOINT")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
