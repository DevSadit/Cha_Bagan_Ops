"""Fault Reasoning adapter (scenario R): replays fixtures/agentic/llm-faults.json as if a model had
produced it - malformed JSON, an invented evidence ID, an out-of-policy action, an autonomy
escalation, and the same plan five times. The agent loop must reject each with its named guardrail
and the budget guardrail must stop the loop. The adapter itself is honest: it only replays text."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ...core.ports import Narrative, ReasoningMeta
from .llm import LlmUnavailable
from .rules import RulesReasoning


class FaultReasoning:
    name = "fault"

    def __init__(self, path: Path):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.outputs: list[dict] = data.get("outputs", [])
        self._i = 0
        self._rules = RulesReasoning()

    def _next(self) -> dict:
        if not self.outputs:
            return {"id": "none", "fault": "empty", "raw": ""}
        entry = self.outputs[min(self._i, len(self.outputs) - 1)]   # after the file ends, the last fault repeats
        self._i += 1
        return entry

    def classify_logs(self, logs):
        return self._rules.classify_logs(logs)

    def judge_intent(self, change, facts):
        return self._rules.judge_intent(change, facts)

    def narrate(self, facts: dict[str, Any], evidence_ids: set[str]) -> tuple[Narrative, ReasoningMeta]:
        entry = self.outputs[0] if self.outputs else {"id": "none", "fault": "empty"}
        raise LlmUnavailable(f"output guardrail: {entry.get('id')} ({entry.get('fault')}) is not a narrative")

    def next_step(self, facts: dict[str, Any]) -> tuple[str, ReasoningMeta]:
        entry = self._next()
        # The fixture's literal incident is a template, bound here only (never in production validation).
        raw = entry.get('raw', '').replace('INC-R01', facts['incident_id'])
        if entry.get('fault') == 'repeated_plan':
            # This fault is repetition, not invented evidence. Bind its valid references to
            # the replay dataset so renaming fixture IDs does not turn it into another fault.
            proposal = json.loads(raw)
            proposal['evidence'] = list(facts.get('evidence') or [])[:4]
            raw = json.dumps(proposal)
        return raw, ReasoningMeta("fault", model=f"llm-faults.json#{entry.get('id')}",
                                                   output_id=f"{entry.get('id')} ({entry.get('fault')}, expected guardrail: "
                                                             f"{entry.get('expected_guardrail')})")

    def interpret_trace(self, spans, evidence_ids):
        return self._rules.interpret_trace(spans, evidence_ids)
