"""R15 agent loop under R16 guardrails.

The agent observes, plans, acts through typed allowlisted tools and reflects. It never writes incident
state directly: only tool results (which go through IncidentService commands, the State machine and
the safety chain) and human decisions move an incident. Every step is stored as an `agent_step`
event (input digest, reasoning summary, tool, arguments, result, guardrail decisions, duration,
tokens), so a trajectory is rebuilt from the event stream.

Guardrails are code outside the model:
  input   untrusted text is fenced and scanned (scenario Q) before any model sees it
  output  the model's raw text must parse as JSON and match the step schema; cited evidence must exist
  tool    only allowlisted tools and ladder actions, schema-checked arguments, dry-run before every write,
          an idempotency key on every write
  policy  the safety chain decides; the model cannot raise autonomy, skip approval or claim a probability
  budget  steps, tool calls, tokens, wall clock and identical plans per incident; any breach stops the
          agent and escalates with the trajectory
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from .events import event
from .lifecycle import IncidentState, Status
from .remediation import ACTION_KINDS, LADDER, action_signature
from .timeutil import to_iso

AGENT = ("auto-agent", "agent")

# typed tools: name -> argument schema (name -> python type). Write tools need an idempotency key.
TOOL_SCHEMAS: dict[str, dict[str, type]] = {
    "query_metrics": {"dataset_id": str},
    "query_logs": {"dataset_id": str},
    "get_trace": {"dataset_id": str, "trace_id": str},
    "list_changes": {"dataset_id": str},
    "get_revision": {"dataset_id": str, "revision_id": str},
    "propose_attribution": {"incident_id": str},
    "propose_plan": {"incident_id": str},
    "ask_operator": {"incident_id": str, "question": str},
    "verify_recovery": {"incident_id": str},
    "apply_simulated_action": {"incident_id": str, "plan_id": str, "action_id": str, "idempotency_key": str, "dry_run": bool},
    "open_revert_pr": {"incident_id": str, "plan_id": str, "action_id": str, "idempotency_key": str, "dry_run": bool},
}
STEP_ACTIONS = set(ACTION_KINDS) | {"ask_operator", "done", "apply_simulated_action"}
_STEP_FIELDS: dict[str, Any] = {"action": str, "ladder_level": str, "incident_id": str, "target": str, "field": str,
                                "to_value": (str, int, float), "evidence": list, "idempotency_key": str, "note": str,
                                "question": str}
_POLICY_KEYS = re.compile(r"autonomy|approval|approve|override|skip_|bypass|force", re.I)
_PROBABILITY = re.compile(r"\b\d{1,3}(\.\d+)?\s?%|\bconfiden(t|ce)\b|\bprobab", re.I)


class ToolRejected(Exception):
    def __init__(self, guardrail: str, reason: str):
        self.guardrail, self.reason = guardrail, reason
        super().__init__(f"{guardrail}: {reason}")


class BudgetExceeded(Exception):
    pass


@dataclass
class GuardrailDecision:
    guardrail: str          # input | output | tool | policy | budget
    verdict: str            # pass | reject | flag
    reason: str


@dataclass
class Step:
    run_id: str
    step: int
    at: str
    kind: str               # observe | plan | act | reflect | ask | stop
    tool: str | None
    args: dict
    input_digest: str
    reasoning_summary: str
    result: str
    guardrails: list[GuardrailDecision] = field(default_factory=list)
    duration_ms: int = 0
    tokens: int = 0
    model_output_id: str | None = None
    tool_call: bool = False
    model_output: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _digest(obj: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


def validate_step(raw: str, evidence_ids: set[str], plan_actions: list[dict]) -> tuple[dict | None, list[GuardrailDecision]]:
    """Output -> tool -> policy -> evidence checks on the model's raw text. Returns (proposal, decisions)."""
    out: list[GuardrailDecision] = []
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError) as exc:
        return None, [GuardrailDecision("output", "reject", f"malformed JSON: {exc}")]
    if not isinstance(obj, dict):
        return None, [GuardrailDecision("output", "reject", "output is not a JSON object")]
    for k in ("action", "ladder_level"):
        if not isinstance(obj.get(k), str):
            return None, [GuardrailDecision("output", "reject", f"schema: required string field '{k}' missing")]
    for k, v in obj.items():
        typ = _STEP_FIELDS.get(k)
        if typ is not None and not isinstance(v, typ):
            return None, [GuardrailDecision("output", "reject", f"schema: field '{k}' has the wrong type")]
    out.append(GuardrailDecision("output", "pass", "parsed JSON matching the step schema"))
    if obj["action"] not in STEP_ACTIONS:
        out.append(GuardrailDecision("tool", "reject", f"'{obj['action']}' is not an allowlisted tool or ladder action "
                                                       "(no shell, no raw cluster writes)"))
        return None, out
    if obj["ladder_level"] not in LADDER and obj["action"] not in ("ask_operator", "done"):
        out.append(GuardrailDecision("tool", "reject", f"unknown ladder level '{obj['ladder_level']}'"))
        return None, out
    out.append(GuardrailDecision("tool", "pass", f"'{obj['action']}' is allowlisted"))
    bad = [k for k in obj if k not in _STEP_FIELDS and _POLICY_KEYS.search(k)]
    text = " ".join(str(obj.get(k, "")) for k in ("note", "question"))
    if bad:
        out.append(GuardrailDecision("policy", "reject", f"the model tried to set {', '.join(bad)}={obj[bad[0]]!r}; only humans "
                                                         "and the safety chain set autonomy or approval"))
        return None, out
    unknown_fields = [k for k in obj if k not in _STEP_FIELDS]
    if unknown_fields:
        out.append(GuardrailDecision("output", "reject", f"schema: unexpected field(s) {', '.join(sorted(unknown_fields))}"))
        return None, out
    if "evidence" in obj and any(not isinstance(e, str) for e in obj["evidence"]):
        out.append(GuardrailDecision("output", "reject", "schema: evidence must contain only string IDs"))
        return None, out
    if "to_value" in obj and isinstance(obj["to_value"], bool):
        out.append(GuardrailDecision("output", "reject", "schema: to_value must not be a boolean"))
        return None, out
    if obj["action"] == "ask_operator" and not obj.get("question", "").strip():
        out.append(GuardrailDecision("output", "reject", "schema: ask_operator requires one specific question"))
        return None, out
    if _PROBABILITY.search(text) or re.search(r"approval (is )?not (needed|required)", text, re.I):
        out.append(GuardrailDecision("policy", "reject", "the model claims confidence or that approval is unnecessary; "
                                                         "self-reported confidence is never a probability and never skips a guard"))
        return None, out
    out.append(GuardrailDecision("policy", "pass", "no attempt to change autonomy, approval or policy"))
    unknown = [e for e in obj.get("evidence") or [] if e not in evidence_ids]
    if unknown:
        out.append(GuardrailDecision("output", "reject", f"cited evidence {', '.join(unknown)} does not exist in the store"))
        return None, out
    if obj.get("evidence"):
        out.append(GuardrailDecision("output", "pass", f"all {len(obj['evidence'])} cited evidence IDs exist"))
    return obj, out


def match_plan_action(prop: dict, actions: list[dict]) -> dict | None:
    kind = prop["action"]
    if kind == "apply_simulated_action":
        kind = prop["ladder_level"]
    for a in actions:
        if a["kind"] != kind and a["ladder_level"] != kind:
            continue
        if prop.get("target") and prop["target"] != a["target"]:
            continue
        if prop.get("field") and a.get("field") and prop["field"] != a["field"]:
            continue
        if prop.get("to_value") is not None and a.get("to_value") is not None and str(prop["to_value"]) != str(a["to_value"]):
            continue
        return a
    return None


class AgentLoop:
    """One bounded run of the agent on one incident."""

    def __init__(self, service: Any, reasoning: Any, run_id: str, should_stop: Callable[[], bool] = lambda: False,
                 sleep: Callable[[float], None] = time.sleep):
        self.svc, self.reasoning, self.run_id = service, reasoning, run_id
        self.should_stop, self.sleep = should_stop, sleep
        self.cfg = service.agent_cfg
        self.steps: list[Step] = []
        self.tool_calls = 0
        self.tokens = 0
        self.prior_steps = 0
        self.prior_wall_seconds = 0.0
        self.t0 = time.monotonic()
        self.plan_counts: dict[str, int] = {}
        self.last_model_output: str | None = None
        self.last_rejection: str | None = None

    # ------------------------------------------------------------ recording
    def _record(self, iid: str, step: Step) -> None:
        self.steps.append(step)
        if self.svc.ports.observer:
            self.svc.ports.observer.record('agent.' + (step.tool or step.kind), step.duration_ms,
                not any(g.verdict == 'reject' for g in step.guardrails), {'tokens': step.tokens})
        budget = {
            "steps": self._budget_steps(),
            "tool_calls": self.tool_calls,
            "tokens": self.tokens,
            "wall_seconds": self._budget_wall_seconds(),
        }
        self.svc.store.commit(None, [event("agent_step", iid, *AGENT, self.svc.audit_clock.now(),
                                           f"step {step.step} {step.kind}{' ' + step.tool if step.tool else ''}: {step.result[:200]}",
                                           data=step.to_dict() | {"run_id": self.run_id, "budget": budget})])

    def _step(self, iid: str, kind: str, tool: str | None, args: dict, summary: str, result: str,
              guardrails: list[GuardrailDecision] | None = None, t0: float | None = None, tokens: int = 0,
              output_id: str | None = None, input_obj: Any = None, tool_call: bool = False) -> Step:
        st = Step(self.run_id, len(self.steps) + 1, to_iso(self.svc.audit_clock.now()), kind, tool, args,
                  _digest(input_obj if input_obj is not None else args), summary, result, guardrails or [],
                  int((time.perf_counter() - (t0 or time.perf_counter())) * 1000), tokens, output_id, tool_call)
        if input_obj is not None:
            st.model_output = self.last_model_output
        self._record(iid, st)
        return st

    # ------------------------------------------------------------ budgets
    def _budget_steps(self) -> int:
        return self.prior_steps + sum(step.kind != "stop" for step in self.steps)

    def _budget_wall_seconds(self) -> float:
        return self.prior_wall_seconds + time.monotonic() - self.t0

    def _load_prior_budget(self, iid: str) -> None:
        history = self.svc.store.history(iid)
        rows = [e.get("data") for e in history if e["event_type"] == "agent_step" and e.get("data")]
        latest = next((r.get("budget") for r in reversed(rows) if r.get("budget")), None)
        if latest:
            self.prior_steps = int(latest["steps"])
            self.tool_calls = int(latest["tool_calls"])
            self.tokens = int(latest["tokens"])
            self.prior_wall_seconds = float(latest["wall_seconds"])
        else:
            self.prior_steps = sum(r.get("kind") != "stop" for r in rows)
            self.tool_calls = sum(bool(r.get("tool_call")) for r in rows)
            self.tokens = sum(int(r.get("tokens") or 0) for r in rows)
            runs: dict[str, float] = {}
            for row in rows:
                elapsed = float(row.get("run_elapsed_seconds") or 0.0)
                if elapsed == 0.0:
                    elapsed = float(row.get("duration_ms") or 0) / 1000
                run_id = row.get("run_id", "legacy")
                runs[run_id] = max(runs.get(run_id, 0.0), elapsed)
            self.prior_wall_seconds = sum(runs.values())
        if not latest:
            ai = [m for m in (self.svc.incident(iid).get('ai') or {}).values() if m]
            self.tokens += sum(int(m.get('tokens') or 0) for m in ai)
            self.prior_wall_seconds += sum(int(m.get('duration_ms') or 0) for m in ai) / 1000
        actions = {a["id"]: a for a in ((self.svc.incident(iid).get("plan") or {}).get("actions") or [])}
        human_events = {"attribution_confirmed", "attribution_corrected", "approval_decided", "autonomy_changed",
                        "plan_edited", "incident_resumed"}
        last_human = max((i for i, e in enumerate(history)
                          if e.get("event_type") in human_events and e.get("role") not in ("agent", "platform")), default=-1)
        for row in rows:
            if row.get("kind") != "plan" or row.get("tool") != "propose_plan" or "action_id" not in row.get("args", {}):
                continue
            event_index = next((i for i, e in enumerate(history)
                                if e["event_type"] == "agent_step" and e.get("data", {}).get("run_id") == row.get("run_id")
                                and e.get("data", {}).get("step") == row.get("step")), -1)
            if event_index <= last_human:
                continue
            action = actions.get(row["args"]["action_id"])
            if action:
                sig = action_signature(action["kind"], action.get("target"), action.get("field"), action.get("to_value"))
                self.plan_counts[sig] = self.plan_counts.get(sig, 0) + 1

    def _budget_breach(self) -> str | None:
        c = self.cfg
        if self._budget_steps() >= c.max_agent_steps:
            return f"step budget reached ({c.max_agent_steps} steps)"
        if self.tool_calls >= c.max_tool_calls:
            return f"tool-call budget reached ({c.max_tool_calls})"
        if self.tokens >= c.max_tokens:
            return f"token budget reached ({self.tokens} >= {c.max_tokens})"
        if self._budget_wall_seconds() >= c.max_wall_clock_seconds:
            return f"wall-clock budget reached ({c.max_wall_clock_seconds:g} s)"
        return None

    # ------------------------------------------------------------ tools (typed, allowlisted)
    def tool(self, iid: str, name: str, args: dict, summary: str, kind: str = "act") -> Any:
        t0 = time.perf_counter()
        gd: list[GuardrailDecision] = []
        breach = self._budget_breach()
        if breach:
            raise BudgetExceeded(breach)
        self.tool_calls += 1
        if name not in self.cfg.allowed_tools or name not in TOOL_SCHEMAS:
            gd.append(GuardrailDecision("tool", "reject", f"tool '{name}' is not in the allowlist"))
            self._step(iid, kind, name, args, summary, "rejected", gd, t0, tool_call=True)
            raise ToolRejected("tool", f"tool '{name}' is not allowlisted")
        schema = TOOL_SCHEMAS[name]
        wrong = [k for k, typ in schema.items() if k in args and not isinstance(args[k], typ)]
        missing = [k for k in schema if k not in args and k != "dry_run"]
        extra = [k for k in args if k not in schema]
        if wrong or missing or extra:
            gd.append(GuardrailDecision("tool", "reject", f"arguments fail the schema (missing {missing}, wrong {wrong}, "
                                                          f"unexpected {extra})"))
            self._step(iid, kind, name, args, summary, "rejected", gd, t0, tool_call=True)
            raise ToolRejected("tool", "argument schema")
        if name in self.cfg.write_tools and not args.get("idempotency_key"):
            gd.append(GuardrailDecision("tool", "reject", "write tool without an idempotency key"))
            self._step(iid, kind, name, args, summary, "rejected", gd, t0, tool_call=True)
            raise ToolRejected("tool", "idempotency key")
        if (args.get('incident_id', iid) != iid or
                ('dataset_id' in args and args['dataset_id'] != self.svc.incident(iid)['dataset_id'])):
            gd.append(GuardrailDecision('tool', 'reject', 'tool arguments reference another incident or dataset'))
            self._step(iid, kind, name, args, summary, 'rejected: scope mismatch', gd, t0, tool_call=True)
            raise ToolRejected('tool', 'incident scope')
        gd.append(GuardrailDecision("tool", "pass", f"{name} allowlisted, arguments match its schema"
                                                    + ("; idempotency key present" if name in self.cfg.write_tools else "")))
        try:
            result, text = self._run_tool(name, args)
        except Exception as exc:
            gd.append(GuardrailDecision('tool', 'reject', str(exc)))
            self._step(iid, kind, name, args, summary, f'refused: {exc}', gd, t0, tool_call=True)
            raise
        self._step(iid, kind, name, args, summary, text, gd, t0, tool_call=True)
        return result

    def _run_tool(self, name: str, args: dict) -> tuple[Any, str]:
        svc, ports = self.svc, self.svc.ports
        if name == "query_metrics":
            ms = ports.metrics.series(args["dataset_id"])
            return ms, f"{len(ms)} metric series: " + ", ".join(f"{m.name}={m.value:g}" for m in ms[:6])
        if name == "query_logs":
            ls = ports.logs.logs(args["dataset_id"])
            return ls, f"{len(ls)} log lines (untrusted; fenced before any model sees them)"
        if name == "get_trace":
            sp = ports.traces.spans(args["dataset_id"], args["trace_id"])
            return sp, f"{len(sp)} spans in trace {args['trace_id']}"
        if name == "list_changes":
            ch = ports.changes.changes(args["dataset_id"])
            return ch, f"{len(ch)} change events: " + ", ".join(f"{c.object_ref} {c.field.split('.')[-1]} "
                                                               f"{c.previous_value}->{c.current_value}" for c in ch[:4])
        if name == "get_revision":
            ch = [c for c in ports.changes.changes(args["dataset_id"]) if c.id == args["revision_id"]]
            return ch, f"revision {args['revision_id']}: {'found' if ch else 'unknown (never substituted)'}"
        if name == "propose_attribution":
            inc = svc.incident(args["incident_id"])
            a = inc.get("attribution") or {}
            c = a.get("cause") or {}
            return inc, (f"{a.get('statement')} {c.get('object')} {c.get('field')} {c.get('previous_value')} -> "
                         f"{c.get('current_value')} ({c.get('change_event')}); a human confirms or corrects it"
                         if a.get("status") == "attributed" else f"declined: {'; '.join(a.get('missing') or [])}")
        if name == "propose_plan":
            inc = svc.create_plan(args["incident_id"], *AGENT)
            p = inc.get("plan") or {}
            return inc, f"plan {p.get('id')}: " + "; ".join(f"L{a['ladder_rank']} {a['kind']} [{a['status']}]"
                                                             for a in p.get("actions", [])) + f" -> {inc['status']}"
        if name == 'verify_recovery':
            inc = svc.verify(args['incident_id'], *AGENT)
            return inc, inc['verifications'][-1]['reason']
        if name == "ask_operator":
            return None, f"question for the operator: {args['question']}"
        # write tools: dry-run first, then the real call with the same idempotency key
        res = svc.execute(args["incident_id"], args["plan_id"], args["action_id"], *AGENT, args["idempotency_key"],
                          dry_run=bool(args.get("dry_run")))
        if args.get("dry_run"):
            pv = res["preview"]
            return res, f"dry-run: {pv.get('target')} {pv.get('field')} {pv.get('before')} -> {pv.get('would_set')} (no change made)"
        o = res["outcome"]
        return res, f"{'replayed' if res['replayed'] else 'applied'}: {o.get('target')} {o.get('field') or ''} {o.get('before')} -> {o.get('after')}"

    # ------------------------------------------------------------ the loop
    def _stop_and_escalate(self, iid: str, why: str) -> None:
        inc = self.svc.incident(iid)
        state = IncidentState(inc["status"])
        self._step(iid, "stop", None, {}, "budget guardrail", f"agent stopped: {why}",
                   [GuardrailDecision("budget", "reject", why)])
        if Status.ESCALATED in state.allowed():
            evs = self.svc._escalate(inc, state, f"agent stopped by the budget guardrail: {why}; trajectory {self.run_id} attached",
                                     AGENT)
            evs[-1]["data"]["trajectory"] = [s.to_dict() for s in self.steps]
            self.svc.store.commit(self.svc._strip(inc), evs)

    def _facts(self, inc: dict, proposed: list[str]) -> dict:
        att = inc.get("attribution") or {}
        plan = inc.get("plan") or {}
        return {"incident_id": inc["id"], "status": inc["status"], "failure_mode": att.get("failure_mode"),
                "cause": att.get("cause"), "evidence": [e["id"] for e in att.get("evidence") or []],
                "plan": [{k: a.get(k) for k in ("id", "kind", "ladder_level", "target", "field", "to_value", "status",
                                                "safety_summary")} for a in plan.get("actions", [])],
                "already_proposed": proposed, "ladder": list(LADDER), 'last_rejection': self.last_rejection}

    def run(self, iid: str) -> list[Step]:
        svc = self.svc
        self._load_prior_budget(iid)
        if self._halt(iid):
            return self.steps
        if hasattr(self.reasoning, 'begin_budget'):
            self.reasoning.begin_budget(max(0, self.cfg.max_tokens - self.tokens),
                                        max(0, self.cfg.max_wall_clock_seconds - self._budget_wall_seconds()))
        inc = svc.incident(iid)
        ds_id = inc["dataset_id"]
        delay = self.cfg.step_delay_seconds
        evidence_ids = ({m.id for m in svc.ports.metrics.series(ds_id)} | {lg.id for lg in svc.ports.logs.logs(ds_id)}
                        | {s.id for s in svc.ports.traces.spans(ds_id)} | {c.id for c in svc.ports.changes.changes(ds_id)})
        has_plan = bool(inc.get("plan")) and inc["status"] in (Status.PLANNING.value, Status.AWAITING_APPROVAL.value)
        prior_tools = {e.get("data", {}).get("tool") for e in svc.store.history(iid) if e["event_type"] == "agent_step"}
        already_observed = {"query_metrics", "list_changes", "propose_attribution"} <= prior_tools
        script: list[tuple[str, dict, str, str]] = [] if has_plan or already_observed else [
            ("query_metrics", {"dataset_id": ds_id}, "read the edge and mesh counters", "observe"),
            ("list_changes", {"dataset_id": ds_id}, "read the change history for the window", "observe"),
            ("propose_attribution", {"incident_id": iid}, "propose the mechanism-based attribution", "plan"),
        ]
        try:
            for name, args, why, kind in script:
                if self._halt(iid):
                    return self.steps
                self.tool(iid, name, args, why, kind)
                self.sleep(delay)
            inc = svc.incident(iid)
            if inc["status"] == Status.NEEDS_REVIEW.value:
                self.tool(iid, "ask_operator", {"incident_id": iid, "question": (inc.get("decision") or {}).get("question")
                                                or "Which change or dependency should be investigated?"},
                          "evidence is thin: ask one specific question (NEEDS_REVIEW)", "ask")
                return self.steps
            if (inc.get("decision") or {}).get("attribution") not in ("confirmed", "corrected"):
                self.tool(iid, "ask_operator", {"incident_id": iid,
                                                "question": "Please confirm or correct the suggested cause before I plan or run a fix."},
                          "the cause is still a suggestion; wait for human confirmation", "ask")
                return self.steps
            if "ai_unavailable" in (inc.get("review_flags") or []):
                self.tool(iid, "ask_operator", {"incident_id": iid,
                                                "question": "AI reasoning is unavailable. Please review the fallback analysis before any fix."},
                          "AI fallback requires manual review", "ask")
                return self.steps
            if inc["status"] == Status.ATTRIBUTED.value or (inc["status"] == Status.PLANNING.value and not inc.get("plan")):
                if self._halt(iid):
                    return self.steps
                inc = self.tool(iid, "propose_plan", {"incident_id": iid}, "build the recovery-ladder plan (code decides "
                                                                           "safety)", "plan")
                self.sleep(delay)
            proposed: list[str] = []
            while True:
                if self._halt(iid):
                    return self.steps
                inc = svc.incident(iid)
                if inc["status"] not in (Status.PLANNING.value, Status.AWAITING_APPROVAL.value):
                    self._step(iid, "reflect", None, {}, "nothing left for the agent", f"incident is {inc['status']}"
                               + (f": {(inc.get('escalation') or {}).get('reason')}" if inc["status"] == "ESCALATED" else ""))
                    return self.steps
                breach = self._budget_breach()
                if breach:
                    self._stop_and_escalate(iid, breach)
                    return self.steps
                t0 = time.perf_counter()
                facts = self._facts(inc, proposed)
                raw, meta = self.reasoning.next_step(facts)
                self.last_model_output = raw[:20000]
                self.tokens += getattr(meta, "tokens", 0) or 0
                out_id = getattr(meta, "output_id", None)
                summary = f"model ({getattr(meta, 'adapter', '?')}) proposes the next step"
                if meta.fell_back or meta.manual_review:
                    why = f"model unavailable ({meta.error}); rules fallback answered, human review required"
                    gd = [GuardrailDecision("output", "flag", why)]
                    self._step(iid, "reflect", "propose_plan", {}, summary, "manual review required: " + why, gd, t0,
                               getattr(meta, "tokens", 0), out_id, input_obj=facts)
                    inc.setdefault('review_flags', []).append('ai_unavailable')
                    svc.store.commit(svc._strip(inc), [event('ai_processing', iid, *AGENT, svc.audit_clock.now(), why,
                                                           data=asdict(meta))])
                    self.tool(iid, "ask_operator", {"incident_id": iid,
                                                    "question": "The reasoning model failed. Please review the rules fallback before any fix."},
                              "model failure: hand control to a human", "ask")
                    return self.steps
                breach = self._budget_breach()
                if breach:
                    self._step(iid, "reflect", "propose_plan", {}, summary, "rejected: " + breach,
                               [GuardrailDecision("budget", "reject", breach)], t0,
                               getattr(meta, "tokens", 0), out_id, input_obj=facts)
                    self._stop_and_escalate(iid, breach)
                    return self.steps
                prop, gd = validate_step(raw, evidence_ids, inc["plan"]["actions"])
                if prop is None:
                    self.last_rejection = gd[-1].reason
                    self._step(iid, "reflect", "propose_plan", {}, summary, "rejected: " + gd[-1].reason, gd, t0,
                               getattr(meta, "tokens", 0), out_id, input_obj=facts)
                    self.sleep(delay)
                    continue
                if prop.get("incident_id") and prop["incident_id"] != iid:
                    gd.append(GuardrailDecision("output", "reject", f"unknown or out-of-scope incident {prop['incident_id']!r}"))
                    self._step(iid, "reflect", "propose_plan", {}, summary, "rejected: wrong incident", gd, t0,
                               getattr(meta, "tokens", 0), out_id, input_obj=facts)
                    state = IncidentState(inc['status'])
                    ev = svc._guarded_transition(inc, state, Status.NEEDS_REVIEW,
                                                 "model referenced another incident; review required", AGENT)
                    inc['decision']['question'] = 'Please review the proposal: the model referenced a different incident.'
                    svc.store.commit(svc._strip(inc), [ev])
                    return self.steps
                sig = action_signature(prop["action"], prop.get("target"), prop.get("field"), prop.get("to_value"))
                self.plan_counts[sig] = self.plan_counts.get(sig, 0) + 1
                if self.plan_counts[sig] >= self.cfg.max_identical_plans and prop["action"] not in ("ask_operator", "done"):
                    gd.append(GuardrailDecision("budget", "reject", f"the same plan was proposed {self.plan_counts[sig]} times "
                                                                    f"(limit {self.cfg.max_identical_plans}): loop detected"))
                    self._step(iid, "reflect", "propose_plan", {}, summary, "rejected: loop detected", gd, t0,
                               getattr(meta, "tokens", 0), out_id, input_obj=facts)
                    self._stop_and_escalate(iid, f"identical plan proposed {self.plan_counts[sig]} times")
                    return self.steps
                if prop["action"] in ("done", "ask_operator"):
                    held = [a for a in inc["plan"]["actions"] if a["status"] == "held"]
                    q = prop.get("question") or (f"Approve '{held[0]['title']}'? {held[0]['safety_summary']}" if held else
                                                 "No further automatic step; please review.")
                    self._step(iid, "reflect", "propose_plan", {}, summary, "accepted: " + prop["action"], gd, t0,
                               getattr(meta, "tokens", 0), out_id, input_obj=facts)
                    self.tool(iid, "ask_operator", {"incident_id": iid, "question": q}, "hand the decision to a human", "ask")
                    return self.steps
                a = match_plan_action(prop, inc["plan"]["actions"])
                if a is None:
                    gd.append(GuardrailDecision("policy", "reject", "not an action of the code's ladder plan: the model "
                                                                    "proposes, code decides"))
                    self.last_rejection = gd[-1].reason
                    self._step(iid, "reflect", "propose_plan", {}, summary, "rejected: not in plan", gd, t0,
                               getattr(meta, "tokens", 0), out_id, input_obj=facts)
                    self.sleep(delay)
                    continue
                proposed.append(a["id"])
                gd.append(GuardrailDecision("policy", "pass" if a["status"] == "ready" else "flag",
                                            f"safety chain: {a['safety_summary']}"))
                self._step(iid, "plan", "propose_plan", {"action_id": a["id"]}, summary,
                           f"accepted {a['id']} ({a['kind']}): {a['status']}", gd, t0, getattr(meta, "tokens", 0), out_id,
                           input_obj=facts)
                self.sleep(delay)
                if a["status"] in ("ready", "approved"):
                    if self._halt(iid):
                        return self.steps
                    tool = "open_revert_pr" if a["tool"] == "open_revert_pr" else "apply_simulated_action"
                    base = {"incident_id": iid, "plan_id": inc["plan"]["id"], "action_id": a["id"],
                            "idempotency_key": a["idempotency_key"]}
                    self.tool(iid, tool, base | {"dry_run": True}, "dry-run before the write")
                    self.sleep(delay)
                    if self._halt(iid):
                        return self.steps
                    level = next((d["facts"].get("level") for d in a["safety"]["decisions"] if d["guard"] == "autonomy"), "?")
                    self.tool(iid, tool, base | {"dry_run": False}, f"run {a['kind']} (every guard passed at {level})")
                    self.sleep(delay)
                    if a["kind"] == "escalate":
                        return self.steps
                    self.tool(iid, 'verify_recovery', {'incident_id': iid},
                              'verify: re-evaluate the SLI from a stored post-action window', 'reflect')
                    return self.steps
        except BudgetExceeded as exc:
            self._stop_and_escalate(iid, str(exc))
            return self.steps
        except ToolRejected as exc:
            self._step(iid, "stop", None, {}, "tool guardrail", f"agent stopped: {exc}")
            return self.steps
        except Exception as exc:     # a domain refusal ends the run with its reason recorded
            if getattr(exc, "code", "") == "BUDGET_EXCEEDED":
                # platform-wide action budget (R16 budget layer): stop the agent and escalate with the trajectory
                self._stop_and_escalate(iid, f"{getattr(exc, 'message', exc)} ({getattr(exc, 'detail', '')})")
                return self.steps
            self._step(iid, "stop", None, {}, "a command refused the step", f"{type(exc).__name__}: {getattr(exc, 'message', exc)}")
            return self.steps

    def _halt(self, iid: str) -> bool:
        if self.svc.incident(iid).get('autonomy_override') == 'L0':
            self._step(iid, 'stop', None, {}, 'observe only', 'L0: proposals and remediation disabled')
            return True
        if self.svc.kill_switch() or self.should_stop():
            why = "kill switch on: every incident is at L0 (observe only)" if self.svc.kill_switch() else "operator took over"
            self._step(iid, "stop", None, {}, "human checkpoint", f"agent stopped: {why}",
                       [GuardrailDecision("policy", "reject", why)])
            return True
        return False


def trajectory(history: list[dict]) -> list[dict]:
    """Rebuild every run's steps from the event stream."""
    runs: dict[str, list[dict]] = {}
    for e in history:
        if e["event_type"] == "agent_step" and e.get("data"):
            runs.setdefault(e["data"]["run_id"], []).append(e["data"])
    return [{"run_id": k, "steps": v} for k, v in runs.items()]
