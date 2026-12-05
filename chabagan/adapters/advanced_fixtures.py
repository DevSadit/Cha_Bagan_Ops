"""Anti-corruption layer for the Part II fixture format (fixtures/advanced/scenario-*.json):
72 h of 1-minute cumulative counters, OTLP traces and logs, and change events from git, gitops,
k8s_audit and feature_flag. Translates one observation window (the last `window_minutes` of the
series, default 5, so Part I and Part II readings use the same burn arithmetic) into domain records.

Stated assumptions (also in the README):
- counter deltas skip scrape gaps (null) and treat a drop as a counter reset (the new value is the increase);
- the edge SLI for these fixtures comes from the metric path: payments-api's destination-reported
  istio_requests_total (aggregate series only, not the per-pod / per-route breakdowns) plus every 5xx
  the payments-api sidecar returned on its upstream calls (each failed upstream call surfaces as one
  user-visible 503; the generator's destination series omit them);
- record IDs are positional (MET-nn, LOG-nn, SPN-nn, CHG-nn): nothing downstream depends on them.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..core.model import ChangeEvent, CounterSeries, Dataset, LogLine, MetricSeries, ServiceInfo, TraceSpan, Window
from ..core.ports import FixtureBundle
from ..core.timeutil import parse_ts

KIND_DIRS = {"destinationrules": "DestinationRule", "virtualservices": "VirtualService", "envoyfilters": "EnvoyFilter",
             "deployments": "Deployment", "services": "Service", "configmaps": "ConfigMap"}
SPAN_KIND = {1: "INTERNAL", 2: "SERVER", 3: "CLIENT", 4: "PRODUCER", 5: "CONSUMER"}
STATUS = {0: "UNSET", 1: "OK", 2: "ERROR"}
DEFAULT_SERVICES = [("gateway-edge", "TEAM-PLATFORM", True), ("payments-api", "TEAM-PAYMENTS", True),
                    ("ledger-service", "TEAM-LEDGER", True), ("kyc-service", "TEAM-RISK", True),
                    ("fx-rates-service", "TEAM-PLATFORM", True), ("fx-rates-cache", "TEAM-PLATFORM", False),
                    ("settlement-service", "TEAM-SETTLEMENT", False), ("notification-service", "TEAM-PLATFORM", False)]


def _attr(v: dict) -> Any:
    for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if k in v:
            return int(v[k]) if k == "intValue" else v[k]
    return None


def _attrs(items: list[dict] | None) -> dict[str, Any]:
    return {a["key"]: _attr(a.get("value") or {}) for a in items or []}


def counter_delta(values: list[float | None], points: int) -> float:
    """Increase over the last `points` intervals, skipping gaps and handling counter resets."""
    window = values[-(points + 1):]
    inc, prev = 0.0, None
    for v in window:
        if v is None:
            prev = None  # do not invent an increase across a missing scrape
            continue
        if prev is not None:
            inc += v - prev if v >= prev else v
        prev = v
    return inc


def _ns(ts: str | int) -> datetime:
    return datetime.fromtimestamp(int(ts) / 1e9, tz=timezone.utc)


class AdvancedIngest:
    def __init__(self, root: Path, window_minutes: int = 5):
        self.root, self.window_minutes = Path(root), window_minutes

    def index(self) -> list[dict]:
        p = self.root / "advanced" / "index.json"
        return json.loads(p.read_text(encoding="utf-8")).get("scenarios", []) if p.exists() else []

    def load(self, scenario: str, dataset_id: str, variant: str | None = None) -> FixtureBundle:
        path = self.root / "advanced" / "variants" / (variant + ".json") if variant else self.root / "advanced" / f"scenario-{scenario}.json"
        d = json.loads(path.read_text(encoding="utf-8"))
        w = d["window"]
        step = int(w.get("step_seconds", 60))
        end = parse_ts(w["end"])
        points = max(1, self.window_minutes * 60 // step)
        start = end - timedelta(seconds=points * step)
        ctx = dict(d.get("context") or {})
        from ..core.timeutil import duration_seconds
        for controller in ctx.get('controllers', []):
            if controller.get('name') == 'flux' and controller.get('interval'):
                controller.setdefault('self_heal',True)
                controller.setdefault('auto_sync',True)
                controller.setdefault('app',controller.get('path'))
                controller.setdefault('revert_within_seconds',duration_seconds(controller['interval']))
        ctx["source_format"] = "advanced (72 h counters, OTLP, change events)"
        ctx["observation_window_minutes"] = self.window_minutes
        ctx["notes"] = d.get("notes", [])
        ctx['history_start'] = w['start']
        ctx['change_provenance'] = d.get('change_events', [])
        services = [ServiceInfo(*s) for s in DEFAULT_SERVICES]
        ds = Dataset(id=dataset_id, scenario=scenario if variant else d.get("scenario", scenario), title=d.get("title", scenario), reading="corrected",
                     window=Window(start, end, None), services=services, context=ctx, loaded_at=datetime.now(timezone.utc))

        metrics: list[MetricSeries] = []
        dest_total = dest_err = upstream_5xx = 0.0
        for n, c in enumerate(d.get("counters") or [], start=1):
            labels = {k: str(v) for k, v in (c.get("labels") or {}).items()}
            vals = c.get("values") or []
            gauge = c.get("type") == "gauge"
            value = next((v for v in reversed(vals) if v is not None), 0.0) if gauge else counter_delta(vals, points)
            metrics.append(MetricSeries(f"MET-{n:02d}", c["name"], labels, start, end, float(value)))
            if c["name"] == "istio_requests_total":
                code = labels.get("response_code", "")
                if (labels.get("reporter") == "destination" and labels.get("destination_service") == "payments-api"
                        and "pod" not in labels and "route" not in labels):
                    dest_total += value
                    dest_err += value if code.startswith("5") else 0
                elif labels.get("reporter") == "source" and labels.get("source_workload") == "payments-api" and code.startswith("5"):
                    upstream_5xx += value
        edge = {"service": "payments-api", "source": "gateway-edge", "derived_from": "istio_requests_total"}
        metrics.append(MetricSeries("MET-EDGE-T", "http_requests_total", edge, start, end, dest_total + upstream_5xx))
        metrics.append(MetricSeries("MET-EDGE-E", "http_requests_errors_total", edge, start, end, dest_err + upstream_5xx))

        spans: list[TraceSpan] = []
        for rs in (d.get("otlp") or {}).get("traces", {}).get("resourceSpans", []):
            svc = _attrs((rs.get("resource") or {}).get("attributes")).get("service.name", "unknown")
            for ss in rs.get("scopeSpans", []):
                for sp in ss.get("spans", []):
                    attrs = _attrs(sp.get("attributes"))
                    spans.append(TraceSpan(f"SPN-{len(spans) + 1:02d}", sp.get("traceId", ""), sp.get("spanId", ""),
                                           sp.get("parentSpanId") or None, svc, SPAN_KIND.get(sp.get("kind"), "UNSPECIFIED"),
                                           STATUS.get((sp.get("status") or {}).get("code", 0), "UNSET"), attrs))
        logs: list[LogLine] = []
        for rl in (d.get("otlp") or {}).get("logs", {}).get("resourceLogs", []):
            svc = _attrs((rl.get("resource") or {}).get("attributes")).get("service.name", "unknown")
            for sl in rl.get("scopeLogs", []):
                for rec in sl.get("logRecords", []):
                    attrs = _attrs(rec.get("attributes"))
                    body = (rec.get("body") or {}).get("stringValue", "")
                    logs.append(LogLine(f"LOG-{len(logs) + 1:02d}", _ns(rec.get("timeUnixNano", 0)),
                                        attrs.get("Service_Name") or svc, str(rec.get("severityText", "INFO")).lower(), body,
                                        rec.get("traceId") or None, attrs))
        logs.sort(key=lambda x: x.timestamp)

        changes: list[ChangeEvent] = []
        for n, ev in enumerate(d.get("change_events") or [], start=1):
            changes.append(self._change(n, ev))
        counters = [CounterSeries(f'MET-{n:02d}', c['name'], {k: str(v) for k, v in c.get('labels', {}).items()},
                                  parse_ts(w['start']), step, c.get('values', []), c.get('type', 'counter'))
                    for n, c in enumerate(d.get('counters', []), start=1)]
        return FixtureBundle(ds, [], metrics, logs, spans, [c for c in changes if c is not None], counters)

    @staticmethod
    def _change(n: int, ev: dict) -> ChangeEvent:
        src, at = ev.get("source", "git"), parse_ts(ev.get("at"))
        cid = f"CHG-{n:02d}"
        if src == "git":
            path = ev.get("path", "")
            folder, _, file = path.rpartition("/")
            kind = KIND_DIRS.get(folder.split("/")[-1], folder or "File")
            return ChangeEvent(cid, "git", ev.get("repo"), path, kind, file.rsplit(".", 1)[0], ev.get("field") or "(file)",
                               _s(ev.get("previous")), _s(ev.get("current")), ev.get("sha"), ev.get("author"), at,
                               ev.get("message", ""), bool(ev.get("is_emergency")), merged_at=at)
        if src == "gitops":
            return ChangeEvent(cid, "gitops", ev.get("app"), None, "Application", ev.get("app") or ev.get("name", "?"), "sync.revision", None,
                               ev.get("revision"), ev.get("revision"), ev.get("initiated_by"), at,
                               f"{ev.get('controller')} {ev.get('event')} {ev.get('result', '')}".strip(), False, synced_at=at)
        if src == "k8s_audit":
            kind, _, name = str(ev.get("resource", "?/?")).partition("/")
            return ChangeEvent(cid, "k8s_audit", None, None, {"destinationrule":"DestinationRule","virtualservice":"VirtualService","envoyfilter":"EnvoyFilter","configmap":"ConfigMap"}.get(kind,kind.capitalize()), name,
                               ev.get("field") or f"(verb {ev.get('verb')})", _s(ev.get("previous")), _s(ev.get("current",ev.get("value"))),
                               None, ev.get("user"), at, f"{ev.get('verb')} {ev.get('resource')}", False)
        return ChangeEvent(cid, src, ev.get("provider"), None, "FeatureFlag", ev.get("flag", "?"), "state",
                           _s(ev.get("previous")), _s(ev.get("current")), None, ev.get("actor"), at,
                           f"flag {ev.get('flag')} {ev.get('previous')} -> {ev.get('current')}", False)


def _s(v: Any) -> str | None:
    return None if v is None else str(v)
