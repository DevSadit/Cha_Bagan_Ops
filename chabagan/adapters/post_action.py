"""Conservative fixture response model, separate from the verification decision.

No capacity curve is supplied: only exact restoration of all affected fields demonstrates
cause removal. The model retains unexplained errors and excluded populations in persisted
new-window observations. These are simulated measurements, never live telemetry.
"""
from collections import Counter
from dataclasses import asdict, replace
import hashlib
import json

from ..core.slo.exclusions import build_rules
from ..core.slo.indicator import indicator_from_metrics, indicator_from_requests
from ..core.timeutil import parse_ts, to_iso


def sample(cluster, incident, requests, metrics, cfg):
    scope, service = incident['dataset_id'], incident['service']
    effects = [e for e in cluster.effects() if e['target'].startswith(scope + '::')]
    identity = hashlib.sha256(json.dumps([incident['id'], [e['idempotency_key'] for e in effects]], sort_keys=True).encode()).hexdigest()[:24]
    oid = 'OBS-' + identity
    with cluster._conn() as conn:
        old = conn.execute('SELECT data_json FROM cluster_observations WHERE id=?', (oid,)).fetchone()
    if old:
        return json.loads(old['data_json'])
    cause = (incident.get('attribution') or {}).get('cause') or {}
    target = cause.get('object')
    fields = [cause] + list(cause.get('related_changes') or [])
    removed = bool(target and cause.get('field'))
    checks = []
    for field in fields:
        live = cluster.live_value(target, field.get('field'), scope) if target else None
        good = live is not None and str(live) == str(field.get('previous_value'))
        removed = removed and good
        checks.append(f"{target} {field.get('field')}: live={live}, known-good={field.get('previous_value')}; restored={good}")
    executed = (incident.get('remediation') or {}).get('executed') or []
    if cause.get('object_kind') == 'Pod':
        removed = any(a['target'] == target and a['kind'] in ('refresh', 'quarantine')
                      and not (a.get('result') or {}).get('reverted_by') for a in executed)
    mode = (incident.get('attribution') or {}).get('failure_mode')
    if mode == 'canary_failure':
        removed = removed or cluster.live_value(target, 'subsets[canary].trafficWeight', scope) == '0%'
    rules = build_rules(cfg.exclusions)
    rows = [r for r in requests if r.service == service]
    slo = cfg.slo_for(service)
    baseline = indicator_from_requests(rows, rules) if rows else indicator_from_metrics(metrics, rules, service, slo.measured_at)
    errors = baseline.errors if baseline else 0
    counters = [s.get('count') or 0 for s in (incident.get('attribution') or {}).get('signals') or []
                if s.get('mode') == mode and s.get('role') == 'cause-counter']
    explained = min(errors, int(max(counters))) if counters else errors
    visible_mechanisms = {'pool_overflow', 'host_ejection', 'upstream_down', 'deadline_exceeded',
                          'connection_termination', 'pod_crash'}
    if mode not in visible_mechanisms:
        explained = 0  # Excluded populations and unsupported causes cannot repair unrelated server failures.
    allowance = explained if removed else 0
    constraints = (incident.get('advanced_analysis') or {}).get('independent_constraints', [])
    if constraints:
        allowance = 0
        checks.append('Other independently changed pool limits remain active; recovery cannot be inferred from reverting only this field.')
    start = parse_ts(incident['window']['end'])
    end = start + (start - parse_ts(incident['window']['start']))
    obs = dict(id=oid, service=service, start=to_iso(start), end=to_iso(end), cause_removed=removed,
               explained_errors=explained, checks=checks, simulated=True,
               model='Exact known-good restoration; fixed workload; retain failures not explained by the mechanism.',
               action_keys=[e['idempotency_key'] for e in effects])
    if rows:
        buckets = Counter()
        for row in rows:
            excluded = any(rule.enabled and rule.spec.is_satisfied_by(row) for rule in rules)
            outcome = row.outcome
            if allowance and not excluded and outcome != 'success':
                outcome = 'success'
                allowance -= 1
            data = asdict(replace(row, id=oid, timestamp=start, offset_s=0, outcome=outcome))
            data['timestamp'] = to_iso(start)
            buckets[json.dumps(data, sort_keys=True)] += 1
        obs.update(path='requests', buckets=[dict(row=json.loads(row), count=n) for row, n in buckets.items()])
    else:
        post = []
        for metric in metrics:
            value = metric.value
            if metric.name == 'http_requests_errors_total' and metric.labels.get('service') == service:
                excluded = any(all(str(metric.labels.get(k)) == str(v) for k, v in (rule.metric or {}).get('subtract_labels', {}).items())
                               for rule in rules if rule.enabled and (rule.metric or {}).get('subtract_labels'))
                if not excluded:
                    value = max(0, value - allowance)
            post.append(asdict(replace(metric, id=oid + ':' + metric.id, window_start=start, window_end=end, value=value)))
        obs.update(path='metrics', metrics=post)
    encoded = json.dumps(obs, default=str)
    with cluster._conn() as conn:
        conn.execute('INSERT OR IGNORE INTO cluster_observations VALUES (?,?)', (oid, encoded))
        return json.loads(conn.execute('SELECT data_json FROM cluster_observations WHERE id=?', (oid,)).fetchone()['data_json'])
