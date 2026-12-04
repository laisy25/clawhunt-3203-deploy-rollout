"""Node supervisor used as the *command* the pipeline runs on a node.

In production the restart command is ``docker compose pull && docker compose up -d``
executed through the bastion / cloud assistant.  Locally the same slot is filled by
this supervisor, which really kills the node process and really starts a new one
with the requested tag - a real restart, not a simulated one.

    python lab/node_ctl.py start    --node app-test-01 --tag v1 --lab lab.json
    python lab/node_ctl.py restart  --node app-test-01 --tag v2 --lab lab.json
    python lab/node_ctl.py stop     --node app-test-01 --lab lab.json
    python lab/node_ctl.py stop-all --lab lab.json

The command prints a human readable line and exits non-zero when the node does not
come back: the pipeline then treats the restart as failed.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from infra import wait_port  # noqa: E402


def load_lab(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def node_entry(lab: dict, name: str) -> dict:
    for node in lab["nodes"]:
        if node["name"] == name:
            return node
    raise SystemExit(f"node_ctl: unknown node {name}")


def pid_file(lab: dict, name: str) -> Path:
    return Path(lab["run_dir"]) / f"{name}.pid"


def node_config(lab: dict, name: str, tag: str) -> Path:
    entry = node_entry(lab, name)
    config = {
        "name": name,
        "port": entry["port"],
        "tag": tag,
        "redis_port": lab["redis_port"],
        "db_url": lab["db_url"],
        "flags_dir": lab["flags_dir"],
        "log_dir": lab["run_dir"],
    }
    path = Path(lab["run_dir"]) / f"{name}.json"
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return path


def kill_pid(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    else:  # pragma: no cover - local verification runs on Windows here
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def stop_node(lab: dict, name: str) -> None:
    pid_path = pid_file(lab, name)
    if pid_path.exists():
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except ValueError:
            pid = 0
        if pid:
            kill_pid(pid)
        pid_path.unlink(missing_ok=True)
    entry = node_entry(lab, name)
    wait_port("127.0.0.1", entry["port"], expect_open=False, timeout=15)


def start_node(lab: dict, name: str, tag: str) -> int:
    entry = node_entry(lab, name)
    config_path = node_config(lab, name, tag)
    log_path = Path(lab["run_dir"]) / f"{name}.log"
    log = log_path.open("a", encoding="utf-8")
    creation = 0
    if os.name == "nt":
        creation = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        [sys.executable, str(HERE / "node_app.py"), "--config", str(config_path)],
        cwd=str(HERE.parent),
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=creation,
        close_fds=True,
    )
    pid_file(lab, name).write_text(str(proc.pid), encoding="utf-8")
    if not wait_port("127.0.0.1", int(entry["port"]), timeout=25):
        print(f"node_ctl: {name} did not open port {entry['port']} in time", flush=True)
        return 4
    print(f"node_ctl: {name} started pid={proc.pid} tag={tag} port={entry['port']}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="node_ctl")
    parser.add_argument("action", choices=["start", "restart", "stop", "stop-all", "status"])
    parser.add_argument("--node", default="")
    parser.add_argument("--tag", default="v1")
    parser.add_argument("--lab", required=True)
    args = parser.parse_args(argv)
    lab = load_lab(args.lab)

    if args.action == "stop-all":
        for node in lab["nodes"]:
            stop_node(lab, node["name"])
            print(f"node_ctl: {node['name']} stopped", flush=True)
        return 0
    if not args.node:
        parser.error("--node is required")
    if args.action == "stop":
        stop_node(lab, args.node)
        print(f"node_ctl: {args.node} stopped", flush=True)
        return 0
    if args.action == "status":
        entry = node_entry(lab, args.node)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            up = sock.connect_ex(("127.0.0.1", int(entry["port"]))) == 0
        print(f"node_ctl: {args.node} {'up' if up else 'down'}", flush=True)
        return 0 if up else 1
    if args.action == "restart":
        stop_node(lab, args.node)
        time.sleep(0.2)
    return start_node(lab, args.node, args.tag)


if __name__ == "__main__":
    raise SystemExit(main())
