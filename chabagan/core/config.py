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
    automation_principals: tuple[str, ...] = ()
    sync_windows: tuple[dict, ...] = ()
    auto_blast_radius: tuple[str, ...] = ("route", "replica", "subset")
    recovered_at_or_below_burn: float = 1.0
    max_failed_remediations: int = 1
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
            ver = d.get("verification") or {}
            return SloConfig(
                services=services, exclusions=exclusions, ladder=ladder, long_window_fill=fill,
                detection=det,
                page_actions=tuple((d.get("severity") or {}).get("page_actions", ["page"])),
                human_change_hold_minutes=int(safety.get("human_change_hold_minutes", 30)),
                emergency_pattern=str(safety.get("emergency_pattern", "^EMERGENCY-")),
                display_offset_hours=float(tz.get("display_offset_hours", 6)),
                display_label=str(tz.get("display_label", "BST")),
                automation_principals=tuple(str(x) for x in safety.get("automation_principals") or ()),
                sync_windows=tuple(dict(x) for x in safety.get("sync_windows") or ()),
                auto_blast_radius=tuple(safety.get("auto_blast_radius") or ("route", "replica", "subset")),
                recovered_at_or_below_burn=float(ver.get("recovered_at_or_below_burn", 1.0)),
                max_failed_remediations=int(ver.get("max_failed_remediations", 1)),
                raw=d,
            )
        except (KeyError, TypeError) as exc:
            raise ConfigError(f"invalid SLO configuration: {exc}") from exc


LEVELS = ("L0", "L1", "L2", "L3")


@dataclass(frozen=True)
class AgentConfig:
    """Typed view of config/agent.yaml (autonomy, tools, budgets, approvals). Budgets stay configurable."""
    default_level: str = "L1"
    per_action: dict[str, str] = field(default_factory=dict)
    kill_switch_default: bool = False
    tools: dict[str, tuple[str, ...]] = field(default_factory=dict)
    max_agent_steps: int = 12
    max_tool_calls: int = 30
    max_tokens: int = 60000
    max_wall_clock_seconds: float = 300
    max_identical_plans: int = 2
    max_actions_per_hour: int = 3
    approval_timeout_minutes: float = 10
    approval_roles: dict[str, tuple[str, ...]] = field(default_factory=dict)
    step_delay_seconds: float = 0.0

    def level_for(self, kind: str) -> str:
        return self.per_action.get(kind, self.default_level)

    def approvers_for(self, kind: str) -> tuple[str, ...]:
        return self.approval_roles.get(kind) or self.approval_roles.get("default") or ("sre", "platform_engineer")

    @property
    def allowed_tools(self) -> set[str]:
        return {t for group in self.tools.values() for t in group}

    @property
    def write_tools(self) -> set[str]:
        return set(self.tools.get("write", ()))

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "AgentConfig":
        au, b, ap = d.get("autonomy") or {}, d.get("budgets") or {}, d.get("approvals") or {}
        per = {k: str(v) for k, v in (au.get("per_action") or {}).items()}
        for k, v in list(per.items()) + [("default", str(au.get("default", "L1")))]:
            if v not in LEVELS:
                raise ConfigError(f"autonomy level for {k} must be one of {LEVELS}, got {v}")
        return AgentConfig(
            default_level=str(au.get("default", "L1")), per_action=per, kill_switch_default=bool(au.get("kill_switch", False)),
            tools={k: tuple(v or ()) for k, v in (d.get("tools") or {}).items()},
            max_agent_steps=int(b.get("max_agent_steps", 12)), max_tool_calls=int(b.get("max_tool_calls", 30)),
            max_tokens=int(b.get("max_tokens", 60000)), max_wall_clock_seconds=float(b.get("max_wall_clock_seconds", 300)),
            max_identical_plans=int(b.get("max_identical_plans", 2)), max_actions_per_hour=int(b.get("max_actions_per_hour", 3)),
            approval_timeout_minutes=float(ap.get("timeout_minutes", 10)),
            approval_roles={k: tuple(v) for k, v in (ap.get("roles") or {}).items()},
            step_delay_seconds=float((d.get("agent") or {}).get("step_delay_seconds", 0.0)))
