"""Domain records. Plain dataclasses: the core imports no framework (Section 19)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class ServiceInfo:
    id: str
    owner: str
    edge_path: bool


@dataclass(frozen=True)
class RequestObservation:
    id: str
    timestamp: datetime          # UTC
    offset_s: int                # seconds after window start (replay clock)
    route: str
    service: str
    outcome: str                 # success | error
    attempt_number: int
    is_canary: bool
    mesh_rejected: bool
    latency_ms: int

    def get(self, name: str) -> Any:
        return getattr(self, name)


@dataclass(frozen=True)
class MetricSeries:
    id: str
    name: str
    labels: dict[str, str]
    window_start: datetime
    window_end: datetime
    value: float


@dataclass(frozen=True)
class CounterSeries:
    id: str
    name: str
    labels: dict[str, str]
    start: datetime
    step_seconds: int
    values: list[float | None]
    kind: str = 'counter'


@dataclass(frozen=True)
class LogLine:
    id: str
    timestamp: datetime
    service: str
    level: str
    message: str                 # untrusted text (R16 input layer)
    trace_id: str | None
    extra: dict[str, Any] = field(default_factory=dict)   # corrected fixtures: response_flags, reporter, ...


@dataclass(frozen=True)
class TraceSpan:
    id: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    service: str
    span_kind: str
    status_code: str
    attributes: dict[str, Any]

    def http_status(self) -> int | None:
        # Anti-corruption: old and new semconv names both appear in the fixtures.
        for key in ("http.response.status_code", "http.status_code"):
            if key in self.attributes:
                try:
                    return int(self.attributes[key])
                except (TypeError, ValueError):
                    return None
        return None


@dataclass(frozen=True)
class ChangeEvent:
    """A configuration revision or any other change to the running system."""
    id: str
    source: str                  # git | gitops | k8s_audit | feature_flag | platform_action
    repository: str | None
    path: str | None
    object_kind: str
    object_name: str
    field: str
    previous_value: str | None
    current_value: str | None
    commit_sha: str | None
    author: str | None
    committed_at: datetime | None
    message: str                 # untrusted text
    is_emergency: bool
    merged_at: datetime | None = None
    synced_at: datetime | None = None

    @property
    def object_ref(self) -> str:
        return f"{self.object_kind}/{self.object_name}"


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime
    requests_per_second: float | None = None

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


@dataclass
class Dataset:
    """One replay of one fixture into the platform. Loading creates this; it detects nothing."""
    id: str
    scenario: str
    title: str
    reading: str                 # part1 | corrected
    window: Window
    services: list[ServiceInfo]
    context: dict[str, Any]
    loaded_at: datetime
    status: str = "loaded"       # loaded | replayed
