"""Specialist agents. Each one owns a typed set of focuses and only read-only tools."""

from __future__ import annotations

from .base import Agent, AgentReport
from .change_agent import ChangeAgent
from .database_agent import DatabaseAgent
from .logs_agent import LogsAgent
from .metrics_agent import MetricsAgent
from .remediation_agent import RemediationAgent
from .runtime_agent import RuntimeAgent
from .tracing_agent import TracingAgent
from .verification_agent import VerificationAgent

REGISTRY: dict[str, Agent] = {
    agent.name: agent
    for agent in (MetricsAgent(), LogsAgent(), TracingAgent(), RuntimeAgent(), ChangeAgent(), DatabaseAgent(),
                  RemediationAgent(), VerificationAgent())
}

__all__ = ["REGISTRY", "Agent", "AgentReport"]
