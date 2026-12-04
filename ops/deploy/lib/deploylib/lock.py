"""Single-flight deployment lock backed by Redis.

Key: ``deploy:lock:{env}`` (configurable prefix), TTL 30 minutes by default.
The value is a JSON holder record so that a blocked deployment can *report who
holds the lock* instead of just failing with "busy".

Design notes
------------
* Acquire is a single ``SET key value NX EX ttl``: atomic on the server, no
  read-modify-write race between two CI runners.
* The holder record carries a monotonically increasing fence token and a random
  deploy id; the fence token is written to the state file, so a holder whose
  lock silently expired cannot be mistaken for the current owner in the log.
* Release is compare-and-delete: we only delete when the stored value still
  carries our own deploy id.  Losing the TTL race (our lock expired and someone
  else took it) therefore never deletes somebody else's lock.
* A heartbeat extends the TTL every ``ttl/3`` seconds so a long rollout does not
  drop the lock, and a lease that silently died is reclaimed by the TTL.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Mapping

from .errors import LockHeldError

try:  # pragma: no cover - import guard, exercised implicitly in tests
    import redis
except Exception:  # pragma: no cover
    redis = None  # type: ignore[assignment]


@dataclass
class LockHandle:
    """A held lock plus the holder record used for reporting."""

    key: str
    holder: dict
    fence: int
    _client: Any
    _released: bool = False

    def refresh(self) -> bool:
        """Extend the TTL when the lock still belongs to this deploy."""
        if self._released:
            return False
        current = self._client.get(self.key)
        if current is None:
            return False
        try:
            record = json.loads(current)
        except (TypeError, ValueError):
            return False
        if record.get("deploy_id") != self.holder.get("deploy_id"):
            return False
        return bool(self._client.expire(self.key, int(self.holder["ttl_seconds"])))

    def release(self) -> bool:
        """Compare-and-delete; never removes a lock owned by somebody else."""
        if self._released:
            return False
        self._released = True
        current = self._client.get(self.key)
        if current is None:
            return False
        try:
            record = json.loads(current)
        except (TypeError, ValueError):
            return False
        if record.get("deploy_id") != self.holder.get("deploy_id"):
            return False
        return bool(self._client.delete(self.key))

    def release_on_exit(self) -> None:  # pragma: no cover - thin wrapper
        self.release()


class _Heartbeat:
    """Background TTL refresher for a held lock."""

    def __init__(self, handle: LockHandle, interval: float) -> None:
        self.handle = handle
        self.interval = max(1.0, interval)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="deploy-lock-heartbeat", daemon=True)
        self.lost = False

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            if not self.handle.refresh():
                self.lost = True
                return

    def __enter__(self) -> "_Heartbeat":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


def connect(redis_url: str, *, timeout: float = 5.0) -> Any:
    if redis is None:  # pragma: no cover
        raise RuntimeError("the 'redis' package is required to use the deploy lock")
    return redis.Redis.from_url(
        redis_url,
        socket_timeout=timeout,
        socket_connect_timeout=timeout,
        decode_responses=True,
        retry_on_timeout=False,
        protocol=2,  # RESP2: every Redis >= 2.6 and every compatible proxy speaks it
    )


def holder_summary(holder: Mapping[str, Any]) -> str:
    """Human readable "who holds the lock" line used in the error message."""
    who = holder.get("triggered_by") or holder.get("actor") or "unknown"
    host = holder.get("runner") or holder.get("host") or "unknown-host"
    started = holder.get("started_at") or "unknown-time"
    ttl = holder.get("ttl_seconds", "?")
    deploy_id = holder.get("deploy_id", "?")
    return (
        f"held by {who} on {host} since {started} "
        f"(deploy_id={deploy_id}, ttl={ttl}s)"
    )


def acquire(
    client: Any,
    *,
    key: str,
    env: str,
    ttl: int = 1800,
    triggered_by: str = "unknown",
    image_tag: str = "",
) -> LockHandle:
    """Acquire the environment lock or raise :class:`LockHeldError`.

    The second deployment must fail *immediately* (acceptance criterion 2), so
    this function never waits or retries.
    """
    deploy_id = uuid.uuid4().hex[:12]
    try:
        fence = int(client.incr(f"{key}:fence"))
    except Exception:  # pragma: no cover - fence is advisory
        fence = 0
    holder = {
        "deploy_id": deploy_id,
        "env": env,
        "image_tag": image_tag,
        "triggered_by": triggered_by,
        "runner": socket.gethostname(),
        "pid": os.getpid(),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "ttl_seconds": int(ttl),
        "fence": fence,
    }
    payload = json.dumps(holder, ensure_ascii=False, sort_keys=True)
    got = client.set(key, payload, nx=True, ex=int(ttl))
    if not got:
        raw = client.get(key)
        existing: dict = {}
        if raw:
            try:
                existing = json.loads(raw)
            except (TypeError, ValueError):
                existing = {"raw": raw}
        remaining = client.ttl(key)
        message = (
            f"another deployment is already running for env={env}: {holder_summary(existing)}; "
            f"lock {key} expires in {remaining}s. Refusing to start a second deployment."
        )
        raise LockHeldError(message, holder=existing)
    return LockHandle(key=key, holder=holder, fence=fence, _client=client)


def heartbeat(handle: LockHandle, ttl: int) -> _Heartbeat:
    return _Heartbeat(handle, ttl / 3.0)
