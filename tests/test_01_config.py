"""Configuration is validated before anything is touched."""

from __future__ import annotations

import pytest

from deploylib.config import load_config
from deploylib.errors import ConfigError

from tests.support import REPO, build_config


def test_repository_node_inventories_parse_for_every_environment():
    for env in ("test", "staging", "prod"):
        config = load_config(
            {
                "DEPLOY_DIR": str(REPO / "ops" / "deploy"),
                "DEPLOY_IMAGE_REPO": "registry.internal/member-space/api",
                "DEPLOY_REDIS_URL": "redis://127.0.0.1:6379/0",
                "DEPLOY_TRANSPORT": "ssh",
                "DEPLOY_SSH_BASTION": "bastion.internal",
                "DEPLOY_BACKUP_CMD": "b",
                "DEPLOY_MIGRATE_CMD": "m",
                "DEPLOY_RESTART_CMD": "r {node} {tag}",
            },
            env=env,
            image_tag="2026.12.05-1",
        )
        assert config.env == env
        assert len(config.nodes) >= 2
        assert config.lock_key == f"deploy:lock:{env}"
        assert config.state_file.name == f"{env}.json"


def test_image_reference_and_lock_key_are_derived(config):
    assert config.image_ref.endswith(":2026.12.05-1")
    assert config.lock_key == "deploy:lock:test"
    assert config.state_file.name == "test.json"


def test_missing_image_repo_is_rejected(tmp_path):
    with pytest.raises(ConfigError) as exc:
        build_config(tmp_path, DEPLOY_IMAGE_REPO="")
    assert "DEPLOY_IMAGE_REPO" in str(exc.value)


def test_unknown_environment_is_rejected(tmp_path):
    env = {
        "DEPLOY_DIR": str(tmp_path / "ops" / "deploy"),
        "DEPLOY_IMAGE_REPO": "r/api",
        "DEPLOY_REDIS_URL": "redis://127.0.0.1:6379/0",
        "DEPLOY_TRANSPORT": "local",
    }
    with pytest.raises(ConfigError):
        load_config(env, env="production", image_tag="v1")


@pytest.mark.parametrize("tag", ["latest", "main", "HEAD"])
def test_mutable_tags_are_rejected(tmp_path, tag):
    deploy_dir = tmp_path / "ops" / "deploy"
    (deploy_dir / "nodes").mkdir(parents=True)
    (deploy_dir / "nodes" / "test.yaml").write_text(
        "nodes:\n  - name: n1\n    base_url: http://127.0.0.1:1\n"
        "    detach_url: http://127.0.0.1:2/d\n    attach_url: http://127.0.0.1:2/a\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc:
        load_config(
            {
                "DEPLOY_DIR": str(deploy_dir),
                "DEPLOY_IMAGE_REPO": "r/api",
                "DEPLOY_REDIS_URL": "redis://127.0.0.1:6379/0",
                "DEPLOY_TRANSPORT": "local",
            },
            env="test",
            image_tag=tag,
        )
    assert "pinnable" in str(exc.value) or "immutable" in str(exc.value)


def test_prod_refuses_the_local_transport(tmp_path):
    deploy_dir = tmp_path / "ops" / "deploy"
    (deploy_dir / "nodes").mkdir(parents=True)
    (deploy_dir / "nodes" / "prod.yaml").write_text(
        "nodes:\n  - name: n1\n    base_url: http://127.0.0.1:1\n"
        "    detach_url: http://127.0.0.1:2/d\n    attach_url: http://127.0.0.1:2/a\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc:
        load_config(
            {
                "DEPLOY_DIR": str(deploy_dir),
                "DEPLOY_IMAGE_REPO": "r/api",
                "DEPLOY_REDIS_URL": "redis://127.0.0.1:6379/0",
                "DEPLOY_TRANSPORT": "local",
            },
            env="prod",
            image_tag="v1",
        )
    assert "bastion" in str(exc.value)


def test_ssh_transport_requires_a_bastion(tmp_path):
    with pytest.raises(ConfigError):
        build_config(tmp_path, DEPLOY_TRANSPORT="ssh", DEPLOY_SSH_BASTION="")


def test_unknown_transport_is_rejected(tmp_path):
    with pytest.raises(ConfigError):
        build_config(tmp_path, DEPLOY_TRANSPORT="telnet")


def test_command_template_with_unknown_placeholder_fails_loudly(config):
    with pytest.raises(ConfigError) as exc:
        config.render("deploy --cluster {cluster}", node="app-test-01")
    assert "cluster" in str(exc.value)


def test_command_template_renders_node_and_tag(config):
    assert config.render("docker compose -f {node}/compose.yml up -d {tag}", node="app-test-01") == (
        "docker compose -f app-test-01/compose.yml up -d 2026.12.05-1"
    )


def test_nodes_file_without_nodes_is_rejected(tmp_path):
    deploy_dir = tmp_path / "ops" / "deploy"
    (deploy_dir / "nodes").mkdir(parents=True)
    (deploy_dir / "nodes" / "test.yaml").write_text("version: 1\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(
            {
                "DEPLOY_DIR": str(deploy_dir),
                "DEPLOY_IMAGE_REPO": "r/api",
                "DEPLOY_REDIS_URL": "redis://127.0.0.1:6379/0",
                "DEPLOY_TRANSPORT": "local",
            },
            env="test",
            image_tag="v1",
        )


def test_environment_specific_nodes_file_is_used(tmp_path):
    """A prod deployment must never read the test inventory."""
    config = build_config(tmp_path)
    assert config.nodes[0].name == "app-test-01"
    with pytest.raises(Exception):
        config.node("app-prod-01")
