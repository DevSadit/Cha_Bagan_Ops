"""Operator-reviewed outcomes, transparent calibration and evidence-constrained reuse."""
from __future__ import annotations

from .events import event


def signature(incident):
    attr = incident.get('attribution') or {}
    return (incident['service'], attr.get('failure_mode'), attr.get('target'))


def lessons(store, incident):
    matches = []
    for summary in store.list_incidents():
        row = store.get_incident(summary['id'])
        review = row.get('learning')
        if row['id'] != incident['id'] and review and signature(row) == signature(incident):
            matches.append({'incident': row['id'], 'label': review['label'], 'lesson': review['lesson'],
                            'actor': review['actor'], 'source': 'operator review; verify against current evidence'})
    return matches[-10:]


def record(service, iid, label, lesson, actor, role):
    service._check_actor(actor, role)
    if label not in ('correct', 'incorrect', 'insufficient') or not lesson.strip():
        raise service.Invalid('Choose correct, incorrect or insufficient and provide a lesson')
    inc = service.incident(iid)
    before = inc.get('learning')
    inc['learning'] = {'label': label, 'lesson': lesson, 'actor': actor, 'role': role,
                       'at': service.audit_clock.now().isoformat(), 'source': 'operator-reviewed label'}
    service.store.commit(service._strip(inc), [event('learning_recorded', iid, actor, role,
                         service.audit_clock.now(), lesson, before=before, after=inc['learning'])])
    return service.incident(iid)


def calibration(store):
    groups = {}
    for summary in store.list_incidents():
        inc = store.get_incident(summary['id'])
        review = inc.get('learning')
        if not review:
            continue
        label = (inc.get('advanced_analysis') or {}).get('confidence', {}).get('label', 'unrated')
        group = groups.setdefault(label, {'correct': 0, 'incorrect': 0, 'insufficient': 0})
        group[review['label']] += 1
    return {'source': 'Operator labels, not organizer ground truth', 'groups': groups,
            'note': 'Counts only. Small or unrepresentative review sets cannot establish calibrated probabilities.'}


def postmortem(inc):
    return {'incident': inc['id'], 'status': inc['status'], 'impact': inc.get('indicator'),
            'cause': inc.get('attribution'), 'recovery': inc.get('verification'), 'closure': inc.get('closure'),
            'timeline': [{k: e.get(k) for k in ('timestamp', 'event_type', 'actor', 'note')}
                         for e in inc.get('history', []) if e['event_type'] != 'projection_checkpoint'],
            'actions': (inc.get('plan') or {}).get('actions', []), 'lesson': inc.get('learning'),
            'limitations': (inc.get('narrative') or {}).get('unknowns', [])}
