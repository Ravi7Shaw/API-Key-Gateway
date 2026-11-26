"""Names of every Redis key the service uses. Keep them in one place (design 7.3)."""

from __future__ import annotations


def key_record(key_id: str) -> str:
    return f"k:{key_id}"


def org_plan(org_id: str) -> str:
    return f"o:{org_id}"


def bucket(org_id: str) -> str:
    return f"b:{org_id}"


def abuse(org_id: str) -> str:
    return f"ab:{org_id}"


def idempotency(org_id: str, digest: str) -> str:
    return f"idem:{org_id}:{digest}"


def ticket(digest: str) -> str:
    return f"tk:{digest}"


def sequence(org_id: str) -> str:
    return f"seq:{org_id}"


def channel(org_id: str) -> str:
    return f"usage:{org_id}"


def negative(key_id: str) -> str:
    return f"nk:{key_id}"


def quota(org_id: str, period: int) -> str:
    return f"q:{org_id}:{period}"


def served(org_id: str, period: int) -> str:
    """Served calls and amount for a period, incremented only after the ledger commit.

    The counter can lag the ledger after a crash, but it never runs ahead of it.
    """
    return f"sv:{org_id}:{period}"
