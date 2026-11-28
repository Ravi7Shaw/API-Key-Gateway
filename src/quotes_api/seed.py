"""Seeding and the migration credential: operations that need Vault but not a running API."""

from __future__ import annotations

from redis.asyncio import Redis
from sqlalchemy import URL

from quotes_api.config import Settings
from quotes_api.db import SessionProvider, database_url, make_engine
from quotes_api.secret_store import SecretManager
from quotes_api.service import create_key, create_org, seed_plans
from quotes_api.vault import DbCredential, VaultClient

DEMO_ORGS: tuple[tuple[str, str], ...] = (
    ("Acme Analytics", "pro"),
    ("Northwind Research", "scale"),
    ("Bluebird Capital", "free"),
    ("Harbour Data", "pro"),
    ("Kestrel Labs", "free"),
)


async def migrator_url(settings: Settings) -> URL:
    """A database URL for the migration role, issued by Vault for this job only (design 5.5.4)."""
    client = VaultClient(settings.vault.addr)
    try:
        info = await client.approle_login(settings.vault.role_id, settings.vault.secret_id)
        if settings.environment == "production" and info.ttl <= 0:
            raise RuntimeError("a Vault token without a lifetime is refused in production")
        credential: DbCredential = await client.database_credential(f"{settings.vault.db_role}-migrator")
        return database_url(
            settings.database_host, settings.database_port, settings.database_name, credential
        )
    finally:
        await client.close()


async def run_seed(settings: Settings, *, demo: bool) -> dict[str, list[str]]:
    sessions = SessionProvider()

    async def install(credential: DbCredential) -> None:
        await sessions.install(
            make_engine(
                database_url(
                    settings.database_host, settings.database_port, settings.database_name, credential
                )
            )
        )

    async def retired(version: int) -> bool:
        del version
        return False

    secret_manager = SecretManager(settings.vault, settings.environment, install, retired)
    redis: Redis = Redis.from_url(settings.redis_url, decode_responses=True)
    report: dict[str, list[str]] = {"plans_created": [], "demo_keys": []}
    try:
        await secret_manager.start()
        async with sessions() as session:
            report["plans_created"] = await seed_plans(session, settings.environment)
        if demo:
            signing = secret_manager.signing_pepper()
            for name, plan in DEMO_ORGS:
                async with sessions() as session:
                    org = await create_org(
                        session, redis, name=name, plan_name=plan, actor="seed", request_id=None
                    )
                    issued = await create_key(
                        session, redis, signing, org_id=org.id, label="demo", actor="seed", request_id=None
                    )
                report["demo_keys"].append(f"{org.id} {issued.row.key_id} {issued.secret.raw}")
    finally:
        await secret_manager.stop()
        await redis.aclose()
        await sessions.close()
    return report
