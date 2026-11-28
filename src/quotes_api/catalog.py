"""Dummy market quotes. Deterministic: the same symbol in the same minute always gives the same quote."""

from __future__ import annotations

import random
import string
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache

SEED = 20261124
UNIVERSE_SIZE = 300
EXCHANGES: tuple[tuple[str, str], ...] = (
    ("NSE", "INR"),
    ("BSE", "INR"),
    ("NYSE", "USD"),
    ("NASDAQ", "USD"),
    ("LSE", "GBP"),
    ("XETRA", "EUR"),
)


@dataclass(frozen=True)
class Instrument:
    symbol: str
    exchange: str
    currency: str
    base_price: float


@dataclass(frozen=True)
class Quote:
    symbol: str
    exchange: str
    currency: str
    price: float
    bid: float
    ask: float
    volume: int
    as_of: str

    def as_dict(self) -> dict[str, str | float | int]:
        return {
            "symbol": self.symbol,
            "exchange": self.exchange,
            "currency": self.currency,
            "price": self.price,
            "bid": self.bid,
            "ask": self.ask,
            "volume": self.volume,
            "as_of": self.as_of,
        }


@lru_cache(maxsize=1)
def build_universe(size: int = UNIVERSE_SIZE) -> tuple[Instrument, ...]:
    """A fixed list of fake instruments. Same seed, same list."""
    rng = random.Random(SEED)
    seen: set[str] = set()
    out: list[Instrument] = []
    while len(out) < size:
        symbol = "".join(rng.choices(string.ascii_uppercase, k=rng.choice((3, 4))))
        if symbol in seen:
            continue
        seen.add(symbol)
        exchange, currency = rng.choice(EXCHANGES)
        base = round(rng.uniform(8.0, 4_500.0), 2)
        out.append(Instrument(symbol, exchange, currency, base))
    return tuple(out)


@lru_cache(maxsize=1)
def _index() -> dict[str, Instrument]:
    return {inst.symbol: inst for inst in build_universe()}


def find_instrument(symbol: str) -> Instrument | None:
    return _index().get(symbol.upper())


def default_instrument() -> Instrument:
    return build_universe()[0]


def quote_for(inst: Instrument, at: datetime) -> Quote:
    """Price for one instrument at one minute. The RNG is seeded from the symbol and the minute."""
    minute = int(at.timestamp() // 60)
    rng = random.Random(f"{inst.symbol}:{minute}")
    drift = rng.uniform(-0.03, 0.03)
    price = round(inst.base_price * (1 + drift), 2)
    spread = max(0.01, round(price * 0.0008, 2))
    return Quote(
        symbol=inst.symbol,
        exchange=inst.exchange,
        currency=inst.currency,
        price=price,
        bid=round(price - spread, 2),
        ask=round(price + spread, 2),
        volume=rng.randint(1_000, 2_000_000),
        as_of=at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:00Z"),
    )
