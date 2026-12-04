"""`ops/deploy/state/{env}.json`: format, atomic write, rollback target."""

from __future__ import annotations

import json

import pytest

from deploylib import state as state_mod
from deploylib.errors import ConfigError
from deploylib.state import DeployState, new_state_for, previous_tag_of, read_state, summarize, write_state


def test_roundtrip_preserves_every_field(tmp_path):
    path = tmp_path / "state" / "test.json"
    original = DeployState(
        env="test",
        previous_tag="v1",
        current_tag="v2",
        alembic_revision="0002",
        migration_reversible=True,
        triggered_by="ops-zhang",
        triggered_at="2026-12-05T00:10:00+0800",
        deploy_id="abc123",
        fence=7,
        last_result="success",
        duration_seconds=42.5,
        smoke={"passed": 5, "total": 5},
    )
    write_state(path, original)
    loaded = read_state(path)
    assert loaded == original


def test_write_is_atomic_and_leaves_no_temp_files(tmp_path):
    path = tmp_path / "test.json"
    write_state(path, DeployState(env="test", current_tag="v1"))
    write_state(path, DeployState(env="test", current_tag="v2", last_result="success"))
    leftovers = [p.name for p in path.parent.iterdir() if p.name != "test.json"]
    assert leftovers == []
    assert json.loads(path.read_text(encoding="utf-8"))["current_tag"] == "v2"


def test_missing_state_returns_none(tmp_path):
    assert read_state(tmp_path / "absent.json") is None


def test_invalid_result_is_rejected(tmp_path):
    with pytest.raises(ConfigError):
        write_state(tmp_path / "test.json", DeployState(env="test", last_result="maybe"))


def test_corrupt_state_file_is_reported(tmp_path):
    path = tmp_path / "test.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        read_state(path)


def test_state_missing_env_is_reported(tmp_path):
    path = tmp_path / "test.json"
    path.write_text('{"current_tag": "v1"}', encoding="utf-8")
    with pytest.raises(ConfigError):
        read_state(path)


def test_previous_tag_is_the_current_tag_of_the_previous_record():
    previous = DeployState(env="test", previous_tag="v0", current_tag="v1")
    assert previous_tag_of(previous) == "v1"
    assert previous_tag_of(None) == ""


def test_new_state_keeps_the_rollback_target():
    previous = DeployState(env="test", previous_tag="v0", current_tag="v1")
    fresh = new_state_for(
        env="test", image_tag="v2", triggered_by="ops-zhang", previous=previous,
        alembic_revision="0002", migration_reversible=True, deploy_id="d1", fence=3,
    )
    assert fresh.previous_tag == "v1"
    assert fresh.current_tag == "v2"
    assert fresh.last_result == "in_progress"
    assert fresh.fence == 3
    assert fresh.triggered_at  # timestamp always present


def test_summary_contains_the_fields_an_operator_needs():
    text = summarize(DeployState(env="prod", previous_tag="v1", current_tag="v2", alembic_revision="0002",
                                 triggered_by="ops-zhang"))
    for fragment in ("env=prod", "v1 -> v2", "revision=0002", "by=ops-zhang"):
        assert fragment in text


def test_repository_test_state_file_is_valid(repo_path):
    """The committed test state file must satisfy the documented format."""
    path = repo_path / "ops" / "deploy" / "state" / "test.json"
    if not path.exists():
        pytest.skip("no committed state file yet")
    loaded = read_state(path)
    assert loaded.env == "test"
    assert loaded.last_result in state_mod.RESULTS
    assert loaded.current_tag
