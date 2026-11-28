"""Demonstration customers, created when the service starts.

They exist so the operator dashboard has something to show in development and demonstrations. Their keys are
generated and their secrets discarded, so nobody holds a usable copy. The service refuses to create them in
the production configuration. Several instances may start at once. A database advisory lock makes the count
and the inserts happen one at a time, so the total never exceeds the target.
"""

from __future__ import annotations

import random

from faker import Faker
from sqlalchemy import func, select, text

from quotes_api.db import SessionProvider
from quotes_api.models import Organization, OrgPlanHistory
from quotes_api.secret_store import SigningPepper
from quotes_api.service import build_key_row, latest_plan_version, new_org_id, utcnow

DEMO_PREFIX = "[demo] "
PLANS = ("free", "pro", "scale")
EXPIRY_CHOICES: tuple[int | None, ...] = (None, 3600, 86400, 2592000)
LOCK_KEY = 424242


async def seed_demo_customers(
    sessions: SessionProvider, signing: SigningPepper, target: int, *, rng: random.Random | None = None
) -> int:
    """Create demonstration customers until there are `target` of them. Returns how many were created."""
    if target <= 0:
        return 0
    rng = rng or random.Random()
    fake = Faker("en_GB")
    fake.seed_instance(rng.randrange(1 << 30))
    created = 0
    async with sessions() as session:
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})
        existing = await session.scalar(
            select(func.count()).select_from(Organization).where(Organization.name.like(f"{DEMO_PREFIX}%"))
        )
        for _ in range(max(0, target - int(existing or 0))):
            plan = rng.choice(PLANS)
            version = await latest_plan_version(session, plan)
            org = Organization(
                id=new_org_id(),
                name=(DEMO_PREFIX + fake.company())[:200],
                plan_name=plan,
                plan_version_id=version.id,
            )
            session.add(org)
            await session.flush()
            session.add(
                OrgPlanHistory(
                    org_id=org.id,
                    plan_version_id=version.id,
                    effective_from=utcnow(),
                    changed_by="demo-seed",
                    reason="demonstration customer",
                )
            )
            issued = build_key_row(
                signing, org_id=org.id, label=fake.word(), ttl_seconds=rng.choice(EXPIRY_CHOICES)
            )
            session.add(issued.row)
            created += 1
        await session.commit()
    return created
