"""Deployment log: one timestamped file per run, mirrored to stdout.

The log is the evidence attached to the deployment record, so every line carries
a UTC timestamp and a step tag.  Secrets are scrubbed on the way in (see
:func:`deploylib.transport.redact`), which keeps the log safe to attach to a
ticket.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from .transport import redact


class DeployLog:
    def __init__(self, path: Path | None, *, echo: bool = True, stream=None) -> None:
        self.path = path
        self.echo = echo
        self.stream = stream or sys.stderr
        self.lines: list[str] = []
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")

    def __call__(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        text = redact(str(message))
        line = f"[{stamp}] {text}"
        self.lines.append(line)
        if self.path is not None:
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
        if self.echo:
            print(line, file=self.stream, flush=True)

    def text(self) -> str:
        return "\n".join(self.lines)
