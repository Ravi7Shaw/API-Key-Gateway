"""Database engines and the session provider.

The serving credential is short-lived (design 5.5.4). When it changes, a new engine is
installed and the old one is disposed of after a grace period, so requests in flight
are not interrupted.
"""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from quotes_api.errors import ApiError
from quotes_api.vault import DbCredential

DISPOSE_GRACE_SECONDS = 60.0


def database_url(host: str, port: int, name: str, credential: DbCredential) -> URL:
    return URL.create(
        "postgresql+psycopg",
        username=credential.username,
        password=credential.password,
        host=host,
        port=port,
        database=name,
    )


def make_engine(url: URL | str) -> AsyncEngine:
    return create_async_engine(url, pool_size=10, max_overflow=10, pool_pre_ping=False)


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def _dispose_later(engine: AsyncEngine) -> None:
    await asyncio.sleep(DISPOSE_GRACE_SECONDS)
    await engine.dispose()


class SessionProvider:
    """Callable that opens a session on the current engine. Install a new engine when credentials change."""

    def __init__(self) -> None:
        self._engine: AsyncEngine | None = None
        self._factory: async_sessionmaker[AsyncSession] | None = None
        self._disposals: set[asyncio.Task[Any]] = set()

    def __call__(self) -> AsyncSession:
        if self._factory is None:
            raise ApiError(
                503,
                "database_unavailable",
                "The database is not connected yet.",
                headers={"Retry-After": "2"},
            )
        return self._factory()

    @property
    def installed(self) -> bool:
        return self._factory is not None

    async def install(self, engine: AsyncEngine) -> None:
        previous = self._engine
        self._engine = engine
        self._factory = make_sessionmaker(engine)
        if previous is not None:
            task = asyncio.create_task(_dispose_later(previous))
            self._disposals.add(task)
            task.add_done_callback(self._disposals.discard)

    async def close(self) -> None:
        for task in list(self._disposals):
            task.cancel()
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None
            self._factory = None
