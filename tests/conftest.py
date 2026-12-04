"""Pytest fixtures shared by the whole suite."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "ops" / "deploy" / "lib", ROOT / "lab", ROOT / "tests"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from tests.support import StubNode, build_config  # noqa: E402


@pytest.fixture()
def config(tmp_path):
    return build_config(tmp_path)


@pytest.fixture()
def client():
    fakeredis = pytest.importorskip("fakeredis")
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture()
def nodes():
    created = [StubNode("app-test-01").start(), StubNode("app-test-02").start()]
    yield created
    for node in created:
        node.stop()


@pytest.fixture()
def repo_path() -> Path:
    return ROOT
