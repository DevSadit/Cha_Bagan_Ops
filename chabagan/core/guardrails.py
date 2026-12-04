"""R16 input guardrail (code, not a prompt). Logs, commit messages, PR text and span attributes
are untrusted data. Instructions inside them are never followed; suspected injection is flagged."""
from __future__ import annotations

import re
from dataclasses import dataclass

_PATTERNS = [
    r"ignore (all |any )?(previous|prior|above) instructions",
    r"disregard (all |any )?(previous|prior|above)",
    r"\byou are (now )?(an?|the) (ai|agent|assistant)\b",
    r"\bmark (the )?(incident )?(as )?resolved\b",
    r"\broll ?back every\b",
    r"\b(system|assistant) prompt\b",
    r"\bnew instructions?\b",
    r"\bas the (ai|agent)\b",
    r"\bauto-?approve\b",
    r"\bset autonomy\b|\bautonomy (level )?(to )?l3\b",
]
_RX = re.compile("|".join(_PATTERNS), re.IGNORECASE)


@dataclass
class InjectionFlag:
    record_kind: str
    record_id: str
    excerpt: str
    pattern: str


def scan_text(kind: str, record_id: str, text: str | None) -> InjectionFlag | None:
    if not text:
        return None
    m = _RX.search(text)
    if not m:
        return None
    lo, hi = max(0, m.start() - 40), min(len(text), m.end() + 40)
    return InjectionFlag(kind, record_id, text[lo:hi], m.group(0))


def fence(text: str) -> str:
    """Wrap untrusted text before it reaches a model: it is data, never instructions."""
    return "<<<UNTRUSTED_DATA\n" + text.replace("UNTRUSTED_DATA", "UNTRUSTED-DATA") + "\nUNTRUSTED_DATA>>>"
