from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest


def test_incident_visible_while_ai_is_blocked_and_completed_in_place(app, client, monkeypatch):
    entered, release = Event(), Event()
    original = app.service.ports.reasoning.classify_logs

    def slow_logs(logs):
        entered.set()
        assert release.wait(15), 'test must release the simulated slow model'
        return original(logs)

    monkeypatch.setattr(app.service.ports.reasoning, 'classify_logs', slow_logs)
    dataset = client.post('/datasets', json={'scenario': 'A'}).json()['dataset_id']
    with ThreadPoolExecutor(max_workers=1) as pool:
        replay = pool.submit(client.post, f'/datasets/{dataset}/replay')
        try:
            assert entered.wait(15)
            assert not replay.done()
            rows = client.get('/incidents').json()
            assert len(rows) == 1
            iid = rows[0]['id']
            inc = client.get(f'/incidents/{iid}').json()
            assert inc['status'] == 'ATTRIBUTING'
            assert inc['analysis_pending']
            assert inc['indicator']['errors'] > 0
            duplicate = client.post(f'/datasets/{dataset}/replay')
            assert duplicate.status_code == 409
            assert duplicate.json()['error'] == 'REPLAY_IN_PROGRESS'
            decision = client.post(f'/incidents/{iid}/attribution', json={
                'decision': 'decline', 'actor': 'tester', 'role': 'sre', 'rationale': 'too early',
            })
            assert decision.status_code == 409
            agent = client.post(f'/incidents/{iid}/agent/run', json={'adapter': 'rules'})
            assert agent.status_code == 409
        finally:
            release.set()
        response = replay.result(timeout=15)

    assert response.status_code == 200
    assert response.json()['incident_id'] == iid
    inc = client.get(f'/incidents/{iid}').json()
    assert inc['status'] == 'ATTRIBUTED'
    assert not inc['analysis_pending']
    assert inc['attribution']['cause']
    assert len(client.get('/incidents').json()) == 1
    assert sum(e['event_type'] == 'incident_detected' for e in inc['history']) == 1
    assert len(app.store.budget_ledger(inc['service'])) == 1


def test_analysis_exception_leaves_visible_reviewable_incident(app, monkeypatch):
    def failed_logs(_):
        raise RuntimeError('model unavailable')

    monkeypatch.setattr(app.service.ports.reasoning, 'classify_logs', failed_logs)
    dataset = app.service.load_fixture('A')
    result = app.service.replay(dataset.id)
    inc = app.service.incident(result['incident_id'])
    assert inc['status'] == 'NEEDS_REVIEW'
    assert not inc['analysis_pending']
    assert 'model unavailable' in inc['stopped']['reason']


def test_interrupted_analysis_can_resume_without_duplicate_incident(app, monkeypatch):
    original = app.service.ports.reasoning.classify_logs

    def interrupted(_):
        raise KeyboardInterrupt('simulated server shutdown')

    monkeypatch.setattr(app.service.ports.reasoning, 'classify_logs', interrupted)
    dataset = app.service.load_fixture('A')
    with pytest.raises(KeyboardInterrupt):
        app.service.replay(dataset.id)
    iid = app.service.incidents()[0]['id']
    assert app.service.incident(iid)['analysis_pending']
    monkeypatch.setattr(app.service.ports.reasoning, 'classify_logs', original)
    result = app.service.replay(dataset.id)
    assert result['incident_id'] == iid
    assert result['status'] == 'ATTRIBUTED'
    assert not app.service.incident(iid)['analysis_pending']
    assert len(app.service.incidents()) == 1


def test_no_anomaly_does_not_publish_an_incident(app, monkeypatch):
    from dataclasses import replace
    from chabagan.core import pipeline

    original = pipeline.observe

    def no_anomaly(*args):
        obs = original(*args)
        obs.detection = replace(obs.detection, detected=False)
        return obs

    monkeypatch.setattr(pipeline, 'observe', no_anomaly)
    dataset = app.service.load_fixture('A')
    assert not app.service.replay(dataset.id)['detected']
    assert app.service.incidents() == []
