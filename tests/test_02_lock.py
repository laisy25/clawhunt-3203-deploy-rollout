"""The deployment lock: single flight, TTL, holder reporting, safe release."""

from __future__ import annotations

import json
import time

import pytest

from deploylib import lock
from deploylib.errors import LockHeldError

KEY = "deploy:lock:test"


def test_acquire_stores_a_holder_record(client):
    handle = lock.acquire(client, key=KEY, env="test", ttl=1800, triggered_by="ops-zhang", image_tag="v1")
    stored = json.loads(client.get(KEY))
    assert stored["deploy_id"] == handle.holder["deploy_id"]
    assert stored["triggered_by"] == "ops-zhang"
    assert stored["env"] == "test"
    assert stored["image_tag"] == "v1"
    assert stored["ttl_seconds"] == 1800
    assert 0 < client.ttl(KEY) <= 1800


def test_second_deploy_is_refused_immediately_and_names_the_holder(client):
    first = lock.acquire(client, key=KEY, env="test", ttl=1800, triggered_by="ops-zhang")
    started = time.monotonic()
    with pytest.raises(LockHeldError) as exc:
        lock.acquire(client, key=KEY, env="test", ttl=1800, triggered_by="ops-li")
    elapsed = time.monotonic() - started
    message = str(exc.value)
    assert elapsed < 1.0, "the second deployment must not wait for the lock"
    assert "already running" in message
    assert "held by ops-zhang" in message
    assert first.holder["deploy_id"] in message
    assert "deploy:lock:test" in message
    assert exc.value.holder["triggered_by"] == "ops-zhang"


def test_release_removes_the_lock_and_is_idempotent(client):
    handle = lock.acquire(client, key=KEY, env="test", ttl=1800, triggered_by="ops-zhang")
    assert handle.release() is True
    assert client.get(KEY) is None
    assert handle.release() is False


def test_release_never_deletes_a_lock_owned_by_somebody_else(client):
    handle = lock.acquire(client, key=KEY, env="test", ttl=1800, triggered_by="ops-zhang")
    # simulate: our lease expired and another deployment took the lock
    client.set(KEY, json.dumps({"deploy_id": "someone-else", "triggered_by": "ops-li"}), ex=1800)
    assert handle.release() is False
    assert json.loads(client.get(KEY))["deploy_id"] == "someone-else"


def test_release_after_expiry_is_a_noop(client):
    handle = lock.acquire(client, key=KEY, env="test", ttl=1800, triggered_by="ops-zhang")
    client.delete(KEY)
    assert handle.release() is False


def test_heartbeat_extends_the_ttl(client):
    handle = lock.acquire(client, key=KEY, env="test", ttl=30, triggered_by="ops-zhang")
    client.expire(KEY, 5)
    assert client.ttl(KEY) <= 5
    assert handle.refresh() is True
    assert client.ttl(KEY) > 5


def test_heartbeat_reports_a_lost_lock(client):
    handle = lock.acquire(client, key=KEY, env="test", ttl=1800, triggered_by="ops-zhang")
    client.set(KEY, json.dumps({"deploy_id": "other"}), ex=1800)
    assert handle.refresh() is False


def test_fence_token_increases_for_every_deployment(client):
    first = lock.acquire(client, key=KEY, env="test", ttl=1800, triggered_by="a")
    first.release()
    second = lock.acquire(client, key=KEY, env="test", ttl=1800, triggered_by="b")
    assert second.fence > first.fence


def test_holder_summary_survives_a_garbage_value(client):
    client.set(KEY, "not-json", ex=60)
    with pytest.raises(LockHeldError) as exc:
        lock.acquire(client, key=KEY, env="test", ttl=1800, triggered_by="ops-li")
    assert "already running" in str(exc.value)
    assert exc.value.holder.get("raw") == "not-json"


def test_locks_are_per_environment(client):
    lock.acquire(client, key="deploy:lock:test", env="test", ttl=1800, triggered_by="a")
    other = lock.acquire(client, key="deploy:lock:staging", env="staging", ttl=1800, triggered_by="b")
    assert other.holder["env"] == "staging"
