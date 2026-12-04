"""Isolated review probes. No application source or demo data is modified."""
import json
import os
import sys
import threading
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ['AGENT_STEP_DELAY_SECONDS'] = '0'
from chabagan.bootstrap import build
from chabagan.core.agent import AgentLoop
from chabagan.core.ports import ReasoningMeta

RESULTS = []

def app(name, default=False):
    if default:
        os.environ.pop('REASONING_ADAPTER', None)
    else:
        os.environ['REASONING_ADAPTER'] = 'rules'
    return build(db_path=str(ROOT / 'tmp/cp2-review' / (name + '-' + uuid4().hex + '.db')))

def incident(a, scenario='A', reading='part1', plan=True):
    s = a.service
    ds = s.load_fixture(scenario, reading)
    iid = s.replay(ds.id)['incident_id']
    i = s.incident(iid)
    if plan:
        s.decide_attribution(iid, 'confirm', 'reviewer', 'sre', 'Review probe')
        i = s.create_plan(iid, 'reviewer', 'sre')
    return i

def approve(a, i, index=0):
    x = i['plan']['actions'][index]
    return a.service.decide_approval(i['id'], i['plan']['id'], x['id'], 'approve', 'reviewer', 'platform_engineer', 'Review probe')

def execute(a, i, role='platform_engineer', index=0):
    x = i['plan']['actions'][index]
    return a.service.execute(i['id'], i['plan']['id'], x['id'], 'reviewer' if role != 'agent' else 'auto-agent', role, x['idempotency_key'])

def record(name, fn):
    try:
        out = fn()
    except Exception as e:
        out = {'probe_error': type(e).__name__, 'detail': str(e)}
    row = {'probe': name, 'result': out}
    RESULTS.append(row)
    print(json.dumps(row), flush=True)

def default_model():
    a = app('default-model', True)
    i = incident(a, plan=False)
    return {'adapters': a.adapters, 'review_flags': i['review_flags'], 'status': i['status'],
            'ai_events': [e['note'] for e in i['history'] if e['event_type'] == 'ai_processing']}

def l2_approved():
    a = app('l2')
    i = approve(a, incident(a, 'B', 'corrected'))
    a.runner.start(i['id'], 'rules', background=False)
    after = a.service.incident(i['id'])
    try:
        direct = execute(a, after, 'agent')
    except Exception as e:
        direct = {'error': getattr(e, 'code', type(e).__name__), 'message': str(e), 'detail': getattr(e, 'detail', '')}
    return {'status': after['status'], 'action_status': after['plan']['actions'][0]['status'],
            'effects': len(a.service.remediation.effects()), 'direct_agent_execute': direct,
            'last_agent_step': [e['data']['result'] for e in after['history'] if e['event_type'] == 'agent_step'][-1]}

def l0_plans():
    a = app('l0')
    i = incident(a, 'E', plan=False)
    s = a.service
    s.decide_attribution(i['id'], 'confirm', 'reviewer', 'sre', 'Review probe')
    s.set_autonomy(i['id'], 'L0', 'reviewer', 'sre', 'Observe only')
    a.runner.start(i['id'], 'rules', background=False)
    after = s.incident(i['id'])
    return {'status': after['status'], 'has_plan': bool(after.get('plan')),
            'tool_calls': [e['data']['tool'] for e in after['history'] if e['event_type'] == 'agent_step']}

def exhausted_before_plan():
    a = app('budget-before-plan')
    i = incident(a, 'E', plan=False)
    cfg = replace(a.service.agent_cfg, max_agent_steps=2)
    a.service._agent_config = lambda: cfg
    a.runner.start(i['id'], 'rules', background=False)
    after = a.service.incident(i['id'])
    return {'status': after['status'], 'escalation': after.get('escalation'),
            'last_step': [e['data']['result'] for e in after['history'] if e['event_type'] == 'agent_step'][-1]}

def unknown_incident_output():
    a = app('unknown-id')
    i = incident(a, 'E')
    x = i['plan']['actions'][0]
    class WrongIdModel:
        def next_step(self, facts):
            return json.dumps({'action': x['kind'], 'ladder_level': x['ladder_level'], 'target': x['target'],
                               'field': x['field'], 'to_value': x['to_value'], 'incident_id': 'INC-NONEXISTENT',
                               'evidence': x['evidence']}), ReasoningMeta('review-probe')
    loop = AgentLoop(a.service, WrongIdModel(), 'REVIEW-WRONG-ID', sleep=lambda _: None)
    loop.run(i['id'])
    return {'status': a.service.incident(i['id'])['status'], 'effects': len(a.service.remediation.effects()),
            'guardrails': [g.__dict__ for step in loop.steps for g in step.guardrails if 'incident' in g.reason]}

def stale_approval():
    a = app('approval-planning')
    i = incident(a, 'E')
    s = a.service
    stale_clock = s.audit_clock.now() + timedelta(minutes=11)
    escalated = s.sweep_approvals(stale_clock)
    pending = [x['id'] for x in s.incident(i['id'])['plan']['actions'] if (x.get('approval') or {}).get('state') == 'pending']
    return {'status': s.incident(i['id'])['status'], 'escalated_after_11_minutes': escalated, 'pending': pending}

def replay_old_plan():
    a = app('old-plan')
    i = approve(a, incident(a))
    execute(a, i)
    a.service.verify(i['id'])
    a.service.close(i['id'], 'reviewer', 'sre', 'Review closure')
    a.service.reopen(i['id'], 'reviewer', 'sre', 'Recovery did not hold')
    new = a.service.create_plan(i['id'], 'reviewer', 'sre')
    try:
        replay = execute(a, i)
        outcome = {'status_code': replay['status_code'], 'replayed': replay['replayed']}
    except Exception as e:
        outcome = {'status_code': getattr(e, 'status', None), 'error': getattr(e, 'code', ''), 'message': str(e)}
    return {'old_plan': i['plan']['id'], 'new_plan': new['plan']['id'], 'replay': outcome}

def concurrent_hour_budget():
    a = app('concurrent-hour-budget')
    items = [approve(a, incident(a)) for _ in range(2)]
    cfg = replace(a.service.agent_cfg, max_actions_per_hour=1)
    a.service._agent_config = lambda: cfg
    original = a.service._actions_last_hour
    barrier = threading.Barrier(2)
    def counted():
        count = original()
        barrier.wait(timeout=15)
        return count
    a.service._actions_last_hour = counted
    outcomes = []
    def run(i):
        try:
            out = execute(a, i)
            outcomes.append({'status': out['status_code']})
        except Exception as e:
            outcomes.append({'error': str(e)})
    ts = [threading.Thread(target=run, args=(i,)) for i in items]
    for t in ts: t.start()
    for t in ts: t.join()
    return {'configured_limit': 1, 'executed_actions': original(), 'effects': len(a.service.remediation.effects()), 'outcomes': outcomes}

for name, fn in [('default_model', default_model), ('approved_L2_agent', l2_approved), ('L0_proposes_plan', l0_plans),
                 ('budget_before_planning', exhausted_before_plan), ('unknown_incident_in_model_output', unknown_incident_output),
                 ('approval_timeout_in_PLANNING', stale_approval), ('replay_superseded_plan', replay_old_plan),
                 ('concurrent_hourly_budget', concurrent_hour_budget)]:
    record(name, fn)
(ROOT / 'tmp/cp2-review/probe-results.json').write_text(json.dumps(RESULTS, indent=2), encoding='utf-8')
