import io
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from chabagan.adapters.live_queries import LiveQueries, normalize_id
from chabagan.adapters.telemetry_outbox import TelemetryOutbox
from chabagan.adapters.reasoning.cache import CachedReasoning
from chabagan.adapters.reasoning.llm import LlmReasoning, FallbackReasoning
from chabagan.adapters.reasoning.rules import RulesReasoning
from chabagan.adapters.resilience import CircuitBreaker
from chabagan.core.model import LogLine
from chabagan.core.slo.export import prometheus_rules


def test_outbox_survives_90_second_outage_and_reuses_identity(app,monkeypatch):
    clock=[1000.0]
    monkeypatch.setattr('chabagan.adapters.telemetry_outbox.time.time',lambda:clock[0])
    outbox=TelemetryOutbox(app.store,'http://collector:4318')
    body={'resourceSpans':[{'scopeSpans':[{'spans':[{'traceId':'ab'*16,'spanId':'cd'*8}]}]}]}
    key=outbox.enqueue('traces',body)
    def unavailable(*args,**kwargs):
        raise OSError('collector down')
    monkeypatch.setattr('urllib.request.urlopen',unavailable)
    assert outbox.flush()==0
    clock[0]+=90
    restarted=TelemetryOutbox(app.store,'http://collector:4318')
    assert restarted.status()['oldest_age_seconds']==90
    assert restarted.enqueue('traces',body)==key
    received=[]
    def recovered(request,**kwargs):
        received.append(json.loads(request.data))
        return io.BytesIO(b'{}')
    monkeypatch.setattr('urllib.request.urlopen',recovered)
    assert restarted.flush()==1 and restarted.flush()==0
    assert received==[body]


def test_live_capture_no_fixture_fallback_and_stable_metric_ids(app,monkeypatch):
    query=LiveQueries(app.store)
    end=datetime.now(timezone.utc).replace(microsecond=0)
    start=end-timedelta(minutes=5)
    def response(backend,path,params):
        if backend!='prometheus':
            raise OSError('unavailable')
        return {'data':{'result':[{'metric':{'__name__':'http_requests_total','service':'payments-api','source':'gateway-edge'},
                                   'values':[[start.timestamp()+i*60,str(i*1000)] for i in range(6)]}]}},'http://prometheus/query'
    monkeypatch.setattr(query,'query',response)
    first=query.capture('payments-api',start,end)
    second=query.capture('payments-api',start,end)
    assert len(first['gaps'])==2
    assert first['evidence_urls']==second['evidence_urls']
    assert app.store.get_dataset(first['dataset_id']).scenario=='LIVE'
    assert app.service.ports.logs.logs(first['dataset_id'])==[]
    assert normalize_id('q6urq6urq6urq6urq6urqw==')=='ab'*16


def test_live_capture_refuses_no_metrics(app,monkeypatch):
    query=LiveQueries(app.store)
    monkeypatch.setattr(query,'query',lambda *args: ({'data':{'result':[]},'traces':[]},'url'))
    end=datetime.now(timezone.utc)
    with pytest.raises(ValueError,match='no series'):
        query.capture('payments-api',end-timedelta(minutes=5),end)


def test_cache_only_reuses_validated_identical_evidence(app,monkeypatch):
    breaker=CircuitBreaker('test')
    llm=LlmReasoning('ollama','http://localhost:11434','test',None,1,breaker)
    calls=[]
    def chat(prompt):
        calls.append(prompt)
        return json.dumps({'items':[{'log_id':'LOG-X','mode':'pool_overflow','flag':'UO','speaker':'mesh','rationale':'Proxy rejects at pool limit'}]})
    monkeypatch.setattr(llm,'_chat',chat)
    cache=CachedReasoning(FallbackReasoning(llm,RulesReasoning(),breaker),app.store)
    log=LogLine('LOG-X',datetime.now(timezone.utc),'payments-api','error','503 UO',None)
    assert not cache.classify_logs([log])[1].cache_hit
    assert cache.classify_logs([log])[1].cache_hit
    cache.classify_logs([replace(log,message='503 UO new event')])
    assert len(calls)==2
    monkeypatch.setattr(llm,'_chat',lambda _: 'invalid json')
    changed=replace(log,message='new evidence')
    assert cache.classify_logs([changed])[1].fell_back
    assert not cache.classify_logs([changed])[1].cache_hit


def test_prometheus_export_has_both_windows_and_no_data_guard(app):
    groups=prometheus_rules(app.config.slo())['groups']
    rules=groups[0]['rules']
    alerts=[r for r in rules if 'alert' in r and 'BurnTier' in r['alert']]
    assert len(alerts)==4
    assert all(r['expr'].count(' and ')==2 for r in alerts)
    assert any('absent_over_time' in r['expr'] for r in rules)
