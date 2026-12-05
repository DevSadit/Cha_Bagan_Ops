"""IncidentCommand: the driving port used by the API and UI.

Status changes go through the State machine; every change is written to the event store
together with its projection in one transaction. Processing state (what the pipeline did)
is kept apart from decision state (what a human decided)."""
from __future__ import annotations

from dataclasses import asdict
from datetime import timedelta
from threading import Lock
from typing import Any, Callable

from .config import AgentConfig, SloConfig
from .events import event
from .lifecycle import IncidentState, InvalidTransition, Status
from .model import Dataset
from .pipeline import Analysis, Ports, assess, observe, run_chain, collect
from .ports import AuditStore, Clock, Notification, Remediation, TelemetryIngest
from .slo.budget import remaining_fraction
from .timeutil import to_iso, parse_ts
from .workflow import WorkflowMixin

PLATFORM = ("cha-bagan-ops", "platform")


class DomainError(Exception):
    status = 400
    code = "BAD_REQUEST"

    def __init__(self, message: str, detail: str = "", code: str | None = None):
        super().__init__(message)
        self.message, self.detail = message, detail
        if code:
            self.code = code


class NotFound(DomainError):
    status, code = 404, "NOT_FOUND"


class Conflict(DomainError):
    status, code = 409, "CONFLICT"


class Forbidden(DomainError):
    status, code = 403, "FORBIDDEN"


class Invalid(DomainError):
    status, code = 422, "INVALID_INPUT"


class Unavailable(DomainError):
    status, code = 503, "UNAVAILABLE"


ROLES = {"sre", "platform_engineer", "service_owner", "engineering_manager"}


class IncidentService(WorkflowMixin):
    NotFound, Conflict, Invalid, Forbidden, Unavailable = NotFound, Conflict, Invalid, Forbidden, Unavailable

    def __init__(self, store: AuditStore, ingest: TelemetryIngest, ports: Ports, clock: Clock, audit_clock: Clock,
                 notifier: Notification, config_provider: Callable[[], SloConfig], remediation: Remediation,
                 agent_config_provider: Callable[[], AgentConfig]):
        self.store, self.ingest, self.ports = store, ingest, ports
        self.clock, self.audit_clock, self.notifier = clock, audit_clock, notifier
        self._config, self._agent_config = config_provider, agent_config_provider
        self.remediation = remediation
        self._replay_lock = Lock()

    @property
    def cfg(self) -> SloConfig:
        return self._config()

    @property
    def agent_cfg(self) -> AgentConfig:
        return self._agent_config()

    # thin method aliases used by the workflow mixin
    _check_actor = staticmethod(lambda actor, role: _check_actor(actor, role))
    _strip = staticmethod(lambda inc: _strip(inc))
    _summary = staticmethod(lambda inc: _summary(inc))

    # ---------------------------------------------------------------- datasets
    def scenarios(self) -> list[dict]:
        return self.ingest.available()

    def load_fixture(self, scenario: str, reading: str = "part1", dataset_id: str | None = None) -> Dataset:
        if reading not in ("part1", "corrected"):
            raise Invalid("reading must be 'part1' or 'corrected'", "field: reading")
        known = {s["id"] for s in self.ingest.available()}
        if scenario not in known:
            raise NotFound(f"unknown scenario {scenario!r}", f"available: {', '.join(sorted(known))}")
        bundle = self.ingest.load(scenario, reading, dataset_id or self.store.next_id("DS"))
        self.store.save_bundle(bundle)
        self.store.commit(None, [event("fixture_loaded", bundle.dataset.id, *PLATFORM, self.audit_clock.now(),
                                       f"scenario {scenario} ({reading}) loaded: {len(bundle.requests)} requests; "
                                       "loading detects nothing - replay it to let the platform decide")])
        return bundle.dataset

    def replay(self, dataset_id: str, actor: str = "sre-demo", role: str = "sre") -> dict:
        """Evaluate every configured edge SLO, preserving the primary response for older clients."""
        if not self._replay_lock.acquire(blocking=False):
            raise Conflict("A replay is already running. Wait for its investigation to finish before replaying again.",
                           "The detected incident is visible in GET /incidents while AI analysis runs.", "REPLAY_IN_PROGRESS")
        try:
            return self._replay_all(dataset_id, actor, role)
        finally:
            self._replay_lock.release()

    def _replay_all(self, dataset_id: str, actor: str, role: str) -> dict:
        self._dataset(dataset_id)
        results = [self._replay_service(dataset_id, name, actor, role)
                   for name, slo in self.cfg.services.items() if slo.edge_path]
        if not results:
            return dict(dataset_id=dataset_id, incident_id=None, detected=False, reason='no configured edge SLOs', services=[])
        primary = next((r for r in results if r['detected']), results[0])
        return primary | {'services': results, 'incident_ids': [r['incident_id'] for r in results if r.get('incident_id')]}

    def _replay_service(self, dataset_id: str, service: str, actor: str, role: str) -> dict:
        ds = self._dataset(dataset_id)
        existing = next((r for r in self.store.list_incidents() if r['dataset_id'] == dataset_id and r['service'] == service), None)
        pending_id = None
        if existing:
            inc = self.incident(existing['id'])
            if not inc.get('analysis_pending'):
                return dict(dataset_id=dataset_id, service=service, incident_id=inc['id'], detected=True,
                            replayed=True, status=inc['status'], severity=inc['severity'], detection=inc['detection'])
            pending_id = inc['id']  # resume an investigation interrupted by a server restart

        def publish_detection(an: Analysis) -> None:
            nonlocal pending_id
            if pending_id is None:
                pending_id = self._open_incident(ds, an, actor, role, pending=True)['id']

        if hasattr(self.ports.reasoning, 'begin_budget'):
            self.ports.reasoning.begin_budget(self.agent_cfg.max_tokens, self.agent_cfg.max_wall_clock_seconds)
        analysis = run_chain(self.ports, ds, self.cfg, detect=True, service=service, on_detected=publish_detection)
        self.store.mark_dataset(ds.id, "replayed")
        det = analysis.observation.detection.to_dict() if analysis.observation and analysis.observation.detection else None
        if analysis.observation is None or not analysis.observation.detection.detected:
            note = analysis.stopped.reason if analysis.stopped else "no anomaly"
            self.store.commit(None, [event("replay_completed", ds.id, actor, role, self.audit_clock.now(), note,
                                           data={"detection": det})])
            return {"dataset_id": ds.id, "service": service, "incident_id": None, "detected": False, "reason": note, "detection": det,
                    "indicator": analysis.observation.indicator.to_dict() if analysis.observation else None}
        incident = self._open_incident(ds, analysis, actor, role, existing_id=pending_id)
        return {"dataset_id": ds.id, "service": service, "incident_id": incident["id"], "detected": True,
                "status": incident["status"], "severity": incident["severity"], "detection": det}

    # ---------------------------------------------------------------- incident creation
    def _open_incident(self, ds: Dataset, an: Analysis, actor: str, role: str,
                       existing_id: str | None = None, pending: bool = False) -> dict:
        now = self.audit_clock.now
        obs = an.observation
        iid = existing_id or self.store.next_id("INC")
        state = IncidentState(Status.DETECTED)
        from datetime import timedelta
        detected_at = ds.window.start + timedelta(seconds=obs.detection.detected_at_offset or 0)
        inc: dict[str, Any] = {
            "id": iid, "dataset_id": ds.id, "scenario": ds.scenario, "reading": ds.reading, "title": ds.title,
            "service": obs.service, "status": state.status.value, "severity": None, "severity_reason": None,
            "detected_at": to_iso(detected_at), "created_at": to_iso(now()),
            "window": {"start": to_iso(ds.window.start), "end": to_iso(ds.window.end)},
            "decision": {"attribution": "pending", "by": None},
            "review_flags": [],
        }
        self._apply_observation(inc, obs)
        events = [
            event("incident_detected", iid, *PLATFORM, now(), "; ".join(obs.detection.reasons),
                  data={"replay_offset_s": obs.detection.detected_at_offset, "detected_at": to_iso(detected_at),
                        "dataset": ds.id}),
            event("indicator_computed", iid, *PLATFORM, now(), _indicator_note(inc),
                  after=_indicator_digest(inc)),
        ]
        events.append(self._transition(inc, state, Status.ATTRIBUTING, "evidence correlation started"))
        if existing_id:
            # Complete the same projection without repeating detection/history or losing operator settings.
            inc = self.store.get_incident(existing_id)
            state = IncidentState(inc['status'])
            events = []
        inc['analysis_pending'] = pending
        if an.correlation:
            cor = an.correlation
            inc["correlation"] = {"joins": cor.joins, "gaps": cor.gaps,
                                  "log_classes": [asdict(c) for c in cor.log_classes], "ai": asdict(cor.log_meta),
                                  "injections": [asdict(f) for f in cor.injections]}
            events.append(event("ai_processing", iid, f"reasoning:{cor.log_meta.adapter}", "agent", now(),
                                 _ai_note("log classification", cor.log_meta), data=asdict(cor.log_meta)))
            for f in cor.injections:
                inc["review_flags"].append("prompt_injection_suspected")
                events.append(event("injection_flagged", iid, *PLATFORM, now(),
                                    f"untrusted {f.record_kind} {f.record_id} contains an instruction ('{f.pattern}'); "
                                    "treated as data, not followed", data=asdict(f)))
            if cor.log_meta.manual_review:
                inc["review_flags"].append("ai_unavailable")
        if an.attribution:
            att = an.attribution
            inc["attribution"] = att.result.to_dict()
            from .advanced import explain_evidence
            from .learning import lessons
            inc['advanced_analysis'] = explain_evidence(an.telemetry, att.result)
            inc['prior_lessons'] = lessons(self.store, inc)
            if any(lesson['label'] == 'incorrect' for lesson in inc['prior_lessons']):
                inc['review_flags'].append('prior_incorrect_attribution')
                att.result.notes.append('A comparable diagnosis was previously corrected; human review of the recorded lesson is required.')
            inc["intent"] = asdict(att.intent) if att.intent else None
            inc["narrative"] = asdict(att.narrative)
            inc['trace_interpretation'] = asdict(att.trace_interpretation) if att.trace_interpretation else None
            inc["ai"] = {"logs": asdict(an.correlation.log_meta) if an.correlation else None,
                         "intent": asdict(att.intent_meta) if att.intent_meta else None,
                         "narrative": asdict(att.narrative_meta),
                         'trace': asdict(att.trace_meta) if att.trace_meta else None}
            for meta in (att.intent_meta, att.trace_meta, att.narrative_meta):
                if meta and meta.manual_review and "ai_unavailable" not in inc["review_flags"]:
                    inc["review_flags"].append("ai_unavailable")
                if meta:
                    events.append(event('ai_processing', iid, f'reasoning:{meta.adapter}', 'agent', now(),
                                        _ai_note('semantic reasoning', meta), data=asdict(meta)))
            r = att.result
            if r.status == "attributed":
                c = r.cause
                events.append(event("cause_attributed", iid, f"reasoning:{att.narrative_meta.adapter}+rules", "agent", now(),
                                    f"{r.statement} {c['object']} {c['field']} {c['previous_value']} -> {c['current_value']} "
                                    f"({c['change_event']}); mode {r.failure_mode}; ruled out: {len(r.ruled_out)}",
                                    data={"evidence": [asdict(e) for e in r.evidence], "cause": c}))
                events.append(self._transition(inc, state, Status.ATTRIBUTED, "object, field and value named with a ruled-out alternative"))
                inc["decision"] = {"attribution": "proposed", "by": None, "note": "a generated attribution is not a confirmed cause"}
            else:
                events.append(event("cause_declined", iid, *PLATFORM, now(),
                                    f"{r.statement}: " + "; ".join(r.missing or r.notes or ["insufficient evidence"]),
                                    data={"missing": r.missing, "candidate": r.cause}))
                events.append(self._transition(inc, state, Status.NEEDS_REVIEW, "evidence insufficient; review requested"))
                inc["decision"] = {"attribution": "review_requested", "by": None,
                                   "question": _review_question(r)}
        if an.assessment:
            self._apply_assessment(inc, an.assessment)
            events.append(event("severity_changed", iid, *PLATFORM, now(), inc["severity_reason"],
                                before=None, after=inc["severity"]))
        if an.stopped:
            inc["stopped"] = {"stage": an.stopped.stage, "reason": an.stopped.reason}
            if state.status == Status.ATTRIBUTING:
                events.append(self._transition(inc, state, Status.NEEDS_REVIEW, an.stopped.reason))
                inc['decision'] = {'attribution': 'review_requested', 'by': None, 'question': an.stopped.reason}
        inc["stages"] = [asdict(s) for s in an.stages]
        inc["summary"] = _summary(inc)
        inc["review_flags"] = sorted(set(inc["review_flags"]))
        self._finalise_budget(inc)
        ledger = {"incident_id": iid, "service": inc["service"], "errors": obs.indicator.errors,
                  "total": obs.indicator.total, "observed_seconds": ds.window.seconds}
        self.store.commit(inc, events, ledger)
        self.notifier.notify("incident", iid, inc["summary"])
        return inc

    def _transition(self, inc: dict, state: IncidentState, target: Status, note: str,
                    actor: tuple[str, str] = PLATFORM) -> dict:
        before = state.status.value
        state.transition(target)
        inc["status"] = state.status.value
        return event("status_changed", inc["id"], *actor, self.audit_clock.now(), note, before=before, after=target.value)

    def _apply_observation(self, inc: dict, obs) -> None:
        inc["indicator"] = obs.indicator.to_dict()
        inc["indicator_metrics"] = obs.indicator_metrics.to_dict() if obs.indicator_metrics else None
        inc["paths_agree"] = obs.paths_agree
        inc["burn"] = obs.burn.to_dict()
        inc["budget"] = obs.budget.to_dict()
        inc["detection"] = obs.detection.to_dict() if obs.detection else inc.get("detection")
        inc['slo_history'] = obs.history
        inc["objective"] = obs.burn.objective
        inc["error_budget_consumed"] = obs.budget.consumed_fraction

    def _apply_assessment(self, inc: dict, a) -> None:
        inc["blast_radius"] = a.blast.to_dict()
        inc["severity"] = a.severity.level
        inc["severity_reason"] = a.severity.reason
        inc["page_threshold"] = a.severity.threshold

    def _finalise_budget(self, inc: dict) -> None:
        slo = self.cfg.slo_for(inc["service"])
        rows = [(r["errors"], r["total"], r["observed_seconds"]) for r in self._budget_rows(inc["service"])
                if r["incident_id"] != inc["id"] and
                (r.get('window_start'), r.get('window_end')) != (inc['window']['start'], inc['window']['end'])]
        rows.append((inc["indicator"]["errors"], inc["indicator"]["total"], _observed_seconds(inc)))
        consumed, remaining = remaining_fraction(slo, rows)
        inc["error_budget_remaining"] = remaining
        inc["error_budget_consumed_all"] = consumed

    def _budget_rows(self, service: str) -> list[dict]:
        rows = self.store.budget_ledger(service)
        if not rows:
            return []
        # Replay time is the latest measured window; wall-clock mode uses actual UTC time.
        reference = max(parse_ts(r['window_end']) for r in rows)
        if getattr(self.clock, 'name', '') != 'replay':
            reference = self.audit_clock.now()
        cutoff = reference - timedelta(days=self.cfg.slo_for(service).window_days)
        result = []
        for row in rows:
            start, end = parse_ts(row['window_start']), parse_ts(row['window_end'])
            seconds = max(0, (min(end, reference) - max(start, cutoff)).total_seconds())
            if seconds:
                fraction = seconds / (end - start).total_seconds()
                result.append(row | {'errors': row['errors'] * fraction, 'total': row['total'] * fraction,
                                     'observed_seconds': seconds})
        return result

    # ---------------------------------------------------------------- queries
    def incident(self, iid: str) -> dict:
        inc = self.store.get_incident(iid)
        if not inc:
            raise NotFound(f"incident {iid} not found", "use GET /incidents for valid identifiers; no substitute is chosen")
        inc["history"] = self.store.history(iid)
        if inc.get("service") in self.cfg.services:   # remaining budget is live: later incidents consume it too
            slo = self.cfg.slo_for(inc["service"])
            ledger = [(r["errors"], r["total"], r["observed_seconds"]) for r in self._budget_rows(inc["service"])]
            inc["error_budget_consumed_all"], inc["error_budget_remaining"] = remaining_fraction(slo, ledger)
        inc["allowed_transitions"] = sorted(s.value for s in IncidentState(inc["status"]).allowed())
        ds = self.store.get_dataset(inc["dataset_id"])
        if ds:
            inc["monitored"] = self.monitored_status(ds.id)
            inc["dataset_context"] = {k: ds.context.get(k) for k in ("controllers", "human_principals", "remediation_attempt",
                                                                      "decision_time") if ds.context.get(k) is not None}
        inc["kill_switch"] = self.kill_switch()
        if inc.get("plan") and inc["status"] not in ("RESOLVED",):
            self._refresh_safety(inc)        # kill switch / autonomy changes show at once (never persisted here)
        return inc

    def incidents(self, **filters: Any) -> list[dict]:
        return self.store.list_incidents(**filters)

    def budget_overview(self) -> list[dict]:
        out = []
        for name, slo in self.cfg.services.items():
            ledger = self._budget_rows(name)
            consumed, remaining = remaining_fraction(slo, [(r["errors"], r["total"], r["observed_seconds"]) for r in ledger])
            out.append({"service": name, "objective": slo.objective, "window_days": slo.window_days,
                        "consumed": consumed, "remaining": remaining,
                        "by_incident": [{"incident_id": r["incident_id"], "errors": r["errors"], "total": r["total"],
                                         "fraction": remaining_fraction(slo, [(r["errors"], r["total"], r["observed_seconds"])])[0]}
                                        for r in ledger]})
        return out

    # ---------------------------------------------------------------- human decisions
    def decide_attribution(self, iid: str, decision: str, actor: str, role: str, rationale: str,
                           correction: dict | None = None) -> dict:
        _check_actor(actor, role)
        if decision not in ("confirm", "decline", "correct"):
            raise Invalid("decision must be confirm, decline or correct", "field: decision")
        if not rationale:
            raise Invalid("a rationale is required for every human decision", "field: rationale")
        inc = self.incident(iid)
        if inc.get('analysis_pending'):
            raise Conflict("The initial investigation is still running. Wait for it to finish before deciding the cause.",
                           code="ANALYSIS_IN_PROGRESS")
        state = IncidentState(inc["status"])
        events, now = [], self.audit_clock.now
        if decision == "confirm":
            if state.status != Status.ATTRIBUTED:
                raise Conflict(f"only an ATTRIBUTED incident can be confirmed; current status is {state.status.value}",
                               "use decision=correct to supply a cause for an incident in NEEDS_REVIEW", "INVALID_TRANSITION")
            inc["decision"] = {"attribution": "confirmed", "by": actor, "role": role, "rationale": rationale, "at": to_iso(now())}
            events.append(event("attribution_confirmed", iid, actor, role, now(), rationale, after=inc["attribution"]["cause"]))
        elif decision == "decline":
            events.append(self._guarded_transition(inc, state, Status.NEEDS_REVIEW, rationale, (actor, role)))
            inc["decision"] = {"attribution": "declined_by_human", "by": actor, "role": role, "rationale": rationale, "at": to_iso(now())}
            events.append(event("cause_declined", iid, actor, role, now(), rationale, before=(inc.get("attribution") or {}).get("cause")))
        else:
            corr = self._validate_correction(inc, correction or {})
            before = (inc.get("attribution") or {}).get("cause")
            if state.status == Status.NEEDS_REVIEW:
                events.append(self._guarded_transition(inc, state, Status.ATTRIBUTING, f"reviewer supplied input: {rationale}", (actor, role)))
            if state.status not in (Status.ATTRIBUTING, Status.ATTRIBUTED):
                raise Conflict(f"cannot correct the attribution while {state.status.value}", "", "INVALID_TRANSITION")
            inc.setdefault("attribution", {})["cause"] = corr
            inc["attribution"]["status"] = "attributed"
            inc["attribution"]["statement"] = "caused by (operator correction)"
            inc["decision"] = {"attribution": "corrected", "by": actor, "role": role, "rationale": rationale, "at": to_iso(now())}
            events.append(event("attribution_corrected", iid, actor, role, now(), rationale, before=before, after=corr))
            if state.status == Status.ATTRIBUTING:
                events.append(self._guarded_transition(inc, state, Status.ATTRIBUTED, "cause supplied by a reviewer", (actor, role)))
        self.store.commit(_strip(inc), events)
        return self.incident(iid)

    def change_severity(self, iid: str, severity: str, reason: str, actor: str, role: str) -> dict:
        _check_actor(actor, role)
        if severity not in ("SEV-1", "SEV-2", "SEV-3", "UNATTRIBUTED"):
            raise Invalid("severity must be SEV-1, SEV-2, SEV-3 or UNATTRIBUTED", "field: severity")
        if not reason:
            raise Invalid("a reason is required to change severity", "field: reason")
        inc = self.incident(iid)
        before = inc["severity"]
        inc["severity"], inc["severity_reason"] = severity, f"{reason} (set by {actor}, {role})"
        self.store.commit(_strip(inc), [event("severity_changed", iid, actor, role, self.audit_clock.now(), reason,
                                               before=before, after=severity)])
        return self.incident(iid)

    def _guarded_transition(self, inc, state, target, note, actor) -> dict:
        try:
            return self._transition(inc, state, target, note, actor)
        except InvalidTransition as exc:
            raise Conflict(str(exc), f"current status {exc.current.value}; prior state kept", "INVALID_TRANSITION") from exc

    def _validate_correction(self, inc: dict, corr: dict) -> dict:
        need = ("object_kind", "object_name", "field", "previous_value", "current_value", "change_event")
        missing = [k for k in need if not corr.get(k)]
        if missing:
            raise Invalid("correction is incomplete", f"missing fields: {', '.join(missing)}")
        changes = {c.id: c for c in self.ports.changes.changes(inc["dataset_id"])}
        by_sha = {c.commit_sha: c for c in changes.values() if c.commit_sha}
        ce = corr["change_event"]
        if ce not in changes and ce not in by_sha:
            raise NotFound(f"change event {ce!r} is not in this incident's change history",
                           "unknown identifiers are never mapped to a valid one; pick a commit sha or revision id from GET /revisions")
        c = changes.get(ce) or by_sha[ce]
        supplied = (corr["object_kind"], corr["object_name"], corr["field"], corr["previous_value"], corr["current_value"])
        recorded = (c.object_kind, c.object_name, c.field, c.previous_value, c.current_value)
        if supplied != recorded:
            raise Invalid("correction does not match the selected change record",
                          f"expected {c.object_ref} {c.field} {c.previous_value} -> {c.current_value}; "
                          "choose a matching record or leave the incident for review")
        return {**corr, "object": c.object_ref, "object_kind": c.object_kind, "object_name": c.object_name,
                "field": c.field, "previous_value": c.previous_value, "current_value": c.current_value,
                "change_id": c.id, "commit_sha": c.commit_sha, "author": c.author,
                "committed_at": to_iso(c.committed_at), "message": c.message, "is_emergency": c.is_emergency,
                "repository": c.repository, "path": c.path,
                "merged_at": to_iso(c.merged_at), "synced_at": to_iso(c.synced_at),
                "source": c.source, "related_changes": [
                    {"id": x.id, "field": x.field, "previous_value": x.previous_value, "current_value": x.current_value}
                    for x in changes.values() if x.id != c.id and c.commit_sha and x.commit_sha == c.commit_sha
                    and x.object_ref == c.object_ref]}

    # ---------------------------------------------------------------- config recompute
    def recompute_all(self, actor: str = "cha-bagan-ops", role: str = "platform") -> list[dict]:
        out = []
        for row in self.store.list_incidents():
            out.append(self.recompute(row["id"], actor, role))
        return out

    def recompute(self, iid: str, actor: str = "cha-bagan-ops", role: str = "platform") -> dict:
        inc = self.incident(iid)
        ds = self._dataset(inc["dataset_id"])
        tel = collect(self.ports, ds)
        obs = observe(tel, self.cfg, detect=False, service=inc['service'])
        before = _indicator_digest(inc)
        sev_before = inc.get("severity")
        self._apply_observation(inc, obs)

        class _A:  # reuse the stored attribution for the assessment
            result = type("R", (), {"to_dict": staticmethod(lambda: inc.get("attribution"))})()
        a = assess(tel, obs, _A() if inc.get("attribution") else None, self.cfg)
        manual = inc.get("severity_reason", "") or ""
        if "(set by" not in manual:
            self._apply_assessment(inc, a)
        else:
            inc["blast_radius"] = a.blast.to_dict()
        self._finalise_budget(inc)
        events = [event("indicator_computed", iid, actor, role, self.audit_clock.now(),
                        "recomputed from stored data after a configuration change: " + _indicator_note(inc),
                        before=before, after=_indicator_digest(inc))]
        if inc.get("severity") != sev_before:
            events.append(event("severity_changed", iid, actor, role, self.audit_clock.now(), inc["severity_reason"],
                                before=sev_before, after=inc["severity"]))
        self.store.commit(_strip(inc), events, {"incident_id": iid, "service": inc["service"],
                                                "errors": obs.indicator.errors, "total": obs.indicator.total,
                                                "observed_seconds": ds.window.seconds})
        return self.incident(iid)

    # ---------------------------------------------------------------- helpers
    def _dataset(self, dataset_id: str) -> Dataset:
        ds = self.store.get_dataset(dataset_id)
        if not ds:
            raise NotFound(f"dataset {dataset_id} not found", "load a fixture first with POST /datasets")
        return ds


# -------------------------------------------------------------------- module helpers

def _check_actor(actor: str, role: str) -> None:
    if not actor:
        raise Invalid("actor is required", "field: actor")
    if role not in ROLES:
        raise Invalid(f"unknown role {role!r}", f"roles: {', '.join(sorted(ROLES))}")


def _observed_seconds(inc: dict) -> float:
    from .timeutil import parse_ts
    return (parse_ts(inc["window"]["end"]) - parse_ts(inc["window"]["start"])).total_seconds()


def _strip(inc: dict) -> dict:
    return {k: v for k, v in inc.items() if k not in ("history", "allowed_transitions")}


def _indicator_digest(inc: dict) -> dict:
    ind, burn = inc["indicator"], inc["burn"]
    return {"objective": inc["objective"], "sli": ind["sli"], "error_rate": ind["error_rate"],
            "errors": ind["errors"], "total": ind["total"], "single_window_burn": burn["single_window"]["burn"],
            "tiers_firing": [t["tier"] for t in burn["tiers"] if t["firing"]],
            "budget_consumed": inc.get("error_budget_consumed")}


def _indicator_note(inc: dict) -> str:
    d = _indicator_digest(inc)
    ex = ", ".join(f"{e['rule_id']} removed {e['removed']:,}" for e in inc["indicator"]["effects"] if e["removed"])
    return (f"SLI {d['sli']:.4%} ({d['errors']:,}/{d['total']:,} user-visible failures) at objective {d['objective']:.3%}; "
            f"short-window burn {d['single_window_burn'] or 0:.1f}x; tiers firing {d['tiers_firing'] or 'none'}; "
            f"exclusions: {ex or 'none removed'}")


def _ai_note(what: str, meta) -> str:
    if meta.fell_back:
        return f"{what}: {meta.adapter} unavailable ({meta.error}); rules fallback used, record flagged for manual review"
    return f"{what} by {meta.adapter}{' (' + meta.model + ')' if meta.model else ''} in {meta.duration_ms} ms"


def _review_question(r) -> str:
    if r.cause:
        return (f"Evidence is incomplete ({'; '.join(r.missing)}). Is {r.cause['object']} {r.cause['field']} "
                f"({r.cause['change_event']}) the cause, or should another change be named?")
    return (f"No change in {', '.join(r.sources_searched)} explains a {r.failure_mode} failure"
            f"{' on ' + r.target if r.target else ''}. Which change or dependency should be investigated?")


def _summary(inc: dict) -> str:
    a = inc.get("attribution") or {}
    c = a.get("cause")
    ind = inc["indicator"]
    head = f"{inc.get('severity') or '?'} {inc['service']}: {ind['error_rate']:.2%} user-visible ({ind['raw_error_rate']:.1%} raw)"
    if inc.get('analysis_pending'):
        s = f"{head}; incident detected, investigating the cause"
    elif c and a.get("status") == "attributed":
        s = f"{head}; {a.get('statement')} {c['object']} {c['field'].split('.')[-1]} {c['previous_value']} -> {c['current_value']} ({c['change_event']})"
    else:
        s = f"{head}; {a.get('failure_mode', 'unknown')} - attribution declined, review requested"
    if inc.get("status") == "ESCALATED" and inc.get("escalation"):
        s += f" | escalated: {inc['escalation']['reason'][:120]}"
    elif inc.get("status") == "RESOLVED":
        s += " | resolved after verified recovery"
    return s
