"""Deployment pipeline for the member-space platform.

The package is deliberately dependency-light (stdlib + ``redis`` + ``yaml``) so
that the same code runs on a CI runner, on a bastion host and in local
verification.
"""

from .errors import ConfigError, DeployError, LockHeldError, StepFailed

__all__ = ["ConfigError", "DeployError", "LockHeldError", "StepFailed"]
__version__ = "1.0.0"
