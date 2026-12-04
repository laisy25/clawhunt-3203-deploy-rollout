"""Lab stand-in for the pre-migration manual backup.

In production ``DEPLOY_BACKUP_CMD`` triggers the managed backup job
(``pg_dump -Fc`` to object storage, or the cloud provider's snapshot API).  Here it
is a real ``pg_dump`` custom-format dump of the real database, written to a file
whose size is printed so the deployment log carries proof that a backup exists.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lab-backup")
    parser.add_argument("--out-dir", default=os.environ.get("LAB_BACKUP_DIR", "lab/backups"))
    args = parser.parse_args(argv)

    pg_bin = Path(os.environ.get("LAB_PG_BIN", ""))
    pg_dump = pg_bin / "pg_dump.exe" if os.name == "nt" else pg_bin / "pg_dump"
    if not pg_dump.exists():
        print(f"lab-backup: pg_dump not found at {pg_dump}", file=sys.stderr)
        return 3
    dsn = os.environ.get("LAB_DATABASE_URL", "")
    # LAB_DATABASE_URL looks like postgresql+psycopg://user@host:port/db
    stripped = dsn.replace("postgresql+psycopg://", "postgresql://")
    from urllib.parse import urlsplit

    parts = urlsplit(stripped)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"member-space-{time.strftime('%Y%m%dT%H%M%S')}.dump"
    cmd = [
        str(pg_dump),
        "-h", parts.hostname or "127.0.0.1",
        "-p", str(parts.port or 5432),
        "-U", (parts.username or "postgres"),
        "-Fc",
        "-f", str(target),
        (parts.path or "/postgres").lstrip("/"),
    ]
    print(f"lab-backup: {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        print(f"lab-backup: pg_dump failed rc={proc.returncode}", file=sys.stderr)
        print(proc.stderr[-2000:], file=sys.stderr)
        return proc.returncode
    size = target.stat().st_size if target.exists() else 0
    print(f"lab-backup: wrote {target} ({size} bytes)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
