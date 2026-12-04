"""Stand-in application node.

This is *not* part of the deployment pipeline: it is the process the pipeline
deploys, so that local verification can restart a real HTTP server behind a real
load balancer and observe real 5xx behaviour.

Endpoints:

* ``/healthz``  -- liveness: process is up and serving;
* ``/readyz``   -- readiness: PostgreSQL reachable *and* Redis reachable
  (exactly what the brief asks the readiness probe to check);
* five read-only business endpoints used by the smoke test;
* ``/admin/version`` -- the image tag this process was started with.

A ``fail-readyz`` flag file (per node) makes ``/readyz`` answer 503 without
killing the process: that is how the health-gate failure of acceptance criterion 3
is injected, deterministically and without patching the pipeline.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

READ_ONLY_PATHS = (
    "/api/v1/members",
    "/api/v1/resources",
    "/api/v1/opportunities",
    "/api/v1/knowledge/search",
    "/api/v1/dashboard/summary",
)

MEMBERS = [
    {"id": "f0c1b6f2-0000-4000-8000-000000000001", "company": "示例智造（虚构）", "tier": "gold"},
    {"id": "f0c1b6f2-0000-4000-8000-000000000002", "company": "示例供应链（虚构）", "tier": "standard"},
    {"id": "f0c1b6f2-0000-4000-8000-000000000003", "company": "示例新能源（虚构）", "tier": "platinum"},
]
RESOURCES = [
    {"id": "r-1", "category": "space", "title": "多功能路演厅（虚构）", "amount_cents": 280000},
    {"id": "r-2", "category": "service", "title": "品牌设计服务（虚构）", "amount_cents": 1500000},
]
OPPORTUNITIES = [
    {"id": "o-1", "stage": "matching", "title": "储能电芯采购对接（虚构）"},
    {"id": "o-2", "stage": "negotiating", "title": "园区智慧照明改造（虚构）"},
]
KNOWLEDGE = [{"id": "k-1", "title": "招商 SOP 第 3 版（虚构）", "score": 0.92}]


class NodeConfig:
    def __init__(self, path: Path) -> None:
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.name: str = raw["name"]
        self.port: int = int(raw["port"])
        self.tag: str = raw["tag"]
        self.redis_port: int = int(raw["redis_port"])
        self.db_url: str = raw["db_url"]
        self.flags_dir: Path = Path(raw["flags_dir"])
        self.log_dir: Path = Path(raw.get("log_dir") or ".")
        self.routes_dir: Path | None = Path(raw["routes_dir"]) if raw.get("routes_dir") else None

    @property
    def fail_flag(self) -> Path:
        return self.flags_dir / f"fail-readyz-{self.name}"


def _redis_ping(port: int, timeout: float = 2.0) -> tuple[bool, str]:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.sendall(b"PING\r\n")
            reply = sock.recv(64)
        ok = reply.startswith(b"+PONG")
        return ok, reply.decode(errors="replace").strip() or "no reply"
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _db_ping(db_url: str, timeout: float = 3.0) -> tuple[bool, str]:
    try:
        import psycopg

        dsn = db_url.replace("postgresql+psycopg://", "postgresql://")
        with psycopg.connect(dsn, connect_timeout=int(timeout)) as conn:
            with conn.cursor() as cur:
                cur.execute("select 1")
                cur.fetchone()
        return True, "ok"
    except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
        return False, f"{type(exc).__name__}: {exc}"


def make_handler(config: NodeConfig):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep the node log readable
            pass

        def _json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("X-Node", config.name)
            self.send_header("X-Version", config.tag)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _injected_failure(self) -> bool:
            """Fail readiness only for the tag named in the flag file.

            Modelling a *broken build* (rather than a permanently broken node) keeps
            the injection deterministic: the rollback restarts the node with the
            previous tag and readiness recovers by itself.
            """
            flag = config.fail_flag
            if not flag.exists():
                return False
            try:
                wanted = flag.read_text(encoding="utf-8").strip()
            except OSError:
                return True
            return wanted in ("*", config.tag)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                self._json(200, {"status": "ok", "node": config.name, "tag": config.tag})
                return
            if path == "/readyz":
                if self._injected_failure():
                    self._json(503, {"status": "not_ready", "reason": "injected readyz failure",
                                     "node": config.name, "tag": config.tag})
                    return
                redis_ok, redis_detail = _redis_ping(config.redis_port)
                db_ok, db_detail = _db_ping(config.db_url)
                if redis_ok and db_ok:
                    self._json(200, {"status": "ready", "redis": "ok", "db": "ok",
                                     "node": config.name, "tag": config.tag})
                else:
                    self._json(503, {"status": "not_ready", "redis": redis_detail, "db": db_detail,
                                     "node": config.name, "tag": config.tag})
                return
            if path == "/admin/version":
                self._json(200, {"node": config.name, "tag": config.tag})
                return
            if path in READ_ONLY_PATHS or path.startswith("/api/v1/"):
                payload = {
                    "/api/v1/members": {"items": MEMBERS, "total": len(MEMBERS)},
                    "/api/v1/resources": {"items": RESOURCES, "total": len(RESOURCES)},
                    "/api/v1/opportunities": {"items": OPPORTUNITIES, "total": len(OPPORTUNITIES)},
                    "/api/v1/knowledge/search": {"items": KNOWLEDGE, "total": len(KNOWLEDGE)},
                    "/api/v1/dashboard/summary": {"members": len(MEMBERS), "opportunities": len(OPPORTUNITIES),
                                                  "resources": len(RESOURCES), "currency": "CNY"},
                }.get(path, {"items": [], "total": 0})
                payload.update({"node": config.name, "tag": config.tag})
                self._json(200, payload)
                return
            self._json(404, {"error": "not found", "path": path})

    return Handler


def bind_server(config: NodeConfig, handler) -> ThreadingHTTPServer:
    """Bind the listener with retries.

    A restart happens while the old process is still tearing down its sockets, so
    the first bind can fail with WSAEADDRINUSE.  Retrying (rather than dying) is
    what a container runtime does for us in production.
    """
    last_error: Exception | None = None
    for attempt in range(60):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", config.port), handler)
            server.daemon_threads = True
            return server
        except OSError as exc:  # address still in use
            last_error = exc
            time.sleep(0.2 if attempt < 30 else 0.5)
    raise SystemExit(f"node {config.name} could not bind port {config.port}: {last_error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="node_app")
    parser.add_argument("--config", required=True, help="path to the node config json")
    args = parser.parse_args(argv)
    config = NodeConfig(Path(args.config))
    server = bind_server(config, make_handler(config))
    print(f"node {config.name} listening on 127.0.0.1:{config.port} tag={config.tag}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
