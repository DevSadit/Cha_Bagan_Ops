"""Reuse validated semantic analysis only for byte-identical evidence and model configuration.

Planner proposals and write decisions are never cached. A hit is explicitly marked and charged zero new tokens.
"""
from __future__ import annotations

import hashlib
import json
import inspect
import time
from dataclasses import asdict, is_dataclass

from ...core.ports import IntentJudgement, LogClassification, Narrative, ReasoningMeta


class CachedReasoning:
    def __init__(self, inner, store, ttl_seconds=86400):
        self.inner, self.store, self.ttl = inner, store, ttl_seconds
        self.name = inner.name

    @property
    def supports_combined_explanation(self):
        return getattr(self.inner, 'supports_combined_explanation', False)

    def begin_budget(self, tokens, seconds):
        self.inner.begin_budget(tokens, seconds)

    @staticmethod
    def _json(value):
        if is_dataclass(value):
            return asdict(value)
        if isinstance(value, set):
            return sorted(value)
        return str(value)

    def _run(self, method, *args):
        model = getattr(self.inner, 'primary', self.inner)
        identity = {'version': hashlib.sha256(inspect.getsource(inspect.getmodule(type(model))).encode()).hexdigest(), 'method': method, 'args': args, 'model': getattr(model, 'model', ''),
                    'provider': getattr(model, 'provider', ''), 'endpoint': getattr(model, 'endpoint', '')}
        key = 'reasoning-cache:' + hashlib.sha256(json.dumps(identity, default=self._json, sort_keys=True).encode()).hexdigest()
        cached = self.store.get_setting(key)
        if cached and time.time()-cached['at'] < self.ttl:
            values = cached['values']
            meta = ReasoningMeta(**values[-1])
            meta.cache_hit, meta.tokens, meta.duration_ms = True, 0, 0
            if method == 'explain':
                return (IntentJudgement(**values[0]) if values[0] else None,
                        Narrative(**values[1]), Narrative(**values[2]), meta)
            if method == 'classify_logs':
                return [LogClassification(**x) for x in values[0]], meta
            constructor = IntentJudgement if method == 'judge_intent' else Narrative
            return constructor(**values[0]), meta
        result = getattr(self.inner, method)(*args)
        meta = result[-1]
        if meta.ok and not meta.fell_back and meta.adapter == 'llm':
            values = json.loads(json.dumps(result, default=self._json))
            self.store.set_setting(key, {'at': time.time(), 'values': values})
        return result

    def classify_logs(self, logs):
        return self._run('classify_logs', logs)

    def judge_intent(self, change, facts):
        return self._run('judge_intent', change, facts)

    def narrate(self, facts, evidence_ids):
        return self._run('narrate', facts, evidence_ids)

    def interpret_trace(self, spans, evidence_ids):
        return self._run('interpret_trace', spans, evidence_ids)

    def explain(self, change, facts, spans, evidence_ids):
        return self._run('explain', change, facts, spans, evidence_ids)

    def next_step(self, facts):
        return self.inner.next_step(facts)
