"""Exclusion rules as composable Specifications chosen by configuration (Section 19).

Every rule explains itself, e.g. "removed 4,080 requests: is_canary = true".
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Protocol

from ..config import ConfigError, ExclusionRuleConfig


class Specification(Protocol):
    def is_satisfied_by(self, item: Any) -> bool: ...
    def explain(self) -> str: ...


@dataclass(frozen=True)
class FieldSpec:
    field: str
    op: str
    value: Any
    _test: Callable[[Any, Any], bool]

    def is_satisfied_by(self, item: Any) -> bool:
        return self._test(item.get(self.field), self.value)

    def explain(self) -> str:
        return f"{self.field} {self.op} {str(self.value).lower() if isinstance(self.value, bool) else self.value}"


@dataclass(frozen=True)
class AllOf:
    parts: tuple[Specification, ...]

    def is_satisfied_by(self, item: Any) -> bool:
        return all(p.is_satisfied_by(item) for p in self.parts)

    def explain(self) -> str:
        return " and ".join(p.explain() for p in self.parts)


_OPS: dict[str, tuple[str, Callable[[Any, Any], bool]]] = {
    "_gt": (">", lambda a, b: a is not None and a > b),
    "_gte": (">=", lambda a, b: a is not None and a >= b),
    "_lt": ("<", lambda a, b: a is not None and a < b),
    "_in": ("in", lambda a, b: a in b),
    "_ne": ("!=", lambda a, b: a != b),
}


def build_spec(match: dict[str, Any]) -> Specification:
    """{'is_canary': True} -> is_canary = true; {'attempt_number_gt': 1} -> attempt_number > 1."""
    if not match:
        raise ConfigError("an exclusion rule needs a non-empty `match`")
    parts: list[Specification] = []
    for key, value in match.items():
        for suffix, (sym, fn) in _OPS.items():
            if key.endswith(suffix):
                parts.append(FieldSpec(key[: -len(suffix)], sym, value, fn))
                break
        else:
            parts.append(FieldSpec(key, "=", value, lambda a, b: a == b))
    return parts[0] if len(parts) == 1 else AllOf(tuple(parts))


@dataclass(frozen=True)
class ExclusionRule:
    id: str
    description: str
    enabled: bool
    spec: Specification
    metric: dict[str, Any]

    def explain(self) -> str:
        return self.spec.explain()


def build_rules(configs: list[ExclusionRuleConfig]) -> list[ExclusionRule]:
    return [ExclusionRule(c.id, c.description, c.enabled, build_spec(c.match), c.metric) for c in configs]
