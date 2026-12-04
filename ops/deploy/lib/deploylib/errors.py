"""Exception types shared by the deployment pipeline."""

from __future__ import annotations


class DeployError(RuntimeError):
    """Base class for every controlled deployment failure."""

    exit_code = 1

    def __init__(self, message: str, *, step: str | None = None) -> None:
        super().__init__(message)
        self.step = step


class ConfigError(DeployError):
    """Bad or missing configuration: fail before touching anything."""

    exit_code = 2


class LockHeldError(DeployError):
    """Another deployment owns the per-environment lock."""

    exit_code = 3

    def __init__(self, message: str, *, holder: dict | None = None) -> None:
        super().__init__(message)
        self.holder = holder or {}


class StepFailed(DeployError):
    """A pipeline step (backup, migration, rollout, smoke) failed."""

    def __init__(self, message: str, *, step: str, detail: str = "") -> None:
        super().__init__(message, step=step)
        self.detail = detail

    def __str__(self) -> str:  # pragma: no cover - message formatting only
        base = super().__str__()
        return f"{base}: {self.detail}" if self.detail else base
