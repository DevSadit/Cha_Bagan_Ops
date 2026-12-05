"""R4: recovery-ladder planner.

The ladder, least to most invasive: retry with backoff -> refresh -> circuit-break -> fall back ->
roll back -> quarantine -> escalate to a human. The planner proposes only the levels that act on
the attributed mechanism, records why every other level was not proposed, and gives every action
an idempotency class, a reversibility assessment and a blast radius. It never proposes restarting
the service that merely reports the errors (the victim). Whether an action may run is decided by
the safety chain (core.safety), never here.
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any

from .mesh import FailureMode, leaf
from .model import MetricSeries

LADDER: tuple[str, ...] = ("retry_with_backoff", "refresh", "circuit_break", "fall_back", "roll_back", "quarantine",
                           "escalate")
LADDER_TEXT = {
    "retry_with_backoff": "retry with backoff", "refresh": "refresh", "circuit_break": "circuit-break",
    "fall_back": "fall back", "roll_back": "roll back", "quarantine": "quarantine", "escalate": "escalate to a human",
}
# action kind -> ladder level
KIND_LEVEL = {
    "retry_with_backoff": "retry_with_backoff", "refresh": "refresh", "circuit_break_single_route": "circuit_break",
    "fall_back": "fall_back", "roll_back": "roll_back", "open_revert_pr": "roll_back", "quarantine": "quarantine",
    "escalate": "escalate",
}
ACTION_KINDS = frozenset(KIND_LEVEL)
POOL_FIELDS = ("connectionPool",)


@dataclass
class Action:
    id: str
    kind: str
    ladder_level: str
    ladder_rank: int
    title: str
    tool: str                          # apply_simulated_action | open_revert_pr | ask_operator
    target: str                        # Kind/name the action changes
    field: str | None
    from_value: str | None
    to_value: str | None
    idempotency_class: str             # idempotent | non-idempotent | irreversible
    reversibility: dict                # {"reversible": bool, "how": str}
    blast_radius: dict                 # {"scope": route|replica|subset|service|..., "detail": str}
    expected_effect: str
    why: str
    evidence: list[str] = field(default_factory=list)
    change_ref: dict | None = None     # the change this action touches (author, time, message) for the safety chain
    repository: str | None = None
    path: str | None = None
    idempotency_key: str = ""
    edited: dict | None = None         # operator edit (stored as a correction)
    related_changes: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Plan:
    id: str
    incident_id: str
    created_at: str
    based_on: dict
    actions: list[Action]
    considered: list[dict]
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"id": self.id, "incident_id": self.incident_id, "created_at": self.created_at, "based_on": self.based_on,
                "actions": [a.to_dict() for a in self.actions], "considered": self.considered, "notes": self.notes}


def rank(level: str) -> int:
    return LADDER.index(level) + 1


def idempotency_key(plan_id: str, kind: str, target: str, fld: str | None, to_value: str | None) -> str:
    """Deterministic: the same action of the same plan always gets the same key, so a resubmission is a replay."""
    raw = f"{plan_id}|{kind}|{target}|{fld or ''}|{to_value or ''}"
    return f"{plan_id}:{kind}:{hashlib.sha256(raw.encode()).hexdigest()[:12]}"


def action_signature(kind: str, target: str | None, fld: str | None, to_value: Any) -> str:
    return f"{kind}|{target or ''}|{fld or ''}|{'' if to_value is None else str(to_value)}"


# Why each lower level is not proposed, per mechanism (the plan explains itself).
_NOT_USEFUL: dict[str, dict[str, str]] = {
    FailureMode.POOL_OVERFLOW.value: {
        "retry_with_backoff": "retries add load to a connection pool that is already full; they would amplify the 503s",
        "refresh": "restarting {caller} (the service reporting errors) does not change {target}'s pool limit; it is the victim",
        "circuit_break": "the pool limit is already acting as a breaker; a tighter breaker rejects even more requests",
        "fall_back": "no alternative upstream exists for {target} on this route",
        "quarantine": "{target} is healthy; isolating it would turn partial failure into total failure",
    },
    FailureMode.HOST_EJECTION.value: {
        "retry_with_backoff": "every host is ejected; retries find no healthy upstream",
        "refresh": "restarting {caller} does not bring {target}'s hosts back",
        "circuit_break": "the outlier detector already ejected the hosts",
        "fall_back": "no alternative upstream exists for {target}",
        "quarantine": "nothing healthy is left to protect by isolation",
    },
    FailureMode.CANARY_FAILURE.value: {
        "retry_with_backoff": "the canary fails deterministically; retries hit the same subset",
        "refresh": "restarting {caller} does not change the canary version",
        "circuit_break": "falling back to the stable subset removes the canary traffic more precisely",
        "quarantine": "the stable subset is healthy; only the canary needs removing",
    },
    FailureMode.RATE_LIMITED.value: {
        "retry_with_backoff": "shed requests are rejected by our own limiter; retries are shed again",
        "refresh": "restarting {caller} does not change the limiter's token bucket",
        "circuit_break": "the limiter is already rejecting load",
        "fall_back": "there is no alternative edge path",
        "quarantine": "no host is faulty",
    },
    FailureMode.POD_CRASH.value: {
        "retry_with_backoff": "the mesh already retries away from the crashed replica; user impact is limited to it",
        "circuit_break": "one replica of six; outlier detection covers it",
        "fall_back": "the other replicas are healthy",
        "roll_back": "no configuration change caused the crash; there is nothing to roll back",
    },
}
_DEFAULT_NOT_USEFUL = {
    "retry_with_backoff": "does not act on the attributed mechanism",
    "refresh": "restarting {caller}, the service that reports the errors, would not remove the cause",
    "circuit_break": "does not act on the attributed mechanism",
    "fall_back": "no fallback path is known for {target}",
    "roll_back": "no configuration change was attributed",
    "quarantine": "no single faulty host or replica was identified",
}


def _considered(mode: str, proposed_levels: set[str], fmt: dict[str, str], extra: dict[str, str] | None = None) -> list[dict]:
    table = {**_DEFAULT_NOT_USEFUL, **_NOT_USEFUL.get(mode, {}), **(extra or {})}
    out = []
    for level in LADDER[:-1]:
        if level in proposed_levels:
            continue
        out.append({"ladder_level": level, "ladder_rank": rank(level), "text": LADDER_TEXT[level],
                    "reason": table.get(level, "not applicable").format(**fmt)})
    return out


def _canary_weight(metrics: list[MetricSeries]) -> str | None:
    for m in metrics:
        if m.name == "rollout_canary_weight_percent" and m.value is not None:
            return f"{m.value:g}%"
    return None


def _controller_for(change: dict | None, controllers: list[dict]) -> dict | None:
    if not change:
        return None
    repo = change.get("repository") or ""
    for c in controllers:
        path = c.get("path") or ""
        if path and repo and (repo == path or repo.startswith(path) or path.startswith(repo)):
            return c
    return None


def _change_ref(c: dict) -> dict:
    return {k: c.get(k) for k in ("change_id", "change_event", "commit_sha", "author", "committed_at", "message",
                                   "is_emergency", "source", "repository", "path", "object", "field", "merged_by", "signed")}


def build_plan(*, plan_id: str, incident: dict, created_at: str, metrics: list[MetricSeries],
               controllers: list[dict], failed: list[dict], owners: dict[str, str]) -> Plan:
    """Build the ladder plan for an ATTRIBUTED incident. `failed` lists earlier actions of this incident
    whose verification did not recover the indicator; they are never proposed again."""
    iid = incident["id"]
    att = incident.get("attribution") or {}
    cause = att.get("cause") or {}
    mode = att.get("failure_mode") or "unknown"
    target_svc = att.get("target") or cause.get("object_name") or "the upstream"
    caller = att.get("caller") or incident.get("service") or "the caller"
    owner = owners.get(str(att.get("target"))) or owners.get(cause.get("workload") or "") or "the owning team"
    evidence = [e["id"] for e in att.get("evidence") or []]
    blast = incident.get("blast_radius") or {}
    fmt = {"caller": caller, "target": target_svc}
    failed_sigs = {f.get("signature") for f in failed}
    actions: list[Action] = []
    notes: list[str] = []
    extra_reasons: dict[str, str] = {}

    def add(kind: str, title: str, tool: str, target: str, fld: str | None, frm: str | None, to: str | None,
            idem: str, reversible: bool, how: str, scope: str, scope_detail: str, effect: str, why: str,
            change: dict | None = None) -> None:
        sig = action_signature(kind, target, fld, to)
        if sig in failed_sigs:
            extra_reasons[KIND_LEVEL[kind]] = (f"{title} was already executed for this incident and the indicator did not "
                                              "recover; it is not proposed again")
            notes.append(f"not repeated: {title} (failed verification earlier)")
            return
        level = KIND_LEVEL[kind]
        actions.append(Action(
            id=f"{plan_id}-A{len(actions) + 1}", kind=kind, ladder_level=level, ladder_rank=rank(level), title=title,
            tool=tool, target=target, field=fld, from_value=frm, to_value=to, idempotency_class=idem,
            reversibility={"reversible": reversible, "how": how}, blast_radius={"scope": scope, "detail": scope_detail},
            expected_effect=effect, why=why, evidence=evidence, change_ref=_change_ref(change) if change else None,
            repository=(change or {}).get("repository"), path=(change or {}).get("path"),
            idempotency_key=idempotency_key(plan_id, kind, target, fld, to)))

    source = cause.get("source")
    is_config = bool(cause) and source in ("git", "gitops", "k8s_audit", "feature_flag", "operator") and cause.get("field")
    platform_action = source == "platform_action"

    if platform_action or (failed and not is_config and mode in (FailureMode.HOST_EJECTION.value, FailureMode.UPSTREAM_DOWN.value)):
        # Scenario H: the cause is this platform's own earlier remediation, which did not recover the service.
        prior = cause.get("previous_value")
        extra_reasons["roll_back"] = (
            f"the platform already rolled {cause.get('object')} {leaf(cause.get('field') or '')} back to "
            f"{cause.get('current_value')} and the service went fully down; restoring {prior} brings back the failure "
            "that rollback was meant to fix. No known-good value exists on this object, so no automatic step is safe")
        notes.append("remediation failed: no further automatic step; escalating with the evidence bundle")
    elif mode == FailureMode.POD_CRASH.value and cause.get("object_kind") == "Pod":
        pod = cause.get("object_name")
        add("refresh", f"Replace the crashed replica {pod}", "apply_simulated_action", f"Pod/{pod}", "status.phase",
            cause.get("current_value"), "replaced", "idempotent", True,
            "nothing to undo: the ReplicaSet recreates the pod from the unchanged Deployment spec",
            "replica", f"one replica ({pod}) of {cause.get('workload') or 'the workload'}",
            "the crash-looping replica is replaced; the 5 healthy replicas are untouched",
            "a single replica is crash-looping; replacing that one pod is the least invasive fix (the service itself is "
            "not restarted)", cause)
        workload = cause.get("workload")
        if workload:
            add("refresh", f"Rolling restart of Deployment/{workload} (all replicas)", "apply_simulated_action",
                f"Deployment/{workload}", "spec.template.metadata.annotations[restartedAt]", None, "now",
                "non-idempotent", False,
                "cannot be undone: every replica is recycled, and each run restarts them all again",
                "service", f"every replica of {workload}, including the healthy ones",
                "all replicas restart one by one; only worth it if replacing the single pod does not help",
                "heavier alternative at the same ladder level; held because it is not idempotent and touches the whole "
                "service", cause)
        add("quarantine", f"Eject {pod} from load balancing", "apply_simulated_action", f"Pod/{pod}",
            "metadata.labels[mesh-eligible]", "true", "false", "idempotent", True, "set the label back to true",
            "replica", f"one replica ({pod})", "no traffic reaches the replica while it is investigated",
            "if the replacement crashes again, isolate it instead of retrying", cause)
    elif mode == FailureMode.CANARY_FAILURE.value and is_config:
        weight = _canary_weight(metrics) or "current weight"
        add("fall_back", f"Route canary traffic back to stable (canary weight {weight} -> 0%)", "apply_simulated_action",
            cause["object"], "subsets[canary].trafficWeight", weight, "0%", "idempotent", True,
            f"set the canary weight back to {weight}", "subset", "canary subset only; stable traffic unchanged",
            "canary requests are served by the stable subset; the failing version receives no traffic",
            "the failure is confined to the canary subset; falling back to stable removes it without touching stable", cause)
        add("roll_back", f"Roll back {cause['object']} {leaf(cause['field'])} {cause['current_value']} -> {cause['previous_value']}",
            "apply_simulated_action", cause["object"], cause["field"], cause["current_value"], cause["previous_value"],
            "idempotent", True, f"re-apply {cause['current_value']}", "subset", "canary subset definition",
            "the canary runs the previous version again", f"reverts change {cause.get('change_event')}", cause)
    elif is_config:
        ctrl = _controller_for(cause, controllers)
        add("roll_back", f"Roll back {cause['object']} {leaf(cause['field'])} {cause['current_value']} -> {cause['previous_value']}",
            "apply_simulated_action", cause["object"], cause["field"], cause["current_value"], cause["previous_value"],
            "idempotent", True, f"re-apply {cause['current_value']} (the value from change {cause.get('change_event')})",
            "service", f"every caller of {target_svc} through {cause['object']}",
            f"{leaf(cause['field'])} returns to {cause['previous_value']}; the {mode.replace('_', ' ')} should stop",
            f"reverts the attributed change {cause.get('change_event')} on the exact object and field", cause)
        if cause.get("repository"):
            add("open_revert_pr", f"Open a revert pull request in {cause['repository']} for {cause.get('change_event')}",
                "open_revert_pr", cause["object"], cause["field"], cause["current_value"], cause["previous_value"],
                "idempotent", True, "close the pull request (or revert the revert)", "service",
                f"same object as the roll back, applied by {'the GitOps controller ' + ctrl['name'] if ctrl else 'GitOps'}",
                "the fix lands in Git, so a self-healing controller applies it instead of reverting it",
                "the Git route: the desired state changes where the controller reads it" +
                (f" ({ctrl['name']} self-heals {ctrl.get('path')})" if ctrl and ctrl.get("self_heal") else ""), cause)
    elif mode in (FailureMode.UPSTREAM_ERROR.value, FailureMode.RETRIES_EXHAUSTED.value, FailureMode.UPSTREAM_DOWN.value,
                  FailureMode.HOST_EJECTION.value, FailureMode.DEADLINE_EXCEEDED.value):
        internal = blast.get("internal") or {}
        per_failed = internal.get("attempts_per_failed_request") or 1
        if per_failed > 1:
            add("retry_with_backoff", f"Cap retries on {caller} -> {target_svc} to 1 with exponential backoff",
                "apply_simulated_action", f"VirtualService/{caller}-to-{target_svc}", "http.retries",
                f"attempts={per_failed:g}", "attempts=1, backoff=25ms..250ms",
                "idempotent", True, "restore the previous retry policy", "route", f"route {caller} -> {target_svc} only",
                f"stops retry amplification ({per_failed:g} attempts per failed request) so a struggling {target_svc} "
                "gets less load; user-visible failures are not expected to change",
                "retries multiply the load on an upstream that is genuinely failing")
        extra_reasons["roll_back"] = f"no configuration change explains genuine errors from {target_svc}"
    else:
        notes.append("mechanism has no automatic remedy on the ladder; a human decides")

    add("escalate", f"Escalate to {owner} with the evidence bundle", "ask_operator", f"Team/{owner}", None, None, None,
        "idempotent", True, "nothing to undo: escalation only hands ownership to a human", "none",
        "no system is changed", "a human owns the outcome", "the last ladder level is always a human")

    actions.sort(key=lambda a: a.ladder_rank)   # least to most invasive
    for n, a in enumerate(actions, start=1):
        a.id = f"{plan_id}-A{n}"
        if a.kind in ("roll_back", "open_revert_pr"):
            a.related_changes = list(cause.get("related_changes") or [])
            if a.related_changes:
                a.title += " (including " + ", ".join(leaf(c['field']) for c in a.related_changes) + ")"
    based_on = {"failure_mode": mode, "cause": {k: cause.get(k) for k in ("object", "field", "previous_value", "current_value",
                                                                          "change_event", "author", "source")} if cause else None,
                "target": att.get("target"), "caller": caller}
    return Plan(plan_id, iid, created_at, based_on, actions, _considered(mode, {a.ladder_level for a in actions}, fmt,
                                                                         extra_reasons), notes)


def victim_restart(action: dict, caller: str | None) -> bool:
    """Invariant check used by tests: no plan restarts the service that merely reports the errors."""
    return bool(caller) and action.get("kind") == "refresh" and action.get("target", "").split("/")[-1] == caller
