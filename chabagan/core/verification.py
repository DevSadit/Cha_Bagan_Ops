"""Verify a persisted post-action observation through the same SLI evaluator as detection."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from .config import SloConfig
from .model import MetricSeries, RequestObservation
from .slo.exclusions import build_rules
from .slo.indicator import indicator_from_metrics, indicator_from_requests
from .timeutil import parse_ts


def observation_indicator(observation: dict, cfg: SloConfig):
    rules = build_rules(cfg.exclusions)
    if observation['path'] == 'requests':
        rows = []
        for bucket in observation['buckets']:
            data = dict(bucket['row'])
            data['timestamp'] = parse_ts(data['timestamp'])
            rows.extend([RequestObservation(**data)] * bucket['count'])
        return indicator_from_requests(rows, rules)
    metrics = [MetricSeries(**(m | {'window_start': parse_ts(m['window_start']),
                                  'window_end': parse_ts(m['window_end'])})) for m in observation['metrics']]
    slo = cfg.slo_for(observation['service'])
    return indicator_from_metrics(metrics, rules, slo.service, slo.measured_at)


@dataclass
class VerificationResult:
    recovered: bool
    cause_removed: bool
    symptom_resolved: bool
    before: dict
    after: dict
    target_burn: float
    explained_errors: int
    unexplained_errors: int
    reason: str
    simulated: bool
    checks: list[str]

    def to_dict(self):
        return asdict(self)


def verify(incident: dict, observation: dict, cfg: SloConfig) -> VerificationResult:
    ind = observation_indicator(observation, cfg)
    allowed = 1 - incident['objective']

    def window(errors, total):
        rate = errors / total if total else 0
        return dict(errors=errors, total=total, error_rate=rate, burn=rate / allowed)

    before = window(incident['indicator']['errors'], incident['indicator']['total'])
    after = window(ind.errors, ind.total) if ind else window(0, 0)
    removed = observation['cause_removed']
    resolved = bool(ind and ind.total) and after['burn'] <= cfg.recovered_at_or_below_burn + 1e-9
    observed = (parse_ts(observation['end']) - parse_ts(observation['start'])).total_seconds()
    hold = float(cfg.raw.get('verification', {}).get('hold_seconds', 300))
    held = observed >= hold
    recovered = removed and resolved and held
    observation['checks'].append(f'Recovery observation covers {observed:g}s; required hold {hold:g}s; satisfied={held}')
    if recovered:
        reason = f"indicator recovered: {before['error_rate']:.2%} -> {after['error_rate']:.2%} in stored observation {observation['id']}"
    elif removed and resolved and not held:
        reason = f'Recovery hold incomplete: observed {observed:g}s of required {hold:g}s'
    elif removed:
        reason = f"cause removed, symptom persists: {after['errors']} failures in the post-action window"
    else:
        reason = 'indicator did not recover: the known-good configuration has not been restored or verified'
    return VerificationResult(recovered, removed, resolved, before, after, cfg.recovered_at_or_below_burn,
                              observation['explained_errors'], after['errors'], reason, True, observation['checks'])
