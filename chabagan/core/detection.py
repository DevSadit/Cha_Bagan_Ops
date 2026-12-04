"""Replay detection. Loading a fixture creates nothing; replaying it streams the request rows
through the detector on the replay clock, and an incident exists only if the detector fires."""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import asdict, dataclass, field
from typing import Sequence

from .config import SloConfig
from .model import MetricSeries, RequestObservation
from .slo.exclusions import ExclusionRule


@dataclass
class Tick:
    offset_s: int
    requests_seen: int
    user_visible_errors: int
    user_visible_total: int
    user_visible_burn: float | None
    raw_error_rate: float
    triggers: list[str]


@dataclass
class DetectionResult:
    detected: bool
    detected_at_offset: int | None
    reasons: list[str] = field(default_factory=list)
    ticks: list[Tick] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class RowWindow:
    """Fast window statistics over rows sorted by offset (user-visible after exclusions)."""

    def __init__(self, rows: Sequence[RequestObservation], rules: list[ExclusionRule]):
        enabled = [r for r in rules if r.enabled]
        self.rows = sorted(rows, key=lambda r: r.offset_s)
        self.offsets = [r.offset_s for r in self.rows]
        self.kept = [not any(rule.spec.is_satisfied_by(r) for rule in enabled) for r in self.rows]
        self.err = [r.outcome != "success" for r in self.rows]
        self.cum_t, self.cum_e = [0], [0]
        for k, e in zip(self.kept, self.err):
            self.cum_t.append(self.cum_t[-1] + k)
            self.cum_e.append(self.cum_e[-1] + (k and e))

    def stats(self, start_s: float, end_s: float) -> tuple[int, int]:
        lo, hi = bisect_left(self.offsets, start_s), bisect_left(self.offsets, end_s)
        return self.cum_e[hi] - self.cum_e[lo], self.cum_t[hi] - self.cum_t[lo]

    def first_error_offset(self) -> int | None:
        for r, k in zip(self.rows, self.kept):
            if k and r.outcome != "success":
                return r.offset_s
        return None


def _health_triggers(metrics: list[MetricSeries]) -> list[str]:
    out = []
    for m in metrics:
        if m.name == "kube_pod_status_ready" and m.value == 0:
            out.append(f"pod {m.labels.get('pod')} not ready ({m.id})")
        elif m.name == "kube_deployment_status_replicas_ready" and m.value == 0:
            out.append(f"deployment {m.labels.get('deployment')} has no ready replicas ({m.id})")
        elif m.name == "up" and m.value == 0:
            out.append(f"scrape target {m.labels.get('job')} down ({m.id})")
    return out


def replay_detect(rows: Sequence[RequestObservation], metrics: list[MetricSeries], rules: list[ExclusionRule],
                  cfg: SloConfig, objective: float, window_seconds: float) -> DetectionResult:
    det = cfg.detection
    allowed = 1 - objective
    win = RowWindow(rows, rules)
    enabled = [r for r in rules if r.enabled]
    res = DetectionResult(False, None)
    step = max(1, det.evaluate_every_seconds)
    t = step
    while True:
        end = min(t, window_seconds)
        seen = bisect_left(win.offsets, end)
        e, n = win.stats(0, end)
        burn = (e / n) / allowed if n >= det.min_requests_for_burn and n else None
        raw_err = sum(win.err[:seen]) / seen if seen else 0.0
        triggers = []
        if burn is not None and burn >= det.min_user_visible_burn:
            triggers.append(f"user-visible burn {burn:.1f}x >= {det.min_user_visible_burn}x over the last {end:.0f} s")
        seen_rows = win.rows[:seen]
        for rule in enabled:
            hit = [r for r in seen_rows if rule.spec.is_satisfied_by(r)]
            if not hit:
                continue
            fail = sum(r.outcome != "success" for r in hit) / len(hit)
            if rule.id != "retried-attempt" and fail >= det.excluded_subset_failure_rate and len(hit) >= 50:
                triggers.append(f"excluded subset '{rule.id}' failing at {fail:.0%} ({len(hit)} requests)")
            if rule.metric.get("subtract_labels", {}).get("status") == "429" and seen and len(hit) / seen >= det.shed_rate:
                triggers.append(f"mesh shedding {len(hit) / seen:.0%} of edge requests")
        if end >= window_seconds:
            triggers += _health_triggers(metrics)   # metric series are window aggregates: evaluated when the window closes
        res.ticks.append(Tick(int(end), seen, e, n, burn, raw_err, triggers))
        if triggers and not res.detected:
            res.detected, res.detected_at_offset, res.reasons = True, int(end), triggers
        if end >= window_seconds:
            break
        t += step
    return res


def metric_detect(indicator, metrics: list[MetricSeries], cfg: SloConfig, objective: float,
                  window_seconds: float) -> DetectionResult:
    """Detection for metric-only datasets: the counters are evaluated when the replayed window closes."""
    det = cfg.detection
    allowed = 1 - objective
    n, e = indicator.total, indicator.errors
    burn = (e / n) / allowed if n >= det.min_requests_for_burn and n else None
    triggers = []
    if burn is not None and burn >= det.min_user_visible_burn:
        triggers.append(f"user-visible burn {burn:.1f}x >= {det.min_user_visible_burn}x over the last {window_seconds:.0f} s "
                        "(metric path)")
    triggers += _health_triggers(metrics)
    tick = Tick(int(window_seconds), int(n), int(e), int(n), burn, indicator.raw_error_rate, triggers)
    return DetectionResult(bool(triggers), int(window_seconds) if triggers else None, triggers, [tick])
