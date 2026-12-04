"""Notification payload, secret handling and the local transport."""

from __future__ import annotations

import types

import pytest

from deploylib import notify
from deploylib.transport import LocalTransport, redact, scrub_env


class _Cfg:
    def __init__(self, **kwargs):
        self.env = "test"
        self.image_tag = "2026.12.05-1"
        self.notify_webhook = ""
        self.notify_sink = ""
        for key, value in kwargs.items():
            setattr(self, key, value)


def test_payload_contains_only_env_version_result_duration():
    payload = notify.build_payload(_Cfg(env="prod", image_tag="v7"), result="success", duration_seconds=41.6)
    assert tuple(payload) == notify.ALLOWED_FIELDS
    assert payload == {"env": "prod", "version": "v7", "result": "success", "duration": "42s"}


def test_payload_never_leaks_hosts_urls_or_tokens():
    cfg = _Cfg(env="prod", image_tag="v7?token=supersecret")
    payload = notify.build_payload(cfg, result="failed", duration_seconds=3)
    assert "supersecret" not in payload["version"]
    assert "http" not in payload["version"]


def test_rendered_text_is_short_and_labelled():
    text = notify.render_text({"env": "test", "version": "v2", "result": "success", "duration": "12s"})
    assert "环境=test" in text and "版本=v2" in text and "结果=success" in text and "耗时=12s" in text


def test_file_sink_delivery(tmp_path):
    sink = tmp_path / "notify" / "ops.log"
    cfg = _Cfg(notify_sink=str(sink))
    sent = notify.send(cfg, notify.build_payload(cfg, result="success", duration_seconds=9), log=lambda _m: None)
    assert sent is True
    body = sink.read_text(encoding="utf-8")
    assert body.count("\n") == 1
    assert "部署通知" in body


def test_missing_sink_is_not_an_error():
    cfg = _Cfg()
    assert notify.send(cfg, notify.build_payload(cfg, result="success", duration_seconds=1), log=lambda _m: None) is False


def test_webhook_failure_does_not_raise(tmp_path):
    cfg = _Cfg(notify_webhook="http://127.0.0.1:1/hook")
    sent = notify.send(cfg, notify.build_payload(cfg, result="failed", duration_seconds=1), log=lambda _m: None)
    assert sent is False


# -- transport --------------------------------------------------------------
def test_redact_strips_credentials_from_urls():
    assert redact("redis://deploy:hunter2@cache:6379/0") == "redis://deploy:***@cache:6379/0"


def test_redact_strips_token_assignments():
    assert "abc123" not in redact("--registry-token=abc123")
    assert "abc123" not in redact("?access_token: abc123")


def test_scrub_env_drops_secret_like_variables():
    cleaned = scrub_env({
        "PATH": "/usr/bin",
        "DEPLOY_REDIS_URL": "redis://cache",
        "DEPLOY_REGISTRY_AUTH": "user:pass",
        "GITHUB_TOKEN": "ghp_x",
        "LAB_DATABASE_URL": "postgresql://localhost/db",
    })
    assert "DEPLOY_REGISTRY_AUTH" not in cleaned
    assert "GITHUB_TOKEN" not in cleaned
    assert cleaned["DEPLOY_REDIS_URL"] == "redis://cache"
    assert cleaned["LAB_DATABASE_URL"] == "postgresql://localhost/db"


def test_local_transport_reports_exit_code_and_duration():
    transport = LocalTransport()
    ok = transport.run('python -c "print(1)"')
    bad = transport.run('python -c "import sys; sys.exit(7)"')
    assert ok.ok is True and "1" in ok.stdout
    assert bad.ok is False and bad.exit_code == 7
    assert ok.duration >= 0


def test_local_transport_keeps_the_command_in_the_result():
    result = LocalTransport().run('python -c "print(2)"')
    assert "python" in result.command


def test_ssh_transport_requires_bastion_and_host():
    from deploylib.transport import SshTransport
    from deploylib.errors import ConfigError

    with pytest.raises(ConfigError):
        SshTransport(bastion="", user="deploy", node_host="app-01")
    with pytest.raises(ConfigError):
        SshTransport(bastion="bastion", user="deploy", node_host="")


def test_ssh_argv_quotes_the_command_once():
    from deploylib.transport import SshTransport

    transport = SshTransport(bastion="bastion.internal", user="deploy", node_host="app-01.internal")
    argv = transport._argv("docker compose pull && docker compose up -d")
    assert "ssh" == argv[0]
    assert "app-01.internal" in argv[-4]
