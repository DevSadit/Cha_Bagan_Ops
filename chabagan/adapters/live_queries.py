"""Bounded live PromQL / LogQL / TraceQL snapshot; stable evidence IDs and explicit query gaps."""
from __future__ import annotations

import hashlib
import base64
import json
import math
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from .advanced_fixtures import AdvancedIngest, _attrs, SPAN_KIND, STATUS
from .resilience import CircuitBreaker
from ..core.model import CounterSeries, Dataset, LogLine, MetricSeries, ServiceInfo, TraceSpan, Window
from ..core.ports import FixtureBundle
from ..core.slo.timeseries import increase


def stable_id(prefix, value):
    return prefix + '-' + hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:16]


def normalize_id(value):
    if not value:
        return value
    if len(value) in (16,32) and all(c in '0123456789abcdefABCDEF' for c in value):
        return value.lower()
    try:
        decoded=base64.b64decode(value,validate=True)
        return decoded.hex() if len(decoded) in (8,16) else value
    except ValueError:
        return value


class LiveQueries:
    def __init__(self, store):
        self.store = store
        self.endpoints = {name: os.environ.get(name.upper() + '_URL', default).rstrip('/') for name, default in
                          [('prometheus', 'http://localhost:9090'), ('loki', 'http://localhost:3100'), ('tempo', 'http://localhost:3200')]}
        self.breakers = {name: CircuitBreaker(name, 2, 30) for name in self.endpoints}

    def query(self, backend, path, params):
        breaker = self.breakers[backend]
        breaker.before()
        url = self.endpoints[backend] + path + '?' + urllib.parse.urlencode(params)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={'Accept': 'application/json'}), timeout=3) as response:
                raw = response.read(16_000_001)
            if len(raw) > 16_000_000:
                raise ValueError('query response exceeds 16 MB; narrow the service or time range')
            data = json.loads(raw)
            if data.get('status') == 'error':
                raise ValueError(data.get('error', 'backend rejected query'))
            breaker.success()
            return data, url
        except Exception as exc:
            breaker.failure(str(exc))
            raise

    def capture(self, service, start, end, changes=()):
        if not service or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_' for c in service):
            raise ValueError('service must be a simple service identifier')
        if not 300 <= (end-start).total_seconds() <= 72*3600:
            raise ValueError('capture window must be between 5 minutes and 72 hours')
        started = time.monotonic()
        refs, gaps, counters, metrics, logs, spans = {}, [], [], [], [], []
        def request(backend, path, params):
            if time.monotonic()-started > 15:
                raise ValueError('15-second snapshot query budget exhausted')
            return self.query(backend, path, params)
        step = max(60, math.ceil((end-start).total_seconds()/4320))
        names = 'istio_requests_total|envoy_cluster_.*|payments_requests_total|http_requests_.*|kube_.*|istio_request_duration_milliseconds_bucket'
        selector = '{__name__=~"' + names + '",source_workload="'+service+'"} or {__name__=~"'+names+'",destination_service="'+service+'"} or {__name__=~"'+names+'",service="'+service+'"} or {__name__=~"envoy_cluster_.*",workload="'+service+'"}'
        try:
            result, url = request('prometheus', '/api/v1/query_range', {'query': selector, 'start':start.timestamp(), 'end':end.timestamp(), 'step':step})
            rows = result['data']['result']
            if len(rows) > 200:
                raise ValueError('more than 200 metric series; narrow the query')
            for row in rows:
                labels = dict(row['metric'])
                name = labels.pop('__name__')
                if name.startswith('envoy_') and name.endswith('_total'):
                    name = name[:-6]
                sid = stable_id('MET', [name, labels])
                refs[sid] = url
                samples = {round((float(t)-start.timestamp())/step): float(v) for t,v in row['values']}
                values = [samples.get(i) for i in range(int((end-start).total_seconds()/step)+1)]
                values = [v if v is None or math.isfinite(v) else None for v in values]
                gauge = name.startswith('kube_') or name.endswith('_active')
                counter = CounterSeries(sid, name, labels, start, step, values, 'gauge' if gauge else 'counter')
                counters.append(counter)
                value = next((v for v in reversed(values) if v is not None), 0) if gauge else increase(counter, 300)
                metrics.append(MetricSeries(sid, name, labels, end-timedelta(minutes=5), end, value))
            if not rows:
                gaps.append('PromQL returned no series; this is no data, not healthy traffic')
        except Exception as exc:
            gaps.append('PromQL unavailable: ' + str(exc))
        try:
            result, url = request('loki', '/loki/api/v1/query_range', {'query':'{service_name="'+service+'"}', 'start':int((end-timedelta(minutes=5)).timestamp()*1e9), 'end':int(end.timestamp()*1e9), 'limit':200})
            for stream in result['data']['result']:
                for row in stream['values']:
                    at, message = row[:2]
                    metadata = stream['stream'] | (row[2] if len(row)>2 else {})
                    lid = stable_id('LOG', [at, message, metadata])
                    refs[lid] = url
                    logs.append(LogLine(lid, datetime.fromtimestamp(int(at)/1e9, timezone.utc), metadata.get('service_name',service),
                                        metadata.get('severity_text','info'), message, normalize_id(metadata.get('trace_id')), metadata))
            if len(logs) >= 200:
                gaps.append('LogQL capped at 200 rows; additional logs may exist')
        except Exception as exc:
            gaps.append('LogQL unavailable: '+str(exc))
        try:
            result, search_url = request('tempo', '/api/search', {'q':'{ resource.service.name = "'+service+'" }', 'start':int((end-timedelta(minutes=5)).timestamp()), 'end':int(end.timestamp()), 'limit':5})
            traces = result.get('traces', [])
            if len(traces) >= 5:
                gaps.append('TraceQL capped at 5 traces; this is sampled evidence')
            for trace in traces:
                payload, url = request('tempo','/api/traces/'+urllib.parse.quote(trace['traceID'],safe=''),{})
                for resource in payload.get('batches', payload.get('resourceSpans', [])):
                    attributes = _attrs(resource.get('resource',{}).get('attributes'))
                    for scope in resource.get('scopeSpans', resource.get('instrumentationLibrarySpans', [])):
                        for span in scope.get('spans', []):
                            sid=stable_id('SPN',[span.get('traceId'),span.get('spanId')])
                            refs[sid]=url
                            attrs=_attrs(span.get('attributes'))
                            if 'http.status_code' in attrs:
                                attrs.setdefault('http.response.status_code',attrs['http.status_code'])
                            spans.append(TraceSpan(sid,normalize_id(span.get('traceId','')),normalize_id(span.get('spanId','')),normalize_id(span.get('parentSpanId')),
                                attributes.get('service.name','unknown'),SPAN_KIND.get(span.get('kind'),'UNSPECIFIED'),
                                STATUS.get(span.get('status',{}).get('code'),'UNSET'),attrs))
            if not traces:
                gaps.append('TraceQL returned no traces; check sampling, collector routing and time range')
        except Exception as exc:
            gaps.append('TraceQL unavailable: '+str(exc))
        # Live edge destination telemetry already includes propagated upstream failures.
        edge = [m for m in metrics if m.name == 'istio_requests_total' and m.labels.get('reporter') == 'destination'
                and m.labels.get('destination_service') == service and 'pod' not in m.labels and 'route' not in m.labels]
        if edge and not any(m.name == 'http_requests_total' for m in metrics):
            for name, value in [('http_requests_total',sum(m.value for m in edge)),
                                ('http_requests_errors_total',sum(m.value for m in edge if m.labels.get('response_code','').startswith('5')))]:
                metrics.append(MetricSeries(stable_id('MET',[name,service]),name,{'service':service,'source':'gateway-edge'},end-timedelta(minutes=5),end,value))
        if not metrics:
            raise ValueError('; '.join(gaps) or 'No metrics: an incident cannot be evaluated')
        did = self.store.next_id('DS')
        dataset = Dataset(did, 'LIVE', 'Live '+service, 'corrected', Window(end-timedelta(minutes=5),end),
                          [ServiceInfo(service,'operator',True)], {'query_gaps':gaps,'evidence_urls':refs,
                          'live_capture':True, 'source_format':'live backend snapshot','history_start':start.isoformat()}, datetime.now(timezone.utc))
        bundle = FixtureBundle(dataset, [], metrics, logs, spans,
                               [AdvancedIngest._change(i,c) for i,c in enumerate(changes,1)], counters)
        self.store.save_bundle(bundle)
        return {'dataset_id':did,'gaps':gaps,'evidence_urls':refs,'queries_seconds':round(time.monotonic()-started,3)}
