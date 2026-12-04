"""R1: the honest user-visible indicator, computable from two independent paths.

Path 1 - raw request rows.  Path 2 - labelled metric series.
Never a dashboard number: the error counter is read raw and the exclusions are applied here.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Iterable, Sequence

from ..model import MetricSeries, RequestObservation
from .exclusions import ExclusionRule


@dataclass
class RuleEffect:
    rule_id: str
    description: str
    enabled: bool
    explanation: str             # what the rule matched, e.g. "is_canary = true"
    removed: int                 # requests removed by this rule (counted independently)
    removed_errors: int
    error_rate_without_rule: float | None   # indicator recomputed with this rule switched off
    sli_without_rule: float | None
    note: str = ""


@dataclass
class Indicator:
    path: str                    # requests | metrics
    raw_total: int
    raw_errors: int
    total: int                   # user-visible requests
    errors: int                  # user-visible failures
    effects: list[RuleEffect] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    source_ids: list[str] = field(default_factory=list)   # metric series the number came from

    @property
    def error_rate(self) -> float:
        return self.errors / self.total if self.total else 0.0

    @property
    def sli(self) -> float:
        return 1.0 - self.error_rate

    @property
    def raw_error_rate(self) -> float:
        return self.raw_errors / self.raw_total if self.raw_total else 0.0

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(error_rate=self.error_rate, sli=self.sli, raw_error_rate=self.raw_error_rate)
        return d


def _is_error(r: RequestObservation) -> bool:
    return r.outcome != "success"


def indicator_from_requests(rows: Sequence[RequestObservation], rules: list[ExclusionRule]) -> Indicator:
    masks = {rule.id: [rule.spec.is_satisfied_by(r) for r in rows] for rule in rules}
    errors = [_is_error(r) for r in rows]
    enabled = [rule for rule in rules if rule.enabled]

    def measure(active: Iterable[ExclusionRule]) -> tuple[int, int]:
        active_masks = [masks[a.id] for a in active]
        total = errs = 0
        for i, is_err in enumerate(errors):
            if any(m[i] for m in active_masks):
                continue
            total += 1
            errs += is_err
        return total, errs

    total, errs = measure(enabled)
    effects = []
    for rule in rules:
        m = masks[rule.id]
        removed = sum(m)
        removed_err = sum(1 for i, hit in enumerate(m) if hit and errors[i])
        if rule.enabled:
            t, e = measure(a for a in enabled if a.id != rule.id)
        else:
            t, e = total, errs
        effects.append(RuleEffect(
            rule_id=rule.id, description=rule.description, enabled=rule.enabled,
            explanation=rule.explain(), removed=removed if rule.enabled else 0, removed_errors=removed_err if rule.enabled else 0,
            error_rate_without_rule=(e / t if t else None), sli_without_rule=(1 - e / t if t else None),
            note="" if rule.enabled else f"disabled in configuration; would remove {removed}",
        ))
    ind = Indicator("requests", len(rows), sum(errors), total, errs, effects)
    overlap = sum(1 for i in range(len(rows)) if sum(masks[r.id][i] for r in enabled) > 1)
    if overlap:
        ind.notes.append(f"{overlap} requests matched more than one rule; each is removed once")
    return ind


# ---------------------------------------------------------------- metric path

def _base(series: list[MetricSeries], name: str, service: str, source: str) -> list[MetricSeries]:
    return [s for s in series if s.name == name and s.labels.get("service") == service
            and s.labels.get("source", source) == source]


def _aggregate(series: list[MetricSeries]) -> tuple[float, list[str]]:
    """The unlabelled aggregate if present, otherwise the sum of its breakdowns."""
    if not series:
        return 0.0, []
    min_labels = min(len(s.labels) for s in series)
    plain = [s for s in series if len(s.labels) == min_labels]
    if len(plain) == 1 and len(series) > 1 and min_labels < max(len(s.labels) for s in series):
        return plain[0].value, [plain[0].id]
    return sum(s.value for s in series), [s.id for s in series]


def _matching(series: list[MetricSeries], labels: dict) -> list[MetricSeries]:
    return [s for s in series if all(str(s.labels.get(k)) == str(v) for k, v in labels.items())]


def indicator_from_metrics(series: list[MetricSeries], rules: list[ExclusionRule], service: str,
                           measured_at: str) -> Indicator | None:
    totals = _base(series, "http_requests_total", service, measured_at)
    errs = _base(series, "http_requests_errors_total", service, measured_at)
    if not totals:
        return None
    raw_total, ids_t = _aggregate(totals)
    raw_err, ids_e = _aggregate(errs)

    removal: dict[str, tuple[float, float, str]] = {}
    for rule in rules:
        m = rule.metric or {}
        if "subtract_labels" in m:
            lab = m["subtract_labels"]
            t_hits, e_hits = _matching(totals, lab), _matching(errs, lab)
            removed_e = sum(s.value for s in e_hits)
            # a request with e.g. status=429 is by definition a failure: when no total series
            # carries the label, the failing series is also the population removed
            removed_t = sum(s.value for s in t_hits) if t_hits else removed_e
            ids = ", ".join(s.id for s in t_hits + e_hits) or "no matching series"
            removal[rule.id] = (removed_t, removed_e, f"series with {lab}: {ids}")
        elif "counter" in m:
            hits = [s for s in series if s.name == m["counter"]]
            val = sum(s.value for s in hits)
            removal[rule.id] = (0.0, 0.0, f"{m['counter']} = {val:,.0f} ({', '.join(s.id for s in hits) or 'absent'}); "
                                          "edge counters already count each user request once")
        else:
            removal[rule.id] = (0.0, 0.0, "rule has no metric mapping")

    def measure(active_ids: set[str]) -> tuple[float, float]:
        t, e = raw_total, raw_err
        for rid in active_ids:
            rt, re_, _ = removal[rid]
            t -= rt
            e -= re_
        return t, e

    enabled_ids = {r.id for r in rules if r.enabled}
    total, err = measure(enabled_ids)
    effects = []
    for rule in rules:
        rt, re_, note = removal[rule.id]
        t, e = measure(enabled_ids - {rule.id}) if rule.enabled else (total, err)
        counter_val = None
        if "counter" in (rule.metric or {}):
            counter_val = int(sum(s.value for s in series if s.name == rule.metric["counter"]))
        effects.append(RuleEffect(
            rule_id=rule.id, description=rule.description, enabled=rule.enabled, explanation=str(rule.metric),
            removed=int(counter_val if counter_val is not None else rt) if rule.enabled else 0,
            removed_errors=int(re_) if rule.enabled else 0,
            error_rate_without_rule=(e / t if t else None), sli_without_rule=(1 - e / t if t else None), note=note,
        ))
    return Indicator("metrics", int(raw_total), int(raw_err), int(total), int(err), effects,
                     source_ids=ids_t + ids_e)
