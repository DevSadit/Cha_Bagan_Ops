"""Error budget (R1, R6). Consumption is stored as counts, so changing the objective
recomputes budget fractions from stored data without re-ingesting anything."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from ..config import ServiceSlo


@dataclass
class BudgetUsage:
    service: str
    objective: float
    window_days: int
    expected_requests: float     # request rate held over the budget window
    budget_errors: float         # failures the objective permits in the window
    consumed_errors: int         # user-visible failures charged (retries never charged twice)
    consumed_fraction: float
    method: str

    def to_dict(self) -> dict:
        return asdict(self)


def budget_usage(slo: ServiceSlo, errors: int, total: int, observed_seconds: float) -> BudgetUsage:
    rate = total / observed_seconds if observed_seconds else 0.0
    expected = rate * slo.window_days * 86400
    budget = expected * slo.allowed_error_rate
    return BudgetUsage(slo.service, slo.objective, slo.window_days, expected, budget, errors,
                       errors / budget if budget else 0.0, slo.budgeting_method)


def remaining_fraction(slo: ServiceSlo, ledger: list[tuple[int, int, float]]) -> tuple[float, float]:
    """ledger rows: (errors, total, observed_seconds) per incident. Returns (consumed, remaining)."""
    errors = sum(e for e, _, _ in ledger)
    total = sum(t for _, t, _ in ledger)
    seconds = sum(s for _, _, s in ledger)
    consumed = budget_usage(slo, errors, total, seconds).consumed_fraction
    return consumed, 1.0 - consumed
