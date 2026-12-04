"""Shared fixtures and small fakes for the deployment pipeline tests.

The unit tests stay in-process: a stub node stands in for the application, a fake
transport records the commands that would run on a node, and fakeredis provides the
lock store.  The full end-to-end run (real processes, real PostgreSQL, real load) is
``tests/test_20_e2e.py``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for extra in (REPO, REPO / "ops" / "deploy" / "lib", REPO / "lab"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from deploylib.config import Config, Node, load_config  # noqa: E402
from deploylib.transport import CommandResult  # noqa: E402


class StubNode:
    """A tiny HTTP node whose health and tag can be changed from the test."""

    def __init__(self, name: str, *, tag: str = "v1") -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.name = name
        self.tag = tag
        self.health_status = 200
        self.ready_status = 200
        self.fail_paths: dict[str, int] = {}
        self.hits = 0
        node = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D401
                pass

            def do_GET(self):  # noqa: N802
                node.hits += 1
                path = self.path.split("?", 1)[0]
                if path == "/healthz":
                    payload, status = {"status": "ok" if node.health_status == 200 else "down"}, node.health_status
                elif path == "/readyz":
                    payload, status = {"status": "ready" if node.ready_status == 200 else "not_ready"}, node.ready_status
                elif path == "/admin/version":
                    payload, status = {"node": node.name, "tag": node.tag}, 200
                elif path.startswith("/api/v1/"):
                    payload, status = {"node": node.name, "tag": node.tag, "items": []}, 200
                    if path in node.fail_paths:
                        payload, status = {"error": "boom"}, node.fail_paths[path]
                else:
                    payload, status = {"error": "not found"}, 404
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.host, self.port = self._server.server_address[:2]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "StubNode":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class FakeTransport:
    """Records the commands the pipeline would execute on a node."""

    name = "fake"

    def __init__(self, *, nodes: dict[str, StubNode] | None = None, fail_on: str = "",
                 stdout: str = "revision=0002\n") -> None:
        self.commands: list[str] = []
        self.nodes = nodes or {}
        self.fail_on = fail_on
        self.stdout = stdout

    def run(self, command: str, *, timeout: float = 900.0, env: dict[str, str] | None = None) -> CommandResult:
        self.commands.append(command)
        if self.fail_on and self.fail_on in command:
            return CommandResult(command=command, exit_code=1, stdout="", stderr="boom", duration=0.01)
        # "restart <node> <tag>" -> flip the stub node's tag
        parts = command.split()
        if parts and parts[0] == "restart" and len(parts) >= 3:
            node = self.nodes.get(parts[1])
            if node is not None:
                node.tag = parts[2]
        return CommandResult(command=command, exit_code=0, stdout=self.stdout, stderr="", duration=0.01)


def build_config(tmp_path: Path, **overrides) -> Config:
    """Create a valid Config backed by throw-away node and smoke files."""
    deploy_dir = tmp_path / "ops" / "deploy"
    (deploy_dir / "nodes").mkdir(parents=True, exist_ok=True)
    (deploy_dir / "nodes" / "test.yaml").write_text(
        "version: 1\nname: test\nnodes:\n"
        "  - name: app-test-01\n    host: 127.0.0.1\n    base_url: http://127.0.0.1:21001\n"
        "    detach_url: http://127.0.0.1:21000/admin/nodes/app-test-01/detach\n"
        "    attach_url: http://127.0.0.1:21000/admin/nodes/app-test-01/attach\n"
        "  - name: app-test-02\n    host: 127.0.0.1\n    base_url: http://127.0.0.1:21002\n"
        "    detach_url: http://127.0.0.1:21000/admin/nodes/app-test-02/detach\n"
        "    attach_url: http://127.0.0.1:21000/admin/nodes/app-test-02/attach\n",
        encoding="utf-8",
    )
    (deploy_dir / "smoke.yaml").write_text(
        "version: 1\nsmoke:\n"
        "  - {name: members, path: /api/v1/members, expect: 200, read_only: true}\n"
        "  - {name: resources, path: /api/v1/resources, expect: 200, read_only: true}\n",
        encoding="utf-8",
    )
    (deploy_dir / "state").mkdir(parents=True, exist_ok=True)
    (deploy_dir / "logs").mkdir(parents=True, exist_ok=True)
    env = {
        "DEPLOY_DIR": str(deploy_dir),
        "DEPLOY_IMAGE_REPO": "registry.internal/member-space/api",
        "DEPLOY_REGISTRY": "http://registry.internal",
        "DEPLOY_REDIS_URL": "redis://127.0.0.1:6379/0",
        "DEPLOY_TRANSPORT": "local",
        "DEPLOY_BACKUP_CMD": "backup --env {env}",
        "DEPLOY_MIGRATE_CMD": "migrate {tag}",
        "DEPLOY_RESTART_CMD": "restart {node} {tag}",
        "DEPLOY_NOTIFY_SINK": str(tmp_path / "notify.log"),
        "DEPLOY_ALEMBIC_DIR": str(REPO / "migrations"),
        "DEPLOY_DRAIN_SECONDS": "0",
        "DEPLOY_HEALTH_STREAK": "3",
        "DEPLOY_HEALTH_INTERVAL": "0.01",
        "DEPLOY_HEALTH_TIMEOUT": "2",
    }
    env.update({k: str(v) for k, v in overrides.items()})
    return load_config(env, env="test", image_tag="2026.12.05-1")


@pytest.fixture()
def config(tmp_path) -> Config:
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
    return REPO
