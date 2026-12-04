"""Smoke test after the rollout: five configurable read-only endpoints.

The list lives in ``ops/deploy/smoke.yaml`` so that it can be changed without
touching the script; every entry must be marked ``read_only: true`` (the loader
refuses anything else) and every response must match the expected status code
(2xx by default).  The endpoints are called through the load balancer, i.e. the
way a real member of the platform would reach them.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import probes
from .config import Config, load_smoke_targets


@dataclass
class SmokeResult:
    name: str
    path: str
    ok: bool
    status: int
    elapsed: float
    detail: str = ""


def run_smoke(config: Config, *, base_url: str, log) -> list[SmokeResult]:
    targets = load_smoke_targets(config.smoke_file)
    log(f"smoke: {len(targets)} read-only endpoints via {base_url}")
    results: list[SmokeResult] = []
    for target in targets:
        res = probes.smoke_probe(base_url, target["path"], expect=target["expect"], timeout=config.smoke_timeout)
        results.append(SmokeResult(target["name"], target["path"], res.ok, res.status, res.elapsed, res.detail))
        log(f"smoke: {target['name']:<28} {target['path']:<28} -> {res.status} "
            f"({res.elapsed:.2f}s) {'ok' if res.ok else 'FAIL'}")
    return results


def all_ok(results: list[SmokeResult]) -> bool:
    return bool(results) and all(r.ok for r in results)


def summary(results: list[SmokeResult]) -> str:
    passed = sum(1 for r in results if r.ok)
    return f"{passed}/{len(results)} smoke checks passed"


def failures(results: list[SmokeResult]) -> str:
    bad = [r for r in results if not r.ok]
    return "\n".join(f"{r.name} ({r.path}) -> {r.status}: {r.detail}" for r in bad)
