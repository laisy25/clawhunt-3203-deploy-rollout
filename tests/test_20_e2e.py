"""End-to-end scenario: two real nodes, real PostgreSQL, real load, real rollback.

Requires ``LAB_DATABASE_URL`` (a scratch database) and ``LAB_PG_BIN`` (directory with
``pg_dump``).  Both are set by ``lab/run_scenario.py``'s caller; when they are
missing the test is skipped instead of failing, because the unit suite stands on
its own.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from tests.support import REPO

pytestmark = pytest.mark.e2e

EVIDENCE = REPO / "evidence"


@pytest.fixture(scope="module")
def scenario_env() -> dict:
    env = dict(os.environ)
    if not env.get("LAB_DATABASE_URL") or not env.get("LAB_PG_BIN"):
        pytest.skip("LAB_DATABASE_URL / LAB_PG_BIN not set: skipping the end-to-end scenario")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def test_three_scenarios_pass_end_to_end(scenario_env):
    proc = subprocess.run(
        [sys.executable, str(REPO / "lab" / "run_scenario.py")],
        cwd=str(REPO), env=scenario_env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=900,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode == 0, output[-4000:]
    assert "all scenarios passed" in output
    for name in ("rolling-deploy-test.log", "health-fail-rollback.log", "prod-approval-gate.log"):
        path = EVIDENCE / name
        assert path.exists(), f"missing evidence {name}"
        text = path.read_text(encoding="utf-8")
        assert "RESULT: PASS" in text
        # the pipeline log legitimately contains [FAIL] gate lines (that is the point of
        # the prod-gate scenario), so only the assertion block must be all green
        assertions = text.split("--- assertions ---")[-1]
        assert "[FAIL]" not in assertions, assertions[-1000:]


def test_rolling_evidence_shows_zero_5xx_and_a_lock_refusal():
    text = (EVIDENCE / "rolling-deploy-test.log").read_text(encoding="utf-8")
    assert "5xx=0" in text
    assert "connection_errors=0" in text
    assert "second deployment exit code: 3" in text
    assert "held by ops-lab" in text
    assert "both nodes now run v2" in text


def test_rollback_evidence_shows_recovery_to_the_previous_tag():
    text = (EVIDENCE / "health-fail-rollback.log").read_text(encoding="utf-8")
    assert "readyz FAILED (503)" in text
    assert "rollback: restoring 2 node(s) to v2" in text
    assert "both nodes restored to v2" in text
    assert '"last_result": "rolled_back"' in text
