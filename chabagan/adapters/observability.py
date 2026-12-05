"""Platform telemetry: persisted measurements, OTel spans/metrics/logs and durable alert transitions."""
from __future__ import annotations

import logging
import os
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone

from ..core.events import event


class Observability:
    def __init__(self, store):
        self.store = store
        self.tracer = self.counter = self.histogram = None
        self.log = logging.getLogger('chabagan.platform')
        with store._conn() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS platform_measurements '
                         '(id INTEGER PRIMARY KEY, at REAL, operation TEXT, duration_ms REAL, ok INTEGER)')
            conn.execute('CREATE INDEX IF NOT EXISTS measurements_time ON platform_measurements(at)')
        self.providers = []
        endpoint = os.environ.get('OTEL_EXPORTER_OTLP_ENDPOINT')
        if endpoint:
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
            from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
            from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
            resource = Resource.create({'service.name': 'cha-bagan-ops', 'service.instance.id': os.environ.get('INSTANCE_ID', str(os.getpid()))})
            provider = TracerProvider(resource=resource)
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint.rstrip('/')+'/v1/traces', timeout=3)))
            self.tracer = provider.get_tracer('chabagan')
            meter_provider = MeterProvider(resource=resource, metric_readers=[PeriodicExportingMetricReader(
                OTLPMetricExporter(endpoint=endpoint.rstrip('/')+'/v1/metrics', timeout=3), export_interval_millis=10000)])
            meter = meter_provider.get_meter('chabagan')
            self.counter = meter.create_counter('chabagan_operations')
            self.histogram = meter.create_histogram('chabagan_operation_duration', unit='ms')
            logger_provider = LoggerProvider(resource=resource)
            logger_provider.add_log_record_processor(BatchLogRecordProcessor(
                OTLPLogExporter(endpoint=endpoint.rstrip('/')+'/v1/logs', timeout=3)))
            self.log.addHandler(LoggingHandler(level=logging.INFO, logger_provider=logger_provider))
            self.log.setLevel(logging.INFO)
            self.providers = [provider, meter_provider, logger_provider]

    def record(self, operation, duration_ms, ok=True, attributes=None, emit_trace=True):
        try:
            with self.store._conn() as conn:
                conn.execute('INSERT INTO platform_measurements(at,operation,duration_ms,ok) VALUES(?,?,?,?)',
                             (time.time(), operation, duration_ms, int(ok)))
            attrs = {'operation': operation, 'success': ok, **(attributes or {})}
            if self.tracer and emit_trace:
                from opentelemetry.trace import Status, StatusCode
                end = time.time_ns()
                span = self.tracer.start_span(operation, start_time=end-int(duration_ms*1e6), attributes=attrs)
                if not ok:
                    span.set_status(Status(StatusCode.ERROR))
                span.end(end_time=end)
            if self.counter:
                self.counter.add(1, attrs)
                self.histogram.record(duration_ms, attrs)
            self.log.info('%s completed in %.1f ms; success=%s', operation, duration_ms, ok, extra={'operation': operation})
        except Exception:
            # Observability failure must not cause recursive failures or grant permission to act.
            pass

    @contextmanager
    def span(self, operation, **attributes):
        start, ok = time.perf_counter(), False
        with self.tracer.start_as_current_span(operation, attributes=attributes) if self.tracer else nullcontext():
            try:
                yield
                ok = True
            finally:
                self.record(operation, (time.perf_counter()-start)*1000, ok, attributes, emit_trace=False)

    def summary(self, window=300):
        with self.store._conn() as conn:
            rows = [dict(r) for r in conn.execute('SELECT * FROM platform_measurements WHERE at>=?', (time.time()-window,))]
        http = [r for r in rows if r['operation'].startswith('http.')]
        durations = sorted(r['duration_ms'] for r in http)
        return {'window_seconds': window, 'requests': len(http), 'request_rate': len(http)/window,
                'success_ratio': sum(r['ok'] for r in http)/len(http) if http else None,
                'objective': .999, 'p95_ms': durations[min(len(durations)-1, int(len(durations)*.95))] if durations else None,
                'measurement': 'All API routes, actual received concurrency, rolling five-minute observed requests; wall-clock middleware timing',
                'stage_calls': len(rows)-len(http), 'otel_export_enabled': bool(self.tracer)}

    def alerts(self, queue, incidents, effects):
        state = queue.status()
        active_burn = [i['id'] for i in incidents if i['status'] not in ('RESOLVED',) and not (i.get('verification') or {}).get('recovered') and
                       any(t['firing'] and t['action'] == 'page' for t in i.get('burn', {}).get('tiers', []))]
        reverted = [e['idempotency_key'] for e in effects if (e.get('result') or {}).get('reverted_by')]
        acknowledged = set(self.store.get_setting('acknowledged_controller_effects', []))
        checks = [
            ('slo_burn', bool(active_burn), 'Both configured long and short burn windows exceed a page threshold',
             'All affected incidents recover or their remeasured burn clears', active_burn),
            ('worker_stalled', not state['worker_alive'] or state['oldest_age_seconds'] > 120,
             'No worker heartbeat for 20 seconds, or oldest pending job older than 120 seconds',
             'Heartbeat is fresh and pending work is younger than 120 seconds', [state]),
            ('controller_reverted_action', bool(set(reverted)-acknowledged), 'A persisted action result reports controller reversion',
             'Operator acknowledges ownership and records the conflict resolution', sorted(set(reverted)-acknowledged)),
        ]
        result = []
        for name, firing, condition, recovery, evidence in checks:
            previous = self.store.get_setting('alert:'+name)
            status = 'firing' if firing else 'clear'
            if not previous or previous['state'] != status:
                at = datetime.now(timezone.utc)
                current = {'name': name, 'state': status, 'at': at.isoformat(), 'evidence': evidence}
                self.store.commit(None, [event('alert_changed', 'ALERT-'+name, 'platform', 'platform', at,
                                              f'{name} {status}', before=previous, after=current)])
                self.store.set_setting('alert:'+name, current)
            result.append({'name': name, 'state': status, 'condition': condition, 'recovery': recovery, 'evidence': evidence})
        return result


class ObservedReasoning:
    """Decorates reasoning without importing telemetry SDKs into the domain."""
    def __init__(self, inner, observer):
        self.inner, self.observer, self.name = inner, observer, inner.name

    def __getattr__(self, name):
        value = getattr(self.inner, name)
        if name not in {'classify_logs', 'judge_intent', 'interpret_trace', 'narrate', 'explain', 'next_step'}:
            return value
        def measured(*args, **kwargs):
            with self.observer.span('reasoning.' + name, adapter=self.name):
                return value(*args, **kwargs)
        return measured
