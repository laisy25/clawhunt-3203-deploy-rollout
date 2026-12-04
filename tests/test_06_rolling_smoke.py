"""Rolling rollout order, health gate, smoke test and automatic rollback."""

from __future__ import annotations

import dataclasses

import pytest

from deploylib import rollback, rolling, smoke
from deploylib.config import Node
from deploylib.errors import StepFailed

from lab.infra import LoadBalancer, free_port

from tests.support import REPO, FakeTransport, StubNode, build_config


def wire(config, nodes, lb):
    """Point the config's inventory at the stub nodes behind the stub load balancer."""
    inventory = tuple(
        Node(
            name=node.name,
            base_url=node.base_url,
            detach_url=f"{lb.url}/admin/nodes/{node.name}/detach",
            attach_url=f"{lb.url}/admin/nodes/{node.name}/attach",
            host="127.0.0.1",
        )
        for node in nodes
    )
    return dataclasses.replace(config, nodes=inventory, drain_seconds=0)


@pytest.fixture()
def lab(tmp_path):
    nodes = [StubNode("app-test-01").start(), StubNode("app-test-02").start()]
    lb = LoadBalancer({n.name: ("127.0.0.1", n.port) for n in nodes}, port=free_port()).start()
    config = wire(build_config(tmp_path), nodes, lb)
    transport = FakeTransport(nodes={n.name: n for n in nodes})
    yield config, lb, transport, nodes
    lb.stop()
    for node in nodes:
        node.stop()


def test_rollout_restarts_every_node_in_inventory_order(lab):
    config, lb, transport, nodes = lab
    deployer = rolling.RollingDeployer(config, transport, lambda _m: None)
    results = deployer.rollout("v2")
    assert [r.node for r in results] == ["app-test-01", "app-test-02"]
    assert [n.tag for n in nodes] == ["v2", "v2"]
    assert transport.commands == ["restart app-test-01 v2", "restart app-test-02 v2"]
    assert sorted(lb.active) == ["app-test-01", "app-test-02"], "every healthy node is attached back"


def test_node_is_detached_before_the_restart_and_attached_after_the_health_gate(lab):
    config, lb, transport, nodes = lab
    seen_during_restart: list[set[str]] = []

    class WatchingTransport(FakeTransport):
        def run(self, command, *, timeout=900.0, env=None):
            seen_during_restart.append(set(lb.active))
            return super().run(command, timeout=timeout, env=env)

    transport = WatchingTransport(nodes={n.name: n for n in nodes})
    rolling.RollingDeployer(config, transport, lambda _m: None).rollout("v2")
    # while the first node was being restarted it was not in the pool
    assert "app-test-01" not in seen_during_restart[0]
    assert "app-test-02" in seen_during_restart[0]


def test_failed_health_gate_stops_the_rollout(lab):
    config, lb, transport, nodes = lab
    nodes[1].ready_status = 503
    deployer = rolling.RollingDeployer(config, transport, lambda _m: None)
    with pytest.raises(StepFailed) as exc:
        deployer.rollout("v2")
    assert exc.value.step == "rollout"
    assert deployer.aborted is True
    # node 1 was upgraded, node 2 is broken and must stay out of the pool
    assert nodes[0].tag == "v2"
    assert "app-test-02" not in lb.active


def test_failed_restart_command_is_fatal(lab):
    config, lb, transport, nodes = lab
    transport.fail_on = "restart app-test-01"
    with pytest.raises(StepFailed) as exc:
        rolling.RollingDeployer(config, transport, lambda _m: None).rollout("v2")
    assert "restart of app-test-01" in str(exc.value)


def test_rollback_restores_the_previous_tag_on_touched_nodes(lab):
    config, lb, transport, nodes = lab
    deployer = rolling.RollingDeployer(config, transport, lambda _m: None)
    deployer.deploy_node(config.nodes[0], "v2")
    deployer.deploy_node(config.nodes[1], "v2")
    outcome = rollback.rollback(config, transport, deployer.touched, to_tag="v1", log=lambda _m: None)
    assert outcome.ok is True
    assert outcome.to_tag == "v1"
    assert [n.tag for n in nodes] == ["v1", "v1"]
    assert sorted(lb.active) == ["app-test-01", "app-test-02"]


def test_rollback_without_a_previous_tag_reports_instead_of_guessing(lab):
    config, lb, transport, nodes = lab
    outcome = rollback.rollback(config, transport, [], to_tag="", log=lambda _m: None)
    assert outcome.ok is False
    assert "first deploy" in outcome.notes[0]


def test_rollback_leaves_a_node_detached_when_it_cannot_recover(lab):
    config, lb, transport, nodes = lab
    deployer = rolling.RollingDeployer(config, transport, lambda _m: None)
    deployer.deploy_node(config.nodes[0], "v2")
    nodes[0].ready_status = 503  # the previous release also cannot start
    outcome = rollback.rollback(config, transport, deployer.touched, to_tag="v1", log=lambda _m: None)
    assert outcome.ok is False
    assert "app-test-01" not in lb.active
    assert any("did not become healthy" in note for note in outcome.notes)


# -- smoke ------------------------------------------------------------------
def test_smoke_runs_five_read_only_endpoints(lab):
    config, lb, transport, nodes = lab
    config = dataclasses.replace(config, smoke_file=REPO / "ops" / "deploy" / "smoke.yaml")
    results = smoke.run_smoke(config, base_url=config.nodes[0].base_url, log=lambda _m: None)
    assert len(results) == 5
    assert smoke.all_ok(results) is True
    assert "5/5" in smoke.summary(results)


def test_smoke_fails_when_an_endpoint_returns_5xx(lab):
    config, lb, transport, nodes = lab
    config = dataclasses.replace(config, smoke_file=REPO / "ops" / "deploy" / "smoke.yaml")
    nodes[0].fail_paths["/api/v1/dashboard/summary"] = 500
    results = smoke.run_smoke(config, base_url=config.nodes[0].base_url, log=lambda _m: None)
    assert smoke.all_ok(results) is False
    assert "dashboard-summary" in smoke.failures(results)


def test_smoke_list_must_be_read_only(tmp_path):
    path = tmp_path / "smoke.yaml"
    path.write_text(
        "smoke:\n  - {name: create-member, path: /api/v1/members, expect: 201, read_only: false}\n",
        encoding="utf-8",
    )
    config = dataclasses.replace(build_config(tmp_path), smoke_file=path)
    with pytest.raises(Exception) as exc:
        smoke.run_smoke(config, base_url="http://127.0.0.1:1", log=lambda _m: None)
    assert "read_only" in str(exc.value)


def test_smoke_expectation_is_honoured(lab):
    config, lb, transport, nodes = lab
    config = dataclasses.replace(config, smoke_file=REPO / "ops" / "deploy" / "smoke.yaml")
    nodes[0].fail_paths["/api/v1/members"] = 200  # still 200
    results = smoke.run_smoke(config, base_url=config.nodes[0].base_url, log=lambda _m: None)
    assert smoke.all_ok(results) is True
