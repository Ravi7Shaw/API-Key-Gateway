"""Plan catalogue (design 17.1). Every plan charges 50 paise per billable call (D-25)."""

from __future__ import annotations

from dataclasses import dataclass

PRICE_PER_CALL_PAISE = 50


@dataclass(frozen=True)
class PlanSpec:
    name: str
    rate_per_sec: int
    burst: int
    monthly_quota: int
    price_per_call_paise: int = PRICE_PER_CALL_PAISE


PLANS: tuple[PlanSpec, ...] = (
    PlanSpec("free", rate_per_sec=5, burst=10, monthly_quota=10_000),
    PlanSpec("pro", rate_per_sec=50, burst=100, monthly_quota=1_000_000),
    PlanSpec("scale", rate_per_sec=250, burst=400, monthly_quota=50_000_000),
)

# Only seeded outside production (design 17.1: the loadtest plan is never in the production seed).
TEST_PLANS: tuple[PlanSpec, ...] = (
    PlanSpec("loadtest", rate_per_sec=1_000, burst=2_000, monthly_quota=1_000_000_000),
    PlanSpec("tiny", rate_per_sec=50, burst=100, monthly_quota=250),
    PlanSpec("abuse", rate_per_sec=50, burst=100, monthly_quota=10_000_000),
)
