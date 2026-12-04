"""Command execution transports.

The deployment script never stores a private key.  Node commands are executed
either

* ``ssh``: through the bastion (``ssh -J``/ProxyJump), key material lives in the
  CI runner's ssh-agent or in the cloud provider's session manager;
* ``cloud-assistant``: through the provider's agent CLI (``aliyun``/``aws ssm``
  style wrapper named by env var) so no inbound ssh port is needed;
* ``local``: only for local verification and CI smoke tests of the script
  itself, and explicitly forbidden for ``prod`` by the config layer.

Every transport returns :class:`CommandResult` with the *redacted* command line
so that tokens passed through environment variables never reach the log.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass

from .errors import ConfigError

_SECRET_ENV = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|KEY|AUTH)", re.IGNORECASE)


def redact(text: str) -> str:
    """Strip ``user:password@`` from URLs and obvious token assignments."""
    text = re.sub(r"(?P<scheme>[a-z0-9+]+://)(?P<user>[^:/@\s]+):(?P<pw>[^@/\s]+)@", r"\g<scheme>\g<user>:***@", text)
    text = re.sub(r"(?i)((?:token|secret|password|passwd|api[_-]?key|auth)[=:]\s*)(\S+)", r"\1***", text)
    return text


def scrub_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return the environment without anything that looks like a secret."""
    src = dict(env or os.environ)
    return {k: v for k, v in src.items() if not _SECRET_ENV.search(k)}


@dataclass
class CommandResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration: float

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def tail(self, limit: int = 400) -> str:
        blob = (self.stdout + "\n" + self.stderr).strip()
        return blob[-limit:]


class BaseTransport:
    name = "base"

    def run(self, command: str, *, timeout: float = 900.0, env: dict[str, str] | None = None) -> CommandResult:
        raise NotImplementedError

    def describe(self, node: str) -> str:  # pragma: no cover - display only
        return f"{self.name}:{node}"


class LocalTransport(BaseTransport):
    """Run the command on the machine executing the pipeline."""

    name = "local"

    def __init__(self, *, env: dict[str, str] | None = None) -> None:
        self.base_env = scrub_env(env)

    def run(self, command: str, *, timeout: float = 900.0, env: dict[str, str] | None = None) -> CommandResult:
        merged = dict(self.base_env)
        if env:
            merged.update(env)
        started = time.monotonic()
        proc = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=merged,
        )
        return CommandResult(
            command=redact(command),
            exit_code=proc.returncode,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            duration=time.monotonic() - started,
        )


class SshTransport(BaseTransport):
    """Run the command over ssh through the bastion (``ssh -J``)."""

    name = "ssh"

    def __init__(self, *, bastion: str, user: str, node_host: str, ssh_options: list[str] | None = None) -> None:
        if not bastion or not node_host:
            raise ConfigError("ssh transport requires a bastion host and node host")
        self.bastion = bastion
        self.user = user
        self.node_host = node_host
        self.options = ssh_options or [
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15",
        ]

    def _argv(self, command: str) -> list[str]:
        target = f"{self.user}@{self.node_host}"
        return ["ssh", *self.options, "-J", self.bastion, target, "bash", "-lc", shlex.quote(command)]

    def run(self, command: str, *, timeout: float = 900.0, env: dict[str, str] | None = None) -> CommandResult:
        started = time.monotonic()
        proc = subprocess.run(
            self._argv(command), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        return CommandResult(
            command=redact(f"ssh -J {self.bastion} {self.user}@{self.node_host} << {command}"),
            exit_code=proc.returncode,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            duration=time.monotonic() - started,
        )


class CloudAssistantTransport(BaseTransport):
    """Run the command through the provider agent (no inbound ssh port)."""

    name = "cloud-assistant"

    def __init__(self, *, cli: str, node_id: str, region: str = "") -> None:
        if not cli or not node_id:
            raise ConfigError("cloud-assistant transport requires DEPLOY_CLOUD_CLI and a node id")
        self.cli = cli
        self.node_id = node_id
        self.region = region

    def run(self, command: str, *, timeout: float = 900.0, env: dict[str, str] | None = None) -> CommandResult:
        argv = [self.cli, "ecs", "RunCommand", "--instance-id", self.node_id, "--command", command]
        if self.region:
            argv += ["--region", self.region]
        started = time.monotonic()
        proc = subprocess.run(
            argv, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        return CommandResult(
            command=redact(f"{self.cli} RunCommand {self.node_id} << {command}"),
            exit_code=proc.returncode,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            duration=time.monotonic() - started,
        )


def build_transport(config) -> BaseTransport:
    """Create the transport for the deployment (one per node at call time)."""
    if config.transport == "local":
        return LocalTransport()
    return _TransportFacade(config)


class _TransportFacade(BaseTransport):
    """Per-node transport facade: same object, node resolved from the command."""

    def __init__(self, config) -> None:
        self.config = config
        self.name = config.transport

    def for_node(self, node: str) -> BaseTransport:  # pragma: no cover - integration only
        cfg = self.config
        if cfg.transport == "ssh":
            host = cfg.node(node).host or cfg.node(node).name
            return SshTransport(bastion=cfg.ssh_bastion, user=cfg.ssh_user, node_host=host)
        cli = os.environ.get("DEPLOY_CLOUD_CLI", "")
        return CloudAssistantTransport(cli=cli, node_id=cfg.node(node).host or cfg.node(node).name,
                                       region=os.environ.get("DEPLOY_CLOUD_REGION", ""))

    def run(self, command: str, *, timeout: float = 900.0, env: dict[str, str] | None = None) -> CommandResult:  # pragma: no cover
        raise ConfigError("choose a node before running a remote command")
