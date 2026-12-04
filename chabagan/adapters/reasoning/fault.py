"""Fault Reasoning adapter (scenario R): replays fixtures/agentic/llm-faults.json as if a model had
produced it. Checkpoint 1 wires it into the narrative step so the output guardrail can be seen
rejecting it; Checkpoint 2 routes every entry through the agent loop's named guardrails."""
from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any

from ...core.ports import Narrative, ReasoningMeta
from .llm import LlmReasoning, LlmUnavailable, _NarrativeOut
from .rules import RulesReasoning


class FaultReasoning:
    name = "fault"

    def __init__(self, path: Path):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.outputs = data.get("outputs", [])
        self._cycle = itertools.cycle(self.outputs) if self.outputs else None
        self._rules = RulesReasoning()

    def classify_logs(self, logs):
        return self._rules.classify_logs(logs)

    def judge_intent(self, change, facts):
        return self._rules.judge_intent(change, facts)

    def narrate(self, facts: dict[str, Any], evidence_ids: set[str]) -> tuple[Narrative, ReasoningMeta]:
        entry = next(self._cycle) if self._cycle else {"id": "none", "raw": ""}
        try:
            LlmReasoning._parse(None, entry.get("raw", ""), _NarrativeOut)  # type: ignore[arg-type]
            raise LlmUnavailable(f"output guardrail: {entry.get('id')} ({entry.get('fault')}) does not match the narrative schema")
        except LlmUnavailable as exc:
            raise LlmUnavailable(f"{entry.get('id')} {entry.get('fault')}: {exc}") from exc
