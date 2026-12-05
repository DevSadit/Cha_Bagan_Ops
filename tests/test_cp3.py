"""Failure recovery and advanced requirements, using evidence changes rather than fixture-name branches."""
from datetime import datetime, timedelta, timezone
import time

import pytest

from chabagan.adapters.jobs import JobQueue
from chabagan.adapters.sqlite_store import SqliteStore
from chabagan.core.model import CounterSeries
from chabagan.core.slo.timeseries import deltas, evaluate_history
from chabagan.worker.service import Worker
from tests.conftest import replay, create_confirmed_plan


def test_worker_lease_recovers_without_losing_request(app):
    d = app.service.load_fixture('A')
    queue = JobQueue(app.store, lease_seconds=.01)
    job = queue.enqueue('replay', d.id, {'dataset_id':d.id})
    claimed = queue.claim('crashed-worker')
    assert claimed['id'] == job['id']
    with app.store._conn() as conn:
        conn.execute('UPDATE jobs SET lease_until=? WHERE id=?',(time.time()-1,job['id']))
    assert Worker(app,'replacement').tick()
    finished = queue.get(job['id'])
    assert finished['state'] == 'completed' and finished['attempts'] == 2
    assert len(app.store.list_incidents()) == 1


def test_replay_admission_does_not_load_large_fixture_in_api(client,app):
    response=client.post('/jobs/replay',json={'scenario':'A','actor':'oncall','role':'sre'})
    assert response.status_code==202
    job=response.json()
    assert app.store.get_dataset(job['entity_id']) is None
    assert Worker(app).tick()
    assert app.jobs.get(job['id'])['state']=='completed'
    assert app.store.get_dataset(job['entity_id']) is not None


def test_shared_queue_serializes_entity_and_fences_stale_owner(app):
    q1, q2 = app.jobs, JobQueue(SqliteStore(app.store.path))
    one = q1.enqueue('action','INC-X',{'n':1})
    two = q1.enqueue('action','INC-X',{'n':2})
    assert q1.claim('one')['id'] == one['id']
    assert q2.claim('two') is None
    assert not q2.finish(one['id'],'stale',result={'wrong':True})
    assert q1.finish(one['id'],'one',result={'ok':True})
    assert q2.claim('two')['id'] == two['id']


def test_event_projection_and_notification_commit_together(app):
    inc = replay(app,'A')
    projected = app.store.replay_projection(inc['id'])
    assert projected['attribution'] == inc['attribution']
    with app.store._conn() as conn:
        assert conn.execute('SELECT COUNT(*) FROM notifications WHERE entity_id=?',(inc['id'],)).fetchone()[0] >= 1
        conn.execute('DELETE FROM incidents WHERE id=?',(inc['id'],))
    assert app.store.get_incident(inc['id']) is None
    assert app.store.replay_projection(inc['id'])['status'] == inc['status']


def test_counter_reset_and_scrape_gap_are_not_bridged():
    s = CounterSeries('m','counter',{},datetime.now(timezone.utc),60,[100,110,None,150,4,10])
    assert deltas(s) == [10,None,None,4,6]


def test_advanced_history_and_metastable_recovery(app):
    m = replay(app,'M')
    assert m['slo_history']['observed_seconds'] > 71*3600
    assert len(m['burn']['tiers']) == 4
    assert m['advanced_analysis']['recovery']['cause_removed'] is True
    assert m['advanced_analysis']['recovery']['symptom_resolved'] is False
    assert m['advanced_analysis']['recovery']['next_step']['status'] == 'held'
    n = replay(app,'N')
    assert n['severity'] == 'SEV-2'
    assert any(s['firing'] for s in n['slo_history']['latency_slis'])
    p = replay(app,'P')
    assert p['slo_history']['gaps'] and p['status'] == 'NEEDS_REVIEW'


def test_unknown_and_low_traffic_do_not_become_healthy(app):
    start=datetime.now(timezone.utc)-timedelta(hours=72)
    s=CounterSeries('m','istio_requests_total',{'reporter':'destination','destination_service':'payments-api','response_code':'200'},start,60,[0]*4321)
    result=evaluate_history([s],'payments-api',app.config.slo())
    assert all(not t.evaluable and not t.firing for t in result.burn.tiers)
    assert result.details['occurrences']['sli'] is None


def test_operator_lessons_are_reused_and_labelled(client,app):
    first=replay(app,'A')
    review=client.post(f'/incidents/{first["id"]}/learning',json={'label':'incorrect','rationale':'Check exact host before reuse','actor':'oncall','role':'sre'})
    assert review.status_code == 200
    second=replay(app,'A')
    assert second['prior_lessons'][0]['incident'] == first['id']
    assert 'prior_incorrect_attribution' in second['review_flags']
    report=client.get('/learning/calibration').json()
    assert report['groups']['corroborated']['incorrect'] == 1
    assert 'operator' in client.get(f'/incidents/{first["id"]}/postmortem').json()['lesson']['source']


def git_action():
    return {'id':'action-g','incident_id':'incident-g','kind':'open_revert_pr','tool':'open_revert_pr',
            'target':'DestinationRule/ledger','field':'maxConnections','from_value':'20','to_value':'200','scope':'local',
            'approval':{'decision':'approve','role':'platform_engineer','actor':'reviewer','rationale':'Restore known good'}}


def test_git_saga_real_commit_and_idempotent_sync(app):
    action=git_action()
    result=app.service.remediation.apply(action,False,'git-key')
    state=result['saga']
    assert [s['step'] for s in state['steps']] == ['pr_opened','ci_passed','reviewed','merged','synced']
    assert len(state['revision']) == 40
    assert app.service.remediation.apply(action,False,'git-key')['replayed']
    assert len(app.service.remediation.effects('git-key')) == 1


def test_git_saga_failure_compensates_reverse_order_and_stops(app):
    action=git_action() | {'_fail_step':'sync'}
    with pytest.raises(ValueError,match='Saga failed'):
        app.service.remediation.apply(action,False,'failed-git-key')
    saga=app.service.remediation.saga('failed-git-key')
    assert [s['step'] for s in saga['steps']][-3:] == ['compensate_merge','compensate_pr','failure']
    assert not app.service.remediation.effects('failed-git-key')
    with pytest.raises(ValueError,match='reviewed replacement'):
        app.service.remediation.apply(action,False,'failed-git-key')


def test_git_revert_conflict_does_not_overwrite_other_operator(app):
    action=git_action()
    app.service.remediation.apply(action | {'tool':'apply_simulated_action','kind':'roll_back','to_value':'90'},False,'other-operator')
    with pytest.raises(ValueError,match='conflict'):
        app.service.remediation.apply(action,False,'conflicting-revert')
    assert app.service.remediation.live_value(action['target'],action['field'],'local') == '90'


def test_alerts_fire_and_clear_with_persisted_transitions(app):
    observer=app.observability
    assert next(a for a in observer.alerts(app.jobs,[],[]) if a['name']=='worker_stalled')['state'] == 'firing'
    app.jobs.heartbeat('worker')
    inc={'id':'x','status':'VERIFYING','burn':{'tiers':[{'action':'page','firing':True}]}}
    effects=[{'idempotency_key':'x','result':{'reverted_by':'Flux'}}]
    alerts=observer.alerts(app.jobs,[inc],effects)
    assert {a['name'] for a in alerts if a['state']=='firing'} == {'slo_burn','controller_reverted_action'}
    app.store.set_setting('acknowledged_controller_effects',['x'])
    inc['verification']={'recovered':True}
    assert all(a['state']=='clear' for a in observer.alerts(app.jobs,[inc],effects))
    assert len(app.store.history('ALERT-slo_burn')) >= 3


def test_action_jobs_preserve_duplicate_action_audit(client,app):
    inc=create_confirmed_plan(app,replay(app,'E')['id'])
    action=inc['plan']['actions'][0]
    payload={'plan_id':inc['plan']['id'],'action_id':action['id'],'idempotency_key':action['idempotency_key'],'actor':'operator','role':'sre'}
    path=f'/incidents/{inc["id"]}/jobs/actions'
    for _ in range(2):
        job=client.post(path,json=payload)
        assert job.status_code == 202
        Worker(app).tick()
        assert app.jobs.get(job.json()['id'])['state'] == 'completed'
    assert len(app.service.remediation.effects(action['idempotency_key'])) == 1
    assert any(e['event_type']=='action_replayed' for e in app.store.history(inc['id']))


def variant(app,name):
    selected=next(row['id'] for row in app.service.scenarios() if row['title']=='Variant: '+name)
    return replay(app,selected)


def test_flux_reconciliation_restores_git_revision_and_requires_git_route(app):
    inc=variant(app,'gitops-flux-slow')
    cause=inc['attribution']['cause']
    assert cause['source']=='git' and cause['current_value']=='20'
    assert cause['synced_at']
    plan=create_confirmed_plan(app,inc['id'])['plan']
    assert any(action['tool']=='open_revert_pr' for action in plan['actions'])
    assert not any(action['tool']=='apply_simulated_action' and action['status']=='ready' for action in plan['actions'])


def test_active_controller_deny_window_cannot_be_overridden(app):
    inc=variant(app,'gitops-sync-window')
    plan=create_confirmed_plan(app,inc['id'])['plan']
    git=next(a for a in plan['actions'] if a['tool']=='open_revert_pr')
    guard=next(g for g in git['safety']['decisions'] if g['guard']=='sync_window')
    assert guard['verdict']=='refuse'
    assert git['safety']['verdict']=='refused'


def test_http2_uses_request_limit_not_connection_count(app):
    inc=variant(app,'http2')
    assert inc['attribution']['cause']['field'].endswith('http2MaxRequests')


def test_kubernetes_audit_preserves_exact_kind_value_and_actor(app):
    inc=variant(app,'authorship-ambiguity')
    cause=inc['attribution']['cause']
    assert cause['source']=='k8s_audit'
    assert cause['object_kind']=='DestinationRule' and cause['current_value']=='20'
    assert cause['author']=='nadia.islam@kolapata.example'
