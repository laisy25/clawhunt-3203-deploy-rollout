"""Automatic rollback.

Triggered by any failed step *after* the first node was touched.  The rollback is
itself a rolling operation in reverse order, reusing the same
detach/drain/restart/health/attach path, but pointing at the ``previous_tag``
recorded in ``state/{env}.json``.

Rules:

* only nodes that were actually restarted are rolled back;
* a node that cannot come back healthy is **left detached** (it must not receive
  traffic) and the rollback is reported as failed, loudly, instead of pretending
  everything is fine;
* the database is *not* downgraded: migrations are additive by contract, so the
  previous application version keeps working against the new schema.  A migration
  with a no-op ``downgrade()`` is refused by the migration gate before any node is
  touched, precisely so that this rule stays true.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import gates, probes
from .config import Config, Node
from .errors import StepFailed


@dataclass
class RollbackResult:
    attempted: bool = False
    ok: bool = True
    to_tag: str = ""
    nodes: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def rollback(config: Config, transport, touched: list, *, to_tag: str, log) -> RollbackResult:
    outcome = RollbackResult(attempted=True, to_tag=to_tag)
    if not to_tag:
        outcome.ok = False
        outcome.notes.append(
            "no previous tag in the state file (first deploy for this environment); "
            "rollout stopped, nodes left detached for a human decision"
        )
        log("rollback: " + outcome.notes[-1])
        return outcome
    if not touched:
        outcome.notes.append("no node was restarted yet; nothing to roll back")
        log("rollback: nothing to roll back")
        return outcome

    log(f"rollback: restoring {len(touched)} node(s) to {to_tag}")
    for item in reversed(touched):
        node: Node = config.node(item.node)
        record = {"node": node.name, "tag": to_tag, "detached": False, "healthy": False, "attached": False}
        try:
            res = probes.lb_detach(node.detach_url, timeout=10)
            record["detached"] = res.ok
            log(f"rollback: detach {node.name} -> {res.status}")
            gates.wait_for_seconds(config.drain_seconds, reason=f"rollback {node.name}", log=log)
            cmd = config.render(config.restart_cmd, node=node.name, tag=to_tag)
            log(f"rollback: {node.name} <- {to_tag}: {cmd}")
            res = transport.run(cmd, timeout=600)
            if not res.ok:
                raise StepFailed(f"rollback restart of {node.name} failed", step="rollback", detail=res.tail())
            ok, lines = probes.wait_healthy(
                node.base_url,
                health_path=config.health_path,
                ready_path=config.ready_path,
                streak=config.health_streak,
                interval=config.health_interval,
                timeout=config.health_timeout,
            )
            for line in lines:
                log("rollback:" + line)
            record["healthy"] = ok
            if not ok:
                raise StepFailed(f"{node.name} did not become healthy on {to_tag}", step="rollback")
            if config.rollback_attach_on_failure:
                res = probes.lb_attach(node.attach_url, timeout=10)
                record["attached"] = res.ok
                log(f"rollback: attach {node.name} -> {res.status}")
                if not res.ok:
                    raise StepFailed(f"could not attach {node.name} back after rollback", step="rollback")
        except StepFailed as exc:
            outcome.ok = False
            outcome.notes.append(f"{node.name}: {exc}")
            log(f"rollback: FAILED for {node.name}: {exc}")
        finally:
            outcome.nodes.append(record)
    for note in outcome.nodes:
        log(f"rollback: {note}")
    return outcome
