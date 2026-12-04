"""Multi-window multi-burn-rate ladder (R1).

burn = observed error rate / (1 - objective). A tier fires only when its long AND short
windows both burn at >= its factor. A single-window rate is always reported beside it.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Callable

from ..config import SloConfig, Tier
from ..timeutil import humanize_seconds

# window_stats(seconds) -> (errors, total) over the last `seconds` of observed data
WindowStats = Callable[[float], tuple[int, int]]
TOLERANCE_S = 1.0


@dataclass
class TierResult:
    tier: int
    long: str
    short: str
    factor: float
    action: str
    short_burn: float | None
    long_burn: float | None
    long_burn_extrapolated: float | None
    long_burn_clean_prefill: float | None
    long_basis: str              # observed | extrapolate | clean_prefill
    evaluable: bool
    firing: bool
    reason: str


@dataclass
class BurnResult:
    objective: float
    allowed_error_rate: float
    observed_seconds: float
    single_window: dict          # {"window": "5m", "error_rate": .., "burn": ..}
    tiers: list[TierResult] = field(default_factory=list)
    long_window_fill: str = "extrapolate"
    assumption: str = ""

    @property
    def firing(self) -> list[TierResult]:
        return [t for t in self.tiers if t.firing]

    def pages(self, page_actions: tuple[str, ...]) -> TierResult | None:
        hits = [t for t in self.firing if t.action in page_actions]
        return min(hits, key=lambda t: t.tier) if hits else None

    def to_dict(self) -> dict:
        return asdict(self)


def _burn(errors: int, total: int, allowed: float) -> float | None:
    return (errors / total) / allowed if total else None


def evaluate_ladder(stats: WindowStats, observed_seconds: float, objective: float, cfg: SloConfig) -> BurnResult:
    allowed = 1.0 - objective
    e_all, t_all = stats(observed_seconds)
    window_label = humanize_seconds(observed_seconds)
    result = BurnResult(
        objective=objective, allowed_error_rate=allowed, observed_seconds=observed_seconds,
        single_window={"window": window_label, "errors": e_all, "total": t_all,
                       "error_rate": (e_all / t_all if t_all else None), "burn": _burn(e_all, t_all, allowed)},
        long_window_fill=cfg.long_window_fill,
    )
    for tier in cfg.ladder:
        result.tiers.append(_evaluate_tier(tier, stats, observed_seconds, allowed, cfg.long_window_fill))
    if any(t.long_basis != "observed" for t in result.tiers if t.evaluable):
        result.assumption = (
            f"Only {window_label} of data is held. Long windows beyond it are filled by "
            f"'{cfg.long_window_fill}' (configurable): 'extrapolate' assumes the observed rate held "
            f"(statement Appendix C); 'clean_prefill' assumes the unobserved history had the same "
            f"traffic and no errors (Section 17 item 5). Both values are shown.")
    return result


def _evaluate_tier(tier: Tier, stats: WindowStats, observed: float, allowed: float, fill: str) -> TierResult:
    short_s, long_s = tier.short_s, tier.long_s
    base = dict(tier=tier.tier, long=tier.long, short=tier.short, factor=tier.factor, action=tier.action)
    if short_s > observed + TOLERANCE_S:
        return TierResult(**base, short_burn=None, long_burn=None, long_burn_extrapolated=None,
                          long_burn_clean_prefill=None, long_basis="none", evaluable=False, firing=False,
                          reason=f"not evaluable: short window {tier.short} needs {tier.short} of data, "
                                 f"{humanize_seconds(observed)} held")
    se, st = stats(short_s)
    short_burn = _burn(se, st, allowed)
    if long_s <= observed + TOLERANCE_S:
        le, lt = stats(long_s)
        long_burn = _burn(le, lt, allowed)
        extrap = clean = None
        basis = "observed"
    else:
        e, t = stats(observed)
        extrap = _burn(e, t, allowed)
        clean = (e / (t * long_s / observed)) / allowed if t else None
        long_burn = extrap if fill == "extrapolate" else clean
        basis = fill
    firing = (short_burn or 0) >= tier.factor and (long_burn or 0) >= tier.factor
    fmt = lambda v: "n/a" if v is None else f"{v:.1f}x"  # noqa: E731
    reason = (f"long {tier.long} {fmt(long_burn)} ({basis}) AND short {tier.short} {fmt(short_burn)} "
              f"{'both >=' if firing else 'not both >='} {tier.factor}x")
    return TierResult(**base, short_burn=short_burn, long_burn=long_burn, long_burn_extrapolated=extrap,
                      long_burn_clean_prefill=clean, long_basis=basis, evaluable=True, firing=firing, reason=reason)
