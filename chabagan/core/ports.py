"""Ports owned by the domain core (hexagonal architecture, Section 19).

Driven ports: MetricsQuery, LogQuery, TraceQuery, ChangeEventQuery (+ RequestQuery),
TelemetryIngest, Reasoning, Remediation, Notification, AuditStore, Clock.
Driving port: IncidentCommand (implemented by core.commands.IncidentService).
Adapters implement these Protocols and are chosen by configuration.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from .model import ChangeEvent, CounterSeries, Dataset, LogLine, MetricSeries, RequestObservation, TraceSpan


# ------------------------------------------------------------------ telemetry
class RequestQuery(Protocol):
    def requests(self, dataset_id: str) -> list[RequestObservation]: ...


class MetricsQuery(Protocol):
    def series(self, dataset_id: str, name: str | None = None) -> list[MetricSeries]: ...
    def counters(self, dataset_id: str) -> list[CounterSeries]: ...


class LogQuery(Protocol):
    def logs(self, dataset_id: str, trace_id: str | None = None) -> list[LogLine]: ...


class TraceQuery(Protocol):
    def spans(self, dataset_id: str, trace_id: str | None = None) -> list[TraceSpan]: ...


class ChangeEventQuery(Protocol):
    def changes(self, dataset_id: str) -> list[ChangeEvent]: ...


@dataclass
class FixtureBundle:
    dataset: Dataset
    requests: list[RequestObservation]
    metrics: list[MetricSeries]
    logs: list[LogLine]
    spans: list[TraceSpan]
    changes: list[ChangeEvent]
    counters: list[CounterSeries] = field(default_factory=list)


class IdempotencyConflict(Exception):
    """The same idempotency key was committed concurrently by another request."""


class TelemetryIngest(Protocol):
    """Reads a fixture and translates it (anti-corruption layer) into domain records."""
    def available(self) -> list[dict[str, Any]]: ...
    def load(self, scenario: str, reading: str, dataset_id: str) -> FixtureBundle: ...


# ------------------------------------------------------------------ reasoning
@dataclass
class LogClassification:
    log_id: str
    mode: str                    # FailureMode value
    flag: str | None             # mesh response flag the line corresponds to (UO, UH, UC, RL ...)
    speaker: str                 # mesh | application | controller | unknown
    rationale: str


@dataclass
class IntentJudgement:
    change_id: str
    reading: str                 # likely_mistake | deliberate_mitigation | automated_rollout | unclear
    rationale: str
    signals: list[str] = field(default_factory=list)


@dataclass
class Narrative:
    text: str
    unknowns: list[str]
    cited_evidence: list[str] = field(default_factory=list)


@dataclass
class ReasoningMeta:
    adapter: str                 # llm | rules | fault
    model: str | None = None
    ok: bool = True
    fell_back: bool = False
    error: str | None = None
    manual_review: bool = False
    duration_ms: int = 0
    rejected: list[str] = field(default_factory=list)   # guardrail rejections of model output
    tokens: int = 0
    output_id: str | None = None       # fault adapter: which recorded output was replayed
    call_id: str | None = None         # shared semantic call; its usage is charged only once
    cache_hit: bool = False


class Reasoning(Protocol):
    name: str

    def classify_logs(self, logs: list[LogLine]) -> tuple[list[LogClassification], ReasoningMeta]: ...
    def judge_intent(self, change: ChangeEvent, facts: dict[str, Any]) -> tuple[IntentJudgement, ReasoningMeta]: ...
    def narrate(self, facts: dict[str, Any], evidence_ids: set[str]) -> tuple[Narrative, ReasoningMeta]: ...
    def interpret_trace(self, spans: list[TraceSpan], evidence_ids: set[str]) -> tuple[Narrative, ReasoningMeta]: ...
    def next_step(self, facts: dict[str, Any]) -> tuple[str, ReasoningMeta]:
        """Agent loop (R15): the model's next proposed step as RAW text. The core validates it with the
        output, tool, policy and budget guardrails; nothing the model says is trusted before that."""
        ...


# ------------------------------------------------------------------ store / infra
class AuditStore(Protocol):
    """Event store + projections. Every state change is written with its history events atomically."""
    def save_bundle(self, bundle: FixtureBundle) -> None: ...
    def get_dataset(self, dataset_id: str) -> Dataset | None: ...
    def list_datasets(self) -> list[Dataset]: ...
    def mark_dataset(self, dataset_id: str, status: str) -> None: ...
    def next_id(self, prefix: str) -> str: ...
    def commit(self, incident: dict | None, events: list[dict], ledger: dict | None = None,
               records: dict | None = None) -> None: ...
    def get_incident(self, incident_id: str) -> dict | None: ...
    def list_incidents(self, **filters: Any) -> list[dict]: ...
    def history(self, entity_id: str) -> list[dict]: ...
    def budget_ledger(self, service: str) -> list[dict]: ...
    def observation(self, dataset_id: str, kind: str, record_id: str) -> dict | None: ...
    def ping(self) -> bool: ...
    def idempotency(self, key: str) -> dict | None: ...
    def actions(self, incident_id: str) -> list[dict]: ...
    def reserve_action(self, key: str, at: str, limit: int) -> bool: ...
    def get_setting(self, key: str, default: Any = None) -> Any: ...
    def set_setting(self, key: str, value: Any) -> None: ...


class Clock(Protocol):
    def now(self, dataset: Dataset | None = None) -> datetime: ...


class Notification(Protocol):
    def notify(self, kind: str, entity_id: str, message: str) -> None: ...


class Remediation(Protocol):
    """Simulated-cluster adapter (CP2); the Git pull-request Saga adapter implements the same port (CP3).
    `apply` must be idempotent per key: a replay returns the stored outcome with replayed=True."""
    name: str
    def apply(self, action: dict[str, Any], dry_run: bool, idempotency_key: str) -> dict[str, Any]: ...
    def live_value(self, target: str, field: str | None, scope: str | None = None) -> str | None: ...
    def effects(self, key: str | None = None) -> list[dict]: ...
    def observe_after(self, incident: dict, requests: list, metrics: list, cfg: Any) -> dict: ...


class Observer(Protocol):
    def record(self, operation: str, duration_ms: float, ok: bool = True, attributes: dict | None = None) -> None: ...
