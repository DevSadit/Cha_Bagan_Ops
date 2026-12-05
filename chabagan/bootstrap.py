"""Composition root: picks one adapter per port from configuration (config/agent.yaml + .env).
Swapping an adapter is a configuration change, never a code change."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .adapters.fixtures import FixtureIngest
from .adapters.infra import ConfigSource, InAppNotifier, ReplayClock, SystemClock, load_env
from .adapters.reasoning.fault import FaultReasoning
from .adapters.reasoning.llm import FallbackReasoning, LlmReasoning
from .adapters.reasoning.rules import RulesReasoning
from .adapters.reasoning.cache import CachedReasoning
from .adapters.resilience import CircuitBreaker
from .adapters.gitops import GitOpsCluster
from .adapters.sqlite_store import SqliteStore, StoreTelemetry
from .core.commands import IncidentService
from .core.pipeline import Ports
from .worker.runner import AgentRunner
from .adapters.jobs import JobQueue
from .adapters.telemetry_outbox import TelemetryOutbox
from .adapters.observability import Observability, ObservedReasoning

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class App:
    service: IncidentService
    store: SqliteStore
    config: ConfigSource
    notifier: InAppNotifier
    breaker: CircuitBreaker | None
    adapters: dict[str, str]
    runner: AgentRunner
    jobs: JobQueue
    observability: Observability
    telemetry_outbox: TelemetryOutbox


def build(root: Path = ROOT, db_path: str | None = None) -> App:
    load_env(root / ".env")
    cfg = ConfigSource(Path(os.environ.get("SLO_CONFIG", root / "config/slo.yaml")),
                       Path(os.environ.get("AGENT_CONFIG", root / "config/agent.yaml")))
    agent = cfg.agent()
    ad = agent.get("adapters", {})
    db = db_path or os.environ.get("DATABASE_PATH") or str(root / "data/platform.db")
    store = SqliteStore(db)
    telemetry = StoreTelemetry(store)

    rcfg = agent.get("reasoning", {})
    kind = os.environ.get("REASONING_ADAPTER") or rcfg.get("adapter", "rules")
    rules, breaker = RulesReasoning(), None
    llm_cfg = rcfg.get("llm", {})
    if kind == "rules":
        reasoning = rules
    else:
        breaker = CircuitBreaker("reasoning", int(llm_cfg.get("breaker_failure_threshold", 2)),
                                 float(llm_cfg.get("breaker_reset_seconds", 60)))
        if kind == "fault":
            primary = FaultReasoning(root / rcfg.get("fault_file", "fixtures/agentic/llm-faults.json"))
        else:
            primary = LlmReasoning(
                provider=os.environ.get("LLM_PROVIDER", llm_cfg.get("provider", "ollama")),
                endpoint=os.environ.get("LLM_ENDPOINT", "http://localhost:11434"),
                model=os.environ.get("LLM_MODEL", ""), api_key=os.environ.get("LLM_API_KEY") or None,
                timeout=float(os.environ.get('LLM_TIMEOUT_SECONDS', llm_cfg.get("timeout_seconds", 20))), breaker=breaker,
                planner_model=os.environ.get('LLM_PLANNER_MODEL') or None)
        reasoning = FallbackReasoning(primary, rules, breaker)
        if kind == 'llm' and os.environ.get('LLM_CACHE', 'true').lower() == 'true':
            reasoning = CachedReasoning(reasoning, store)

    observability = Observability(store)
    reasoning = ObservedReasoning(reasoning, observability)
    ports = Ports(telemetry, telemetry, telemetry, telemetry, telemetry, reasoning, observability)
    notifier = InAppNotifier()
    clock = ReplayClock() if ad.get("clock", "replay") == "replay" else SystemClock()
    remediation = GitOpsCluster(store)
    svc = IncidentService(store, FixtureIngest(Path(os.environ.get("FIXTURES_DIR") or root / "fixtures")), ports, clock, SystemClock(), notifier, cfg.slo,
                          remediation, cfg.agent_config)
    fault_file = root / rcfg.get("fault_file", "fixtures/agentic/llm-faults.json")
    factories = {"configured": lambda: reasoning, "rules": RulesReasoning, "fault": lambda: FaultReasoning(fault_file)}
    runner = AgentRunner(svc, factories)
    names = {"telemetry": f"{telemetry.name} (replayed fixtures in the store)", "store": f"sqlite ({db})",
             "reasoning": kind if kind == "rules" else f"{kind} -> rules fallback (circuit breaker)",
             "clock": clock.name, "remediation": f"{remediation.name} cluster (no real cluster is touched)"}
    if kind == "llm":
        names["reasoning"] += f" [{os.environ.get('LLM_PROVIDER', llm_cfg.get('provider', 'ollama'))}: {os.environ.get('LLM_MODEL') or 'no model set'}]"
        if os.environ.get('LLM_PLANNER_MODEL'):
            names['reasoning'] += f" [planner: {os.environ['LLM_PLANNER_MODEL']}]"
    return App(svc, store, cfg, notifier, breaker, names, runner, JobQueue(store), observability, TelemetryOutbox(store, os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")))
