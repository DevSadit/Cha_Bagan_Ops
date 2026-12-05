"""Decide -> Remediate -> Verify (R4-R6) as IncidentService commands.

Every state change goes through the State machine and is committed with its history events (and the
plan/action/idempotency records) in one transaction. Processing state stays apart from decision state:
an executed action is not a recovery, and only a human closes an incident.

Execution validation order (statement Section 12): field presence and type -> identifier resolution ->
idempotency -> authorisation and approval -> state preconditions. A replay of an applied action is
answered with the original outcome even after the incident moved on.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta

from .events import event
from .lifecycle import IncidentState, Status
from .ports import IdempotencyConflict
from .remediation import action_signature, build_plan, idempotency_key
from .safety import SafetyContext, effective_level, evaluate, safety_summary
from .timeutil import parse_ts, to_iso
from .verification import verify as verify_indicator

AGENT = ("auto-agent", "agent")
PLATFORM = ("cha-bagan-ops", "platform")
KILL_SWITCH = "kill_switch"


class WorkflowMixin:
    """Mixed into core.commands.IncidentService (which supplies store, clocks, config and errors)."""

    # ---------------------------------------------------------------- context
    def kill_switch(self) -> bool:
        return bool(self.store.get_setting(KILL_SWITCH, self.agent_cfg.kill_switch_default))

    def _controllers(self, ds) -> list[dict]:
        return list(ds.context.get("controllers") or [])

    def _controller_evidence(self, inc: dict) -> list[str]:
        out = []
        for m in self.ports.metrics.series(inc["dataset_id"]):
            if m.name.startswith("argocd_app") or m.name.startswith("flux_"):
                out.append(f"{m.id} {m.name}{{{', '.join(f'{k}={v}' for k, v in m.labels.items())}}} = {m.value:g}")
        for lg in self.ports.logs.logs(inc["dataset_id"]):
            low = lg.message.lower()
            if "self-heal" in low or "out-of-band" in low or "argocd" in lg.service:
                out.append(f"{lg.id} {lg.service}: {lg.message[:140]}")
        return out

    def _safety_ctx(self, inc: dict, action: dict, approval: dict | None) -> SafetyContext:
        ds = self._dataset(inc["dataset_id"])
        level, why = effective_level(action["kind"], self.agent_cfg, self.kill_switch(), inc.get("autonomy_override"))
        return SafetyContext(now=self.clock.now(ds), slo=self.cfg, agent=self.agent_cfg, controllers=self._controllers(ds),
                             human_principals=list(ds.context.get("human_principals") or []), level=level, level_reason=why,
                             approval=approval, controller_evidence=self._controller_evidence(inc), observed_sync_windows=ds.context.get("sync_windows", []))

    def _evaluate_action(self, inc: dict, a: dict) -> dict:
        approval = a.get("approval") if (a.get("approval") or {}).get("decision") == "approve" else None
        dec = evaluate(a, self._safety_ctx(inc, a, approval)).to_dict()
        a["safety"] = dec
        a["safety_summary"] = safety_summary(dec)
        a["requires_approval"] = dec["verdict"] in ("needs_approval", "approved")
        if a.get("status") in (None, "proposed", "held", "refused", "ready", "approved"):
            a["status"] = {"auto": "ready", "approved": "approved", "needs_approval": "held", "refused": "refused"}[dec["verdict"]]
        a["approval_state"] = ("approved" if dec["verdict"] == "approved" else "not_required" if dec["verdict"] == "auto"
                               else "refused" if dec["verdict"] == "refused" else
                               (a.get("approval") or {}).get("state", "pending"))
        return dec

    def _refresh_safety(self, inc: dict) -> None:
        for a in (inc.get("plan") or {}).get("actions", []):
            if a.get("status") not in ("executed", "failed", "rejected"):
                self._evaluate_action(inc, a)

    def _owners(self, ds) -> dict[str, str]:
        return {s.id: s.owner for s in ds.services}

    def _action(self, inc: dict, plan_id: str, action_id: str) -> dict:
        plan = inc.get("plan")
        if not plan or plan["id"] != plan_id:
            historical = next((a for a in self.store.actions(inc['id'])
                               if a.get('plan_id') == plan_id and a['id'] == action_id), None)
            if historical:
                return historical
            known = [p for p in inc.get("plan_ids", [])]
            raise self.NotFound(f"plan {plan_id!r} not found on incident {inc['id']}",
                                f"current plan: {plan['id'] if plan else 'none'}; earlier plans: {', '.join(known) or 'none'}")
        for a in plan["actions"]:
            if a["id"] == action_id:
                return a
        raise self.NotFound(f"action {action_id!r} not found in plan {plan_id}",
                            "valid action ids: " + ", ".join(a["id"] for a in plan["actions"]))

    # ---------------------------------------------------------------- R4 plan
    def create_plan(self, iid: str, actor: str = AGENT[0], role: str = AGENT[1], resumed: bool = False) -> dict:
        if role != "agent":
            self._check_actor(actor, role)
        inc = self.incident(iid)
        if role == "agent" and (self.kill_switch() or inc.get("autonomy_override") == "L0"):
            raise self.Conflict("L0 permits observation only", "a human must raise autonomy before proposals", "AUTONOMY_REQUIRED")
        if (inc.get("decision") or {}).get("attribution") not in ("confirmed", "corrected"):
            raise self.Conflict("the proposed cause has not been confirmed by a human",
                                "confirm or correct the attribution before creating a remediation plan",
                                "ATTRIBUTION_NOT_CONFIRMED")
        state = IncidentState(inc["status"])
        events: list[dict] = []
        if state.status == Status.ATTRIBUTED:
            events.append(self._guarded_transition(inc, state, Status.PLANNING, "remediation ladder plan being assembled",
                                                   (actor, role)))
        elif state.status != Status.PLANNING:
            raise self.Conflict(f"a plan can be created only from ATTRIBUTED or PLANNING; current status is {state.status.value}",
                                "confirm or correct the attribution first; an escalated incident must be resumed by a human",
                                "INVALID_TRANSITION")
        ds = self._dataset(inc["dataset_id"])
        plan_id = self.store.next_id("PLAN")
        failed = (inc.get("remediation") or {}).get("failed", [])
        plan = build_plan(plan_id=plan_id, incident=inc, created_at=to_iso(self.audit_clock.now()),
                          metrics=self.ports.metrics.series(ds.id), controllers=self._controllers(ds), failed=failed,
                          owners=self._owners(ds)).to_dict()
        plan["status"] = "proposed"
        plan["created_by"] = {"actor": actor, "role": role}
        old_plans, old_actions = [], []
        if inc.get("plan"):
            inc.setdefault("plan_ids", []).append(inc["plan"]["id"])
            old = inc['plan']
            for action in old['actions']:
                if (action.get('approval') or {}).get('state') == 'pending':
                    action['approval']['state'] = 'cancelled'
                    action['approval']['reason'] = 'superseded by a new plan'
            old['status'] = 'superseded'
            events.append(event('plan_superseded', iid, actor, role, self.audit_clock.now(),
                                f"{old['id']} superseded by {plan_id}; pending approvals cancelled"))
            old_plans, old_actions = [old], old['actions']
        inc["plan"] = plan
        now = self.audit_clock.now
        for a in plan["actions"]:
            a.update(incident_id=iid, plan_id=plan_id, status="proposed")
            self._evaluate_action(inc, a)
        events.append(event("plan_proposed", iid, actor, role, now(),
                            "; ".join(f"L{a['ladder_rank']} {a['ladder_level']}: {a['title']} [{a['safety_summary']}]"
                                      for a in plan["actions"]),
                            data={"plan_id": plan_id, "actions": [{k: a[k] for k in ("id", "kind", "ladder_level", "ladder_rank",
                                                                                         "idempotency_class", "reversibility",
                                                                                         "blast_radius", "status")}
                                                                    for a in plan["actions"]],
                                  "considered": plan["considered"]}))
        for a in plan["actions"]:
            dec = a["safety"]
            if dec["verdict"] == "needs_approval":
                a["approval"] = {"state": "pending", "requested_at": to_iso(now()), "roles": dec["approver_roles"]}
                events.append(event("approval_requested", iid, *PLATFORM, now(),
                                    f"{a['title']}: {a['safety_summary']}; approver role: {' or '.join(dec['approver_roles'])}",
                                    data={"plan_id": plan_id, "action_id": a["id"], "guards": dec["decisions"]}))
            elif dec["verdict"] == "refused":
                events.append(event("action_refused", iid, *PLATFORM, now(), f"{a['title']}: {a['safety_summary']}",
                                    data={"plan_id": plan_id, "action_id": a["id"], "guard": dec["blocking"],
                                          "evidence": (dec["blocking"] or {}).get("facts", {}).get("evidence")}))
        change_actions = [a for a in plan["actions"] if a["kind"] != "escalate"]
        refused = [a for a in change_actions if a["status"] == "refused"]
        if not change_actions:
            for a in plan["actions"]:
                a.update(status="executed", outcome={"escalated_to": a["target"], "at": to_iso(now())},
                         executed_by={"actor": PLATFORM[0], "role": PLATFORM[1], "at": to_iso(now())})
            events += self._escalate(inc, state, "no safe automatic remediation remains: " + "; ".join(plan["notes"] or
                                                                                              ["the ladder is exhausted"]),
                                     PLATFORM)
        elif refused and not resumed:
            r = refused[0]
            events += self._escalate(inc, state, f"refused to proceed: {r['safety_summary']}", PLATFORM,
                                     conflict=r["safety"]["blocking"])
        elif change_actions[0]["status"] == "held":
            events.append(self._guarded_transition(inc, state, Status.AWAITING_APPROVAL,
                                                   f"{change_actions[0]['title']} needs approval: {change_actions[0]['safety_summary']}",
                                                   PLATFORM))
        inc["summary"] = self._summary(inc)
        self.store.commit(self._strip(inc), events,
                          records={"plan": plan, 'plans': old_plans, "actions": old_actions + plan["actions"]})
        self.notifier.notify("plan", iid, f"plan {plan_id}: {inc['status']}")
        return self.incident(iid)

    # ---------------------------------------------------------------- approvals
    def decide_approval(self, iid: str, plan_id: str, action_id: str, decision: str, actor: str, role: str,
                        rationale: str, edits: dict | None = None) -> dict:
        if decision not in ("approve", "reject", "escalate"):
            raise self.Invalid("decision must be approve, reject or escalate", "field: decision")
        if not rationale:
            raise self.Invalid("a rationale is required for every approval decision", "field: rationale")
        self._check_actor(actor, role)
        self.sweep_approvals()
        inc = self.incident(iid)
        a = self._action(inc, plan_id, action_id)
        if not inc.get('plan') or inc['plan']['id'] != plan_id:
            raise self.Conflict('superseded plan cannot be approved', 'approve the current plan', 'INVALID_TRANSITION')
        roles = list(self.agent_cfg.approvers_for(a["kind"]))
        if role not in roles:
            raise self.Forbidden(f"role {role} may not decide on {a['kind']}",
                                 f"permission held by: {', '.join(roles)} (config approvals.roles); switch role or ask one of them")
        state = IncidentState(inc["status"])
        if state.status not in (Status.AWAITING_APPROVAL, Status.PLANNING):
            raise self.Conflict(f"no approval is open: current status is {state.status.value}",
                                "approvals are decided while the incident is PLANNING or AWAITING_APPROVAL; prior state kept",
                                "INVALID_TRANSITION")
        if decision == "approve" and (inc.get("decision") or {}).get("attribution") not in ("confirmed", "corrected"):
            note = "approval refused: a human must confirm or correct the proposed cause first"
            self.store.commit(None, [event("approval_refused", iid, actor, role, self.audit_clock.now(), note,
                                           data={"plan_id": plan_id, "action_id": action_id,
                                                 "code": "ATTRIBUTION_NOT_CONFIRMED", "rationale": rationale})])
            raise self.Conflict(note, "use the attribution controls to confirm or correct the cause, then approve the plan",
                                "ATTRIBUTION_NOT_CONFIRMED")
        if a.get("status") in ("executed", "failed"):
            raise self.Conflict(f"{a['id']} was already executed", "replay it with the same idempotency key to see its outcome",
                                "INVALID_TRANSITION")
        now = self.audit_clock.now
        events: list[dict] = []
        if decision == "approve" and edits:
            allowed = {"to_value"}
            bad = set(edits) - allowed
            if bad:
                raise self.Invalid("only to_value may be edited", f"unexpected fields: {', '.join(sorted(bad))}")
            before = a.get("to_value")
            a["edited"] = {"field": "to_value", "before": before, "after": str(edits["to_value"]), "by": actor, "role": role,
                           "at": to_iso(now()), "rationale": rationale}
            a["to_value"] = str(edits["to_value"])
            a["idempotency_key"] = idempotency_key(plan_id, a["kind"], a["target"], a.get("field"), a["to_value"])
            events.append(event("plan_edited", iid, actor, role, now(),
                                f"{a['id']} to_value {before} -> {a['to_value']} (operator edit stored as a correction): {rationale}",
                                before={"to_value": before}, after={"to_value": a["to_value"]},
                                data={"plan_id": plan_id, "action_id": a["id"]}))
        a["approval"] = {**(a.get("approval") or {}), "state": {"approve": "approved", "reject": "rejected",
                                                                 "escalate": "escalated"}[decision],
                         "decision": decision, "actor": actor, "role": role, "at": to_iso(now()), "rationale": rationale,
                         "args": {k: a.get(k) for k in ("kind", "target", "field", "from_value", "to_value", "related_changes")}}
        events.append(event("approval_decided", iid, actor, role, now(), f"{decision} {a['title']}: {rationale}",
                            data={"plan_id": plan_id, "action_id": a["id"], "decision": decision, "args": a["approval"]["args"]}))
        if decision == "approve":
            self._evaluate_action(inc, a)
        elif decision == "reject":
            a["status"] = "rejected"
            events.append(self._guarded_transition(inc, state, Status.NEEDS_REVIEW,
                                                   f"plan rejected by {actor} ({role}): {rationale}", (actor, role)))
            inc["decision"] = {**(inc.get("decision") or {}), "plan": "rejected", "question":
                               "The plan was rejected. Correct the attribution or supply the cause to plan again."}
        else:
            events += self._escalate(inc, state, f"escalated by {actor} ({role}): {rationale}", (actor, role))
        self.store.commit(self._strip(inc), events, records={"plan": inc["plan"], "actions": inc["plan"]["actions"]})
        return self.incident(iid)

    def sweep_approvals(self, now: datetime | None = None) -> list[str]:
        """An approval that times out escalates; it never auto-approves."""
        now = now or self.audit_clock.now()
        limit = timedelta(minutes=self.agent_cfg.approval_timeout_minutes)
        escalated = []
        for row in self.store.list_incidents():
            if row['status'] not in (Status.PLANNING.value, Status.AWAITING_APPROVAL.value):
                continue
            inc = self.incident(row["id"])
            pending = [a for a in (inc.get("plan") or {}).get("actions", [])
                       if (a.get("approval") or {}).get("state") == "pending"]
            stale = [a for a in pending if now - parse_ts(a["approval"]["requested_at"]) >= limit]
            if not stale:
                continue
            for a in stale:
                a["approval"]["state"] = "timed_out"
                a["status"] = "held"
            state = IncidentState(inc["status"])
            evs = self._escalate(inc, state, f"approval timed out after {self.agent_cfg.approval_timeout_minutes:g} min "
                                             f"({', '.join(a['id'] for a in stale)}); escalated, never auto-approved", PLATFORM)
            self.store.commit(self._strip(inc), evs, records={"plan": inc["plan"], "actions": inc["plan"]["actions"]})
            escalated.append(inc["id"])
        return escalated

    # ---------------------------------------------------------------- R5 execute
    def execute(self, iid: str, plan_id: str | None, action_id: str | None, actor: str, role: str,
                key: str | None, dry_run: bool = False) -> dict:
        # 1. field presence and type
        missing = [n for n, v in (("plan_id", plan_id), ("action_id", action_id), ("actor", actor), ("role", role),
                                  ("idempotency_key", key)) if not v]
        if missing:
            raise self.Invalid("execution request is incomplete", f"missing fields: {', '.join(missing)}")
        if role != "agent":
            self._check_actor(actor, role)
        # 2. identifier resolution
        inc = self.incident(iid)
        a = self._action(inc, plan_id, action_id)
        now = self.audit_clock.now
        # 3. idempotency (before state, so a legitimate replay after the incident moved on still answers 200)
        prior = self.store.idempotency(key)
        if prior:
            if prior["action_id"] != a["id"]:
                raise self.Conflict(f"idempotency key {key!r} already belongs to {prior['action_id']}",
                                    "use the action's own idempotency_key", "IDEMPOTENCY_KEY_REUSED")
            self.store.commit(None, [event("action_replayed", iid, actor, role, now(),
                                           f"duplicate submission of {a['id']} (key {key}) suppressed; original outcome "
                                           "returned, no second effect",
                                           data={"plan_id": plan_id, "action_id": a["id"], "idempotency_key": key,
                                                 "original": prior["outcome"]})])
            return {"replayed": True, "status_code": 200, "action_id": a["id"], "outcome": prior["outcome"],
                    "effects_applied": len(self.remediation.effects(key)), "incident": self.incident(iid)}
        if key != a["idempotency_key"]:
            raise self.Invalid("idempotency_key does not match the action", f"expected {a['idempotency_key']}")
        if not inc.get('plan') or inc['plan']['id'] != plan_id:
            raise self.Conflict("the plan was superseded", "only an already-applied historical action can be replayed", "INVALID_TRANSITION")
        self.sweep_approvals()
        inc = self.incident(iid)
        a = self._action(inc, plan_id, action_id)
        # Another API may have committed the same action while approvals/state were refreshed.
        # The action record and VERIFYING transition are atomic; re-enter the replay branch before guards.
        if self.store.idempotency(key):
            return self.execute(iid, plan_id, action_id, actor, role, key, dry_run)
        if role == 'agent':
            level, _ = effective_level(a['kind'], self.agent_cfg, self.kill_switch(), inc.get('autonomy_override'))
            if level in ('L0', 'L1'):
                raise self.Conflict(f"{level} does not permit agent execution", "a human must set L2 or L3", "AUTONOMY_REQUIRED")
        if a["kind"] != "escalate" and (inc.get("decision") or {}).get("attribution") not in ("confirmed", "corrected"):
            note = "action held: a human must confirm or correct the proposed cause before remediation"
            self.store.commit(self._strip(inc), [event("action_refused", iid, actor, role, now(), note,
                                                       data={"plan_id": plan_id, "action_id": a["id"],
                                                             "code": "ATTRIBUTION_NOT_CONFIRMED"})])
            raise self.Conflict(note, "use the attribution controls to confirm or correct the cause, then retry",
                                "ATTRIBUTION_NOT_CONFIRMED")
        if role == "agent" and set(inc.get("review_flags") or []) & {"ai_unavailable", "prior_incorrect_attribution"}:
            note = "automatic action held: AI reasoning is unavailable and the incident requires manual review"
            self.store.commit(self._strip(inc), [event("action_refused", iid, actor, role, now(), note,
                                                       data={"plan_id": plan_id, "action_id": a["id"],
                                                             "code": "MANUAL_REVIEW_REQUIRED"})])
            raise self.Conflict(note, "a human must review the fallback analysis before any action",
                                "MANUAL_REVIEW_REQUIRED")
        # 4. authorisation and approval (safety chain)
        if role != "agent":
            roles = list(self.agent_cfg.approvers_for(a["kind"]))
            if role not in roles:
                raise self.Forbidden(f"role {role} may not execute {a['kind']}", f"permission held by: {', '.join(roles)}")
        dec = self._evaluate_action(inc, a)
        if dec["verdict"] in ("refused", "needs_approval"):
            b = dec["blocking"] or {}
            facts = b.get("facts") or {}
            note = f"{a['title']} not executed: {a['safety_summary']}"
            self.store.commit(self._strip(inc), [event("action_refused", iid, actor, role, now(), note,
                                                       data={"plan_id": plan_id, "action_id": a["id"], "guard": b,
                                                             "code": dec["code"]})],
                              records={"plan": inc["plan"], "actions": inc["plan"]["actions"]})
            if dec["code"] == "RECENT_HUMAN_CHANGE":
                raise self.Conflict(f"{facts.get('author')} changed {(a.get('change_ref') or {}).get('object')} "
                                    f"{facts.get('age_minutes')} min ago (at {facts.get('committed_at')})",
                                    f"automatic action refused; the incident stays {inc['status']}. Review instead: a "
                                    f"{' or '.join(dec['approver_roles'])} must approve this exact action first",
                                    "RECENT_HUMAN_CHANGE")
            if dec["code"] == "SELF_HEAL_CONFLICT":
                raise self.Conflict(b.get("reason", "self-heal conflict"),
                                    "use the Git route (open_revert_pr) or ask the controller owner; prior state kept",
                                    "SELF_HEAL_CONFLICT")
            raise self.Conflict(f"approval missing for {a['title']}: {b.get('reason', '')}",
                                f"approver role: {' or '.join(dec['approver_roles'])}; prior state kept ({inc['status']})",
                                "APPROVAL_REQUIRED" if dec["code"] != "EMERGENCY_CHANGE" else "EMERGENCY_CHANGE")
        if role == "agent" and dec["verdict"] not in ("auto", "approved"):
            raise self.Conflict("the agent may run only actions every guard allows", "a human must execute approved actions",
                                "APPROVAL_REQUIRED")
        # 5. state preconditions
        state = IncidentState(inc["status"])
        if state.status not in (Status.PLANNING, Status.AWAITING_APPROVAL):
            raise self.Conflict(f"cannot execute while {state.status.value}",
                                f"current status {state.status.value}; prior state kept", "INVALID_TRANSITION")
        if not self.store.ping():
            raise self.Unavailable("state store unreachable: remediation refused (fail-closed)", "read-only degraded mode")
        if dry_run:
            return {"dry_run": True, "action_id": a["id"], "preview": self.remediation.apply(self._apply_payload(inc, a), True, key),
                    "safety": dec}
        if a["kind"] != "escalate" and not self.store.reserve_action(key, to_iso(now()), self.agent_cfg.max_actions_per_hour):
            note = "platform-wide action budget reached"
            self.store.commit(self._strip(inc), [event("action_refused", iid, actor, role, now(), note,
                                                       data={"plan_id": plan_id, "action_id": a["id"],
                                                             "code": "BUDGET_EXCEEDED",
                                                             "limit": self.agent_cfg.max_actions_per_hour})])
            raise self.Conflict(note, f"max {self.agent_cfg.max_actions_per_hour} executed actions per hour "
                                "(config budgets.max_actions_per_hour); no further action is allowed",
                                "BUDGET_EXCEEDED")
        events: list[dict] = []
        if a["kind"] == "escalate":
            outcome = {"escalated_to": a["target"], "at": to_iso(now())}
            a.update(status="executed", outcome=outcome, executed_by={"actor": actor, "role": role, "at": to_iso(now())})
            events.append(event("action_executed", iid, actor, role, now(), f"{a['title']}",
                                data={"plan_id": plan_id, "action_id": a["id"], "idempotency_key": key, "outcome": outcome}))
            events += self._escalate(inc, state, f"{a['title']} (ladder level 7)", (actor, role))
        else:
            if state.status == Status.PLANNING:
                events.append(self._guarded_transition(inc, state, Status.EXECUTING, f"{a['title']} (no approval needed: "
                                                       f"{a['safety_summary']})", (actor, role)))
            else:
                ap = a.get("approval") or {}
                why = (f"approved by {ap['actor']} ({ap['role']})" if dec["verdict"] == "approved"
                       else f"allowed without approval: {a['safety_summary']}")
                events.append(self._guarded_transition(inc, state, Status.EXECUTING, f"{a['title']} {why}", (actor, role)))
            try:
                result = self.remediation.apply(self._apply_payload(inc, a), False, key)
            except ValueError as exc:
                raise self.Conflict(str(exc), 'No verified recovery; review the durable Saga history before replanning', 'REMEDIATION_FAILED') from exc
            outcome = {**result, "action_id": a["id"]}
            a.update(status="executed", outcome=outcome, executed_by={"actor": actor, "role": role, "at": to_iso(now())},
                     result=result)
            events.append(event("action_executed", iid, actor, role, now(),
                                f"{a['title']}: {result.get('before')} -> {result.get('after')} on {a['target']}"
                                f"{' (' + result['note'] + ')' if result.get('note') else ''}",
                                before={a.get("field") or "state": result.get("before")},
                                after={a.get("field") or "state": result.get("after")},
                                data={"plan_id": plan_id, "action_id": a["id"], "idempotency_key": key,
                                      "evidence": a.get("evidence"), "approval": a.get("approval"), "safety": dec["decisions"],
                                      "outcome": outcome}))
            inc.setdefault("remediation", {}).setdefault("executed", []).append(
                {k: a.get(k) for k in ("id", "plan_id", "kind", "title", "target", "field", "from_value", "to_value", "result")})
            events.append(self._guarded_transition(inc, state, Status.VERIFYING, "action applied; waiting to observe the "
                                                   "indicator recover (an executed action is not a recovery)", PLATFORM))
        request_hash = hashlib.sha256(json.dumps([plan_id, a["id"], key], sort_keys=True).encode()).hexdigest()[:16]
        inc["summary"] = self._summary(inc)
        try:
            self.store.commit(self._strip(inc), events, records={
                "plan": inc["plan"], "actions": inc["plan"]["actions"],
                "idempotency": {"key": key, "request_hash": request_hash, "action_id": a["id"], "outcome": outcome}})
        except IdempotencyConflict:
            prior = self.store.idempotency(key)
            if not prior or prior["action_id"] != a["id"]:
                raise
            replay_event = event("action_replayed", iid, actor, role, now(),
                                 f"duplicate submission of {a['id']} (key {key}) suppressed; original outcome "
                                 "returned, no second effect",
                                 data={"plan_id": plan_id, "action_id": a["id"], "idempotency_key": key,
                                       "original": prior["outcome"]})
            self.store.commit(None, [replay_event])
            current = self.incident(iid)
            return {"replayed": True, "status_code": 200, "action_id": a["id"], "outcome": prior["outcome"],
                    "effects_applied": len(self.remediation.effects(key)), "incident": current}
        self.notifier.notify("action", iid, f"{a['title']} executed by {actor}")
        return {"replayed": False, "status_code": 201, "action_id": a["id"], "outcome": outcome,
                "effects_applied": len(self.remediation.effects(key)), "incident": self.incident(iid)}

    def _apply_payload(self, inc: dict, a: dict) -> dict:
        ds = self._dataset(inc["dataset_id"])
        ctrl = next((c for c in self._controllers(ds) if c.get("self_heal") and a.get("repository") and c.get("path")
                     and (a["repository"] == c["path"] or a["repository"].startswith(c["path"]))), None)
        return {**{k: a.get(k) for k in ("id", "kind", "tool", "target", "field", "from_value", "to_value", "related_changes")},
                "self_heal_controller": ctrl, "scope": inc["dataset_id"], "incident_id": inc["id"], "approval": a.get("approval")}

    def _actions_last_hour(self) -> int:
        cutoff = self.audit_clock.now() - timedelta(hours=1)
        n = 0
        for row in self.store.list_incidents():
            for a in self.store.actions(row["id"]):
                ex = a.get("executed_by") or {}
                if a.get("kind") != "escalate" and ex.get("at") and parse_ts(ex["at"]) >= cutoff:
                    n += 1
        return n

    # ---------------------------------------------------------------- R5/R6 verify
    def verify(self, iid: str, actor: str = PLATFORM[0], role: str = PLATFORM[1]) -> dict:
        inc = self.incident(iid)
        state = IncidentState(inc["status"])
        if state.status != Status.VERIFYING:
            raise self.Conflict(f"verification needs an executed action: current status is {state.status.value}",
                                "execute an approved action first; prior state kept", "INVALID_TRANSITION")
        executed = [a for a in (inc.get("plan") or {}).get("actions", []) if a.get("status") == "executed" and a["kind"] != "escalate"]
        observation = self.remediation.observe_after(inc, self.ports.requests.requests(inc['dataset_id']),
                                                    self.ports.metrics.series(inc['dataset_id']), self.cfg)
        res = verify_indicator(inc, observation, self.cfg).to_dict()
        res['observation'] = observation
        res["at"], res["by"] = to_iso(self.audit_clock.now()), {"actor": actor, "role": role}
        res["actions"] = [a["id"] for a in executed]
        inc.setdefault("verifications", []).append(res)
        now = self.audit_clock.now
        events: list[dict] = []
        if res["recovered"]:
            inc["verification"] = res
            events.append(event("recovery_verified", iid, actor, role, now(), res["reason"] + " [simulated post-action window]",
                                before=res["before"], after=res["after"], data={"checks": res["checks"]}))
            inc["decision"] = {**(inc.get("decision") or {}), "closure": "ready: a human may close the incident"}
        else:
            for a in executed:
                a["status"] = "failed"
                inc.setdefault("remediation", {}).setdefault("failed", []).append(
                    {"action_id": a["id"], "title": a["title"], "signature": action_signature(a["kind"], a["target"], a.get("field"),
                                                                                              a.get("to_value")),
                     "reason": res["reason"], "at": res["at"]})
            events.append(event("status_changed", iid, actor, role, now(), f"verification failed: {res['reason']}",
                                before=Status.VERIFYING.value, after=Status.PLANNING.value, data={"verification": res}))
            state.transition(Status.PLANNING)
            inc["status"] = Status.PLANNING.value
            failed_n = len(inc["remediation"]["failed"])
            if failed_n >= self.cfg.max_failed_remediations:
                events += self._escalate(inc, state, f"remediation failed ({failed_n} failed fix"
                                                     f"{'es' if failed_n > 1 else ''}; limit {self.cfg.max_failed_remediations}): "
                                                     f"{res['reason']}. No retry loop: a human owns the outcome", PLATFORM)
        inc["summary"] = self._summary(inc)
        self.store.commit(self._strip(inc), events, records={"plan": inc["plan"], "actions": inc["plan"]["actions"]}
                          if inc.get("plan") else None)
        return self.incident(iid)

    # ---------------------------------------------------------------- R6 close
    def close(self, iid: str, actor: str, role: str, rationale: str) -> dict:
        self._check_actor(actor, role)
        if not rationale:
            raise self.Invalid("a closure needs a rationale", "field: rationale")
        inc = self.incident(iid)
        now = self.audit_clock.now
        ver = inc.get("verification")
        state = IncidentState(inc["status"])
        if not ver or not ver.get("recovered") or state.status != Status.VERIFYING:
            why = ("no verified recovery is recorded" if not ver else "the recorded verification did not recover the indicator")
            self.store.commit(None, [event("closure_refused", iid, actor, role, now(),
                                           f"closure refused: {why} (status {state.status.value})")])
            if state.status != Status.VERIFYING and ver:
                raise self.Conflict(f"cannot close while {state.status.value}", f"current status {state.status.value}; prior "
                                    "state kept", "INVALID_TRANSITION")
            raise self.Conflict(f"closure refused: {why}", "a verification must be recorded first: execute the fix, then "
                                "POST /incidents/{id}/verification; prior state kept", "CLOSURE_WITHOUT_VERIFICATION")
        closure = {"actor": actor, "role": role, "at": to_iso(now()), "rationale": rationale,
                   "recovery": {"before": ver["before"], "after": ver["after"], "reason": ver["reason"], "simulated": True},
                   "error_budget_consumed": inc.get("error_budget_consumed"),
                   "error_budget_remaining_after": inc.get("error_budget_remaining"),
                   "user_visible_failures_charged": inc["indicator"]["errors"]}
        inc["closure"] = closure
        state.transition(Status.RESOLVED, verification_recorded=True, closure_recorded=True)
        before = inc["status"]
        inc["status"] = Status.RESOLVED.value
        inc["summary"] = self._summary(inc)
        self.store.commit(self._strip(inc), [
            event("status_changed", iid, actor, role, now(), "human closure with a verified recovery", before=before,
                  after=Status.RESOLVED.value),
            event("incident_resolved", iid, actor, role, now(),
                  f"closed: {rationale}. Recovery {ver['before']['error_rate']:.2%} -> {ver['after']['error_rate']:.2%}; "
                  f"error budget consumed by this incident {inc.get('error_budget_consumed') or 0:.2%} of the "
                  f"{self.cfg.slo_for(inc['service']).window_days}-day budget", data={"closure": closure})])
        return self.incident(iid)

    # ---------------------------------------------------------------- escalation / resume / reopen
    def _evidence_bundle(self, inc: dict) -> dict:
        att = inc.get("attribution") or {}
        return {"indicator": {k: inc["indicator"].get(k) for k in ("sli", "error_rate", "errors", "total", "raw_error_rate")},
                "burn": {"single_window": inc["burn"]["single_window"],
                         "tiers_firing": [t["tier"] for t in inc["burn"]["tiers"] if t.get("firing")]},
                "attribution": {"status": att.get("status"), "failure_mode": att.get("failure_mode"), "cause": att.get("cause"),
                                "evidence": att.get("evidence"), "ruled_out": att.get("ruled_out")},
                "blast_radius": {"scope": (inc.get("blast_radius") or {}).get("scope")},
                "actions": [{k: a.get(k) for k in ("id", "title", "status", "safety_summary", "outcome")}
                            for a in (inc.get("plan") or {}).get("actions", [])],
                "failed_remediations": (inc.get("remediation") or {}).get("failed", []),
                "earlier_platform_action": (inc.get("dataset_context") or {}).get("remediation_attempt"),
                "verifications": inc.get("verifications", []),
                "monitored_service": inc.get("monitored"),
                "error_budget_consumed": inc.get("error_budget_consumed")}

    def _escalate(self, inc: dict, state: IncidentState, reason: str, actor: tuple[str, str], conflict: dict | None = None) -> list[dict]:
        before = state.status.value
        try:
            state.transition(Status.ESCALATED)
        except Exception as exc:
            raise self.Conflict(str(exc), f"current status {before}; prior state kept", "INVALID_TRANSITION") from exc
        inc["status"] = Status.ESCALATED.value
        bundle = self._evidence_bundle(inc)
        inc["escalation"] = {"reason": reason, "at": to_iso(self.audit_clock.now()), "by": actor[0], "conflict": conflict,
                             "evidence_bundle": bundle}
        inc.setdefault("escalations", []).append({"reason": reason, "at": inc["escalation"]["at"]})
        now = self.audit_clock.now
        self.notifier.notify("escalation", inc["id"], reason)
        return [event("status_changed", inc["id"], *actor, now(), reason, before=before, after=Status.ESCALATED.value),
                event("incident_escalated", inc["id"], *actor, now(), reason,
                      data={"conflict": conflict, "evidence_bundle": bundle})]

    def resume(self, iid: str, actor: str, role: str, rationale: str) -> dict:
        self._check_actor(actor, role)
        if not rationale:
            raise self.Invalid("resuming needs a rationale", "field: rationale")
        inc = self.incident(iid)
        state = IncidentState(inc["status"])
        ev = self._guarded_transition(inc, state, Status.PLANNING, f"human resumed ownership: {rationale} "
                                      f"(escalation reason kept: {(inc.get('escalation') or {}).get('reason')})", (actor, role))
        self.store.commit(self._strip(inc), [ev, event("incident_resumed", iid, actor, role, self.audit_clock.now(), rationale,
                                                       data={"escalation": inc.get("escalation")})])
        return self.create_plan(iid, actor, role, resumed=True)

    def reopen(self, iid: str, actor: str, role: str, reason: str) -> dict:
        self._check_actor(actor, role)
        if not reason:
            raise self.Invalid("reopening needs a reason", "field: reason")
        inc = self.incident(iid)
        state = IncidentState(inc["status"])
        events = [self._guarded_transition(inc, state, Status.ATTRIBUTING, f"reopened: {reason}", (actor, role))]
        inc.setdefault("closures", []).append(inc.get("closure"))
        inc["closure"], inc["verification"] = None, None
        events.append(event("incident_reopened", iid, actor, role, self.audit_clock.now(), reason,
                            data={"original_closure": inc["closures"][-1]}))
        target = Status.ATTRIBUTED if (inc.get("attribution") or {}).get("status") == "attributed" else Status.NEEDS_REVIEW
        events.append(self._transition(inc, state, target, "attribution re-read from stored evidence"))
        self.store.commit(self._strip(inc), events)
        return self.incident(iid)

    # ---------------------------------------------------------------- autonomy / kill switch
    def set_autonomy(self, iid: str, level: str | None, actor: str, role: str, rationale: str) -> dict:
        self._check_actor(actor, role)
        if not rationale.strip():
            raise self.Invalid('a rationale is required', 'field: rationale')
        if level not in (None, "L0", "L1", "L2", "L3"):
            raise self.Invalid("level must be L0, L1, L2, L3 or null (back to config)", "field: level")
        inc = self.incident(iid)
        before = inc.get("autonomy_override")
        inc["autonomy_override"] = level
        self._refresh_safety(inc)
        evs = [event("autonomy_changed", iid, actor, role, self.audit_clock.now(),
                     f"autonomy {before or 'config'} -> {level or 'config'}: {rationale}", before=before, after=level)]
        state = IncidentState(inc["status"])
        plan = inc.get("plan") or {}
        ready = [a for a in plan.get("actions", []) if a["kind"] != "escalate" and a.get("status") in ("ready", "approved")]
        first = next((a for a in plan.get("actions", []) if a["kind"] != "escalate"
                      and a.get("status") not in ("refused", "rejected", "failed")), None)
        if state.status == Status.AWAITING_APPROVAL and ready and first is ready[0]:
            pending = first.get("approval") or {}
            if pending.get("state") == "pending":
                first["approval"] = {**pending, "state": "not_required", "decision": "level_raised",
                                     "actor": actor, "role": role, "at": to_iso(self.audit_clock.now()),
                                     "rationale": rationale}
                first["approval_state"] = "not_required"
                first["requires_approval"] = False
            evs.append(event("approval_decided", iid, actor, role, self.audit_clock.now(),
                             f"{first['title']} is now allowed without approval at {level} (every other guard still passed): "
                             f"{rationale}",
                             data={"plan_id": plan["id"], "action_id": first["id"], "decision": "level_raised"}))
        self.store.commit(self._strip(inc), evs, records={"plan": plan, "actions": plan.get("actions", [])} if plan else None)
        return self.incident(iid)

    def set_kill_switch(self, on: bool, actor: str, role: str, rationale: str = "") -> dict:
        self._check_actor(actor, role)
        if not rationale.strip():
            raise self.Invalid('a rationale is required', 'field: rationale')
        self.store.set_setting(KILL_SWITCH, bool(on))
        self.store.commit(None, [event("kill_switch_changed", "platform", actor, role, self.audit_clock.now(),
                                       f"kill switch {'ON: every incident drops to L0' if on else 'off'}: {rationale}",
                                       after=bool(on))])
        return {"kill_switch": bool(on)}

    # ---------------------------------------------------------------- degraded mode (H)
    def monitored_status(self, dataset_id: str) -> dict:
        down, facts = False, []
        for m in self.ports.metrics.series(dataset_id):
            if m.name == "up" and m.value == 0:
                down = True
                facts.append(f"{m.id}: up{{job={m.labels.get('job')}}} = 0")
            elif m.name == "kube_deployment_status_replicas_ready" and m.value == 0:
                down = True
                facts.append(f"{m.id}: {m.labels.get('deployment')} has 0 ready replicas")
        return {"state": "down" if down else "up", "facts": facts,
                "note": ("the monitored service is down; the platform keeps serving its own status and history from its own "
                         "store (degraded: telemetry for the down service is stale)") if down else ""}

