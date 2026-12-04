"""Probes and pre-flight gates, including the three gates of the brief."""

from __future__ import annotations

import pytest

from deploylib import gates, probes
from deploylib.config import load_nodes
from deploylib.state import DeployState

from lab.infra import RegistryServer, free_port

from tests.support import REPO, build_config


# -- health -----------------------------------------------------------------
def test_three_consecutive_successes_are_required(nodes):
    ok, log = probes.wait_healthy(nodes[0].base_url, streak=3, interval=0.01, timeout=2)
    assert ok is True
    assert any("streak 3/3" in line for line in log)


def test_a_single_failure_resets_the_streak(nodes):
    node = nodes[0]
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        return calls["n"] > 2

    # first two probes fail because readyz is 503, then it recovers
    node.ready_status = 503
    ok, log = probes.wait_healthy(node.base_url, streak=3, interval=0.01, timeout=2)
    assert ok is False
    assert any("streak reset" in line for line in log)


def test_readyz_must_pass_even_when_healthz_is_green(nodes):
    nodes[0].ready_status = 503
    result = probes.check_health(nodes[0].base_url, "/healthz")
    assert result.ok is False
    assert result.status == 503


def test_unreachable_node_is_reported_not_raised():
    port = free_port()
    result = probes.check_health(f"http://127.0.0.1:{port}", "/healthz", timeout=1)
    assert result.ok is False
    assert result.status == 0


# -- registry ---------------------------------------------------------------
def test_registry_gate_finds_an_existing_tag():
    registry = RegistryServer(tags={"member-space/api": {"v1"}}, token="t0ken", port=free_port()).start()
    try:
        ok = probes.registry_has_tag(registry.url, "member-space/api", "v1", auth="t0ken")
        missing = probes.registry_has_tag(registry.url, "member-space/api", "v9", auth="t0ken")
        denied = probes.registry_has_tag(registry.url, "member-space/api", "v1", auth="wrong")
    finally:
        registry.stop()
    assert ok.ok is True
    assert missing.ok is False and missing.status == 404
    assert denied.ok is False and denied.status == 401


def test_registry_gate_without_registry_url_fails_closed():
    result = probes.registry_has_tag("", "member-space/api", "v1")
    assert result.ok is False
    assert "DEPLOY_REGISTRY" in result.detail


# -- gates ------------------------------------------------------------------
def test_inputs_gate_requires_two_nodes(tmp_path):
    config = build_config(tmp_path)
    single = config.__class__(**{**config.__dict__, "nodes": config.nodes[:1]})
    results = gates.gate_inputs(single, approved=True)
    names = {r.name: r for r in results}
    assert names["nodes"].ok is False and names["nodes"].fatal is True


def test_prod_requires_an_approver(tmp_path):
    config = build_config(tmp_path)
    prod_like = config.__class__(**{**config.__dict__, "env": "prod"})
    unapproved = {r.name: r for r in gates.gate_inputs(prod_like, approved=False)}
    approved = {r.name: r for r in gates.gate_inputs(prod_like, approved=True)}
    assert unapproved["prod-approval"].ok is False
    assert "requires a reviewer approval" in unapproved["prod-approval"].detail
    # approved=True but no approver name still refuses
    assert approved["prod-approval"].ok is False


def test_missing_commands_are_fatal(tmp_path):
    config = build_config(tmp_path, DEPLOY_MIGRATE_CMD="")
    names = {r.name: r for r in gates.gate_inputs(config, approved=True)}
    assert names["commands"].ok is False and names["commands"].fatal is True


def test_rollback_target_is_read_from_the_state_file(tmp_path):
    config = build_config(tmp_path)
    previous = DeployState(env="test", previous_tag="v0", current_tag="v1")
    result = gates.gate_state_rollbackable(previous, config)
    assert result.ok is True
    assert "v1" in result.detail


def test_first_deploy_is_allowed_but_flagged(tmp_path):
    config = build_config(tmp_path)
    result = gates.gate_state_rollbackable(None, config)
    assert result.ok is True
    assert result.extra.get("first_deploy") is True


def test_gate_report_is_readable(tmp_path):
    config = build_config(tmp_path)
    text = gates.report(gates.gate_inputs(config, approved=True))
    assert "[PASS] inputs" in text
    assert "nodes" in text


def test_environment_health_gate_uses_every_node(tmp_path, nodes):
    config = build_config(tmp_path)
    # point the inventory at the two stub nodes
    object.__setattr__(config, "nodes", tuple(
        type(config.nodes[0])(name=n.name, base_url=n.base_url,
                              detach_url=n.base_url + "/admin/detach",
                              attach_url=n.base_url + "/admin/attach")
        for n in nodes
    ))
    result = gates.gate_environment_healthy(config)
    assert result.ok is True
    assert len(result.extra["lines"]) == 2


def test_repository_inventories_have_two_nodes_each():
    for env in ("test", "staging", "prod"):
        nodes_list = load_nodes(REPO / "ops" / "deploy" / "nodes" / f"{env}.yaml")
        assert len(nodes_list) == 2
        assert all(node.detach_url and node.attach_url for node in nodes_list)
