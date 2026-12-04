"""``ops/deploy/state/{env}.json``: the last known good deployment record.

Written twice per deployment:

1. right after pre-flight, before the migration, holding the *currently running*
   tag plus the alembic revision that is live in the database;
2. after a successful rollout (``last_result=success``) or after a rollback
   (``last_result=rolled_back``), which also advances ``alembic_revision`` to the
   revision the migration actually reached.

Writes are atomic (temp file + ``os.replace``): a CI runner killed mid-write can
never leave a half-written JSON file behind, because the previous version is
still intact.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigError

RESULTS = ("in_progress", "success", "failed", "rolled_back")


@dataclass
class DeployState:
    env: str
    previous_tag: str = ""
    current_tag: str = ""
    alembic_revision: str = ""
    migration_reversible: bool = True
    triggered_by: str = "unknown"
    triggered_at: str = ""
    deploy_id: str = ""
    fence: int = 0
    last_result: str = "in_progress"
    last_error: str = ""
    duration_seconds: float = 0.0
    smoke: dict = field(default_factory=dict)
    rolled_back_to: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "DeployState":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        data = {k: v for k, v in raw.items() if k in known}
        if "env" not in data:
            raise ConfigError("state file is missing the 'env' field")
        return cls(**data)


def read_state(path: Path) -> DeployState | None:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"state file {path} is not readable JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"state file {path} must contain a JSON object")
    return DeployState.from_dict(raw)


def write_state(path: Path, state: DeployState) -> None:
    if state.last_result not in RESULTS:
        raise ConfigError(f"last_result {state.last_result!r} is not one of {RESULTS}")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):  # pragma: no cover - only on a failed replace
            os.unlink(tmp)


def previous_tag_of(state: DeployState | None) -> str:
    """The tag to roll back to is the tag that was running before this deploy."""
    if state is None:
        return ""
    return state.current_tag or state.previous_tag


def new_state_for(
    *,
    env: str,
    image_tag: str,
    triggered_by: str,
    previous: DeployState | None,
    alembic_revision: str,
    migration_reversible: bool,
    deploy_id: str,
    fence: int,
) -> DeployState:
    import time

    return DeployState(
        env=env,
        previous_tag=previous_tag_of(previous),
        current_tag=image_tag,
        alembic_revision=alembic_revision,
        migration_reversible=migration_reversible,
        triggered_by=triggered_by or "unknown",
        triggered_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        deploy_id=deploy_id,
        fence=fence,
        last_result="in_progress",
    )


def summarize(state: DeployState) -> str:
    bits: list[Any] = [
        f"env={state.env}",
        f"{state.previous_tag or '-'} -> {state.current_tag}",
        f"revision={state.alembic_revision or '-'}",
        f"reversible={str(state.migration_reversible).lower()}",
        f"by={state.triggered_by}",
        f"at={state.triggered_at}",
    ]
    return " ".join(bits)
