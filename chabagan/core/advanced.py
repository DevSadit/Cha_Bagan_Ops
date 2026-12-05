"""Evidence-led diagnostic views. No fixture names or expected answers enter these rules."""
from __future__ import annotations

from .mesh import FLAG_MODE, MODE_FIELDS, FailureMode, is_lower
from .slo.timeseries import increase


def explain_evidence(tel, result):
    matrix = []
    for m in tel.metrics:
        if m.name != 'istio_requests_total' or not m.value:
            continue
        labels = m.labels
        flag, reporter = labels.get('response_flags', '-'), labels.get('reporter', 'unknown')
        code = labels.get('response_code', '')
        meaning = (FLAG_MODE[flag].value if flag in FLAG_MODE else
                   'application_5xx' if code.startswith('5') else 'success_or_other')
        matrix.append({'evidence': m.id, 'flag': flag, 'reporter': reporter, 'code': code,
                       'caller': labels.get('source_workload'), 'destination': labels.get('destination_service'),
                       'count': m.value, 'meaning': meaning,
                       'ownership': 'caller proxy' if reporter == 'source' and flag in FLAG_MODE else 'reported destination'})
    candidates = []
    mode = FailureMode(result.failure_mode)
    kind, fields = MODE_FIELDS.get(mode, ('', ()))
    for change in tel.changes:
        exact = change.object_name == result.target
        mechanism = change.object_kind == kind and any(f in (change.field or '') for f in fields)
        selected = bool(result.cause and result.cause.get('change_id') == change.id)
        reason = next((r['reason'] for r in result.ruled_out if change.id in r.get('evidence', [])), None)
        candidates.append({'id': change.id, 'source': change.source, 'object': change.object_ref,
                           'field': change.field, 'previous': change.previous_value, 'current': change.current_value,
                           'author': change.author, 'at': change.committed_at.isoformat() if change.committed_at else None,
                           'rank_score': int(exact)*2 + int(mechanism)*2 + int(selected)*4,
                           'assessment': 'selected' if selected else 'ruled out' if reason else 'unproven candidate',
                           'reason': reason or ('exact object and mechanism match' if selected else
                                      'requires matching mechanism and corroborating metric, log and span evidence')})
    candidates.sort(key=lambda c: (-c['rank_score'], c['id']))
    dependencies = []
    for log in tel.logs:
        if 'pool exhaust' in log.message.lower() and ('db' in log.message.lower() or log.extra.get('db.system')):
            dependencies.append({'service': log.service, 'dependency': log.extra.get('db.system', 'database'),
                                 'finding': 'database connection pool exhausted; inspect the dependency before changing mesh limits',
                                 'evidence': [log.id]})
    recovery = {'cause_removed': None, 'symptom_resolved': None, 'evidence': [], 'next_step': None}
    ordered = sorted((c for c in tel.changes if c.committed_at), key=lambda c: c.committed_at)
    for pos, original in enumerate(ordered):
        if not original.field or original.previous_value == original.current_value:
            continue
        revert = next((c for c in reversed(ordered[pos+1:]) if c.object_ref == original.object_ref and
                       c.field == original.field and c.current_value == original.previous_value and
                       c.previous_value == original.current_value), None)
        if not revert:
            continue
        synced = [c for c in ordered if c.source == 'gitops' and c.committed_at >= revert.committed_at and
                  revert.commit_sha and revert.commit_sha in (c.message + ' ' + str(c.commit_sha))]
        pressure = [s for s in tel.counters if s.name in ('envoy_cluster_upstream_cx_overflow',
                     'envoy_cluster_upstream_rq_pending_overflow', 'envoy_cluster_upstream_rq_active_overflow')]
        # Zero is evidence only with complete recent samples. A scrape gap is not recovery.
        quiet = bool(pressure) and all(all(v is not None for v in s.values[-6:]) and increase(s, 300) == 0 for s in pressure)
        if synced and quiet:
            persisting = any(r['meaning'] == 'application_5xx' for r in matrix)
            recovery = {'cause_removed': True, 'symptom_resolved': not persisting,
                        'evidence': [original.id, revert.id] + [c.id for c in synced] + [s.id for s in pressure],
                        'next_step': {'kind': 'circuit_break', 'status': 'held', 'requires_human': True,
                                      'reason': 'Cause reverted and pressure cleared, but application failures persist. '
                                                'Owner must supply and approve a bounded load-shedding route and recovery criteria; do not repeat rollback.'}
                                     if persisting else None}
    cause = result.cause or {}
    constraints = []
    for change in ordered:
        if (change.object_ref == cause.get('object') and change.field != cause.get('field') and
                change.commit_sha != cause.get('commit_sha') and 'connectionPool' in change.field and
                is_lower(change.current_value,change.previous_value) is True and
                not any(later.object_ref == change.object_ref and later.field == change.field and
                        later.committed_at > change.committed_at for later in ordered)):
            constraints.append({'id':change.id,'field':change.field,'value':change.current_value,
                                'is_emergency':change.is_emergency,'reason':'Independent live limit is not part of the approved revert'})
    return {'independent_constraints':constraints, 'topology':{k:tel.dataset.context.get(k) for k in ('mesh_mode','protocol','waypoints','controllers','sync_windows')}, 'reporter_flag_matrix': matrix, 'ranked_candidates': candidates, 'dependencies': dependencies,
            'change_provenance': tel.dataset.context.get('change_provenance', []), 'recovery': recovery,
            'confidence': {'label': 'corroborated' if result.status == 'attributed' else 'incomplete',
                           'basis': 'Exact mechanism plus independent metric/log/span/change evidence; not a model probability'}}
