"""Lab stand-in for the migration command the pipeline runs on one node.

In production ``DEPLOY_MIGRATE_CMD`` is
``docker run --rm --network internal -e DATABASE_URL "$IMAGE" alembic upgrade head``.
Here the same job is done in-process against the real PostgreSQL instance, and the
required machine-readable tail line ``revision=<rev>`` is printed for the runner.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="lab-migrate")
    parser.add_argument("--alembic-root", default=str(ROOT))
    parser.add_argument("revision", nargs="?", default="head")
    args = parser.parse_args(argv)

    url = os.environ.get("LAB_DATABASE_URL", "").strip()
    if not url:
        print("lab-migrate: LAB_DATABASE_URL is required", file=sys.stderr)
        return 2
    cfg = Config(str(Path(args.alembic_root) / "alembic.ini"))
    cfg.set_main_option("script_location", str(Path(args.alembic_root) / "migrations"))
    print(f"lab-migrate: alembic upgrade {args.revision}", flush=True)
    command.upgrade(cfg, args.revision)

    engine = create_engine(url, future=True)
    with engine.connect() as connection:
        current = MigrationContext.configure(connection).get_current_revision()
    engine.dispose()
    print(f"lab-migrate: current revision {current}", flush=True)
    print(f"revision={current}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
