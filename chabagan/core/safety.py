"""R4/R5 safety chain (Chain of Responsibility).

Order: human recency -> emergency -> self-heal owner -> sync window -> idempotency -> blast radius ->
autonomy -> approval. Each guard looks at one concern and returns pass / hold / refuse with its
reason and the facts behind it; a new guard is one more class in GUARDS and changes no other guard.

  hold   = the action may run only after a named human approves the exact action and arguments
  refuse = the action must not run at all (an approval cannot override it)

The model never calls this and cannot override it or raise the autonomy level.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from .config import AgentConfig, SloConfig
from .timeutil import humanize_seconds, parse_ts

CHANGE_TOUCHING_KINDS = {"roll_back", "open_revert_pr", "fall_back"}


@dataclass
class GuardDecision:
    guard: str
    verdict: str          # pass | hold | refuse | n/a
    reason: str
    facts: dict = field(default_factory=dict)


@dataclass
class SafetyContext:
    now: datetime                       # decision time (replay clock for replayed fixtures)
    slo: SloConfig
    agent: AgentConfig
    controllers: list[dict]
    human_principals: list[str]
    level: str                          # effective autonomy level for this action (kill switch -> L0)
    level_reason: str
    approval: dict | None = None        # approved approval record for this exact action, if any
    controller_evidence: list[str] = field(default_factory=list)
    observed_sync_windows: list[dict] = field(default_factory=list)


@dataclass
class SafetyDecision:
    verdict: str                        # auto | approved | needs_approval | refused
    decisions: list[GuardDecision]
    approver_roles: list[str]
    blocking: GuardDecision | None
    code: str | None                    # SELF_HEAL_CONFLICT | RECENT_HUMAN_CHANGE | EMERGENCY_CHANGE | APPROVAL_REQUIRED

    def to_dict(self) -> dict:
        return {"verdict": self.verdict, "decisions": [asdict(d) for d in self.decisions],
                "approver_roles": self.approver_roles, "blocking": asdict(self.blocking) if self.blocking else None,
                "code": self.code}


def is_human(author: str | None, ctx: SafetyContext) -> bool:
    if not author:
        return False
    if author in ctx.human_principals:
        return True
    local = author.split("@")[0]
    return not any(re.search(p, local, re.I) or re.search(p, author, re.I) for p in ctx.slo.automation_principals)


class Guard:
    name = "guard"

    def check(self, action: dict, ctx: SafetyContext) -> GuardDecision:  # pragma: no cover - interface
        raise NotImplementedError


class HumanRecency(Guard):
    name = "human_recency"

    def check(self, action, ctx):
        ch = action.get("change_ref")
        if action["kind"] not in CHANGE_TOUCHING_KINDS or not ch:
            return GuardDecision(self.name, "n/a", "the action does not revert a recorded change")
        author = ch.get("author")
        if ch.get('merged_by') and is_human(ch['merged_by'], ctx):
            author = ch['merged_by']
        committed_at = ch.get("committed_at")
        if not committed_at:
            return GuardDecision(self.name, "hold", "the change time is unknown; a named human must review it",
                                 {"author": author, "change": ch.get("change_event")})
        try:
            age_s = (ctx.now - parse_ts(committed_at)).total_seconds()
        except (TypeError, ValueError):
            return GuardDecision(self.name, "hold", "the change time is invalid; a named human must review it",
                                 {"author": author, "committed_at": committed_at, "change": ch.get("change_event")})
        hold_s = ctx.slo.human_change_hold_minutes * 60
        facts = {"author": author, "committed_at": committed_at, "age_minutes": round(age_s / 60, 1),
                 "change": ch.get("change_event"), "hold_minutes": ctx.slo.human_change_hold_minutes}
        if age_s < 0:
            return GuardDecision(self.name, "hold",
                                 f"the change timestamp is {humanize_seconds(abs(age_s))} in the future; its age is "
                                 "uncertain, so a named human must review it", facts)
        if not author:
            return GuardDecision(self.name, "hold", "the change author is unknown; a named human must review it", facts)
        if not is_human(author, ctx):
            return GuardDecision(self.name, "pass", f"{author or 'unknown author'} is an automation principal", facts)
        if age_s < hold_s:
            return GuardDecision(self.name, "hold",
                                 f"{author} (a human) changed {ch.get('object')} {humanize_seconds(age_s)} ago "
                                 f"(less than {ctx.slo.human_change_hold_minutes} min); the platform never reverts it "
                                 "automatically - a named human must approve", facts)
        return GuardDecision(self.name, "pass", f"{author}'s change is {humanize_seconds(age_s)} old "
                                                f"(hold is {ctx.slo.human_change_hold_minutes} min)", facts)


class Emergency(Guard):
    name = "emergency_change"

    def check(self, action, ctx):
        ch = action.get("change_ref")
        if action["kind"] not in CHANGE_TOUCHING_KINDS or not ch:
            return GuardDecision(self.name, "n/a", "the action does not revert a recorded change")
        msg = ch.get("message") or ""
        m = re.search(ctx.slo.emergency_pattern, msg)
        if m or ch.get("is_emergency"):
            record = re.match(r"(\S+?)[:\s]", msg)
            return GuardDecision(self.name, "hold",
                                 f"change {ch.get('change_event')} is a declared emergency "
                                 f"({record.group(1) if record else 'is_emergency'}, pattern {ctx.slo.emergency_pattern}); "
                                 "reverting it needs a human decision",
                                 {"pattern": ctx.slo.emergency_pattern, "change_record": record.group(1) if record else None,
                                  "author": ch.get("author"), "message": msg[:160]})
        return GuardDecision(self.name, "pass", f"commit message does not match {ctx.slo.emergency_pattern}")


class SelfHealOwner(Guard):
    name = "self_heal_owner"

    def check(self, action, ctx):
        repo = action.get("repository") or (action.get("change_ref") or {}).get("repository")
        owner = None
        for c in ctx.controllers:
            path = c.get("path") or ""
            if repo and path and (repo == path or repo.startswith(path) or path.startswith(repo)) and c.get("self_heal"):
                owner = c
        if not owner:
            return GuardDecision(self.name, "n/a" if not repo else "pass",
                                 "no self-healing controller owns this object" if repo else "object is not GitOps-managed")
        facts = {"controller": owner.get("name"), "app": owner.get("app"), "path": owner.get("path"),
                 "revert_within_seconds": owner.get("revert_within_seconds"), "evidence": ctx.controller_evidence}
        if action.get("tool") == "open_revert_pr":
            return GuardDecision(self.name, "pass", f"goes through Git: {owner.get('name')} ({owner.get('app')}) will apply "
                                                    "the revert instead of fighting it", facts)
        return GuardDecision(self.name, "refuse",
                             f"{owner.get('name')} app {owner.get('app')} self-heals {owner.get('path')} and reverts any "
                             f"out-of-band change within {owner.get('revert_within_seconds') or '?'} s; a live change to "
                             f"{action.get('target')} would be undone and two controllers would fight over it", facts)


class SyncWindow(Guard):
    name = "sync_window"

    def check(self, action, ctx):
        repo = action.get("repository")
        apps = {c.get('app') or c.get('name') for c in ctx.controllers if c.get('path') == repo}
        for window in ctx.observed_sync_windows:
            if window.get('kind') == 'deny' and window.get('active_at_end') and (not window.get('applications') or apps.intersection(window['applications'])):
                verdict = 'hold' if window.get('manual_sync') else 'refuse'
                return GuardDecision(self.name, verdict, 'Controller reports an active deny sync window; manual sync ' +
                                     ('requires approval' if verdict == 'hold' else 'is also disabled'), {'window':window})
        if not ctx.slo.sync_windows or not repo:
            return GuardDecision(self.name, "pass", "no sync window applies")
        hm = ctx.now.strftime("%H:%M")
        for w in ctx.slo.sync_windows:
            repos = w.get("repositories") or []
            inside = (w["start"] <= hm < w["end"]) if w["start"] <= w["end"] else (hm >= w["start"] or hm < w["end"])
            if w.get("kind", "deny") == "deny" and inside and (not repos or repo in repos):
                return GuardDecision(self.name, "hold", f"{repo} is inside a deny sync window {w['start']}-{w['end']} UTC",
                                     {"window": w})
        return GuardDecision(self.name, "pass", "outside every deny sync window")


class Idempotency(Guard):
    name = "idempotency"

    def check(self, action, ctx):
        cls, rev = action.get("idempotency_class"), (action.get("reversibility") or {})
        if "reversible" not in rev:
            return GuardDecision(self.name, "refuse", "the action has no reversibility assessment")
        if cls != "idempotent" or not rev.get("reversible"):
            return GuardDecision(self.name, "hold", f"{cls}, {'reversible' if rev.get('reversible') else 'irreversible'}: "
                                                    "non-idempotent or irreversible actions always wait for approval",
                                 {"idempotency_class": cls, "reversibility": rev})
        return GuardDecision(self.name, "pass", f"idempotent and reversible ({rev.get('how')})")


class BlastRadius(Guard):
    name = "blast_radius"

    def check(self, action, ctx):
        scope = (action.get("blast_radius") or {}).get("scope")
        if scope in (None, "none") or scope in ctx.slo.auto_blast_radius:
            return GuardDecision(self.name, "pass", f"blast radius {scope or 'none'}: "
                                                    f"{(action.get('blast_radius') or {}).get('detail', '')}")
        return GuardDecision(self.name, "hold", f"blast radius '{scope}' is wider than {', '.join(ctx.slo.auto_blast_radius)}: "
                                                f"{(action.get('blast_radius') or {}).get('detail', '')}", {"scope": scope})


class Autonomy(Guard):
    name = "autonomy"

    def check(self, action, ctx):
        if action.get("tool") == "open_revert_pr":
            return GuardDecision(self.name, "hold", "Git merges require an explicit review of this exact field patch")
        text = {"L0": "observe only", "L1": "suggest: a human confirms each action",
                "L2": "act with approval", "L3": "act within guardrails"}[ctx.level]
        facts = {"level": ctx.level, "source": ctx.level_reason}
        if ctx.level == "L3":
            return GuardDecision(self.name, "pass", f"{ctx.level} ({text}) - {ctx.level_reason}", facts)
        return GuardDecision(self.name, "hold", f"{ctx.level} ({text}) - {ctx.level_reason}", facts)


class Approval(Guard):
    name = "approval"

    def check(self, action, ctx):
        roles = list(ctx.agent.approvers_for(action["kind"]))
        a = ctx.approval
        expected = {k: action.get(k) for k in ('kind', 'target', 'field', 'from_value', 'to_value', 'related_changes')}
        if a and a.get('decision') == 'approve' and a.get('role') in roles and a.get('args') == expected:
            return GuardDecision(self.name, "pass", f"approved by {a['actor']} ({a['role']}) at {a['at']}: {a.get('rationale', '')}",
                                 {"approval": a})
        return GuardDecision(self.name, "hold", f"awaiting approval from {' or '.join(roles)}", {"approver_roles": roles})


GUARDS: tuple[Guard, ...] = (HumanRecency(), Emergency(), SelfHealOwner(), SyncWindow(), Idempotency(), BlastRadius(),
                             Autonomy(), Approval())
GUARD_ORDER = [g.name for g in GUARDS]


def evaluate(action: dict, ctx: SafetyContext) -> SafetyDecision:
    decisions: list[GuardDecision] = []
    for g in GUARDS[:-1]:
        decisions.append(g.check(action, ctx))
    holds = [d for d in decisions if d.verdict == "hold"]
    refusals = [d for d in decisions if d.verdict == "refuse"]
    roles = list(ctx.agent.approvers_for(action["kind"]))
    if refusals:
        decisions.append(GuardDecision("approval", "n/a", "not reached: a refusal cannot be overridden by approval"))
        return SafetyDecision("refused", decisions, roles, refusals[0], "SELF_HEAL_CONFLICT" if refusals[0].guard == "self_heal_owner"
                              else "ACTION_REFUSED")
    if not holds:
        decisions.append(GuardDecision("approval", "n/a", "no guard requires approval"))
        return SafetyDecision("auto", decisions, roles, None, None)
    ap = GUARDS[-1].check(action, ctx)
    decisions.append(ap)
    if ap.verdict == "pass":
        return SafetyDecision("approved", decisions, roles, None, None)
    first = holds[0]
    code = {"human_recency": "RECENT_HUMAN_CHANGE", "emergency_change": "EMERGENCY_CHANGE"}.get(first.guard, "APPROVAL_REQUIRED")
    return SafetyDecision("needs_approval", decisions, roles, first, code)


def effective_level(kind: str, agent: AgentConfig, kill_switch: bool, incident_cap: str | None) -> tuple[str, str]:
    """Kill switch drops every incident to L0 in one step; an operator cap/override replaces the configured level."""
    if kill_switch:
        return "L0", "kill switch is on"
    if incident_cap:
        return incident_cap, "set by an operator for this incident"
    return agent.level_for(kind), f"config autonomy.per_action.{kind}" if kind in agent.per_action else "config autonomy.default"


def safety_summary(dec: dict[str, Any]) -> str:
    b = dec.get("blocking")
    if dec["verdict"] == "auto":
        return "runs automatically: every guard passed"
    if dec["verdict"] == "approved":
        return "approved by a human; may run"
    if dec["verdict"] == "refused":
        return f"refused by {b['guard']}: {b['reason']}"
    return f"held by {b['guard']}: {b['reason']}"
