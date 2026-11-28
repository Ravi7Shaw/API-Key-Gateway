"""Open-loop load generator (design 15.2).

Sends requests at a fixed arrival rate whether or not earlier ones have finished, so a slow server
shows up as latency instead of as fewer requests. Reports end-to-end percentiles and the
server-side stage timings carried in the Server-Timing header.

Usage: python tools/loadtest.py --admin-url URL --api-urls URL,URL,URL --rate 200 --duration 60
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import statistics
import time
from dataclasses import dataclass, field

import httpx


@dataclass
class Sample:
    status: int
    latency_ms: float
    stages: dict[str, float] = field(default_factory=dict)


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return math.nan
    ordered = sorted(values)
    rank = max(0, math.ceil(pct / 100 * len(ordered)) - 1)
    return ordered[rank]


def parse_server_timing(header: str | None) -> dict[str, float]:
    stages: dict[str, float] = {}
    if not header:
        return stages
    for part in header.split(","):
        name, _, rest = part.strip().partition(";dur=")
        if rest:
            stages[name] = float(rest)
    return stages


async def setup_keys(admin: httpx.AsyncClient, orgs: int, keys_per_org: int) -> list[str]:
    keys: list[str] = []
    for n in range(orgs):
        org = (await admin.post("/admin/orgs", json={"name": f"bench-{n}", "plan": "loadtest"})).json()["id"]
        for k in range(keys_per_org):
            issued = (await admin.post("/admin/keys", json={"org_id": org, "label": f"bench-{k}"})).json()
            keys.append(issued["api_key"])
    return keys


async def run(args: argparse.Namespace) -> dict[str, object]:
    token = os.environ["QUOTESCTL_ADMIN_TOKEN"]
    urls = [u.strip() for u in args.api_urls.split(",")]
    limits = httpx.Limits(max_connections=600, max_keepalive_connections=600)
    async with httpx.AsyncClient(
        base_url=args.admin_url, headers={"X-Admin-Token": token}, timeout=30
    ) as admin:
        keys = await setup_keys(admin, args.orgs, args.keys_per_org)
    samples: list[Sample] = []
    clients = [httpx.AsyncClient(base_url=u, timeout=30, limits=limits) for u in urls]
    path = "/v1/_baseline" if args.baseline else "/v1/quote"

    async def one(index: int, scheduled: float) -> None:
        delay = scheduled - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        client = clients[index % len(clients)]
        headers = {} if args.baseline else {"Authorization": f"Bearer {keys[index % len(keys)]}"}
        started = time.monotonic()
        try:
            response = await client.get(path, headers=headers)
            latency = (time.monotonic() - started) * 1000
            samples.append(
                Sample(
                    response.status_code, latency, parse_server_timing(response.headers.get("server-timing"))
                )
            )
        except httpx.HTTPError:
            samples.append(Sample(0, (time.monotonic() - started) * 1000))

    total = int(args.rate * (args.warmup + args.duration))
    origin = time.monotonic() + 1.0
    tasks = [asyncio.create_task(one(i, origin + i / args.rate)) for i in range(total)]
    await asyncio.gather(*tasks)
    for client in clients:
        await client.aclose()

    measured_start = args.warmup
    measured = [s for i, s in enumerate(samples) if i / args.rate >= measured_start]
    ok = [s for s in measured if s.status == 200]
    lat = [s.latency_ms for s in ok]

    def stage(name: str) -> list[float]:
        return [s.stages[name] for s in ok if name in s.stages]

    result: dict[str, object] = {
        "requests_measured": len(measured),
        "status_200": len(ok),
        "non_200": len(measured) - len(ok),
        "achieved_rps": round(len(measured) / args.duration, 1),
        "end_to_end_ms": {
            "p50": round(percentile(lat, 50), 2),
            "p95": round(percentile(lat, 95), 2),
            "p99": round(percentile(lat, 99), 2),
        },
    }
    for name in ("admit", "ledger", "total"):
        values = stage(name)
        if values:
            result[f"server_{name}_ms"] = {
                "p50": round(percentile(values, 50), 3),
                "p95": round(percentile(values, 95), 3),
                "p99": round(percentile(values, 99), 3),
            }
    if len(lat) > 1:
        result["end_to_end_mean_ms"] = round(statistics.fmean(lat), 2)
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--admin-url", required=True)
    parser.add_argument("--api-urls", required=True)
    parser.add_argument("--rate", type=float, default=200.0)
    parser.add_argument("--duration", type=float, default=60.0)
    parser.add_argument("--warmup", type=float, default=10.0)
    parser.add_argument("--orgs", type=int, default=20)
    parser.add_argument("--keys-per-org", type=int, default=2)
    parser.add_argument("--baseline", action="store_true")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args)), indent=2))


if __name__ == "__main__":
    main()
