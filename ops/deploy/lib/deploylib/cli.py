"""Command line entry point used by ``ops/deploy/deploy.sh`` and by CI.

    python -m deploylib.cli --env test --image-tag 2026.12.05-1 [--approved-by alice]

Exit codes
----------
0   deployment finished and the smoke test passed
1   deployment failed (rolled back when a container had already been replaced)
2   configuration error / pre-flight gate refused
3   another deployment holds ``deploy:lock:{env}``
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from .config import load_config
from .deploylog import DeployLog
from .errors import ConfigError
from .runner import run
from .transport import build_transport


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="deploy.sh",
        description="Rolling deployment for the member-space platform (detach, drain, migrate, health-gate, smoke).",
    )
    parser.add_argument("--env", required=True, help="test | staging | prod")
    parser.add_argument("--image-tag", required=True, help="immutable image tag to deploy")
    parser.add_argument("--approved-by", default=os.environ.get("DEPLOY_APPROVED_BY", ""),
                        help="GitHub Environments reviewer that approved a prod deployment")
    parser.add_argument("--state-dir", default=None, help="override ops/deploy/state (tests)")
    parser.add_argument("--log-dir", default=None, help="override ops/deploy/logs (tests)")
    parser.add_argument("--smoke-file", default=None, help="override ops/deploy/smoke.yaml")
    parser.add_argument("--nodes-file", default=None, help="override ops/deploy/nodes.yaml")
    parser.add_argument("--quiet", action="store_true", help="do not mirror the log to stderr")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    env = dict(os.environ)
    if args.state_dir:
        env["DEPLOY_STATE_DIR"] = args.state_dir
    if args.log_dir:
        env["DEPLOY_LOG_DIR"] = args.log_dir
    if args.smoke_file:
        env["DEPLOY_SMOKE_FILE"] = args.smoke_file
    if args.nodes_file:
        env["DEPLOY_NODES_FILE"] = args.nodes_file
    if args.approved_by:
        env["DEPLOY_APPROVED_BY"] = args.approved_by

    try:
        config = load_config(env, env=args.env, image_tag=args.image_tag)
    except ConfigError as exc:
        print(f"deploy: configuration error: {exc}", file=sys.stderr)
        return exc.exit_code

    log_path = Path(config.log_dir) / f"deploy-{config.env}-{time.strftime('%Y%m%dT%H%M%S')}.log"
    log = DeployLog(log_path, echo=not args.quiet)
    log(f"deploy: log file {log_path}")
    transport = build_transport(config)
    code = run(config, transport=transport, log_path=log_path)
    log(f"deploy: exit {code}")
    return code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
