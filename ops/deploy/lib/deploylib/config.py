"""Configuration loading for the deployment pipeline.

All settings come from environment variables (12-factor): no secret, token or
private key ever lives in the repository.  Every command template is validated
and rendered with a restricted format map so that a typo fails fast instead of
silently running a half-empty command.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

import yaml

from .errors import ConfigError

VALID_ENVS = ("test", "staging", "prod")


def _need(env: Mapping[str, str], key: str) -> str:
    value = (env.get(key) or "").strip()
    if not value:
        raise ConfigError(f"missing required environment variable {key}")
    return value


def _int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:  # pragma: no cover - defensive
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc


def _bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    raw = (env.get(key) or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"boolean environment variable {key}={raw!r} is not understood")


@dataclass(frozen=True)
class Node:
    """One application node in the target environment."""

    name: str
    base_url: str
    detach_url: str
    attach_url: str
    host: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "Node":
        for key in ("name", "base_url", "detach_url", "attach_url"):
            if not str(raw.get(key) or "").strip():
                raise ConfigError(f"nodes.yaml entry is missing {key!r}: {raw!r}")
        return cls(
            name=str(raw["name"]).strip(),
            base_url=str(raw["base_url"]).strip().rstrip("/"),
            detach_url=str(raw["detach_url"]).strip(),
            attach_url=str(raw["attach_url"]).strip(),
            host=str(raw.get("host") or "").strip(),
        )


@dataclass(frozen=True)
class Config:
    env: str
    image_tag: str
    image_repo: str
    registry_url: str
    registry_auth: str
    redis_url: str
    nodes: tuple[Node, ...]
    state_dir: Path
    smoke_file: Path
    log_dir: Path
    transport: str
    ssh_bastion: str
    ssh_user: str
    restart_cmd: str
    backup_cmd: str
    migrate_cmd: str
    notify_sink: str
    notify_webhook: str
    alembic_dir: Path
    alembic_config: Path
    health_path: str = "/healthz"
    ready_path: str = "/readyz"
    health_timeout: float = 5.0
    health_interval: float = 1.0
    health_streak: int = 3
    drain_seconds: int = 30
    smoke_timeout: float = 10.0
    lock_ttl: int = 1800
    lock_key_prefix: str = "deploy:lock"
    triggered_by: str = ""
    allow_irreversible: bool = False
    approved_by: str = ""
    allow_local_prod: bool = False
    rollback_attach_on_failure: bool = True
    extra: dict = field(default_factory=dict)

    # -- derived ---------------------------------------------------------
    @property
    def image_ref(self) -> str:
        return f"{self.image_repo}:{self.image_tag}"

    @property
    def lock_key(self) -> str:
        return f"{self.lock_key_prefix}:{self.env}"

    @property
    def state_file(self) -> Path:
        return self.state_dir / f"{self.env}.json"

    def node(self, name: str) -> Node:
        for node in self.nodes:
            if node.name == name:
                return node
        raise ConfigError(f"unknown node {name!r}")

    def render(self, template: str, **extra: object) -> str:
        """Render a command template with the safe, known set of keys."""
        mapping = {
            "env": self.env,
            "tag": self.image_tag,
            "image": self.image_ref,
            "registry": self.registry_url,
            "repo": self.image_repo,
        }
        mapping.update({k: v for k, v in extra.items() if v is not None})
        try:
            return template.format(**mapping)
        except KeyError as exc:
            raise ConfigError(
                f"command template references unknown placeholder {exc.args[0]!r}: {template}"
            ) from exc


def load_nodes(path: str | Path) -> tuple[Node, ...]:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"nodes file not found: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    items = raw.get("nodes")
    if not isinstance(items, list) or not items:
        raise ConfigError(f"{p} must contain a non-empty 'nodes' list")
    nodes = tuple(Node.from_mapping(item) for item in items)
    names = [n.name for n in nodes]
    if len(set(names)) != len(names):
        raise ConfigError(f"duplicate node names in {p}: {names}")
    return nodes


def load_smoke_targets(path: str | Path) -> list[dict]:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"smoke file not found: {p}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    items = raw.get("smoke")
    if not isinstance(items, list) or not items:
        raise ConfigError(f"{p} must contain a non-empty 'smoke' list")
    out = []
    for item in items:
        if not isinstance(item, dict) or "path" not in item:
            raise ConfigError(f"smoke entry must be a mapping with 'path': {item!r}")
        out.append(
            {
                "name": str(item.get("name") or item["path"]),
                "path": str(item["path"]),
                "expect": int(item.get("expect", 200)),
                "read_only": bool(item.get("read_only", True)),
            }
        )
    for item in out:
        if not item["read_only"]:
            raise ConfigError(f"smoke endpoint {item['name']} is not marked read_only")
    return out


def load_config(env_vars: Mapping[str, str] | None = None, *, env: str, image_tag: str) -> Config:
    env_vars = env_vars or os.environ
    env = (env or "").strip()
    image_tag = (image_tag or "").strip()
    if env not in VALID_ENVS:
        raise ConfigError(f"--env must be one of {VALID_ENVS}, got {env!r}")
    if not image_tag:
        raise ConfigError("an explicit --image-tag is required (never 'latest')")
    if image_tag in ("latest", "main", "HEAD"):
        raise ConfigError(f"image tag {image_tag!r} is not pinnable; pass an immutable tag")

    deploy_dir = Path(env_vars.get("DEPLOY_DIR") or "ops/deploy").resolve()
    # One inventory file per environment keeps node URLs and LB endpoints apart,
    # so a typo in the prod inventory can never be used by a test deployment.
    nodes_file = env_vars.get("DEPLOY_NODES_FILE") or deploy_dir / "nodes" / f"{env}.yaml"
    nodes = load_nodes(nodes_file)
    state_dir = Path(env_vars.get("DEPLOY_STATE_DIR") or deploy_dir / "state")
    log_dir = Path(env_vars.get("DEPLOY_LOG_DIR") or deploy_dir / "logs")
    smoke_file = Path(env_vars.get("DEPLOY_SMOKE_FILE") or deploy_dir / "smoke.yaml")

    transport = (env_vars.get("DEPLOY_TRANSPORT") or "ssh").strip().lower()
    if transport not in ("ssh", "cloud-assistant", "local"):
        raise ConfigError(f"DEPLOY_TRANSPORT={transport!r} is not supported")
    if transport == "ssh":
        _need(env_vars, "DEPLOY_SSH_BASTION")
    if env == "prod" and transport == "local":
        raise ConfigError(
            "prod deploys must run through a bastion or cloud assistant, not the local transport"
        )

    return Config(
        env=env,
        image_tag=image_tag,
        image_repo=_need(env_vars, "DEPLOY_IMAGE_REPO"),
        registry_url=(env_vars.get("DEPLOY_REGISTRY") or "").rstrip("/"),
        registry_auth=(env_vars.get("DEPLOY_REGISTRY_AUTH") or "").strip(),
        redis_url=_need(env_vars, "DEPLOY_REDIS_URL"),
        nodes=nodes,
        state_dir=state_dir,
        smoke_file=smoke_file,
        log_dir=log_dir,
        transport=transport,
        ssh_bastion=(env_vars.get("DEPLOY_SSH_BASTION") or "").strip(),
        ssh_user=(env_vars.get("DEPLOY_SSH_USER") or "deploy").strip(),
        restart_cmd=(env_vars.get("DEPLOY_RESTART_CMD") or "").strip(),
        backup_cmd=(env_vars.get("DEPLOY_BACKUP_CMD") or "").strip(),
        migrate_cmd=(env_vars.get("DEPLOY_MIGRATE_CMD") or "").strip(),
        notify_sink=(env_vars.get("DEPLOY_NOTIFY_SINK") or "").strip(),
        notify_webhook=(env_vars.get("DEPLOY_NOTIFY_WEBHOOK") or "").strip(),
        alembic_dir=Path(env_vars.get("DEPLOY_ALEMBIC_DIR") or "migrations"),
        alembic_config=Path(env_vars.get("DEPLOY_ALEMBIC_CONFIG") or "alembic.ini"),
        health_path=(env_vars.get("DEPLOY_HEALTH_PATH") or "/healthz").strip(),
        ready_path=(env_vars.get("DEPLOY_READY_PATH") or "/readyz").strip(),
        health_timeout=float(env_vars.get("DEPLOY_HEALTH_TIMEOUT") or 5.0),
        health_interval=float(env_vars.get("DEPLOY_HEALTH_INTERVAL") or 1.0),
        health_streak=_int(env_vars, "DEPLOY_HEALTH_STREAK", 3),
        drain_seconds=_int(env_vars, "DEPLOY_DRAIN_SECONDS", 30),
        smoke_timeout=float(env_vars.get("DEPLOY_SMOKE_TIMEOUT") or 10.0),
        lock_ttl=_int(env_vars, "DEPLOY_LOCK_TTL", 1800),
        lock_key_prefix=(env_vars.get("DEPLOY_LOCK_KEY_PREFIX") or "deploy:lock").strip(),
        triggered_by=(env_vars.get("DEPLOY_TRIGGERED_BY") or env_vars.get("GITHUB_ACTOR") or "unknown").strip(),
        allow_irreversible=_bool(env_vars, "DEPLOY_ALLOW_IRREVERSIBLE", False),
        approved_by=(env_vars.get("DEPLOY_APPROVED_BY") or "").strip(),
        allow_local_prod=_bool(env_vars, "DEPLOY_ALLOW_LOCAL_PROD", False),
        rollback_attach_on_failure=_bool(env_vars, "DEPLOY_ROLLBACK_ATTACH", True),
    )
