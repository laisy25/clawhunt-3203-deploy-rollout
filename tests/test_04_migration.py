"""Migration gate: backup before DDL, forward-compatible revisions only."""

from __future__ import annotations

import pytest

from deploylib import migrate
from deploylib.errors import ConfigError, StepFailed

from tests.support import FakeTransport, REPO, build_config


def test_repository_migration_tree_has_a_single_reversible_head():
    head, reversible, notes = migrate.inspect_migration_tree(REPO / "migrations")
    assert head.rev == "0002"
    assert reversible is True
    assert notes == []


def test_destructive_upgrade_is_refused_even_when_the_downgrade_is_real(tmp_path):
    """Only-add rule: dropping or narrowing something in upgrade() is refused."""
    config = build_config(tmp_path, DEPLOY_ALEMBIC_DIR=str(tmp_path / "migrations"))
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    (versions / "0005_narrow.py").write_text(
        "revision = '0005'\ndown_revision = None\n\n"
        "def upgrade():\n    op.drop_column('member_account', 'tier')\n    op.alter_column('member_account', 'status')\n\n"
        "def downgrade():\n    op.add_column('member_account', sa.Column('tier', sa.String(32)))\n",
        encoding="utf-8",
    )
    transport = FakeTransport(stdout="revision=0005\n")
    with pytest.raises(StepFailed) as exc:
        migrate.run_migration(config, transport, config.nodes[0], log=lambda _msg: None)
    assert "additive only" in str(exc.value)
    assert "drop_column" in str(exc.value)
    assert transport.commands == [], "no backup and no DDL for a destructive migration"


def test_raw_sql_drop_is_detected(tmp_path):
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / "0001_raw.py").write_text(
        "revision = '0001'\ndown_revision = None\n\n"
        "def upgrade():\n    op.execute('ALTER TABLE member_account DROP COLUMN tier')\n\n"
        "def downgrade():\n    op.add_column('member_account', sa.Column('tier', sa.String(32)))\n",
        encoding="utf-8",
    )
    head, reversible, notes = migrate.inspect_migration_tree(tmp_path / "migrations")
    assert head.rev == "0001"
    assert reversible is True
    assert any("raw DDL DROP COLUMN" in note for note in notes)


def test_additive_repository_tree_is_accepted():
    head, reversible, notes = migrate.inspect_migration_tree(REPO / "migrations")
    assert not any("destructive" in note for note in notes)


def test_repository_tree_does_not_trip_the_downgrade_gate():
    """downgrade() legitimately drops what upgrade() created: it must not be flagged."""
    revisions = migrate.load_revisions(REPO / "migrations")
    for revision in revisions.values():
        assert revision.reversible is True


def test_irreversible_head_is_detected(tmp_path):
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / "0001_init.py").write_text(
        "revision = '0001'\ndown_revision = None\n\n"
        "def upgrade():\n    op.create_table('t')\n\n"
        "def downgrade():\n    op.drop_table('t')\n",
        encoding="utf-8",
    )
    (versions / "0002_drop.py").write_text(
        "revision = '0002'\ndown_revision = '0001'\n\n"
        "def upgrade():\n    op.drop_column('t', 'c')\n\n"
        "def downgrade():\n    pass\n",
        encoding="utf-8",
    )
    head, reversible, notes = migrate.inspect_migration_tree(tmp_path / "migrations")
    assert head.rev == "0002"
    assert reversible is False
    assert any("0002" in note for note in notes)


def test_two_heads_are_rejected(tmp_path):
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    for rev, down in (("0001", "None"), ("0002", "None")):
        (versions / f"{rev}.py").write_text(
            f"revision = '{rev}'\ndown_revision = {down}\n\n"
            "def upgrade():\n    op.create_table('t')\n\n"
            "def downgrade():\n    op.drop_table('t')\n",
            encoding="utf-8",
        )
    with pytest.raises(ConfigError) as exc:
        migrate.inspect_migration_tree(tmp_path / "migrations")
    assert "exactly one head" in str(exc.value)


def test_parse_revision_reads_the_contract_line():
    assert migrate.parse_revision("noise\nrevision=0002\nmore noise\n") == "0002"


def test_parse_revision_requires_the_contract_line():
    with pytest.raises(StepFailed):
        migrate.parse_revision("alembic upgrade head finished")


def test_revision_mismatch_is_fatal():
    head = migrate.Revision(rev="0002", down=("0001",), path=REPO / "migrations" / "versions" / "x.py", reversible=True)
    migrate.verify_expected_revision("0002", head)
    with pytest.raises(StepFailed) as exc:
        migrate.verify_expected_revision("0001", head)
    assert "disagree" in str(exc.value)


def test_backup_runs_before_the_migration(tmp_path):
    config = build_config(tmp_path)
    transport = FakeTransport()
    result = migrate.run_migration(config, transport, config.nodes[0], log=lambda _msg: None)
    assert result["revision"] == "0002"
    assert len(transport.commands) == 2
    assert transport.commands[0].startswith("backup")
    assert transport.commands[1].startswith("migrate")


def test_failed_backup_aborts_before_any_migration(tmp_path):
    config = build_config(tmp_path)
    transport = FakeTransport(fail_on="backup")
    with pytest.raises(StepFailed) as exc:
        migrate.run_migration(config, transport, config.nodes[0], log=lambda _msg: None)
    assert exc.value.step == "backup"
    assert transport.commands == ["backup --env test"]


def test_migration_command_failure_is_reported(tmp_path):
    config = build_config(tmp_path)
    transport = FakeTransport(fail_on="migrate")
    with pytest.raises(StepFailed) as exc:
        migrate.run_migration(config, transport, config.nodes[0], log=lambda _msg: None)
    assert exc.value.step == "migrate"


def test_irreversible_head_blocks_the_deployment(tmp_path):
    config = build_config(tmp_path, DEPLOY_ALEMBIC_DIR=str(tmp_path / "migrations"))
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    (versions / "0009_drop.py").write_text(
        "revision = '0009'\ndown_revision = None\n\n"
        "def upgrade():\n    op.drop_column('t', 'c')\n\n"
        "def downgrade():\n    pass\n",
        encoding="utf-8",
    )
    transport = FakeTransport()
    with pytest.raises(StepFailed) as exc:
        migrate.run_migration(config, transport, config.nodes[0], log=lambda _msg: None)
    assert "not reversible" in str(exc.value)
    assert transport.commands == [], "no backup and no DDL when the revision cannot be undone"


def test_irreversible_head_can_be_forced_explicitly(tmp_path):
    from deploylib.config import load_config

    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    (versions / "0009_drop.py").write_text(
        "revision = '0009'\ndown_revision = None\n\n"
        "def upgrade():\n    op.drop_column('t', 'c')\n\n"
        "def downgrade():\n    pass\n",
        encoding="utf-8",
    )
    deploy_dir = tmp_path / "ops" / "deploy"
    (deploy_dir / "nodes").mkdir(parents=True)
    (deploy_dir / "nodes" / "test.yaml").write_text(
        "nodes:\n  - name: n1\n    base_url: http://127.0.0.1:1\n"
        "    detach_url: http://127.0.0.1:2/d\n    attach_url: http://127.0.0.1:2/a\n",
        encoding="utf-8",
    )
    config = load_config(
        {
            "DEPLOY_DIR": str(deploy_dir),
            "DEPLOY_IMAGE_REPO": "r/api",
            "DEPLOY_REDIS_URL": "redis://127.0.0.1:6379/0",
            "DEPLOY_TRANSPORT": "local",
            "DEPLOY_BACKUP_CMD": "backup",
            "DEPLOY_MIGRATE_CMD": "migrate",
            "DEPLOY_RESTART_CMD": "restart {node} {tag}",
            "DEPLOY_ALEMBIC_DIR": str(tmp_path / "migrations"),
            "DEPLOY_ALLOW_IRREVERSIBLE": "1",
        },
        env="test",
        image_tag="v2",
    )
    result = migrate.run_migration(config, FakeTransport(stdout="revision=0009\n"), config.nodes[0],
                                   log=lambda _msg: None)
    assert result["reversible"] is False
