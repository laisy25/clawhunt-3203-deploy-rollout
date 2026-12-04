"""Ops-group notification.

The message sent to the operations group is deliberately tiny and *closed*: only
``env``, ``version``, ``result`` and ``duration`` are allowed, because a
deployment notification is a broadcast that often ends up on a phone lock screen
and in an unprivileged chat.  No host name, no URL, no token, no log excerpt.

``build_payload`` is the single place that decides what may leave the runner, and
``redact`` is applied as a second line of defence.
"""

from __future__ import annotations

from .transport import redact

ALLOWED_FIELDS = ("env", "version", "result", "duration")

_FIELD_ORDER = {
    "env": "环境",
    "version": "版本",
    "result": "结果",
    "duration": "耗时",
}


def build_payload(config, *, result: str, duration_seconds: float) -> dict:
    payload = {
        "env": config.env,
        "version": config.image_tag,
        "result": result,
        "duration": f"{duration_seconds:.0f}s",
    }
    # Belt and braces: a tag or env value that somehow contains a secret or a URL
    # must not leak into the broadcast.
    cleaned = {k: redact(str(v)) for k, v in payload.items()}
    assert tuple(cleaned) == ALLOWED_FIELDS
    return cleaned


def render_text(payload: dict) -> str:
    parts = [f"{_FIELD_ORDER[k]}={payload[k]}" for k in ALLOWED_FIELDS if k in payload]
    return "部署通知 | " + " | ".join(parts)


def send(config, payload: dict, *, log) -> bool:
    """Deliver to a webhook, or to a file sink when no webhook is configured."""
    from . import probes

    text = render_text(payload)
    log(f"notify: {text}")
    if config.notify_webhook:
        res = probes.notify(config.notify_webhook, {"msgtype": "text", "text": {"content": text}})
        log(f"notify: webhook -> {res.status} ({'ok' if res.ok else 'FAILED'})")
        if not res.ok:
            # A notification failure must not turn a successful deployment into a
            # failed one; it is logged and the exit code stays unaffected.
            return False
        return True
    if config.notify_sink:
        from pathlib import Path

        path = Path(config.notify_sink)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(text + "\n")
        log(f"notify: appended to {path}")
        return True
    log("notify: no DEPLOY_NOTIFY_WEBHOOK / DEPLOY_NOTIFY_SINK configured, skipping")
    return False
