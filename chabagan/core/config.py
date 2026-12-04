"""Typed SLO configuration. Parsed from a plain dict so the core never imports a YAML library."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .timeutil import duration_seconds


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ExclusionRuleConfig:
    id: str
    enabled: bool
    description: str
    match: dict[str, Any]
    metric: dict[str, Any]


@dataclass(frozen=True)
class Tier:
    tier: int
    long: str
    short: str
    factor: float
    action: str

    @property
    def long_s(self) -> float:
        return duration_seconds(self.long)

    @property
    def short_s(self) -> float:
        return duration_seconds(self.short)


@dataclass(frozen=True)
class ServiceSlo:
    service: str
    objective: float
    window_days: int
    edge_path: bool
    measured_at: str
    budgeting_method: str

    @property
    def allowed_error_rate(self) -> float:
        return 1.0 - self.objective


@dataclass(frozen=True)
class DetectionConfig:
    evaluate_every_seconds: int = 60
    min_requests_for_burn: int = 1000
    min_user_visible_burn: float = 1.0
    excluded_subset_failure_rate: float = 0.5
    shed_rate: float = 0.10


@dataclass(frozen=True)
class SloConfig:
    services: dict[str, ServiceSlo]
    exclusions: list[ExclusionRuleConfig]
    ladder: list[Tier]
    long_window_fill: str
    detection: DetectionConfig
    page_actions: tuple[str, ...]
    human_change_hold_minutes: int
    emergency_pattern: str
    display_offset_hours: float
    display_label: str
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    def slo_for(self, service: str) -> ServiceSlo:
        if service not in self.services:
            raise ConfigError(f"no SLO configured for service {service!r}")
        return self.services[service]

    @property
    def page_threshold(self) -> Tier:
        pages = [t for t in self.ladder if t.action in self.page_actions]
        return max(pages or self.ladder, key=lambda t: t.factor)

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "SloConfig":
        try:
            services = {
                name: ServiceSlo(
                    service=name,
                    objective=float(s["objective"]),
                    window_days=int(s.get("window_days", 30)),
                    edge_path=bool(s.get("edge_path", True)),
                    measured_at=str(s.get("measured_at", "gateway-edge")),
                    budgeting_method=str(s.get("budgeting_method", "occurrences")),
                )
                for name, s in (d.get("services") or {}).items()
            }
            for s in services.values():
                if not 0 < s.objective < 1:
                    raise ConfigError(f"objective for {s.service} must be between 0 and 1, got {s.objective}")
            exclusions = [
                ExclusionRuleConfig(
                    id=str(e["id"]), enabled=bool(e.get("enabled", True)),
                    description=str(e.get("description", "")),
                    match=dict(e.get("match") or {}), metric=dict(e.get("metric") or {}),
                )
                for e in d.get("exclusions") or []
            ]
            ladder = sorted(
                (Tier(int(t["tier"]), str(t["long"]), str(t["short"]), float(t["factor"]), str(t.get("action", "page")))
                 for t in d.get("burn_rate_ladder") or []),
                key=lambda t: t.tier,
            )
            for t in ladder:
                t.long_s, t.short_s  # validate durations early
            fill = str(d.get("long_window_fill", "extrapolate"))
            if fill not in ("extrapolate", "clean_prefill"):
                raise ConfigError("long_window_fill must be extrapolate or clean_prefill")
            det = DetectionConfig(**(d.get("detection") or {}))
            safety = d.get("safety") or {}
            tz = d.get("timezone") or {}
            return SloConfig(
                services=services, exclusions=exclusions, ladder=ladder, long_window_fill=fill,
                detection=det,
                page_actions=tuple((d.get("severity") or {}).get("page_actions", ["page"])),
                human_change_hold_minutes=int(safety.get("human_change_hold_minutes", 30)),
                emergency_pattern=str(safety.get("emergency_pattern", "^EMERGENCY-")),
                display_offset_hours=float(tz.get("display_offset_hours", 6)),
                display_label=str(tz.get("display_label", "BST")),
                raw=d,
            )
        except (KeyError, TypeError) as exc:
            raise ConfigError(f"invalid SLO configuration: {exc}") from exc
