"""R8: counter-reset aware, gap-aware SLOs computed from retained samples, never scenario IDs."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from ..model import CounterSeries
from .burn import evaluate_ladder


def deltas(series: CounterSeries) -> list[float | None]:
    return [None if a is None or b is None else (b-a if b >= a else b)
            for a, b in zip(series.values, series.values[1:])]


def increase(series: CounterSeries, seconds: float) -> float:
    points = max(1, int(seconds / series.step_seconds))
    return sum(v for v in deltas(series)[-points:] if v is not None)


@dataclass
class HistoryEvaluation:
    burn: object
    details: dict


def evaluate_history(series: list[CounterSeries], service: str, cfg, include_proxy_errors=True) -> HistoryEvaluation | None:
    if not series or not any(s.kind == "counter" for s in series):
        return None
    slo = cfg.slo_for(service)
    settings = cfg.raw.get('advanced_slo', {})
    min_coverage = float(settings.get('minimum_coverage', .99))
    if any(s.step_seconds <= 0 or len(s.values) < 2 for s in series):
        raise ValueError('SLO history requires at least two samples and a positive step')
    if len({(s.start,s.step_seconds,len(s.values)) for s in series}) != 1:
        raise ValueError('SLO history must use aligned timestamps and sample counts')
    step = series[0].step_seconds
    count = min(len(s.values) - 1 for s in series if s.kind == 'counter')
    duration = count * step
    cache = {s.id: deltas(s) for s in series if s.kind == 'counter'}

    def amount(s, seconds):
        return sum(v for v in cache[s.id][-max(1, int(seconds / s.step_seconds)):] if v is not None)

    def excluded(s):
        labels = s.labels
        return any(rule.enabled and (
            (rule.match.get('is_canary') and labels.get('rollout') == 'canary') or
            (rule.match.get('mesh_rejected') and (labels.get('response_code') == '429' or labels.get('response_flags') == 'RL')) or
            (rule.match.get('attempt_number_gt') and int(labels.get('attempt_number', '1')) > rule.match['attempt_number_gt']))
                   for rule in cfg.exclusions)

    edge, errors = [], []
    for s in series:
        labels = s.labels
        if s.name != 'istio_requests_total' or 'pod' in labels or 'route' in labels or excluded(s):
            continue
        code = labels.get('response_code', '')
        destination = labels.get('reporter') == 'destination' and labels.get('destination_service') == service
        proxy_error = include_proxy_errors and labels.get('reporter') == 'source' and labels.get('source_workload') == service and code.startswith('5')
        if destination or proxy_error:
            edge.append(s)
            if code.startswith('5'):
                errors.append(s)
    if not edge:
        return None

    def occurrence_stats(seconds):
        return sum(amount(s, seconds) for s in errors), sum(amount(s, seconds) for s in edge)

    def stats(seconds):
        if slo.budgeting_method != 'timeslices':
            return occurrence_stats(seconds)
        valid = failed = 0
        for idx in range(-min(count, max(1, int(seconds/step))), 0):
            if any(cache[s.id][idx] is None for s in edge):
                continue
            total = sum(cache[s.id][idx] for s in edge)
            if total >= cfg.detection.min_requests_for_burn:
                valid += 1
                failed += sum(cache[s.id][idx] for s in errors)/total > slo.allowed_error_rate
        return failed, valid

    def coverage(seconds):
        points = min(count, max(1, int(seconds/step)))
        return sum(all(cache[s.id][idx] is not None for s in edge) for idx in range(-points, 0)) / points

    burn = evaluate_ladder(stats, duration, slo.objective, cfg)
    for tier in burn.tiers:
        conf = next(t for t in cfg.ladder if t.tier == tier.tier)
        total = occurrence_stats(conf.short_s)[1]
        covered = min(coverage(conf.short_s), coverage(conf.long_s))
        if covered < min_coverage or total < cfg.detection.min_requests_for_burn:
            tier.evaluable = tier.firing = False
            tier.reason = (f'no-data / low-traffic guard: coverage {covered:.1%}, {total:g} requests in {tier.short}; '
                           f'requires {min_coverage:.1%} and {cfg.detection.min_requests_for_burn} requests')
    # Preserve the useful current-window reading next to genuine long-window calculations.
    current_e, current_t = stats(300)
    burn.single_window = {'window': '5m', 'errors': current_e, 'total': current_t,
                         'error_rate': current_e/current_t if current_t else None,
                         'burn': current_e/current_t/slo.allowed_error_rate if current_t else None}
    missing = [idx for idx in range(count) if any(cache[s.id][idx] is None for s in edge)]
    intervals = []
    for idx in missing:
        if intervals and intervals[-1]['last_index'] == idx-1:
            intervals[-1]['last_index'] = idx
            intervals[-1]['cleared_at'] = (series[0].start + timedelta(seconds=(idx+2)*step)).isoformat()
        else:
            intervals.append({'first_index': idx, 'last_index': idx,
                              'fired_at': (series[0].start + timedelta(seconds=(idx+1)*step)).isoformat(),
                              'cleared_at': (series[0].start + timedelta(seconds=(idx+2)*step)).isoformat()})
    for gap in intervals:
        if gap['last_index'] == count-1:
            gap['cleared_at'] = None
    resets = [{'id': s.id, 'at': (s.start + timedelta(seconds=idx*s.step_seconds)).isoformat()}
              for s in series if s.kind == 'counter' for idx, (a, b) in enumerate(zip(s.values, s.values[1:]), 1)
              if a is not None and b is not None and b < a]
    merchant = []
    for name in sorted({s.labels['merchant'] for s in series if 'merchant' in s.labels}):
        own = [s for s in series if s.name == 'payments_requests_total' and s.labels.get('merchant') == name]
        total = sum(amount(s, 300) for s in own)
        failed = sum(amount(s, 300) for s in own if s.labels.get('outcome') == 'error')
        minimum = int(settings.get('merchant_min_requests', 5))
        merchant.append({'merchant': name, 'errors': failed, 'total': total, 'error_rate': failed/total if total else None,
                         'low_traffic': total < minimum, 'firing': total >= minimum and failed/total > slo.allowed_error_rate})
    latency = []
    threshold = float(settings.get('latency_threshold_ms', 300))
    objective = float(settings.get('latency_objective', .99))
    for route in sorted({s.labels.get('route', '') for s in series if s.name.endswith('_milliseconds_bucket')}):
        buckets = [s for s in series if s.name.endswith('_milliseconds_bucket') and s.labels.get('route', '') == route
                   and s.labels.get('destination_service') == service]
        total_series = next((s for s in buckets if s.labels.get('le') == '+Inf'), None)
        good_series = next((s for s in buckets if float(s.labels.get('le', 'inf')) == threshold), None)
        if not total_series or not good_series:
            continue
        total, good = amount(total_series, 300), amount(good_series, 300)
        rate = good/total if total else None
        latency.append({'route': route, 'threshold_ms': threshold, 'objective': objective, 'good': good, 'total': total,
                        'sli': rate, 'firing': total >= cfg.detection.min_requests_for_burn and rate < objective,
                        'evidence': [good_series.id, total_series.id]})
    valid, good_slices = 0, 0
    for idx in range(count):
        if any(cache[s.id][idx] is None for s in edge):
            continue
        total = sum(cache[s.id][idx] for s in edge)
        if total < cfg.detection.min_requests_for_burn:
            continue
        valid += 1
        good_slices += sum(cache[s.id][idx] for s in errors)/total <= slo.allowed_error_rate
    all_e, all_t = occurrence_stats(duration)
    from .budget import budget_usage
    budget_errors, budget_total = (valid-good_slices,valid) if slo.budgeting_method == 'timeslices' else (all_e,all_t)
    historical_budget = budget_usage(slo,budget_errors,budget_total,duration).to_dict()
    details = {'historical_budget':historical_budget, 'observed_seconds': duration, 'sample_step_seconds': step, 'coverage': coverage(duration),
               'no_data': coverage(300) < min_coverage, 'gaps': intervals, 'counter_resets': resets,
               'merchant_slis': merchant, 'latency_slis': latency,
               'occurrences': {'sli': 1-all_e/all_t if all_t else None, 'errors': all_e, 'total': all_t},
               'timeslices': {'sli': good_slices/valid if valid else None, 'good': good_slices, 'evaluated': valid,
                              'unknown_or_low_traffic': count-valid}, 'selected_method': slo.budgeting_method,
               'edge_derivation': 'destination aggregate plus source proxy 5xx (fixture convention)' if include_proxy_errors else 'destination edge only; source errors are not counted twice'}
    return HistoryEvaluation(burn, details)
