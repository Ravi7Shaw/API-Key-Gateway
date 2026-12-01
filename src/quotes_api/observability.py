"""Logs and metrics for the API.

Each request writes one line: method, route template, status, duration and request id. No header,
credential, token, key or password is ever logged. The metrics endpoint reports counts and timings for this
process. Each API instance reports its own numbers, so a scraper reads every instance and adds them up.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

LOG = logging.getLogger("quotes_api.request")
BUCKETS: tuple[float, ...] = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5)
_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})


def configure_logging(level: str, log_file: str | None) -> None:
    """Send the service's log lines to standard output, and to a file when one is named. Runs once."""
    root = logging.getLogger("quotes_api")
    if root.handlers:
        return
    chosen = level.upper() if level.upper() in _LEVELS else "INFO"
    root.setLevel(chosen)
    root.propagate = False
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s")
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    root.addHandler(console)
    if log_file:
        file_handler = RotatingFileHandler(log_file, maxBytes=10_000_000, backupCount=3, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class Metrics:
    """Counters and a latency histogram, safe to update from concurrent requests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[tuple[str, str, int], int] = {}
        self._events: dict[str, int] = {}
        self._buckets = [0] * len(BUCKETS)
        self._latency_sum = 0.0
        self._latency_count = 0
        self.started_at = time.time()

    def observe_request(self, method: str, route: str, status: int, seconds: float) -> None:
        with self._lock:
            key = (method, route, status)
            self._requests[key] = self._requests.get(key, 0) + 1
            self._latency_sum += seconds
            self._latency_count += 1
            for index, bound in enumerate(BUCKETS):
                if seconds <= bound:
                    self._buckets[index] += 1
                    break

    def count_event(self, event: str) -> None:
        with self._lock:
            self._events[event] = self._events.get(event, 0) + 1

    def render(self) -> str:
        with self._lock:
            requests = dict(self._requests)
            events = dict(self._events)
            buckets = list(self._buckets)
            latency_sum = self._latency_sum
            latency_count = self._latency_count
        lines = [
            "# HELP quotes_http_requests_total Requests served, by method, route template and status.",
            "# TYPE quotes_http_requests_total counter",
        ]
        for (method, route, status), value in sorted(requests.items()):
            lines.append(
                f'quotes_http_requests_total{{method="{_label(method)}",route="{_label(route)}",'
                f'status="{status}"}} {value}'
            )
        lines += [
            "# HELP quotes_events_total Business events in this process.",
            "# TYPE quotes_events_total counter",
        ]
        for event, value in sorted(events.items()):
            lines.append(f'quotes_events_total{{event="{_label(event)}"}} {value}')
        lines += [
            "# HELP quotes_http_request_duration_seconds Time to answer a request.",
            "# TYPE quotes_http_request_duration_seconds histogram",
        ]
        cumulative = 0
        for bound, count in zip(BUCKETS, buckets, strict=True):
            cumulative += count
            lines.append(f'quotes_http_request_duration_seconds_bucket{{le="{bound}"}} {cumulative}')
        lines.append(f'quotes_http_request_duration_seconds_bucket{{le="+Inf"}} {latency_count}')
        lines.append(f"quotes_http_request_duration_seconds_sum {latency_sum:.6f}")
        lines.append(f"quotes_http_request_duration_seconds_count {latency_count}")
        lines += [
            "# HELP quotes_process_start_time_seconds Unix time when this process started.",
            "# TYPE quotes_process_start_time_seconds gauge",
            f"quotes_process_start_time_seconds {self.started_at:.3f}",
        ]
        return "\n".join(lines) + "\n"
