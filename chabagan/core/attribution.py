"""R2: attribute a failure to a control-plane object, field and change - by mechanism, not recency.

Deterministic rules decide; the Reasoning port (LLM) only supplies log classifications, an
intent reading and the narrative. When the evidence does not support a specific object,
field and value, the engine declines, says what is missing, and uses "correlated with".
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Any

from .mesh import (FLAG_MODE, METRIC_MODE, MODE_FIELDS, MODE_TEXT, FailureMode, is_lower, leaf,
                   pool_field_priority, service_from_cluster)
from .model import ChangeEvent, LogLine, MetricSeries, ServiceInfo, TraceSpan
from .ports import LogClassification
from .timeutil import humanize_seconds, to_iso

STRENGTH = {"cause-counter": 3, "state": 2, "leading": 2, "log": 1, "span": 1, "symptom": 1}


@dataclass
class Signal:
    mode: FailureMode
    role: str
    count: float
    target: str | None
    evidence_kind: str
    evidence_id: str
    caller: str | None = None
    reporter: str | None = None
    detail: str = ""

    @property
    def strength(self) -> int:
        return STRENGTH.get(self.role, 0)


@dataclass
class EvidenceLink:
    kind: str                    # metric | log | span | change
    id: str
    why: str


@dataclass
class AttributionResult:
    status: str                  # attributed | declined
    statement: str               # "caused by" | "correlated with" | "no cause claimed"
    failure_mode: str
    failure_mode_text: str
    target: str | None           # constrained / failing dependency or replica
    caller: str | None
    reporter: str | None
    distinguishing_metric: dict | None
    leading_indicator: dict | None
    upstream_health: dict
    cause: dict | None
    evidence: list[EvidenceLink] = field(default_factory=list)
    ruled_out: list[dict] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    signals: list[dict] = field(default_factory=list)
    sources_searched: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    reading: str = "corrected"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class AttributionInput:
    metrics: list[MetricSeries]
    logs: list[LogLine]
    spans: list[TraceSpan]
    changes: list[ChangeEvent]
    log_classes: list[LogClassification]
    services: list[ServiceInfo]
    context: dict[str, Any]
    measured_at: str
    onset: datetime | None
    user_visible_errors: int
    excluded: dict[str, int]
    reading: str


# --------------------------------------------------------------------------- signals

def collect_signals(inp: AttributionInput) -> list[Signal]:
    sig: list[Signal] = []
    canary_totals = {tuple(sorted((k, v) for k, v in m.labels.items() if k != "status")): m.value
                     for m in inp.metrics if m.name == "http_requests_total" and m.labels.get("rollout") == "canary"}
    canary_target = _canary_target(inp)
    for m in inp.metrics:
        if m.value is None:
            continue
        if m.name in METRIC_MODE and m.value > 0:
            mode, role = METRIC_MODE[m.name]
            if role == "amplifier":
                continue
            target = service_from_cluster(m.labels.get("cluster")) or m.labels.get("workload")
            sig.append(Signal(mode, role, m.value, target, "metric", m.id, caller=m.labels.get("workload"),
                              reporter=m.labels.get("reporter"), detail=f"{m.name} = {m.value:,.0f}"))
        elif m.name == "istio_requests_total" and m.labels.get("response_flags") in FLAG_MODE and m.value > 0:
            sig.append(Signal(FLAG_MODE[m.labels["response_flags"]], "cause-counter", m.value,
                              m.labels.get("destination_service"), "metric", m.id,
                              caller=m.labels.get("source_workload"), reporter=m.labels.get("reporter"),
                              detail=f"{m.labels.get('response_code')} {m.labels['response_flags']} = {m.value:,.0f}"))
        elif m.name == "http_requests_errors_total" and m.labels.get("rollout") == "canary" and m.value > 0:
            key = tuple(sorted((k, v) for k, v in m.labels.items() if k != "status"))
            total = canary_totals.get(key)
            if total and m.value / total >= 0.5:
                sig.append(Signal(FailureMode.CANARY_FAILURE, "cause-counter", m.value, canary_target, "metric", m.id,
                                  detail=f"canary errors {m.value:,.0f} of {total:,.0f} ({m.value / total:.0%})"))
        elif m.name == "kube_pod_status_ready" and m.value == 0:
            sig.append(Signal(FailureMode.POD_CRASH, "state", 1, m.labels.get("pod"), "metric", m.id,
                              detail=f"pod {m.labels.get('pod')} not ready"))
        elif m.name == "kube_deployment_status_replicas_ready" and m.value == 0:
            sig.append(Signal(FailureMode.UPSTREAM_DOWN, "state", 1, m.labels.get("deployment"), "metric", m.id,
                              detail=f"{m.labels.get('deployment')} has 0 ready replicas"))

    by_trace = defaultdict(list)
    for s in inp.spans:
        by_trace[s.trace_id].append(s)
    for s in inp.spans:
        code = s.http_status()
        if s.status_code != "ERROR" and (code or 0) < 500 and code != 429:
            continue
        flags = str(s.attributes.get("response_flags") or "-")
        tgt = s.attributes.get("server.address") if s.span_kind == "CLIENT" else s.service
        caller = s.service if s.span_kind == "CLIENT" else None
        if s.attributes.get("subset") == "canary" or s.attributes.get("rollout") == "canary":
            sig.append(Signal(FailureMode.CANARY_FAILURE, "span", 1, canary_target or tgt, "span", s.id, caller=caller))
        elif flags in FLAG_MODE:
            if flags == "UC" and s.attributes.get("k8s.pod.name"):
                tgt = s.attributes["k8s.pod.name"]
            sig.append(Signal(FLAG_MODE[flags], "span", 1, tgt, "span", s.id, caller=caller, detail=f"flag {flags}"))
        elif code == 429:
            sig.append(Signal(FailureMode.RATE_LIMITED, "span", 1, s.service, "span", s.id))
        elif s.span_kind == "SERVER" and s.service != inp.measured_at:
            has_failing_child = any(c.parent_span_id == s.span_id and c.status_code == "ERROR" for c in by_trace[s.trace_id])
            if not has_failing_child:
                sig.append(Signal(FailureMode.UPSTREAM_ERROR, "span", 1, s.service, "span", s.id,
                                  detail="SERVER span returned 5xx with no mesh flag"))

    for lc in inp.log_classes:
        if lc.mode in (FailureMode.UNKNOWN.value, "none"):
            continue
        log = next((x for x in inp.logs if x.id == lc.log_id), None)
        tgt = _log_target(log, lc)
        sig.append(Signal(FailureMode(lc.mode), "log", 1, tgt, "log", lc.log_id, detail=lc.rationale))
    return sig


def _canary_target(inp: AttributionInput) -> str | None:
    for route in inp.context.get("active_canary_routes", []) or []:
        for s in inp.spans:
            if s.attributes.get("subset") == "canary" and s.attributes.get("server.address"):
                return s.attributes["server.address"]
        return route.get("route")
    return None


def _log_target(log: LogLine | None, lc: LogClassification) -> str | None:
    if log is None:
        return None
    import json
    try:
        body = json.loads(log.message)
    except (ValueError, TypeError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    if lc.mode == FailureMode.POD_CRASH.value:
        return body.get("pod")
    if lc.mode == FailureMode.UPSTREAM_DOWN.value:
        return log.service
    return body.get("upstream") or service_from_cluster(log.extra.get("upstream_cluster")) or log.service


def dominant_mode(signals: list[Signal]) -> tuple[FailureMode, str | None]:
    if not signals:
        return FailureMode.UNKNOWN, None
    by_mode: dict[FailureMode, list[Signal]] = defaultdict(list)
    for s in signals:
        by_mode[s.mode].append(s)

    def score(mode: FailureMode) -> tuple[int, float, int]:
        ss = by_mode[mode]
        top = max(s.strength for s in ss)
        return top, sum(s.count for s in ss if s.strength == top), len(ss)

    mode = max(by_mode, key=score)
    if mode == FailureMode.UPSTREAM_DOWN and FailureMode.HOST_EJECTION in by_mode:
        mode = FailureMode.HOST_EJECTION
    if mode == FailureMode.RETRIES_EXHAUSTED and FailureMode.UPSTREAM_ERROR in by_mode:
        mode = FailureMode.UPSTREAM_ERROR
    targets: dict[str, float] = defaultdict(float)
    for s in by_mode[mode]:
        if s.target:
            targets[s.target] += s.strength * 10 + 1
    return mode, (max(targets, key=targets.get) if targets else None)


# --------------------------------------------------------------------------- health

def upstream_health(inp: AttributionInput, target: str | None) -> dict:
    facts, verdict = [], "unknown"
    if not target:
        return {"verdict": verdict, "facts": facts}
    for m in inp.metrics:
        if m.name == "kube_deployment_status_replicas_ready" and m.labels.get("deployment") == target:
            facts.append({"id": m.id, "kind": "metric", "fact": f"{target}: {m.value:.0f} ready replicas"})
            verdict = "down" if m.value == 0 else "healthy"
        if m.name == "envoy_cluster_outlier_detection_ejections_active" and service_from_cluster(m.labels.get("cluster")) == target and m.value > 0:
            facts.append({"id": m.id, "kind": "metric", "fact": f"{m.value:.0f} {target} hosts ejected by the caller's outlier detection"})
    for s in inp.spans:
        if s.service == target and s.span_kind == "SERVER":
            ok = s.status_code == "OK"
            facts.append({"id": s.id, "kind": "span", "fact": f"{target} SERVER span {'OK' if ok else 'ERROR'} ({s.http_status()})"})
            if ok and verdict == "unknown":
                verdict = "healthy"
    for lg in inp.logs:
        if lg.service == target:
            low = lg.message.lower()
            if '"status":200' in low.replace(" ", "") or "request served" in low:
                facts.append({"id": lg.id, "kind": "log", "fact": f"{target} still serving requests: {lg.message[:80]}"})
                if verdict == "unknown":
                    verdict = "healthy"
            if lg.level in ("fatal", "panic") or "panic" in low:
                facts.append({"id": lg.id, "kind": "log", "fact": f"{target} crashed: {lg.message[:90]}"})
                verdict = "down"
    return {"verdict": verdict, "facts": facts}


# --------------------------------------------------------------------------- candidates

def _expand_platform_actions(inp: AttributionInput) -> list[ChangeEvent]:
    """A recorded platform remediation is itself a change event (scenario H: the roll-back
    re-applied the previous revision's value)."""
    out = list(inp.changes)
    att = inp.context.get("remediation_attempt")
    if att and att.get("target"):
        kind, _, name = att["target"].partition("/")
        prior = [c for c in inp.changes if c.object_kind == kind and c.object_name == name]
        prior.sort(key=lambda c: c.committed_at.timestamp() if c.committed_at else float("-inf"))
        last = prior[-1] if prior else None
        from .timeutil import parse_ts
        out.append(ChangeEvent(
            id="ACT-" + (att.get("action") or "action"), source="platform_action", repository=None, path=None,
            object_kind=kind, object_name=name, field=last.field if last else "(unknown field)",
            previous_value=last.current_value if last else None, current_value=str(att.get("applied_value")),
            commit_sha=None, author="cha-bagan-ops (platform action)", committed_at=parse_ts(att.get("at")),
            message=f"{att.get('action')} on {att['target']}: {att.get('note', '')}", is_emergency=False))
    return out


def _identity_ok(mode: FailureMode, c: ChangeEvent, target: str | None) -> bool:
    if mode == FailureMode.RATE_LIMITED:
        return True                       # the local limiter is identified by kind + field, not by host
    if target is None:
        return False
    if mode == FailureMode.CANARY_FAILURE:
        return c.object_name == f"{target}-canary" or (c.object_name == target and "[canary]" in c.field)
    return c.object_name == target        # exact identity, never similarity


def rank_candidates(inp: AttributionInput, mode: FailureMode, target: str | None,
                    metric_names: set[str]) -> tuple[list[ChangeEvent], list[dict]]:
    changes = _expand_platform_actions(inp)
    ruled: list[dict] = []
    if mode not in MODE_FIELDS:
        for c in changes:
            ruled.append({"alternative": f"{c.object_ref} {c.field} {c.previous_value} -> {c.current_value} ({c.commit_sha or c.id})",
                          "reason": f"this mechanism ({mode.value}) is not produced by a {c.object_kind} {leaf(c.field)} change; "
                                    + ("a retry policy amplifies failures but does not cause them" if "retries" in c.field else "no causal path"),
                          "evidence": [c.id]})
        return [], ruled
    kind, keys = MODE_FIELDS[mode]
    pool = []
    for c in changes:
        if c.object_kind != kind or not any(k in c.field for k in keys):
            ruled.append({"alternative": f"{c.object_ref} {c.field} ({c.commit_sha or c.id})",
                          "reason": f"different mechanism: a {c.object_kind} {leaf(c.field)} change cannot produce {mode.value}",
                          "evidence": [c.id]})
            continue
        if not _identity_ok(mode, c, target):
            ruled.append({"alternative": f"{c.object_ref} {c.field} ({c.commit_sha or c.id})",
                          "reason": f"different object: the evidence names {target}, not {c.object_name} "
                                    "(objects are matched by exact identity, never by name similarity)",
                          "evidence": [c.id]})
            continue
        pool.append(c)

    # superseded: an older change to the same object+field is no longer the live value
    live: list[ChangeEvent] = []
    by_key: dict[tuple, list[ChangeEvent]] = defaultdict(list)
    for c in pool:
        by_key[(c.object_ref, c.field)].append(c)
    for key, group in by_key.items():
        group.sort(key=lambda c: c.committed_at.timestamp() if c.committed_at else float("-inf"))
        latest = group[-1]
        syncs = [sync for sync in inp.changes if sync.source == 'gitops' and sync.commit_sha and sync.committed_at
                 and latest.committed_at and sync.committed_at > latest.committed_at
                 and any(term in sync.message.lower() for term in ('succeeded','drift corrected'))]
        for sync in sorted(syncs,key=lambda item:item.committed_at):
            applied = next((revision for revision in group if revision.commit_sha == sync.commit_sha), None)
            if applied:
                latest = replace(applied,synced_at=sync.committed_at)
        for older in (revision for revision in group if revision.id != latest.id):
            ruled.append({"alternative": f"{older.object_ref} {older.field} {older.previous_value} -> {older.current_value} "
                                         f"({older.commit_sha or older.id}, {to_iso(older.committed_at)})",
                          "reason": f"older revision on the same object: superseded by {latest.commit_sha or latest.id} "
                                    f"({latest.previous_value} -> {latest.current_value}), so {older.current_value} is not the live value",
                          "evidence": [older.id, latest.id]})
        live.append(latest)

    survivors = []
    for c in live:
        if mode in (FailureMode.POOL_OVERFLOW, FailureMode.RATE_LIMITED):
            lower = is_lower(c.current_value, c.previous_value)
            if lower is False:
                ruled.append({"alternative": f"{c.object_ref} {c.field} {c.previous_value} -> {c.current_value}",
                              "reason": "the limit was raised, which cannot cause overflow or shedding", "evidence": [c.id]})
                continue
        if mode in (FailureMode.HOST_EJECTION, FailureMode.UPSTREAM_DOWN):
            crash_logs = [lg for lg in inp.logs if (lg.level in ("fatal", "error") or "panic" in lg.message.lower())
                          and leaf(c.field) in lg.message and f"={c.current_value}" in lg.message.replace(" ", "")]
            ejection_cap_increased = mode == FailureMode.HOST_EJECTION and c.field.endswith('maxEjectionPercent') and is_lower(c.current_value,c.previous_value) is False
            if not crash_logs and is_lower(c.current_value, c.previous_value) is False and not ejection_cap_increased:
                ruled.append({"alternative": f"{c.object_ref} {c.field} {c.previous_value} -> {c.current_value} ({c.commit_sha or c.id})",
                              "reason": f"raised the value to {c.current_value}; no crash or ejection evidence references this value",
                              "evidence": [c.id]})
                continue
        survivors.append(c)

    # within one commit prefer the field the distinguishing counter implicates
    order = pool_field_priority(metric_names)

    def priority(c: ChangeEvent) -> tuple:
        pri = next((i for i, fld in enumerate(order) if fld in c.field), len(order))
        return (c.source != "platform_action", pri, -(c.committed_at.timestamp() if c.committed_at else 0))

    survivors.sort(key=priority)
    return survivors, ruled


# --------------------------------------------------------------------------- main entry

def attribute(inp: AttributionInput) -> AttributionResult:
    signals = collect_signals(inp)
    mode, target = dominant_mode(signals)
    mode_sigs = [s for s in signals if s.mode == mode or
                 (mode == FailureMode.UPSTREAM_ERROR and s.mode == FailureMode.RETRIES_EXHAUSTED) or
                 (mode == FailureMode.HOST_EJECTION and s.mode == FailureMode.UPSTREAM_DOWN)]
    caller = next((s.caller for s in mode_sigs if s.caller), None)
    reporter = next((s.reporter for s in mode_sigs if s.reporter), None)
    metric_names = {m.name for m in inp.metrics if (m.value or 0) > 0}
    res = AttributionResult(
        status="declined", statement="no cause claimed", failure_mode=mode.value, failure_mode_text=MODE_TEXT[mode],
        target=target, caller=caller, reporter=reporter, distinguishing_metric=None, leading_indicator=None,
        upstream_health=upstream_health(inp, target if mode not in (FailureMode.RATE_LIMITED, FailureMode.POD_CRASH) else None),
        cause=None, reading=inp.reading,
        signals=[{"mode": s.mode.value, "role": s.role, "evidence": s.evidence_id, "target": s.target, "detail": s.detail, "count": s.count}
                 for s in signals],
        sources_searched=sorted({c.source for c in inp.changes} | {"git", "gitops", "k8s_audit", "feature_flag", "platform_action"}),
    )
    if mode == FailureMode.UNKNOWN:
        res.missing.append("no mesh, health or application signal explains the failures")
        res.notes.append("anomaly detected but no failure mode could be classified; review requested")
        return res

    _pick_metrics(res, inp, mode, target)
    candidates, ruled = rank_candidates(inp, mode, target, metric_names)
    res.ruled_out.extend(ruled)

    if mode == FailureMode.POD_CRASH:
        _pod_cause(res, inp, target)
    elif candidates:
        c = candidates[0]
        related = [x for x in candidates[1:] if x.commit_sha and x.commit_sha == c.commit_sha]
        for other in candidates[1:]:
            if other not in related:
                res.ruled_out.append({"alternative": f"{other.object_ref} {other.field} ({other.commit_sha or other.id})",
                                      "reason": f"ranked below {c.commit_sha or c.id}: weaker mechanism match", "evidence": [other.id]})
        res.cause = _cause_dict(c, related, inp)
        res.evidence.append(EvidenceLink("change", c.id, f"{c.source} change to {c.object_ref} {c.field} {c.previous_value} -> {c.current_value}"))
    else:
        res.missing.append(f"no change event in any searched source ({', '.join(res.sources_searched)}) "
                           f"modifies a {MODE_FIELDS.get(mode, ('', ()))[0] or 'configuration'} field that can produce {mode.value}")

    _pick_log_and_span(res, inp, mode, target)
    _alternatives(res, inp, mode, target)
    kinds = {e.kind for e in res.evidence}
    for k in ("metric", "log", "span"):
        if k not in kinds:
            res.missing.append(f"no {k} evidence for this mechanism")
    if res.cause and res.cause.get('source') in ('git','gitops','k8s_audit','feature_flag') and (
            res.cause.get('previous_value') is None or res.cause.get('current_value') is None):
        res.missing.append('Exact before/after values are missing; a correlated patch is not a proven causal field change')
    if res.cause and not res.missing:
        res.status, res.statement = "attributed", "caused by"
    elif res.cause:
        res.status, res.statement = "declined", "correlated with"
        res.notes.append("a candidate exists but evidence is incomplete; reported as a correlation and sent for review")
    else:
        res.status, res.statement = "declined", "no cause claimed"
    _timing_notes(res, inp)
    return res


def _pick_metrics(res: AttributionResult, inp: AttributionInput, mode: FailureMode, target: str | None) -> None:
    def md(m: MetricSeries, why: str) -> dict:
        return {"id": m.id, "name": m.name, "labels": m.labels, "value": m.value, "why": why}

    mm = {m.name: m for m in inp.metrics}
    if mode == FailureMode.POOL_OVERFLOW:
        pend = mm.get("envoy_cluster_upstream_rq_pending_overflow")
        cx = mm.get("envoy_cluster_upstream_cx_overflow")
        if inp.reading == "corrected":
            if pend:
                res.distinguishing_metric = md(
                    pend,
                    "counts the 503s (flag UO) rejected in the caller's sidecar because the pending-request limit is reached "
                    "(corrected reading, Section 17 item 2)",
                )
                if cx:
                    res.leading_indicator = md(
                        cx, "connection-pool limit reached; fires first and signals pool pressure (corrected reading)"
                    )
            elif cx:
                res.distinguishing_metric = md(
                    cx, "only available pool-overflow counter; pending-overflow is absent"
                )
            if pend and cx:
                res.notes.append(
                    "Corrected reading selected: upstream_rq_pending_overflow counts the UO 503s; "
                    "upstream_cx_overflow is the earlier pool-pressure signal. Part I treats cx_overflow as distinguishing."
                )
        else:
            if cx:
                res.distinguishing_metric = md(
                    cx, "connection-pool limit reached; distinguishing pool-pressure signal (Part I reading)"
                )
            if pend:
                res.leading_indicator = md(
                    pend,
                    "related pending-request overflow counter; the corrected reading interprets it as the UO 503 count",
                )
            if cx and pend:
                res.notes.append(
                    "Part I reading selected: upstream_cx_overflow distinguishes the pool failure; "
                    "upstream_rq_pending_overflow is the related counter. The corrected reading treats pending_overflow as the UO 503 count."
                )
        if not res.distinguishing_metric and pend:
            res.distinguishing_metric = md(
                pend, "only available pool-overflow counter; upstream_cx_overflow is absent"
            )
            res.notes.append("upstream_cx_overflow is absent; the available pending-overflow counter is shown as a fallback.")
        if not pend and not cx:
            res.notes.append("pool-overflow counters absent (proxy stats may be trimmed); mode inferred from response flag UO")
    elif mode == FailureMode.RATE_LIMITED:
        m = mm.get("envoy_http_local_rate_limited")
        if m:
            res.distinguishing_metric = md(m, "requests shed by the mesh local rate limiter (429 RL), separate from application 503s")
    elif mode == FailureMode.CANARY_FAILURE:
        m = next((m for m in inp.metrics if m.name == "http_requests_errors_total" and m.labels.get("rollout") == "canary"), None)
        if m:
            res.distinguishing_metric = md(m, "errors carried by the canary rollout label, separate from stable traffic")
    elif mode in (FailureMode.HOST_EJECTION, FailureMode.UPSTREAM_DOWN):
        m = mm.get("envoy_cluster_outlier_detection_ejections_active") or mm.get("kube_deployment_status_replicas_ready")
        if m:
            res.distinguishing_metric = md(m, "hosts ejected / no ready replicas: the upstream really is down (not a limit we set)")
    elif mode == FailureMode.POD_CRASH:
        m = next((m for m in inp.metrics if m.name == "kube_pod_status_ready" and m.value == 0), None)
        if m:
            res.distinguishing_metric = md(m, "one replica not ready; the other replicas serve")
    elif mode in (FailureMode.UPSTREAM_ERROR, FailureMode.RETRIES_EXHAUSTED):
        r = mm.get("envoy_cluster_upstream_rq_retry")
        if r:
            ok = mm.get("envoy_cluster_upstream_rq_retry_success")
            why = "retried attempts against the upstream" + (f"; retry_success = {ok.value:.0f}: retries never help" if ok else "")
            res.distinguishing_metric = md(r, why)
    if res.distinguishing_metric:
        res.evidence.append(EvidenceLink("metric", res.distinguishing_metric["id"], res.distinguishing_metric["why"]))
    if res.leading_indicator and res.leading_indicator["id"] != (res.distinguishing_metric or {}).get("id"):
        res.evidence.append(EvidenceLink("metric", res.leading_indicator["id"], res.leading_indicator["why"]))
    if not res.distinguishing_metric:
        generic = next((m for m in inp.metrics if m.name == "http_requests_errors_total"
                        and m.labels.get("source") == inp.measured_at), None)
        if generic:
            res.evidence.append(EvidenceLink("metric", generic.id, "user-visible error counter at the edge (not mechanism-specific)"))


def _pick_log_and_span(res: AttributionResult, inp: AttributionInput, mode: FailureMode, target: str | None) -> None:
    classes = {lc.log_id: lc for lc in inp.log_classes}
    logs = [lg for lg in inp.logs if classes.get(lg.id) and classes[lg.id].mode in
            (mode.value, FailureMode.UPSTREAM_DOWN.value if mode == FailureMode.HOST_EJECTION else mode.value,
             FailureMode.RETRIES_EXHAUSTED.value if mode == FailureMode.UPSTREAM_ERROR else mode.value)]
    if not logs and res.cause:
        logs = [lg for lg in inp.logs if res.cause["object"] in lg.message]
    for lg in logs[:2]:
        lc = classes.get(lg.id)
        res.evidence.append(EvidenceLink("log", lg.id, (lc.rationale if lc else f"references {res.cause['object']}")))
    spans = []
    for s in inp.spans:
        flags = str(s.attributes.get("response_flags") or "-")
        hit = (flags in FLAG_MODE and FLAG_MODE[flags] == mode) or \
              (mode == FailureMode.CANARY_FAILURE and (s.attributes.get("subset") == "canary" or s.attributes.get("rollout") == "canary")) or \
              (mode == FailureMode.RATE_LIMITED and s.http_status() == 429) or \
              (mode == FailureMode.HOST_EJECTION and flags == "UH") or \
              (mode == FailureMode.POD_CRASH and s.attributes.get("k8s.pod.name") == target) or \
              (mode == FailureMode.UPSTREAM_ERROR and (flags == "URX" or (s.span_kind == "SERVER" and s.service == target and s.status_code == "ERROR")))
        if hit:
            spans.append(s)
    for s in spans[:2]:
        why = f"{s.span_kind} span of {s.service}"
        if s.span_kind == "CLIENT":
            why += f" calling {s.attributes.get('server.address')} (flag {s.attributes.get('response_flags', '-')})"
            peers = [x for x in inp.spans if x.trace_id == s.trace_id and x.service == s.attributes.get("server.address") and x.span_kind == "SERVER"]
            if not peers and mode == FailureMode.POOL_OVERFLOW:
                why += f"; no {s.attributes.get('server.address')} SERVER span in trace {s.trace_id}: the request never reached the upstream"
        res.evidence.append(EvidenceLink("span", s.id, why))


def _cause_dict(c: ChangeEvent, related: list[ChangeEvent], inp: AttributionInput) -> dict:
    provenance = next((p for p in inp.context.get('change_provenance', []) if p.get('sha') == c.commit_sha and p.get('field') == c.field), {}) if c.commit_sha else {}
    return {
        'merged_by':provenance.get('merged_by'), 'signed':provenance.get('signed'),
        "object_kind": c.object_kind, "object_name": c.object_name, "object": c.object_ref, "field": c.field,
        "previous_value": c.previous_value, "current_value": c.current_value, "change_event": c.commit_sha or c.id,
        "change_id": c.id, "source": c.source, "repository": c.repository, "path": c.path, "commit_sha": c.commit_sha,
        "author": c.author, "committed_at": to_iso(c.committed_at), "merged_at": to_iso(c.merged_at),
        "synced_at": to_iso(c.synced_at), "message": c.message, "is_emergency": c.is_emergency,
        "related_changes": [{"id": r.id, "field": r.field, "previous_value": r.previous_value, "current_value": r.current_value,
                             "note": "same commit; per Section 17 item 3 this is the limit that turns queueing into fast 503 UO"
                             if "PendingRequests" in r.field else "same commit"} for r in related],
    }


def _pod_cause(res: AttributionResult, inp: AttributionInput, pod: str | None) -> None:
    if not pod:
        res.missing.append("pod name not present in the evidence")
        return
    restarts = next((m for m in inp.metrics if m.name == "kube_pod_container_status_restarts_total" and m.labels.get("pod") == pod), None)
    deployment = pod.rsplit("-", 2)[0] if pod.count("-") >= 2 else pod
    res.cause = {
        "object_kind": "Pod", "object_name": pod, "object": f"Pod/{pod}", "field": "status.ready",
        "previous_value": "true", "current_value": f"false (CrashLoopBackOff{f', {restarts.value:.0f} restarts' if restarts else ''})",
        "change_event": "pod state transition (kube state metrics)", "change_id": restarts.id if restarts else None,
        "source": "k8s_state", "repository": None, "path": None, "commit_sha": None, "author": None, "committed_at": None,
        "merged_at": None, "synced_at": None, "message": "", "is_emergency": False, "related_changes": [],
        "workload": deployment,
    }
    res.notes.append(f"no configuration change in any searched source; the failure is confined to replica {pod} of {deployment}")
    if restarts:
        res.evidence.append(EvidenceLink("metric", restarts.id, f"{pod} restarted {restarts.value:.0f} times"))


def _alternatives(res: AttributionResult, inp: AttributionInput, mode: FailureMode, target: str | None) -> None:
    caller = res.caller or next((s.service for s in inp.spans if s.span_kind == "CLIENT"), None)
    health = res.upstream_health
    if mode == FailureMode.POOL_OVERFLOW:
        if caller:
            res.ruled_out.append({"alternative": f"{caller} is broken (restart or scale it)",
                                  "reason": f"the 503s carry flag UO, set by {caller}'s own sidecar when its connection pool to {target} is full; "
                                            f"{caller} is the victim. Restarting it does not change the configured limit.",
                                  "evidence": [e.id for e in res.evidence if e.kind in ("span", "metric")][:2]})
        if health["verdict"] == "healthy":
            res.ruled_out.append({"alternative": f"{target} is down",
                                  "reason": f"{target} is healthy and still serving: " + "; ".join(f["fact"] for f in health["facts"]),
                                  "evidence": [f["id"] for f in health["facts"]]})
    elif mode == FailureMode.CANARY_FAILURE:
        stable = next((m for m in inp.metrics if m.name == "http_requests_errors_total" and m.labels.get("rollout") == "stable"), None)
        stable_t = next((m for m in inp.metrics if m.name == "http_requests_total" and m.labels.get("rollout") == "stable"), None)
        if stable and stable_t:
            res.ruled_out.append({"alternative": f"the stable {target} (whole service) is broken",
                                  "reason": f"stable traffic fails at {stable.value / stable_t.value:.2%} ({stable.value:,.0f} of {stable_t.value:,.0f}); "
                                            "the spike is confined to the canary subset",
                                  "evidence": [stable.id, stable_t.id]})
    elif mode == FailureMode.RATE_LIMITED:
        app = next((m for m in inp.metrics if m.name == "http_requests_errors_total" and m.labels.get("status") == "503"), None)
        res.ruled_out.append({"alternative": "an application failure behind the edge",
                              "reason": "the shed requests are 429 with flag RL from the edge limiter, answered before the application saw them"
                                        + (f"; genuine application 503s are only {app.value:,.0f}" if app else ""),
                              "evidence": [app.id] if app else []})
    elif mode == FailureMode.POD_CRASH:
        ready = next((m for m in inp.metrics if m.name == "kube_deployment_status_replicas_ready"), None)
        spec = next((m for m in inp.metrics if m.name == "kube_deployment_spec_replicas"), None)
        dep = (res.cause or {}).get("workload", "the service")
        res.ruled_out.append({"alternative": f"{dep} (the whole service) is broken",
                              "reason": (f"{ready.value:.0f} of {spec.value:.0f} replicas ready" if ready and spec else "other replicas serve")
                                        + f"; failures are confined to replica {target}",
                              "evidence": [m.id for m in (ready, spec) if m]})
    elif mode == FailureMode.UPSTREAM_ERROR:
        res.notes.append(f"{target} genuinely returns 5xx (its own SERVER span fails with no mesh flag); retries amplify but do not cause it")
    elif mode == FailureMode.HOST_EJECTION:
        res.notes.append(f"{target} is really down ({health['verdict']}): this is not a limit we configured rejecting traffic")
    if not res.ruled_out:
        res.ruled_out.append({"alternative": "the service reporting the errors is the broken thing",
                              "reason": "the mechanism points at " + (target or "another component"), "evidence": []})


def _timing_notes(res: AttributionResult, inp: AttributionInput) -> None:
    if not res.cause or not res.cause.get("committed_at") or not inp.onset:
        return
    from .timeutil import parse_ts
    committed = parse_ts(res.cause["committed_at"])
    delta = (inp.onset - committed).total_seconds()
    if delta < 0:
        res.notes.append(f"commit time is {humanize_seconds(delta)} AFTER the first user-visible failure "
                         "(the Part I fixture's timing is inconsistent, Section 17 item 10); attributed by mechanism, not timing")
    else:
        res.notes.append(f"change landed {humanize_seconds(delta)} before the first user-visible failure")
    if res.cause.get("merged_at") or res.cause.get("synced_at"):
        res.notes.append(f"commit {res.cause['committed_at']}, merge {res.cause.get('merged_at')}, sync {res.cause.get('synced_at')} recorded separately")
