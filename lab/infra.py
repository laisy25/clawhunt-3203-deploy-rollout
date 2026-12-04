"""In-process stand-ins for the infrastructure the pipeline talks to.

Local verification only.  Nothing here ships to production: the pipeline talks to
real Redis, a real docker registry and the real load-balancer API.  These small
servers implement just enough of each protocol (RESP / registry v2 / LB admin) to
run the *unmodified* pipeline against two real application processes, real
PostgreSQL and real HTTP traffic.

* :class:`RespServer`  -- RESP (Redis protocol) subset: SET NX/EX, GET, DEL, TTL,
  EXPIRE, INCR, PING.  A real TCP server, so the cross-process lock contention
  between two deployment runs is genuinely atomic.
* :class:`RegistryServer` -- docker registry v2 manifest endpoint (HEAD/GET), with
  an optional bearer token, so the "image tag must exist" gate is exercised for
  real (including the 401 and 404 branches).
* :class:`LoadBalancer` -- HTTP reverse proxy with detach/attach admin endpoints
  and round-robin over the attached nodes.  This is what makes the drain window
  meaningful: a detached node receives no new connections.
"""

from __future__ import annotations

import http.client
import json
import socket
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit


# --------------------------------------------------------------------------
# RESP (Redis protocol subset)
# --------------------------------------------------------------------------
class _RespStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, tuple[str, float | None]] = {}

    def _alive(self, key: str) -> str | None:
        item = self._data.get(key)
        if item is None:
            return None
        value, expires = item
        if expires is not None and expires <= time.time():
            self._data.pop(key, None)
            return None
        return value

    def set(self, key: str, value: str, *, nx: bool = False, xx: bool = False, ex: float | None = None) -> bool:
        with self._lock:
            existing = self._alive(key)
            if nx and existing is not None:
                return False
            if xx and existing is None:
                return False
            self._data[key] = (value, None if ex is None else time.time() + ex)
            return True

    def get(self, key: str) -> str | None:
        with self._lock:
            return self._alive(key)

    def delete(self, keys: list[str]) -> int:
        with self._lock:
            removed = 0
            for key in keys:
                if self._alive(key) is not None:
                    removed += 1
                self._data.pop(key, None)
            return removed

    def ttl(self, key: str) -> int:
        with self._lock:
            item = self._data.get(key)
            if item is None or self._alive(key) is None:
                return -2
            _, expires = item
            if expires is None:
                return -1
            return max(0, int(expires - time.time()))

    def expire(self, key: str, seconds: int) -> int:
        with self._lock:
            if self._alive(key) is None:
                return 0
            value, _ = self._data[key]
            self._data[key] = (value, time.time() + seconds)
            return 1

    def incr(self, key: str) -> int:
        with self._lock:
            current = self._alive(key)
            value = int(current) + 1 if current and current.lstrip("-").isdigit() else 1
            self._data[key] = (str(value), None)
            return value

    def flush(self) -> None:
        with self._lock:
            self._data.clear()


class _RespHandler(socketserver.StreamRequestHandler):
    store: _RespStore

    def _read_line(self) -> bytes:
        line = self.rfile.readline()
        if not line:
            raise ConnectionError("eof")
        return line.rstrip(b"\r\n")

    def _read_command(self) -> list[str] | None:
        line = self._read_line()
        if not line:
            return None
        if not line.startswith(b"*"):
            return [part.decode() for part in line.split()]
        count = int(line[1:])
        args: list[str] = []
        for _ in range(count):
            head = self._read_line()
            if not head.startswith(b"$"):
                raise ConnectionError("bad bulk header")
            length = int(head[1:])
            args.append(self.rfile.read(length).decode("utf-8", "replace"))
            self.rfile.read(2)  # trailing CRLF
        return args

    def _write(self, data: bytes) -> None:
        self.wfile.write(data)
        self.wfile.flush()

    def _bulk(self, value: str | None) -> None:
        if value is None:
            self._write(b"$-1\r\n")
        else:
            raw = value.encode("utf-8")
            self._write(b"$%d\r\n%s\r\n" % (len(raw), raw))

    def handle(self) -> None:  # noqa: C901 - a protocol dispatch is meant to be flat
        while True:
            try:
                args = self._read_command()
            except (ConnectionError, ValueError, OSError):
                return
            if not args:
                continue
            verb = args[0].upper()
            try:
                if verb == "PING":
                    self._write(b"+PONG\r\n")
                elif verb == "ECHO":
                    self._bulk(args[1])
                elif verb == "SET":
                    nx = any(a.upper() == "NX" for a in args)
                    xx = any(a.upper() == "XX" for a in args)
                    ex = None
                    upper = [a.upper() for a in args]
                    if "EX" in upper:
                        ex = float(args[upper.index("EX") + 1])
                    if "PX" in upper:
                        ex = float(args[upper.index("PX") + 1]) / 1000.0
                    ok = self.store.set(args[1], args[2], nx=nx, xx=xx, ex=ex)
                    self._write(b"+OK\r\n" if ok else b"$-1\r\n")
                elif verb == "GET":
                    self._bulk(self.store.get(args[1]))
                elif verb == "DEL":
                    self._write(b":%d\r\n" % self.store.delete(args[1:]))
                elif verb == "EXISTS":
                    self._write(b":%d\r\n" % sum(1 for k in args[1:] if self.store.get(k) is not None))
                elif verb in ("TTL", "PTTL"):
                    self._write(b":%d\r\n" % self.store.ttl(args[1]))
                elif verb == "EXPIRE":
                    self._write(b":%d\r\n" % self.store.expire(args[1], int(args[2])))
                elif verb in ("INCR", "INCRBY"):
                    step = int(args[2]) if verb == "INCRBY" else 1
                    value = 0
                    for _ in range(abs(step)):
                        value = self.store.incr(args[1])
                    self._write(b":%d\r\n" % value)
                elif verb == "TYPE":
                    self._write(b"+string\r\n")
                elif verb in ("CLIENT", "SELECT", "AUTH", "SETINFO"):
                    self._write(b"+OK\r\n")
                elif verb == "INFO":
                    self._bulk("# Server\r\nredis_version:7.2.0-lab\r\n# Keyspace\r\n")
                elif verb in ("FLUSHDB", "FLUSHALL"):
                    self.store.flush()
                    self._write(b"+OK\r\n")
                elif verb == "COMMAND":
                    self._write(b"*0\r\n")
                elif verb == "QUIT":
                    self._write(b"+OK\r\n")
                    return
                else:
                    self._write(b"-ERR unknown command '%s'\r\n" % args[0].encode())
            except (BrokenPipeError, ConnectionResetError):
                return


class _ThreadedTcpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class RespServer:
    """A real TCP RESP server with a single shared store."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.store = _RespStore()
        store = self.store

        class Handler(_RespHandler):
            pass

        Handler.store = store
        self._server = _ThreadedTcpServer((host, port), Handler)
        self.host, self.port = self._server.server_address[:2]
        self._thread = threading.Thread(target=self._server.serve_forever, name="resp-server", daemon=True)

    @property
    def url(self) -> str:
        return f"redis://{self.host}:{self.port}/0"

    def start(self) -> "RespServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "RespServer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


# --------------------------------------------------------------------------
# docker registry v2 manifest endpoint
# --------------------------------------------------------------------------
class RegistryServer:
    def __init__(self, *, tags: dict[str, set[str]], token: str = "", host: str = "127.0.0.1", port: int = 0) -> None:
        self.tags = tags
        self.token = token
        registry = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # silence
                pass

            def _authorized(self) -> bool:
                if not registry.token:
                    return True
                return self.headers.get("Authorization", "") == f"Bearer {registry.token}"

            def _reply(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_HEAD(self) -> None:  # noqa: N802
                self._manifest(head_only=True)

            def do_GET(self) -> None:  # noqa: N802
                self._manifest(head_only=False)

            def _manifest(self, *, head_only: bool) -> None:
                if not self._authorized():
                    self._reply(401, b'{"errors":[{"code":"UNAUTHORIZED"}]}',
                                {"Content-Type": "application/json", "WWW-Authenticate": 'Bearer realm="lab"'})
                    return
                parts = urlsplit(self.path).path.strip("/").split("/")
                if len(parts) < 4 or parts[0] != "v2" or parts[-2] != "manifests":
                    self._reply(404, b'{"errors":[{"code":"NOT_FOUND"}]}', {"Content-Type": "application/json"})
                    return
                tag = parts[-1]
                repo = "/".join(parts[1:-2])
                if tag in registry.tags.get(repo, set()):
                    digest = "sha256:" + __import__("hashlib").sha256(
                        f"{repo}:{tag}".encode()).hexdigest()
                    self._reply(200, b"" if head_only else b'{"schemaVersion":2}',
                                {"Docker-Content-Digest": digest,
                                 "Content-Type": "application/vnd.docker.distribution.manifest.v2+json"})
                else:
                    self._reply(404, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}',
                                {"Content-Type": "application/json"})

        self._server = ThreadingHTTPServer((host, port), Handler)
        self._server.daemon_threads = True
        self.host, self.port = self._server.server_address[:2]
        self._thread = threading.Thread(target=self._server.serve_forever, name="registry", daemon=True)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "RegistryServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "RegistryServer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


# --------------------------------------------------------------------------
# load balancer with detach/attach
# --------------------------------------------------------------------------
class LoadBalancer:
    """Round-robin reverse proxy over the *attached* nodes.

    ``detach`` removes a node from the pool immediately; requests already being
    proxied to it finish normally, which is exactly the drain semantics the
    pipeline relies on.
    """

    def __init__(self, nodes: dict[str, tuple[str, int]], *, host: str = "127.0.0.1", port: int = 0) -> None:
        self.nodes = nodes
        self.active = set(nodes)
        self._lock = threading.Lock()
        self._cursor = 0
        self.requests = 0
        self.upstream: dict[str, int] = {name: 0 for name in nodes}
        balancer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                self._upstream: dict[str, http.client.HTTPConnection] = {}

            def finish(self) -> None:
                for conn in self._upstream.values():
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
                self._upstream.clear()
                super().finish()

            def log_message(self, *args: Any) -> None:
                pass

            def _json(self, status: int, payload: dict) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Upstream", "-")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _admin(self) -> bool:
                parts = urlsplit(self.path).path.strip("/").split("/")
                if not parts or parts[0] != "admin":
                    return False
                if len(parts) == 2 and parts[1] == "status":
                    with balancer._lock:
                        self._json(200, {"active": sorted(balancer.active), "upstream": balancer.upstream})
                    return True
                if len(parts) == 4 and parts[1] == "nodes" and parts[3] in ("detach", "attach"):
                    name = parts[2]
                    with balancer._lock:
                        if name not in balancer.nodes:
                            self._json(404, {"error": f"unknown node {name}"})
                            return True
                        if parts[3] == "detach":
                            balancer.active.discard(name)
                        else:
                            balancer.active.add(name)
                        self._json(200, {"active": sorted(balancer.active)})
                    return True
                self._json(404, {"error": "unknown admin route"})
                return True

            def do_POST(self) -> None:  # noqa: N802
                if not self._admin():
                    self._proxy()

            def do_PUT(self) -> None:  # noqa: N802
                if not self._admin():
                    self._proxy()

            def do_GET(self) -> None:  # noqa: N802
                if not self._admin():
                    self._proxy()

            def _proxy(self) -> None:
                with balancer._lock:
                    sockaddr = None
                    pool = [n for n in balancer.nodes if n in balancer.active]
                    if pool:
                        name = pool[balancer._cursor % len(pool)]
                        balancer._cursor += 1
                        sockaddr = balancer.nodes[name]
                        balancer.upstream[name] += 1
                        balancer.requests += 1
                if sockaddr is None:
                    self._json(503, {"error": "no healthy upstream"})
                    return
                host, port = sockaddr
                # Upstream connections are pooled per handler: at a few thousand
                # requests per second, one connection per request would burn through
                # the ephemeral port range and the probe would see WSAEADDRINUSE.
                for attempt in (1, 2):
                    conn = self._upstream.get(name)
                    if conn is None:
                        conn = http.client.HTTPConnection(host, port, timeout=10)
                        self._upstream[name] = conn
                    try:
                        conn.request("GET", self.path, headers={"Host": f"{host}:{port}"})
                        upstream = conn.getresponse()
                        body = upstream.read()
                        self.send_response(upstream.status)
                        self.send_header("Content-Type", upstream.getheader("Content-Type", "application/json"))
                        self.send_header("X-Upstream", name)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    except Exception as exc:  # noqa: BLE001 - upstream down: 502 is the honest answer
                        try:
                            conn.close()
                        except Exception:  # noqa: BLE001
                            pass
                        self._upstream.pop(name, None)
                        if attempt == 2:
                            body = json.dumps({"error": "bad gateway", "detail": str(exc)}).encode()
                            try:
                                self.send_response(502)
                                self.send_header("Content-Type", "application/json")
                                self.send_header("X-Upstream", name)
                                self.send_header("Content-Length", str(len(body)))
                                self.end_headers()
                                self.wfile.write(body)
                            except OSError:
                                pass

        self._server = ThreadingHTTPServer((host, port), Handler)
        self._server.daemon_threads = True
        self.host, self.port = self._server.server_address[:2]
        self._thread = threading.Thread(target=self._server.serve_forever, name="lb", daemon=True)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "LoadBalancer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "LoadBalancer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


def free_port(host: str = "127.0.0.1", *, low: int = 21000, high: int = 21999) -> int:
    """Pick a free port *outside* the OS ephemeral range.

    Binding port 0 would hand out an ephemeral port, and on Windows the client
    side of a connection can then collide with it (WSAEADDRINUSE on connect), which
    looks like a broken node.  Choosing from a quiet high-but-fixed range avoids
    that class of flakiness entirely.
    """
    for port in range(low, high):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            try:
                sock.bind((host, port))
            except OSError:
                continue
            return port
    raise RuntimeError(f"no free port in {low}-{high}")


def wait_port(host: str, port: int, *, timeout: float = 20.0, expect_open: bool = True) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.3)
            try:
                sock.connect((host, port))
                open_now = True
            except OSError:
                open_now = False
        if open_now == expect_open:
            return True
        time.sleep(0.1)
    return False
