"""The workflow file is part of the deliverable, so it is tested like code."""

from __future__ import annotations

import yaml

import pytest

from tests.support import REPO

WORKFLOW = REPO / ".github" / "workflows" / "deploy.yml"


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def triggers(workflow: dict) -> dict:
    return workflow.get(True) or workflow.get("on") or {}


def test_only_manual_dispatch(workflow):
    assert set(triggers(workflow)) == {"workflow_dispatch"}


def test_dispatch_inputs_are_env_and_image_tag(workflow):
    inputs = triggers(workflow)["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"env", "image_tag", "confirm_prod"}
    assert inputs["env"]["type"] == "choice"
    assert inputs["env"]["options"] == ["test", "staging", "prod"]
    assert inputs["image_tag"]["required"] is True


def test_one_deployment_per_environment_at_a_time(workflow):
    concurrency = workflow["concurrency"]
    assert "deploy-${{ inputs.env }}" in concurrency["group"]
    assert concurrency["cancel-in-progress"] is False


def test_prod_job_waits_behind_the_prod_environment(workflow):
    job = workflow["jobs"]["deploy-prod"]
    assert job["environment"]["name"] == "prod"
    assert job["if"] == "inputs.env == 'prod'"
    assert job["needs"] == "guard"


def test_lower_environments_use_their_own_environment(workflow):
    job = workflow["jobs"]["deploy"]
    assert job["environment"]["name"] == "${{ inputs.env }}"
    assert job["if"] == "inputs.env != 'prod'"


def test_guard_job_runs_before_any_deployment(workflow):
    guard = workflow["jobs"]["guard"]
    assert workflow["jobs"]["deploy"]["needs"] == "guard"
    steps = yaml.safe_dump(guard)
    assert "DEPLOY-PROD" in steps
    assert "latest" in steps


def test_deployment_steps_call_the_script(workflow):
    for name in ("deploy", "deploy-prod"):
        dumped = yaml.safe_dump(workflow["jobs"][name])
        assert "ops/deploy/deploy.sh" in dumped


def test_no_secret_is_used_as_a_plain_environment_literal(workflow):
    raw = WORKFLOW.read_text(encoding="utf-8")
    assert "secrets.DEPLOY_REDIS_URL" in raw
    assert "secrets.DEPLOY_REGISTRY_AUTH" in raw
    assert "password" not in raw.lower()


def test_permissions_are_read_only(workflow):
    assert workflow["permissions"] == {"contents": "read"}


def test_artifacts_capture_state_and_logs(workflow):
    dumped = yaml.safe_dump(workflow["jobs"])
    assert "ops/deploy/state/*.json" in dumped
    assert "ops/deploy/logs/*.log" in dumped


def test_deliverable_files_exist():
    assert (REPO / "ops" / "deploy" / "deploy.sh").read_text(encoding="utf-8").startswith("#!/usr/bin/env bash")
    assert (REPO / "ops" / "deploy" / "state" / "README.md").exists()
    assert (REPO / "ops" / "deploy" / "smoke.yaml").exists()
