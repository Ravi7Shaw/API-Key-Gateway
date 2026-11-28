"""T-4: usage matches requests served across a hard kill and a restart of one instance."""

import concurrent.futures
import threading
import time
import uuid

import httpx
from conftest import Cluster, new_key, new_org, query


def test_every_success_is_billed_and_every_billed_row_was_served(
    cluster: Cluster, admin: httpx.Client
) -> None:
    org = new_org(admin, "loadtest", "Crash org")
    key = new_key(admin, org)["api_key"]
    headers = {"Authorization": f"Bearer {key}"}
    victim = cluster.ports[1]
    successes: set[str] = set()
    severed = 0
    lock = threading.Lock()
    stop_at = time.monotonic() + 6.0

    def worker(worker_id: int) -> None:
        nonlocal severed
        client = httpx.Client(timeout=5)
        n = 0
        while time.monotonic() < stop_at:
            request_id = uuid.uuid4().hex
            port = cluster.ports[(worker_id + n) % len(cluster.ports)]
            n += 1
            try:
                response = client.get(
                    f"http://127.0.0.1:{port}/v1/quote", headers={**headers, "X-Request-Id": request_id}
                )
                if response.status_code == 200:
                    with lock:
                        successes.add(request_id)
            except httpx.TransportError:
                with lock:
                    severed += 1
        client.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(worker, i) for i in range(12)]
        time.sleep(2.0)
        cluster.kill(victim)
        time.sleep(1.5)
        cluster.start(victim)
        for future in futures:
            future.result()

    ledger_ids = [r[0] for r in query("SELECT request_id FROM usage_events WHERE org_id = %s", org)]
    assert len(ledger_ids) == len(set(ledger_ids)), "no request is billed twice"
    missing = successes - set(ledger_ids)
    assert not missing, f"{len(missing)} responses were 200 but have no ledger row"
    extra = set(ledger_ids) - successes
    assert len(extra) <= severed, (
        "rows without a seen 200 may only come from requests whose response was lost"
    )
    usage = httpx.get(cluster.url(0) + "/usage", headers=headers).json()
    assert usage["used"] == len(ledger_ids)
