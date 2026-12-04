"""Rolling rollout: detach -> drain -> pull/up -> health gate -> attach.

Why this order:

* **detach first**: the load balancer must stop opening new connections to the
  node before the container is recycled, otherwise a request that arrives during
  the restart gets a connection reset (a 5xx at the edge);
* **drain window** (30s in production): gives in-flight requests time to finish,
  so a keep-alive connection can never be cut in half;
* **health streak** (``/healthz`` *and* ``/readyz`` three times in a row): a
  container that answers once and then crash-loops is not attached back;
* **attach last**: traffic only returns once the new tag is proven healthy.

A failure at node *k* stops the loop immediately; nodes ``0..k-1`` are already on
the new tag, so the caller hands the touched list to the rollback routine.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import gates, probes
from .config import Config, Node
from .errors import StepFailed


@dataclass
class NodeResult:
    node: str
    detached: bool = False
    restarted: bool = False
    healthy: bool = False
    attached: bool = False
    duration: float = 0.0
    detail: str = ""


@dataclass
class RollingDeployer:
    config: Config
    transport: object
    log: object
    results: list[NodeResult] = field(default_factory=list)
    aborted: bool = False

    # -- helpers ---------------------------------------------------------
    def _detach(self, node: Node, result: NodeResult) -> None:
        res = probes.lb_detach(node.detach_url, timeout=10)
        self.log(f"  lb: detach {node.name} -> {res.status} ({res.elapsed:.2f}s)")
        if not res.ok:
            raise StepFailed(f"could not detach {node.name} from the load balancer",
                             step="rollout", detail=res.detail)
        result.detached = True

    def _attach(self, node: Node, result: NodeResult) -> None:
        res = probes.lb_attach(node.attach_url, timeout=10)
        self.log(f"  lb: attach {node.name} -> {res.status} ({res.elapsed:.2f}s)")
        result.attached = res.ok
        if not res.ok:
            raise StepFailed(f"node {node.name} is healthy but could not be attached back",
                             step="rollout", detail=res.detail)

    def _restart(self, node: Node, tag: str, result: NodeResult) -> None:
        cmd = self.config.render(self.config.restart_cmd, node=node.name, tag=tag)
        self.log(f"  node: {node.name} <- {tag}: {cmd}")
        res = self.transport.run(cmd, timeout=600)
        self.log(f"  node: {node.name} restart exit={res.exit_code} duration={res.duration:.2f}s")
        if res.stdout.strip():
            for line in res.stdout.strip().splitlines()[-5:]:
                self.log(f"  node[{node.name}] {line}")
        if not res.ok:
            raise StepFailed(f"restart of {node.name} with tag {tag} failed",
                             step="rollout", detail=res.tail())
        result.restarted = True

    def _health(self, node: Node, result: NodeResult) -> None:
        ok, lines = probes.wait_healthy(
            node.base_url,
            health_path=self.config.health_path,
            ready_path=self.config.ready_path,
            streak=self.config.health_streak,
            interval=self.config.health_interval,
            timeout=self.config.health_timeout,
        )
        for line in lines:
            self.log(line)
        result.healthy = ok
        if not ok:
            raise StepFailed(
                f"{node.name} did not pass {self.config.health_streak} consecutive "
                f"{self.config.health_path}+{self.config.ready_path} probes",
                step="rollout",
                detail="\n".join(lines[-4:]),
            )

    # -- public ----------------------------------------------------------
    def deploy_node(self, node: Node, tag: str) -> NodeResult:
        import time

        started = time.monotonic()
        result = NodeResult(node=node.name)
        self.results.append(result)
        self.log(f"rollout: node {node.name} -> {tag}")
        try:
            self._detach(node, result)
            gates.wait_for_seconds(self.config.drain_seconds, reason=f"{node.name} detached", log=self.log)
            self._restart(node, tag, result)
            self._health(node, result)
            self._attach(node, result)
        finally:
            result.duration = time.monotonic() - started
        self.log(f"rollout: node {node.name} done in {result.duration:.2f}s")
        return result

    def rollout(self, tag: str) -> list[NodeResult]:
        for node in self.config.nodes:
            if self.aborted:
                break
            try:
                self.deploy_node(node, tag)
            except StepFailed:
                self.aborted = True
                raise
        return self.results

    @property
    def touched(self) -> list[NodeResult]:
        return [r for r in self.results if r.restarted]
