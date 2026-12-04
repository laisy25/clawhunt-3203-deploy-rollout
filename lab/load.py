"""Continuous load generator used to prove "no 5xx during a rolling deploy".

Each worker keeps a persistent HTTP/1.1 connection to the load balancer (like a
real member of the platform) and records:

* status classes (2xx counted as success, 5xx counted separately - that is the
  acceptance signal);
* connection-level failures (reset / refused / timeout), counted as errors: a
  restart that drops in-flight connections shows up here even if the edge would
  have retried it;
* latency samples for p50/p95.

Usage:
    python lab/load.py --url http://127.0.0.1:PORT --workers 8 --duration 20
"""

from __future__ import annotations

import argparse
import http.client
import json
import statistics
import threading
import time
from urllib.parse import urlsplit

PATHS = (
    "/api/v1/members?page=1&per_page=5",
    "/api/v1/resources?page=1&per_page=5",
    "/api/v1/opportunities?page=1&per_page=5",
    "/api/v1/knowledge/search?q=%E6%8B%9B%E5%95%86",
    "/api/v1/dashboard/summary",
)


class LoadRunner:
    def __init__(self, base_url: str, *, workers: int = 8, timeout: float = 5.0) -> None:
        parts = urlsplit(base_url)
        self.host = parts.hostname or "127.0.0.1"
        self.port = int(parts.port or 80)
        self.workers = workers
        self.timeout = timeout
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self.total = 0
        self.ok = 0
        self.s5xx = 0
        self.s4xx = 0
        self.errors = 0
        self.error_samples: list[str] = []
        self.latencies: list[float] = []
        self._started_at = 0.0
        self._ended_at = 0.0
        self.by_status: dict[int, int] = {}

    def _worker(self, index: int) -> None:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        position = index
        while not self._stop.is_set():
            path = PATHS[position % len(PATHS)]
            position += 1
            started = time.perf_counter()
            try:
                conn.request("GET", path, headers={"Connection": "keep-alive"})
                resp = conn.getresponse()
                body = resp.read()
                status = int(resp.status)
                elapsed = time.perf_counter() - started
                with self._lock:
                    self.total += 1
                    self.latencies.append(elapsed)
                    self.by_status[status] = self.by_status.get(status, 0) + 1
                    if 200 <= status < 300:
                        self.ok += 1
                    elif status >= 500:
                        self.s5xx += 1
                        if len(self.error_samples) < 8:
                            self.error_samples.append(f"HTTP {status} {path} body={body[:160]!r}")
                    else:
                        self.s4xx += 1
                if resp.will_close:
                    conn.close()
                    conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
            except Exception as exc:  # noqa: BLE001 - network failures are data here
                with self._lock:
                    self.total += 1
                    self.errors += 1
                    if len(self.error_samples) < 8:
                        self.error_samples.append(f"{type(exc).__name__}: {exc}")
                conn.close()
                conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
                time.sleep(0.01)
        conn.close()

    def start(self) -> "LoadRunner":
        self._started_at = time.perf_counter()
        for index in range(self.workers):
            thread = threading.Thread(target=self._worker, args=(index,), name=f"load-{index}", daemon=True)
            thread.start()
            self._threads.append(thread)
        return self

    def stop(self) -> dict:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=15)
        self._ended_at = time.perf_counter()
        return self.stats()

    def stats(self) -> dict:
        with self._lock:
            duration = max(0.001, (self._ended_at or time.perf_counter()) - self._started_at)
            latencies = sorted(self.latencies)
            def quantile(q: float) -> float:
                if not latencies:
                    return 0.0
                index = min(len(latencies) - 1, max(0, int(round(q * (len(latencies) - 1)))))
                return latencies[index] * 1000.0
            return {
                "total_requests": self.total,
                "ok_2xx": self.ok,
                "s5xx": self.s5xx,
                "s4xx": self.s4xx,
                "connection_errors": self.errors,
                "duration_seconds": round(duration, 2),
                "requests_per_second": round(self.total / duration, 1),
                "p50_ms": round(quantile(0.5), 1),
                "p95_ms": round(quantile(0.95), 1),
                "max_ms": round(quantile(1.0), 1),
                "by_status": dict(sorted(self.by_status.items())),
                "error_samples": list(self.error_samples),
            }


def render(stats: dict) -> str:
    lines = [
        "load: %(total_requests)s requests in %(duration_seconds)ss (%(requests_per_second)s rps, %(workers)s workers)"
        % {**stats, "workers": stats.get("workers", "?")},
        "load: 2xx=%(ok_2xx)s  5xx=%(s5xx)s  4xx=%(s4xx)s  connection_errors=%(connection_errors)s" % stats,
        "load: latency p50=%(p50_ms)sms p95=%(p95_ms)sms max=%(max_ms)sms" % stats,
        "load: status histogram %(by_status)s" % stats,
    ]
    for sample in stats["error_samples"]:
        lines.append(f"load: sample error: {sample}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="load")
    parser.add_argument("--url", required=True)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--duration", type=float, default=20.0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    runner = LoadRunner(args.url, workers=args.workers).start()
    time.sleep(args.duration)
    stats = runner.stop()
    stats["workers"] = args.workers
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print(render(stats))
    return 0 if stats["s5xx"] == 0 and stats["connection_errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
