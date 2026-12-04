"""HTTP probes: registry manifests, node health, load-balancer attach/detach.

Everything goes through :mod:`urllib.request` on purpose: the deployment runner
must work on a bare CI image with no third-party HTTP client.  Redirects are not
followed (a 302 on /healthz is a failure, not a success).
"""

from __future__ import annotations

import base64
import json
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .transport import redact


@dataclass
class ProbeResult:
    ok: bool
    status: int
    detail: str
    body: str = ""
    elapsed: float = 0.0

    def __str__(self) -> str:  # pragma: no cover - display only
        return f"{'OK' if self.ok else 'FAIL'} {self.status} {self.detail}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
    body: bytes | None = None,
) -> ProbeResult:
    started = time.monotonic()
    req = urllib.request.Request(url, method=method, data=body, headers=headers or {})
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            payload = resp.read(4096).decode("utf-8", "replace")
            status = int(resp.status)
            return ProbeResult(200 <= status < 300, status, url, payload, time.monotonic() - started)
    except urllib.error.HTTPError as exc:
        payload = ""
        try:
            payload = exc.read(2048).decode("utf-8", "replace")
        except Exception:  # pragma: no cover - defensive
            pass
        return ProbeResult(False, int(exc.code), f"{method} {url} -> HTTP {exc.code}", payload,
                           time.monotonic() - started)
    except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as exc:
        reason = getattr(exc, "reason", exc)
        return ProbeResult(False, 0, f"{method} {url} -> {redact(str(reason))}", "", time.monotonic() - started)


def check_health(base_url: str, path: str, *, timeout: float = 5.0) -> ProbeResult:
    """A node is healthy when /healthz answers 2xx *and* /readyz answers 2xx.

    ``/healthz`` proves the process is up, ``/readyz`` proves the process can
    reach its dependencies (PostgreSQL + Redis).  Both must pass: a node that is
    alive but cannot reach the database must not receive traffic.
    """
    health = _request(base_url.rstrip("/") + path, timeout=timeout)
    if not health.ok:
        return health
    ready = check_ready(base_url, "/readyz" if path == "/healthz" else path, timeout=timeout)
    if not ready.ok:
        return ready
    return ProbeResult(True, health.status, f"{base_url} healthz+readyz 2xx in {health.elapsed + ready.elapsed:.2f}s",
                       ready.body)


def check_ready(base_url: str, path: str, *, timeout: float = 5.0) -> ProbeResult:
    return _request(base_url.rstrip("/") + path, timeout=timeout)


def wait_healthy(
    base_url: str,
    *,
    health_path: str = "/healthz",
    ready_path: str = "/readyz",
    streak: int = 3,
    interval: float = 1.0,
    timeout: float = 5.0,
    sleep=None,
) -> tuple[bool, list[str]]:
    """Require ``streak`` *consecutive* successful health+ready probes.

    A single failure resets the streak: this is what stops a rollout when a new
    container is crash-looping after it answered the first probe.
    """
    sleep = sleep or time.sleep
    log: list[str] = []
    consecutive = 0
    attempts = 0
    max_attempts = max(streak * 10, streak)
    while consecutive < streak and attempts < max_attempts:
        attempts += 1
        h = _request(base_url.rstrip("/") + health_path, timeout=timeout)
        r = _request(base_url.rstrip("/") + ready_path, timeout=timeout)
        if h.ok and r.ok:
            consecutive += 1
            log.append(f"  probe {attempts}: healthz {h.status} readyz {r.status} -> streak {consecutive}/{streak}")
        else:
            consecutive = 0
            where = "healthz" if not h.ok else "readyz"
            bad = h if not h.ok else r
            log.append(f"  probe {attempts}: {where} FAILED ({bad.status}) {bad.detail} -> streak reset 0/{streak}")
        if consecutive < streak:
            sleep(interval)
    return consecutive >= streak, log


def service_healthy(nodes, *, health_path: str, ready_path: str, timeout: float = 5.0) -> tuple[bool, list[str]]:
    """Pre-flight: the environment we are about to replace must be healthy."""
    lines: list[str] = []
    ok = True
    for node in nodes:
        h = _request(node.base_url.rstrip("/") + health_path, timeout=timeout)
        r = _request(node.base_url.rstrip("/") + ready_path, timeout=timeout)
        if h.ok and r.ok:
            lines.append(f"  {node.name}: healthz {h.status} readyz {r.status}")
        else:
            ok = False
            bad = h if not h.ok else r
            lines.append(f"  {node.name}: UNHEALTHY {bad.detail}")
    return ok, lines


def registry_has_tag(registry_url: str, repo: str, tag: str, *, auth: str = "", timeout: float = 8.0) -> ProbeResult:
    """Ask the registry whether ``repo:tag`` exists (docker registry v2 API).

    ``auth`` is ``user:password`` or a bare bearer token and is only ever put in
    the ``Authorization`` header: it never appears in the log or the command
    line.
    """
    if not registry_url:
        return ProbeResult(False, 0, "DEPLOY_REGISTRY is not set, cannot verify the image tag")
    url = f"{registry_url.rstrip('/')}/v2/{repo}/manifests/{tag}"
    headers = {"Accept": "application/vnd.docker.distribution.manifest.v2+json"}
    if auth:
        if ":" in auth:
            user, _, password = auth.partition(":")
            token = base64.b64encode(f"{user}:{password}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"
        else:
            headers["Authorization"] = f"Bearer {auth}"
    res = _request(url, method="HEAD", headers=headers, timeout=timeout)
    if res.ok:
        return ProbeResult(True, res.status, f"tag {repo}:{tag} present in {registry_url}", "")
    if res.status in (401, 403):
        return ProbeResult(False, res.status, f"registry denied access to {repo}:{tag} (check DEPLOY_REGISTRY_AUTH)")
    if res.status == 404:
        return ProbeResult(False, 404, f"tag {repo}:{tag} does not exist in {registry_url}")
    return res


def lb_detach(url: str, *, timeout: float = 8.0) -> ProbeResult:
    """Remove one node from the load balancer."""
    return _post(url, timeout=timeout)


def lb_attach(url: str, *, timeout: float = 8.0) -> ProbeResult:
    """Put one node back into the load balancer."""
    return _post(url, timeout=timeout)


def _post(url: str, *, timeout: float = 8.0) -> ProbeResult:
    res = _request(url, method="POST", headers={"Content-Length": "0"}, timeout=timeout)
    if res.status == 405:  # some LB APIs only accept PUT
        res = _request(url, method="PUT", headers={"Content-Length": "0"}, timeout=timeout)
    return res


def smoke_probe(base_url: str, path: str, *, expect: int = 200, timeout: float = 10.0) -> ProbeResult:
    res = _request(base_url.rstrip("/") + path, timeout=timeout)
    if res.status != expect:
        return ProbeResult(False, res.status, f"{path} -> {res.status}, expected {expect}", res.body, res.elapsed)
    return res


def notify(webhook: str, payload: dict, *, timeout: float = 8.0) -> ProbeResult:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    return _request(webhook, method="POST", headers=headers, timeout=timeout, body=body)
