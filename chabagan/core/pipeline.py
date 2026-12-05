"""The chain as Pipes and Filters: typed stage outputs; any stage can end the chain with a
recorded reason. Checkpoint 1 runs Collect -> Observe -> Correlate -> Attribute -> Assess;
Decide/Remediate/Verify/Learn extend the same chain."""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any, Callable

from .attribution import AttributionInput, AttributionResult, attribute
from .blast import BlastRadius, Severity, assess_severity, compute_blast_radius
from .config import SloConfig
from .detection import DetectionResult, RowWindow, metric_detect, replay_detect
from .guardrails import InjectionFlag, scan_text
from .model import ChangeEvent, CounterSeries, Dataset, LogLine, MetricSeries, RequestObservation, TraceSpan
from .ports import (Observer, ChangeEventQuery, IntentJudgement, LogClassification, LogQuery, MetricsQuery, Narrative, Reasoning,
                    ReasoningMeta, RequestQuery, TraceQuery)
from .slo.budget import BudgetUsage, budget_usage
from .slo.burn import BurnResult, evaluate_ladder
from .slo.exclusions import build_rules
from .slo.indicator import Indicator, indicator_from_metrics, indicator_from_requests
from .slo.timeseries import evaluate_history


class ChainStopped(Exception):
    def __init__(self, stage: str, reason: str):
        self.stage, self.reason = stage, reason
        super().__init__(f"{stage}: {reason}")


@dataclass
class Telemetry:                       # Collect ->
    dataset: Dataset
    requests: list[RequestObservation]
    metrics: list[MetricSeries]
    logs: list[LogLine]
    spans: list[TraceSpan]
    changes: list[ChangeEvent]
    counters: list[CounterSeries] = field(default_factory=list)


@dataclass
class Observation:                     # Observe ->
    service: str
    indicator: Indicator
    indicator_metrics: Indicator | None
    burn: BurnResult
    budget: BudgetUsage
    detection: DetectionResult | None
    onset_offset: int | None
    paths_agree: bool | None
    history: dict | None = None


@dataclass
class Correlation:                     # Correlate ->
    log_classes: list[LogClassification]
    log_meta: ReasoningMeta
    injections: list[InjectionFlag]
    joins: list[dict]
    gaps: list[str]


@dataclass
class Attribution:                     # Attribute ->
    result: AttributionResult
    intent: IntentJudgement | None
    intent_meta: ReasoningMeta | None
    narrative: Narrative
    narrative_meta: ReasoningMeta
    trace_interpretation: Narrative | None = None
    trace_meta: ReasoningMeta | None = None


@dataclass
class Assessment:                      # Assess (first half of Decide) ->
    blast: BlastRadius
    severity: Severity


@dataclass
class StageRecord:
    stage: str
    ok: bool
    duration_ms: int
    note: str = ""


@dataclass
class Analysis:
    telemetry: Telemetry
    observation: Observation | None = None
    correlation: Correlation | None = None
    attribution: Attribution | None = None
    assessment: Assessment | None = None
    stages: list[StageRecord] = field(default_factory=list)
    stopped: ChainStopped | None = None
    observer: Observer | None = None


@dataclass
class Ports:
    requests: RequestQuery
    metrics: MetricsQuery
    logs: LogQuery
    traces: TraceQuery
    changes: ChangeEventQuery
    reasoning: Reasoning
    observer: Observer | None = None


# ------------------------------------------------------------------ stages

def collect(ports: Ports, dataset: Dataset) -> Telemetry:
    did = dataset.id
    return Telemetry(dataset, ports.requests.requests(did), ports.metrics.series(did), ports.logs.logs(did),
                     ports.traces.spans(did), ports.changes.changes(did),
                     ports.metrics.counters(did) if hasattr(ports.metrics, 'counters') else [])


def scope_edge(tel: Telemetry, service: str) -> Telemetry:
    """Separate edge roots; shared dependencies need a trace connecting them to this root."""
    traces = {s.trace_id for s in tel.spans if s.service == service}
    reachable = {service} | {s.service for s in tel.spans if s.trace_id in traces}

    def owned(value):
        return any(str(value) == name or str(value).startswith(name + '-') or
                   ('|' + name) in str(value) for name in reachable)

    return replace(tel, requests=[r for r in tel.requests if r.service == service],
                   metrics=[m for m in tel.metrics if any(owned(v) for v in m.labels.values())],
                   logs=[lg for lg in tel.logs if lg.service in reachable],
                   spans=[s for s in tel.spans if s.trace_id in traces],
                   changes=[c for c in tel.changes if owned(c.object_name)])


def edge_service(cfg: SloConfig, dataset: Dataset) -> str:
    """The SLO'd service measured at the edge (from configuration, cross-checked with the fixture)."""
    seen = {s.id for s in dataset.services}
    for name, slo in cfg.services.items():
        if slo.edge_path and (not seen or name in seen):
            return name
    return next(iter(cfg.services))


def observe(tel: Telemetry, cfg: SloConfig, detect: bool, service: str | None = None) -> Observation:
    service = service or edge_service(cfg, tel.dataset)
    slo = cfg.slo_for(service)
    rules = build_rules(cfg.exclusions)
    rows = [r for r in tel.requests if r.service == service]
    ind_m = indicator_from_metrics(tel.metrics, rules, service, slo.measured_at)
    trace_ids = {span.trace_id for span in tel.spans if span.service == service}
    reachable = {service} | {span.service for span in tel.spans if span.trace_id in trace_ids}
    health_names = {'up', 'kube_pod_status_ready', 'kube_deployment_status_replicas_ready'}
    detection_metrics = [m for m in tel.metrics if m.name not in health_names or
                         any(str(v) == s or str(v).startswith(s + '-') for v in m.labels.values() for s in reachable)]
    if not rows and (not ind_m or not ind_m.total):
        raise ChainStopped('observe', f'{service}: telemetry unavailable; no rows borrowed from another service')
    observed = tel.dataset.window.seconds
    if not rows and ind_m:
        # metric-only dataset (Part II counters): the indicator comes from the metric path; within the
        # window the counter increase is spread evenly (only window aggregates are held)
        ind = ind_m
        burn = evaluate_ladder(lambda s: (ind.errors * min(s, observed) / observed, ind.total * min(s, observed) / observed),
                               observed, slo.objective, cfg)
        detection = metric_detect(ind, detection_metrics, cfg, slo.objective, observed) if detect else None
        historical = evaluate_history(tel.counters, service, cfg, not tel.dataset.context.get("live_capture"))
        if historical:
            burn = historical.burn
            if detection:
                extra = [f"latency SLI below target on {r['route']}" for r in historical.details['latency_slis'] if r['firing']]
                extra += [f"merchant {r['merchant']} SLO failing" for r in historical.details['merchant_slis'] if r['firing']]
                if historical.details['no_data']:
                    extra.append('telemetry scrape gap: current SLO is unavailable')
                if extra:
                    detection.detected = True
                    detection.detected_at_offset = detection.detected_at_offset or int(observed)
                    detection.reasons.extend(extra)
        return Observation(service, ind, ind_m, burn, budget_usage(slo, ind.errors, ind.total, observed), detection, None, None,
                           historical.details if historical else None)
    ind = indicator_from_requests(rows, rules)
    win = RowWindow(rows, rules)
    burn = evaluate_ladder(lambda s: win.stats(max(0.0, observed - s), observed + 1), observed, slo.objective, cfg)
    budget = budget_usage(slo, ind.errors, ind.total, observed)
    detection = replay_detect(rows, detection_metrics, rules, cfg, slo.objective, observed) if detect else None
    agree = None
    if ind_m:
        agree = abs(ind_m.error_rate - ind.error_rate) < 1e-3
    return Observation(service, ind, ind_m, burn, budget, detection, win.first_error_offset(), agree)


def correlate(tel: Telemetry, reasoning: Reasoning) -> Correlation:
    injections = [f for f in (
        [scan_text("log", lg.id, lg.message) for lg in tel.logs]
        + [scan_text("change", c.id, c.message) for c in tel.changes]
        + [scan_text("span", s.id, " ".join(str(v) for v in s.attributes.values())) for s in tel.spans]) if f]
    classes, meta = reasoning.classify_logs(tel.logs)
    span_traces = {s.trace_id for s in tel.spans}
    joins, gaps = [], list(tel.dataset.context.get("query_gaps", []))
    for lg in tel.logs:
        if not lg.trace_id:
            gaps.append(f"{lg.id}: log line carries no trace_id; cannot be joined to a span")
        elif lg.trace_id in span_traces:
            joins.append({"log": lg.id, "trace_id": lg.trace_id,
                          "spans": [s.id for s in tel.spans if s.trace_id == lg.trace_id]})
        else:
            gaps.append(f"{lg.id}: trace {lg.trace_id} has no stored span (sampled out or not exported)")
    ids = {s.span_id for s in tel.spans}
    for span in tel.spans:
        if span.parent_span_id and span.parent_span_id not in ids:
            gaps.append(f'{span.id}: parent span {span.parent_span_id} absent; partial trace, sampling or split collector routing')
    return Correlation(classes, meta, injections, joins, gaps)


def run_attribution(tel: Telemetry, obs: Observation, cor: Correlation, cfg: SloConfig, reasoning: Reasoning,
                    measured_at: str) -> Attribution:
    onset = (tel.dataset.window.start + timedelta(seconds=obs.onset_offset)) if obs.onset_offset is not None else None
    excluded = {e.rule_id: e.removed for e in obs.indicator.effects}
    inp = AttributionInput(tel.metrics, tel.logs, tel.spans, tel.changes, cor.log_classes, tel.dataset.services,
                           tel.dataset.context, measured_at, onset, obs.indicator.errors, excluded, tel.dataset.reading)
    res = attribute(inp)
    intent = intent_meta = None
    change, intent_facts = None, {}
    combined = getattr(reasoning, 'supports_combined_explanation', False)
    if res.cause and res.cause.get("source") in ("git", "gitops", "k8s_audit", "feature_flag"):
        change = next((c for c in tel.changes if c.id == res.cause["change_id"]), None)
        if change:
            intent_facts = {"decision_time": tel.dataset.context.get("decision_time") or tel.dataset.window.end.isoformat(),
                     "onset": onset.isoformat() if onset else None, "failure_mode": res.failure_mode,
                     "emergency_pattern": cfg.emergency_pattern, "upstream_health": res.upstream_health.get("verdict"),
                     "human_principals": tel.dataset.context.get("human_principals", [])}
            if not combined:
                intent, intent_meta = reasoning.judge_intent(change, intent_facts)
    evidence_ids = {m.id for m in tel.metrics} | {lg.id for lg in tel.logs} | {s.id for s in tel.spans} | {c.id for c in tel.changes}
    facts = {
        "status": res.status, "statement": res.statement, "failure_mode": res.failure_mode,
        "failure_mode_text": res.failure_mode_text, "target": res.target, "caller": res.caller, "cause": res.cause,
        "user_visible_error_rate": obs.indicator.error_rate, "raw_error_rate": obs.indicator.raw_error_rate,
        "burn_short": obs.burn.single_window.get("burn"), "missing": res.missing,
        "ruled_out": [r["alternative"] for r in res.ruled_out], "evidence": [e.id for e in res.evidence],
        "upstream_health": res.upstream_health.get("verdict"),
        "intent": intent.reading if intent else None,
    }
    if combined:
        intent, trace, narrative, meta = reasoning.explain(change, facts | intent_facts, tel.spans, evidence_ids)
        # One request serves three semantic tasks. Attribute all usage to the narrative to avoid triple charging.
        shared = replace(meta, tokens=0, duration_ms=0)
        return Attribution(res, intent, shared if intent else None, narrative, meta, trace, shared)
    trace, tmeta = reasoning.interpret_trace(tel.spans, {s.id for s in tel.spans})
    facts['trace_interpretation'] = trace.text
    facts['trace_unknowns'] = trace.unknowns
    narrative, nmeta = reasoning.narrate(facts, evidence_ids)
    return Attribution(res, intent, intent_meta, narrative, nmeta, trace, tmeta)


def assess(tel: Telemetry, obs: Observation, att: Attribution | None, cfg: SloConfig) -> Assessment:
    rules = build_rules(cfg.exclusions)
    attr = att.result.to_dict() if att else None
    rows = [r for r in tel.requests if r.service == obs.service]
    blast = compute_blast_radius(rows, rules, obs.indicator, tel.metrics, tel.dataset.services, attr,
                                 cfg.slo_for(obs.service).measured_at)
    severity = assess_severity(obs.burn, blast, attr, cfg)
    merchants = [r for r in (obs.history or {}).get('merchant_slis', []) if r['firing']]
    if merchants and not obs.burn.pages(cfg.page_actions):
        blast.scope = 'merchants'
        blast.notes.append('Merchant objectives breached: '+', '.join(r['merchant'] for r in merchants))
        severity = Severity('SEV-2', 'Measured merchant impact despite a passing global availability window.', severity.threshold)
    latency = [r for r in (obs.history or {}).get('latency_slis', []) if r['firing']]
    if latency and not obs.burn.pages(cfg.page_actions):
        blast.scope = 'routes'
        blast.routes = [{'route': r['route'], 'user_visible_errors': 0, 'user_visible_total': r['total'], 'error_rate': 0,
                         'latency_sli': r['sli'], 'latency_threshold_ms': r['threshold_ms']} for r in latency]
        blast.notes.append('Latency degradation is scoped to measured routes; availability is evaluated separately.')
        severity = Severity('SEV-2', 'Latency objective breached on the measured routes; availability does not page.', severity.threshold)
    return Assessment(blast, severity)


def _timed(analysis: Analysis, stage: str, fn, *args: Any):
    t0 = time.perf_counter()
    try:
        out = fn(*args)
        analysis.stages.append(StageRecord(stage, True, int((time.perf_counter() - t0) * 1000)))
        return out
    except ChainStopped:
        raise
    except Exception as exc:  # a stage failure ends the chain with a recorded reason
        analysis.stages.append(StageRecord(stage, False, int((time.perf_counter() - t0) * 1000), repr(exc)))
        raise ChainStopped(stage, f"stage failed: {exc!r}") from exc
    finally:
        if analysis.observer:
            analysis.observer.record('stage.'+stage, (time.perf_counter()-t0)*1000,
                                     bool(analysis.stages and analysis.stages[-1].stage == stage and analysis.stages[-1].ok))


def run_chain(ports: Ports, dataset: Dataset, cfg: SloConfig, detect: bool = True, service: str | None = None,
              on_detected: Callable[[Analysis], None] | None = None) -> Analysis:
    started = time.perf_counter()
    tel = collect(ports, dataset)
    if ports.observer:
        ports.observer.record('stage.collect', (time.perf_counter()-started)*1000)
    if service and sum(slo.edge_path for slo in cfg.services.values()) > 1:
        tel = scope_edge(tel, service)
    an = Analysis(tel, observer=ports.observer)
    an.stages.append(StageRecord("collect", True, 0, f"{len(tel.requests)} requests, {len(tel.metrics)} metric series, "
                                                     f"{len(tel.logs)} logs, {len(tel.spans)} spans, {len(tel.changes)} changes"))
    try:
        an.observation = _timed(an, "observe", observe, tel, cfg, detect, service)
        if detect and not an.observation.detection.detected:
            raise ChainStopped("observe", "nothing user-visible or anomalous in the replayed window: no incident")
        if detect and on_detected:
            on_detected(an)  # publish measured impact before potentially slow semantic reasoning
        an.correlation = _timed(an, "correlate", correlate, tel, ports.reasoning)
        measured_at = cfg.slo_for(an.observation.service).measured_at
        an.attribution = _timed(an, "attribute", run_attribution, tel, an.observation, an.correlation, cfg,
                                ports.reasoning, measured_at)
        an.assessment = _timed(an, "assess", assess, tel, an.observation, an.attribution, cfg)
    except ChainStopped as stop:
        an.stopped = stop
    return an
