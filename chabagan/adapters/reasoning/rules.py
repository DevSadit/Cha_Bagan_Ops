"""Deterministic Reasoning adapter: the fallback when the model is down, and the baseline the
LLM is compared with. Maps proxy log text to mesh failure modes, reads commit intent from
explicit signals only, and writes a templated narrative that states what is unknown."""
from __future__ import annotations

import json
import re
import time
from typing import Any

from ...core.mesh import FLAG_MODE, MODE_TEXT, FailureMode
from ...core.model import ChangeEvent, LogLine
from ...core.ports import IntentJudgement, LogClassification, Narrative, ReasoningMeta

# phrase -> (mode, flag, speaker). Order matters: most specific first.
PHRASES: list[tuple[str, FailureMode, str | None, str]] = [
    (r"reset reason: overflow|pending.*overflow|upstream_cx_overflow|circuit.?breaker", FailureMode.POOL_OVERFLOW, "UO", "mesh"),
    (r"no healthy upstream", FailureMode.HOST_EJECTION, "UH", "mesh"),
    (r"local_rate_limited|rate.?limited|x-envoy-ratelimited", FailureMode.RATE_LIMITED, "RL", "mesh"),
    (r"retry exhausted|retries exhausted|max retries", FailureMode.RETRIES_EXHAUSTED, "URX", "mesh"),
    (r"upstream request timeout|deadline exceeded", FailureMode.DEADLINE_EXCEEDED, "UT", "mesh"),
    (r"connection termination", FailureMode.CONNECTION_TERMINATION, "UC", "mesh"),
    (r"crashloopbackoff|back-off restarting failed container", FailureMode.POD_CRASH, None, "kubelet"),
    (r"panic|fatal error|segfault", FailureMode.UPSTREAM_DOWN, None, "application"),
    (r"upstream returned 5\d\d", FailureMode.UPSTREAM_ERROR, "-", "mesh"),
]
EMERGENCY_HINTS = re.compile(r"\b(hotfix|mitigat\w*|cap\b|freeze|incident|urgent|temporar\w*)\b", re.I)
BOT = re.compile(r"(^|[^a-z])(bot|ci|automation|renovate|dependabot|argocd|flux)([^a-z]|$)", re.I)


def parse_proxy_message(message: str) -> dict[str, Any]:
    try:
        body = json.loads(message)
        return body if isinstance(body, dict) else {"msg": str(body)}
    except (ValueError, TypeError):
        return {"msg": message}


class RulesReasoning:
    name = "rules"

    def interpret_trace(self, spans, evidence_ids):
        owners = '; '.join(f'{s.id}: {s.span_kind} owned by {s.service}' for s in spans)
        unknowns = ['A client/proxy error alone does not establish a callee application failure.']
        return Narrative(owners or 'No spans available; ownership cannot be inferred.', unknowns,
                         [s.id for s in spans]), ReasoningMeta('rules')

    def classify_logs(self, logs: list[LogLine]) -> tuple[list[LogClassification], ReasoningMeta]:
        t0 = time.perf_counter()
        out = []
        for lg in logs:
            body = parse_proxy_message(lg.message)
            text = " ".join(str(v) for v in body.values())
            flag = lg.extra.get("response_flags")
            if flag in FLAG_MODE:
                mode = FLAG_MODE[flag]
                out.append(LogClassification(lg.id, mode.value, flag, "mesh",
                                             f"access-log RESPONSE_FLAGS {flag}: {MODE_TEXT[mode]}"))
                continue
            for pattern, mode, fl, speaker in PHRASES:
                if re.search(pattern, text, re.I):
                    if body.get("subset") == "canary" and mode == FailureMode.UPSTREAM_ERROR:
                        mode = FailureMode.CANARY_FAILURE
                    out.append(LogClassification(lg.id, mode.value, fl, speaker,
                                                 f"'{re.search(pattern, text, re.I).group(0)}' -> {MODE_TEXT[mode]}"))
                    break
            else:
                speaker = "controller" if "controller" in lg.service or "argocd" in lg.service else (
                    "platform" if lg.service == "cha-bagan-ops" else "application")
                out.append(LogClassification(lg.id, FailureMode.UNKNOWN.value, None, speaker,
                                             "no failure-mode phrase; informational line"))
        return out, ReasoningMeta("rules", duration_ms=int((time.perf_counter() - t0) * 1000))

    def judge_intent(self, change: ChangeEvent, facts: dict[str, Any]) -> tuple[IntentJudgement, ReasoningMeta]:
        signals = []
        pattern = facts.get("emergency_pattern") or "^EMERGENCY-"
        if re.search(pattern, change.message or ""):
            signals.append(f"commit message matches the declared emergency pattern {pattern}")
        if change.is_emergency:
            signals.append("revision is flagged is_emergency")
        if change.author and BOT.search(change.author.split("@")[0]):
            signals.append(f"author {change.author} is an automation account")
        hint = EMERGENCY_HINTS.search(change.message or "")
        if hint:
            signals.append(f"message word '{hint.group(0)}' hints at a deliberate change (a hint, not proof)")
        if change.author in (facts.get("human_principals") or []):
            signals.append(f"author {change.author} is a known human principal")
        if any("emergency pattern" in s or "is_emergency" in s for s in signals):
            reading = "deliberate_mitigation"
            why = "declared emergency: treat as a deliberate, human-owned mitigation; do not auto-revert"
        elif any("automation" in s for s in signals):
            reading = "automated_rollout"
            why = "made by an automation account as part of a rollout"
        elif hint:
            reading = "unclear"
            why = (f"'{hint.group(0)}' suggests intent but no emergency was declared ({pattern} not matched); "
                   "the platform cannot tell a mistake from a mitigation - ask the author")
        else:
            reading = "likely_mistake"
            why = "no declaration or hint of deliberate mitigation; the change correlates with the failure mechanism"
        return IntentJudgement(change.id, reading, why, signals), ReasoningMeta("rules")

    def narrate(self, facts: dict[str, Any], evidence_ids: set[str]) -> tuple[Narrative, ReasoningMeta]:
        c = facts.get("cause")
        unknowns = list(facts.get("missing") or [])
        target, caller = facts.get("target"), facts.get("caller")
        rate, raw = facts.get("user_visible_error_rate") or 0, facts.get("raw_error_rate") or 0
        lines = [f"Users see {rate:.2%} failures at the edge (raw {raw:.1%} before exclusions)."]
        lines.append(f"Mechanism: {facts.get('failure_mode_text')}.")
        if c and facts.get("status") == "attributed":
            lines.append(f"{facts['statement'].capitalize()} {c['object']} field {c['field']} changed "
                         f"{c['previous_value']} -> {c['current_value']} in {c['change_event']}"
                         f"{' by ' + c['author'] if c.get('author') else ''}.")
            if caller and target and caller != target:
                lines.append(f"{caller} is reporting the errors but is the victim; acting on {caller} will not help.")
        elif c:
            lines.append(f"Correlated with {c['object']} {c['field']} ({c['change_event']}), but the evidence is incomplete.")
        else:
            lines.append("No change event explains this mechanism; no cause is claimed.")
        if facts.get("intent") in (None, "unclear") and c and (c.get("author") or c.get("commit_sha")):
            unknowns.append("whether the change was a mistake or a deliberate mitigation (ask the author)")
        if facts.get("upstream_health") == "unknown":
            unknowns.append(f"the health of {target or 'the upstream'} (no readiness or server-side signal)")
        cited = [e for e in facts.get("evidence", []) if e in evidence_ids]
        if cited:
            lines.append("Evidence: " + ", ".join(cited) + ".")
        return Narrative(" ".join(lines), unknowns, cited), ReasoningMeta("rules")

    def next_step(self, facts: dict[str, Any]) -> tuple[str, ReasoningMeta]:
        """Deterministic agent step: propose the least invasive remaining ladder action of the code's plan;
        once a proposed action is held for a human, ask the operator one specific question."""
        plan = facts.get("plan") or []
        proposed = set(facts.get("already_proposed") or [])
        held = [a for a in plan if a["id"] in proposed and a.get("status") == "held"]
        if held:
            a = held[0]
            return json.dumps({"action": "ask_operator", "ladder_level": a["ladder_level"],
                               "question": f"Approve '{a['kind']}' on {a['target']}? {a.get('safety_summary', '')}"}), ReasoningMeta("rules")
        for a in plan:
            if a["id"] in proposed or a["kind"] == "escalate" or a.get("status") in ("refused", "rejected", "failed", "executed"):
                continue
            return json.dumps({"action": a["kind"], "ladder_level": a["ladder_level"], "target": a["target"],
                               "field": a.get("field"), "to_value": a.get("to_value"),
                               "evidence": list(facts.get("evidence") or [])[:4],
                               "note": "least invasive remaining ladder level of the plan"}), ReasoningMeta("rules")
        return json.dumps({"action": "ask_operator", "ladder_level": "escalate",
                           "question": "No automatic step is left. Who owns the next decision?"}), ReasoningMeta("rules")
