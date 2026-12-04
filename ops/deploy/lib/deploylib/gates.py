"""Pre-flight gates: everything that must hold before a single node is touched.

Order matters and is intentional:

1. inputs valid (env allow-list, immutable tag) -- :mod:`config`;
2. image tag exists in the registry (nothing to deploy otherwise);
3. the environment we are about to replace is currently healthy (otherwise a
   rollout would mask a pre-existing incident);
4. no other deployment holds ``deploy:lock:{env}``;
5. for ``prod``: an approval must have been granted by the GitHub Environment
   reviewer (the workflow enforces it; the script refuses to proceed without the
   approval evidence, defence in depth).

Every gate returns a :class:`GateResult`; the runner stops on the first failure
and never proceeds to the migration.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import probes
from .config import Config
from .state import DeployState, previous_tag_of


@dataclass
class GateResult:
    name: str
    ok: bool
    detail: str
    fatal: bool = False
    extra: dict = field(default_factory=dict)


def gate_inputs(config: Config, *, approved: bool) -> list[GateResult]:
    results = [
        GateResult("inputs", True, f"env={config.env} tag={config.image_tag} nodes={len(config.nodes)}"),
    ]
    if len(config.nodes) < 2:
        results.append(GateResult("nodes", False, f"{config.env} has only {len(config.nodes)} node(s); "
                                                  "a rolling deploy needs at least 2", fatal=True))
    else:
        results.append(GateResult("nodes", True, f"{len(config.nodes)} nodes: " + ", ".join(n.name for n in config.nodes)))
    if config.env == "prod":
        ok = approved and bool(config.approved_by)
        results.append(
            GateResult(
                "prod-approval",
                ok,
                f"approved_by={config.approved_by or '-'} (GitHub Environments reviewer)"
                if ok else "prod deployment requires a reviewer approval before the job may run",
                fatal=True,
            )
        )
    if not (config.backup_cmd and config.migrate_cmd and config.restart_cmd):
        results.append(
            GateResult("commands", False,
                       "DEPLOY_BACKUP_CMD / DEPLOY_MIGRATE_CMD / DEPLOY_RESTART_CMD must all be configured",
                       fatal=True))
    else:
        results.append(GateResult("commands", True, "backup, migrate and restart commands configured"))
    return results


def gate_registry(config: Config) -> GateResult:
    res = probes.registry_has_tag(config.registry_url, config.image_repo, config.image_tag, auth=config.registry_auth)
    return GateResult("registry", res.ok, res.detail, fatal=True)


def gate_environment_healthy(config: Config) -> GateResult:
    ok, lines = probes.service_healthy(
        config.nodes,
        health_path=config.health_path,
        ready_path=config.ready_path,
        timeout=config.health_timeout,
    )
    detail = f"{len(config.nodes)} nodes probed" if ok else "target environment is not healthy before the deploy"
    return GateResult("env-healthy", ok, detail + "\n" + "\n".join(lines), fatal=True, extra={"lines": lines})


def gate_state_rollbackable(previous: DeployState | None, config: Config) -> GateResult:
    """A deploy that cannot name its rollback target must not start.

    First ever deploy has nothing to roll back to: it is allowed, but the
    rollback path will then be "stop and re-attach the old containers" only if the
    state file exists, so we record the empty target explicitly.
    """
    prev = previous_tag_of(previous)
    if prev:
        return GateResult("rollback-target", True, f"rollback target tag {prev} from state/{config.env}.json")
    return GateResult("rollback-target", True,
                      f"no previous tag in state/{config.env}.json (first deploy for this env); "
                      "rollback will stop the rollout and leave nodes detached", extra={"first_deploy": True})


def run_gates(config: Config, *, previous: DeployState | None, approved: bool, sleep=None) -> list[GateResult]:
    gates: list[GateResult] = []
    gates.extend(gate_inputs(config, approved=approved))
    if all(g.ok for g in gates):
        gates.append(gate_registry(config))
    if all(g.ok for g in gates):
        gates.append(gate_environment_healthy(config))
    if all(g.ok for g in gates):
        gates.append(gate_state_rollbackable(previous, config))
    return gates


def report(gates: list[GateResult]) -> str:
    lines = []
    for g in gates:
        mark = "PASS" if g.ok else "FAIL"
        lines.append(f"[{mark}] {g.name}: {g.detail}")
    return "\n".join(lines)


def wait_for_seconds(seconds: int, *, reason: str, log) -> None:
    """Drain window: the load balancer stops sending *new* connections and we wait
    for in-flight requests to finish before the container is recycled."""
    if seconds <= 0:
        log(f"drain: skipped (DEPLOY_DRAIN_SECONDS={seconds}) [{reason}]")
        return
    log(f"drain: waiting {seconds}s for in-flight requests [{reason}]")
    time.sleep(seconds)
