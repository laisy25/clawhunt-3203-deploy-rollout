"""End-to-end local verification of the deployment pipeline.

Runs the *unmodified* pipeline (``python -m deploylib.cli``) three times against
real infrastructure available on this machine:

* real PostgreSQL 16 (migrations, backup via ``pg_dump``);
* a real RESP server (cross-process ``deploy:lock:{env}`` contention);
* a real docker registry v2 endpoint (image-tag gate);
* a real HTTP load balancer with detach/attach (drain semantics);
* two real application processes that are really killed and restarted.

Scenarios
---------
1. ``rolling``      -- test env, 2 nodes, v1 -> v2, continuous load, second
                       deployment attempted while the lock is held.  Covers
                       acceptance criteria 1 and 2.
2. ``health-fail``  -- deploy the deliberately broken tag v3: node 2 fails
                       ``/readyz``, the rollout stops and rolls both nodes back to
                       v2.  Covers acceptance criterion 3.
3. ``prod-gate``    -- prod without an approval: refused before any step, plus a
                       static report of the workflow approval gate.  Covers the
                       scripted half of acceptance criterion 4.

Evidence is written to ``evidence/*.log``; the script exits non-zero if any
assertion fails, so it can be used as a test.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "ops" / "deploy" / "lib"))

from infra import LoadBalancer, RegistryServer, RespServer, free_port, wait_port  # noqa: E402
from load import LoadRunner, render as render_load  # noqa: E402

EVIDENCE = REPO / "evidence"
IMAGE_REPO = "member-space/api"
TAGS = {"v1", "v2"}
BROKEN_TAG = "v3"
LAB_TOKEN = "lab-bearer-token"


class ScenarioError(RuntimeError):
    pass


def log(message: str) -> None:
    print(f"[scenario] {message}", flush=True)


def http_json(url: str, timeout: float = 5.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def node_tag(port: int) -> str:
    try:
        return http_json(f"http://127.0.0.1:{port}/admin/version").get("tag", "?")
    except Exception as exc:  # noqa: BLE001
        return f"unreachable ({exc})"


def reset_database(db_url: str, dbname: str) -> None:
    import psycopg

    admin_dsn = db_url.replace("postgresql+psycopg://", "postgresql://").rsplit("/", 1)[0] + "/postgres"
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')
            cur.execute(f'CREATE DATABASE "{dbname}"')


class Lab:
    def __init__(self, *, db_url: str, pg_bin: str, keep: bool = False) -> None:
        self.db_url = db_url
        self.pg_bin = pg_bin
        self.keep = keep
        self.run_dir = REPO / "lab" / f".run-{os.getpid()}-{int(time.time() * 1000)}"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.flags_dir = self.run_dir / "flags"
        self.backup_dir = self.run_dir / "backups"
        self.logs_dir = self.run_dir / "logs"
        for path in (self.flags_dir, self.backup_dir, self.logs_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.ports = {}
        cursor = 21000
        for name in ("redis", "lb", "registry", "node1", "node2"):
            port = free_port(low=cursor, high=21999)
            self.ports[name] = port
            cursor = port + 1
        self.node_names = ("app-test-01", "app-test-02")
        self.lab_json = self.run_dir / "lab.json"
        self.nodes_yaml = self.run_dir / "nodes-test.yaml"
        self.state_dir = REPO / "ops" / "deploy" / "state"
        self.state_file = self.state_dir / "test.json"
        self.redis: RespServer | None = None
        self.registry: RegistryServer | None = None
        self.lb: LoadBalancer | None = None

    # -- lifecycle -------------------------------------------------------
    def write_config(self) -> None:
        payload = {
            "run_dir": str(self.run_dir),
            "redis_port": self.ports["redis"],
            "db_url": self.db_url,
            "flags_dir": str(self.flags_dir),
            "nodes": [
                {"name": self.node_names[0], "port": self.ports["node1"]},
                {"name": self.node_names[1], "port": self.ports["node2"]},
            ],
        }
        self.lab_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        lb = f"http://127.0.0.1:{self.ports['lb']}"
        lines = ["version: 1", "name: test", "nodes:"]
        for index, name in enumerate(self.node_names):
            port = self.ports["node1"] if index == 0 else self.ports["node2"]
            lines += [
                f"  - name: {name}",
                f"    host: 127.0.0.1",
                f"    base_url: http://127.0.0.1:{port}",
                f"    detach_url: {lb}/admin/nodes/{name}/detach",
                f"    attach_url: {lb}/admin/nodes/{name}/attach",
            ]
        self.nodes_yaml.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def start(self) -> "Lab":
        self.write_config()
        self.redis = RespServer(port=self.ports["redis"]).start()
        self.registry = RegistryServer(tags={IMAGE_REPO: TAGS | {BROKEN_TAG}}, token=LAB_TOKEN,
                                       port=self.ports["registry"]).start()
        self.lb = LoadBalancer(
            {self.node_names[0]: ("127.0.0.1", self.ports["node1"]),
             self.node_names[1]: ("127.0.0.1", self.ports["node2"])},
            port=self.ports["lb"],
        ).start()
        for name in self.node_names:
            self.node_ctl("start", node=name, tag="v1")
        for name, port in zip(self.node_names, (self.ports["node1"], self.ports["node2"])):
            if not wait_port("127.0.0.1", port, timeout=25):
                raise ScenarioError(f"node {name} did not start")
        log(f"lab up: redis={self.ports['redis']} lb={self.ports['lb']} registry={self.ports['registry']} "
            f"nodes={self.ports['node1']},{self.ports['node2']}")
        return self

    def node_ctl(self, action: str, *, node: str = "", tag: str = "") -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(HERE / "node_ctl.py"), action, "--lab", str(self.lab_json)]
        if node:
            cmd += ["--node", node]
        if tag:
            cmd += ["--tag", tag]
        return subprocess.run(cmd, cwd=str(REPO), capture_output=True, text=True, encoding="utf-8", errors="replace")

    def stop(self) -> None:
        try:
            self.node_ctl("stop-all")
        except Exception:  # noqa: BLE001
            pass
        for server in (self.lb, self.registry, self.redis):
            if server is not None:
                try:
                    server.stop()
                except Exception:  # noqa: BLE001
                    pass
        if not self.keep:
            shutil.rmtree(self.run_dir, ignore_errors=True)

    # -- pipeline env ----------------------------------------------------
    def deploy_env(self, *, env: str = "test", extra: dict | None = None) -> dict:
        env_vars = dict(os.environ)
        py = sys.executable
        env_vars.update({
            "DEPLOY_DIR": str(REPO / "ops" / "deploy"),
            "DEPLOY_IMAGE_REPO": IMAGE_REPO,
            "DEPLOY_REGISTRY": f"http://127.0.0.1:{self.ports['registry']}",
            "DEPLOY_REGISTRY_AUTH": LAB_TOKEN,
            "DEPLOY_REDIS_URL": f"redis://127.0.0.1:{self.ports['redis']}/0",
            "DEPLOY_TRANSPORT": "local",
            "DEPLOY_NODES_FILE": str(self.nodes_yaml),
            "DEPLOY_STATE_DIR": str(self.state_dir),
            "DEPLOY_SMOKE_FILE": str(REPO / "ops" / "deploy" / "smoke.yaml"),
            "DEPLOY_LOG_DIR": str(self.logs_dir),
            "DEPLOY_NOTIFY_SINK": str(self.run_dir / "notify.log"),
            "DEPLOY_BACKUP_CMD": f'"{py}" "{HERE / "backup.py"}"',
            "DEPLOY_MIGRATE_CMD": f'"{py}" "{HERE / "migrate.py"}"',
            "DEPLOY_RESTART_CMD": f'"{py}" "{HERE / "node_ctl.py"}" restart --node {{node}} --tag {{tag}} '
                                  f'--lab "{self.lab_json}"',
            "DEPLOY_DRAIN_SECONDS": "2",
            "DEPLOY_HEALTH_INTERVAL": "0.2",
            "DEPLOY_HEALTH_TIMEOUT": "3",
            "DEPLOY_HEALTH_STREAK": "3",
            "DEPLOY_TRIGGERED_BY": "ops-lab",
            "LAB_DATABASE_URL": self.db_url,
            "LAB_PG_BIN": self.pg_bin,
            "LAB_BACKUP_DIR": str(self.backup_dir),
            "PYTHONPATH": str(REPO / "ops" / "deploy" / "lib") + os.pathsep + os.environ.get("PYTHONPATH", ""),
            "PYTHONIOENCODING": "utf-8",
        })
        if extra:
            env_vars.update(extra)
        return env_vars

    def deploy_cmd(self, tag: str, *, env: str = "test", approved_by: str = "") -> list[str]:
        cmd = [sys.executable, "-m", "deploylib.cli", "--env", env, "--image-tag", tag]
        if approved_by:
            cmd += ["--approved-by", approved_by]
        return cmd


def write_evidence(name: str, text: str) -> Path:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    path = EVIDENCE / name
    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8", newline="\n")
    log(f"evidence written: {path.name} ({len(text)} chars)")
    return path


def scenario_rolling(lab: Lab) -> str:
    log("scenario 1: 2-node rolling deploy v1 -> v2 with continuous load (AC1, AC2)")
    load = LoadRunner(f"http://127.0.0.1:{lab.ports['lb']}", workers=8).start()
    time.sleep(1.0)

    env_vars = lab.deploy_env()
    started = time.time()
    proc = subprocess.Popen(lab.deploy_cmd("v2"), cwd=str(REPO), env=env_vars,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    lock_env = lab.deploy_env()
    lock_holder_seen = False
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            check = subprocess.run(
                [sys.executable, "-c",
                 "import redis,os,sys;c=redis.Redis.from_url(os.environ['DEPLOY_REDIS_URL'],decode_responses=True);"
                 "print(c.get('deploy:lock:test') or '')"],
                env=lock_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
            if check.stdout.strip() and check.stdout.strip() != "None":
                lock_holder_seen = True
                break
        except subprocess.SubprocessError:
            pass
        time.sleep(0.1)

    second = subprocess.run(lab.deploy_cmd("v2"), cwd=str(REPO), env=env_vars,
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    out, _ = proc.communicate(timeout=300)
    load_stats = load.stop()
    load_stats["workers"] = 8
    duration = time.time() - started

    versions = {name: node_tag(port) for name, port in zip(lab.node_names, (lab.ports["node1"], lab.ports["node2"]))}
    state = json.loads(lab.state_file.read_text(encoding="utf-8")) if lab.state_file.exists() else {}

    assertions = [
        ("deploy first run exit code 0", proc.returncode == 0, f"exit={proc.returncode}"),
        ("lock was observed while deploying", lock_holder_seen, "deploy:lock:test present"),
        ("second deployment refused with exit 3", second.returncode == 3, f"exit={second.returncode}"),
        ("refusal names the lock holder",
         "already running" in (second.stdout + second.stderr) and "held by ops-lab" in (second.stdout + second.stderr),
         "message contains holder"),
        ("both nodes now run v2", all(v == "v2" for v in versions.values()), str(versions)),
        ("load test saw 0 x 5xx", load_stats["s5xx"] == 0, f"5xx={load_stats['s5xx']}"),
        ("load test saw 0 connection errors", load_stats["connection_errors"] == 0,
         f"errors={load_stats['connection_errors']}"),
        ("load test actually ran", load_stats["total_requests"] >= 300, f"total={load_stats['total_requests']}"),
        ("state file records success", state.get("last_result") == "success", str(state.get("last_result"))),
        ("state file records previous tag v1", state.get("previous_tag") == "v1", str(state.get("previous_tag"))),
        ("state file records alembic revision", state.get("alembic_revision") == "0002",
         str(state.get("alembic_revision"))),
        ("smoke passed 5/5", state.get("smoke", {}).get("passed") == 5, str(state.get("smoke"))),
    ]

    lines = [
        "=== AC1: test 环境 2 节点滚动部署（v1 -> v2），期间 8 并发持续压测 ===",
        f"starter: {time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(started))}  duration={duration:.1f}s",
        "",
        "--- pipeline log (python -m deploylib.cli --env test --image-tag v2) ---",
        out.strip(),
        "",
        "--- continuous load through the load balancer (8 workers, keep-alive) ---",
        render_load(load_stats),
        "",
        "--- node versions after the rollout (/admin/version) ---",
        *[f"{name}: tag={tag}" for name, tag in versions.items()],
        "",
        "--- ops/deploy/state/test.json ---",
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        "",
        "=== AC2: 部署锁存在时第二次部署立即退出并提示持有者 ===",
        f"second deployment exit code: {second.returncode} (3 = lock held)",
        "second deployment output:",
        (second.stdout + second.stderr).strip(),
        "",
        "--- assertions ---",
        *[f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}" for name, ok, detail in assertions],
        "",
        "RESULT: " + ("PASS" if all(ok for _, ok, _ in assertions) else "FAIL"),
    ]
    text = "\n".join(lines)
    write_evidence("rolling-deploy-test.log", text)
    failures = [name for name, ok, _ in assertions if not ok]
    if failures:
        raise ScenarioError("rolling scenario failed: " + "; ".join(failures))
    return text


def scenario_health_fail(lab: Lab) -> str:
    log("scenario 2: broken tag v3 fails /readyz on node 2 -> stop + automatic rollback (AC3)")
    flag = lab.flags_dir / f"fail-readyz-{lab.node_names[1]}"
    flag.write_text(BROKEN_TAG, encoding="utf-8")
    try:
        proc = subprocess.run(lab.deploy_cmd(BROKEN_TAG), cwd=str(REPO), env=lab.deploy_env(),
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    finally:
        flag.unlink(missing_ok=True)
    out = proc.stdout + proc.stderr
    versions = {name: node_tag(port) for name, port in zip(lab.node_names, (lab.ports["node1"], lab.ports["node2"]))}
    state = json.loads(lab.state_file.read_text(encoding="utf-8"))
    lb_status = http_json(f"http://127.0.0.1:{lab.ports['lb']}/admin/status")

    assertions = [
        ("deployment exit code is 1", proc.returncode == 1, f"exit={proc.returncode}"),
        ("readyz failure was detected", "readyz FAILED" in out, "health probe lines present"),
        ("rollout stopped before the smoke test", "step 5/5" not in out, "no smoke step in the log"),
        ("rollback ran", "rollback:" in out and "restoring" in out, "rollback section present"),
        ("both nodes restored to v2", all(v == "v2" for v in versions.values()), str(versions)),
        ("both nodes attached back to the LB", sorted(lb_status.get("active", [])) == sorted(lab.node_names),
         str(lb_status.get("active"))),
        ("state marked rolled_back", state.get("last_result") == "rolled_back", str(state.get("last_result"))),
        ("state records the rollback target", state.get("rolled_back_to") == "v2", str(state.get("rolled_back_to"))),
        ("current tag is back to v2", state.get("current_tag") == "v2", str(state.get("current_tag"))),
        ("failure step recorded in state", "rollout" in (state.get("last_error") or ""), str(state.get("last_error"))),
    ]
    lines = [
        "=== AC3: 故意让健康检查失败（新镜像 v3 的 /readyz 在 app-test-02 上返回 503）===",
        f"starter: {time.strftime('%Y-%m-%dT%H:%M:%S%z')}",
        "injection: lab/flags/fail-readyz-app-test-02 contains the tag v3; the node answers /readyz 503 only for that tag",
        "",
        "--- pipeline log (python -m deploylib.cli --env test --image-tag v3) ---",
        out.strip(),
        "",
        "--- node versions after the rollback ---",
        *[f"{name}: tag={tag}" for name, tag in versions.items()],
        f"--- load balancer pool: {lb_status.get('active')}",
        "",
        "--- ops/deploy/state/test.json ---",
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        "",
        "--- assertions ---",
        *[f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}" for name, ok, detail in assertions],
        "",
        "RESULT: " + ("PASS" if all(ok for _, ok, _ in assertions) else "FAIL"),
    ]
    text = "\n".join(lines)
    write_evidence("health-fail-rollback.log", text)
    failures = [name for name, ok, _ in assertions if not ok]
    if failures:
        raise ScenarioError("health-fail scenario failed: " + "; ".join(failures))
    return text


def workflow_report() -> str:
    import yaml

    raw = yaml.safe_load((REPO / ".github" / "workflows" / "deploy.yml").read_text(encoding="utf-8"))
    # PyYAML turns the bare key `on` into True; look both up.
    triggers = raw.get(True) or raw.get("on") or {}
    dispatch = triggers.get("workflow_dispatch") or {}
    inputs = dispatch.get("inputs") or {}
    jobs = raw.get("jobs") or {}
    lines = ["--- .github/workflows/deploy.yml 结构（prod 审批门禁） ---",
             "workflow_dispatch inputs: " + ", ".join(f"{k}({v.get('type')})" for k, v in inputs.items()),
             f"工作流级 concurrency: {raw.get('concurrency')}"]
    prod_jobs = []
    for name, job in jobs.items():
        environment = job.get("environment")
        env_name = environment.get("name") if isinstance(environment, dict) else environment
        condition = job.get("if")
        lines.append(f"- job {name}: environment={env_name!r} if={condition!r} needs={job.get('needs')}")
        if str(env_name) == "prod" or (condition and "prod" in str(condition)):
            prod_jobs.append((name, env_name))
    lines += [
        "",
        "判定:",
        f"- 运行 prod 的 job 必须声明 environment=prod：{[n for n, e in prod_jobs if e == 'prod']}",
        "- 该 environment 在 GitHub 仓库设置中配置 required reviewers 后，job 会在执行任何 step 之前停在 "
        "'Waiting for approval'，审批通过才进入 pre-flight；这由 GitHub 侧强制，脚本无法绕过。",
        "- 脚本侧的第二道门：deploylib.gates.gate_inputs 在 env=prod 且没有 --approved-by 时直接失败（见下）。",
        "- guard job 先校验 env / 不可变 tag / confirm_prod=DEPLOY-PROD，不合格时连审批都不会发起。",
    ]
    return "\n".join(lines)


def scenario_prod_gate(lab: Lab) -> str:
    log("scenario 3: prod deploy without approval is refused before any step (AC4 scripted half)")
    extra = {
        "DEPLOY_TRANSPORT": "ssh",
        "DEPLOY_SSH_BASTION": "bastion.invalid",
        "DEPLOY_NODES_FILE": str(REPO / "ops" / "deploy" / "nodes" / "prod.yaml"),
    }
    env_vars = lab.deploy_env(extra=extra)
    env_vars.pop("DEPLOY_APPROVED_BY", None)
    proc = subprocess.run(lab.deploy_cmd("v2", env="prod"), cwd=str(REPO), env=env_vars,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    out = proc.stdout + proc.stderr
    proc_without_ssh = subprocess.run(
        lab.deploy_cmd("v2", env="prod"), cwd=str(REPO),
        env={**lab.deploy_env(), "DEPLOY_TRANSPORT": "local"}, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    local_out = proc_without_ssh.stdout + proc_without_ssh.stderr

    assertions = [
        ("prod without approval is refused (exit 2)", proc.returncode == 2, f"exit={proc.returncode}"),
        ("refusal names the missing approval", "requires a reviewer approval" in out, "gate message present"),
        ("no step ran before the gate", "step 2/5" not in out and "step 4/5" not in out, "no state write / rollout"),
        ("prod refuses the local transport", proc_without_ssh.returncode == 2, f"exit={proc_without_ssh.returncode}"),
        ("local-transport refusal is explicit", "must run through a bastion" in local_out, "config error message"),
    ]
    state_exists = (REPO / "ops" / "deploy" / "state" / "prod.json").exists()
    assertions.append(("no prod state file was created", not state_exists, str(state_exists)))

    lines = [
        "=== AC4: prod 部署在审批前处于等待状态 ===",
        "说明：真实的 'Waiting for approval' 界面只存在于客户自己的 GitHub 仓库（Environment 配 required reviewers）。",
        "本机没有该仓库的运行记录，因此这里给两层可验证证据：脚本侧审批门禁 + 工作流结构判定；",
        "真实 GitHub 运行页需在客户仓库触发一次 workflow_dispatch(env=prod) 才能截图，步骤见 README「prod 审批」。",
        "",
        workflow_report(),
        "",
        "--- 脚本侧：未带审批信息的 prod 部署被拒绝 ---",
        f"exit code: {proc.returncode}",
        out.strip(),
        "",
        "--- 脚本侧：prod 不允许 local transport（必须经过堡垒机/云助手）---",
        f"exit code: {proc_without_ssh.returncode}",
        local_out.strip(),
        "",
        "--- assertions ---",
        *[f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}" for name, ok, detail in assertions],
        "",
        "RESULT: " + ("PASS" if all(ok for _, ok, _ in assertions) else "FAIL"),
    ]
    text = "\n".join(lines)
    write_evidence("prod-approval-gate.log", text)
    failures = [name for name, ok, _ in assertions if not ok]
    if failures:
        raise ScenarioError("prod-gate scenario failed: " + "; ".join(failures))
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run_scenario")
    parser.add_argument("--db-url", default=os.environ.get("LAB_DATABASE_URL", ""))
    parser.add_argument("--pg-bin", default=os.environ.get("LAB_PG_BIN", ""))
    parser.add_argument("--only", default="", help="rolling | health-fail | prod-gate")
    parser.add_argument("--keep-run-dir", action="store_true")
    args = parser.parse_args(argv)
    if not args.db_url or not args.pg_bin:
        print("LAB_DATABASE_URL and LAB_PG_BIN are required", file=sys.stderr)
        return 3

    dbname = urlsplit(args.db_url.replace("postgresql+psycopg://", "postgresql://")).path.lstrip("/") or "deploy_lab"
    log(f"resetting database {dbname}")
    reset_database(args.db_url, dbname)

    # Baseline: v1 is already deployed (database at revision 0001), so the first
    # pipeline run is a real upgrade to v2 and the state file has a real
    # previous_tag to roll back to.
    env = {**os.environ, "LAB_DATABASE_URL": args.db_url, "PYTHONIOENCODING": "utf-8"}
    baseline = subprocess.run([sys.executable, str(HERE / "migrate.py"), "0001"], cwd=str(REPO),
                              env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if baseline.returncode != 0:
        log("baseline migration failed:\n" + baseline.stdout + baseline.stderr)
        return 3
    log("baseline: database at revision 0001 (the release that is currently in production)")

    lab = Lab(db_url=args.db_url, pg_bin=args.pg_bin, keep=args.keep_run_dir)
    lab.state_file.unlink(missing_ok=True)
    for stale in (lab.state_dir / "prod.json", lab.state_dir / "staging.json"):
        stale.unlink(missing_ok=True)
    from deploylib.state import DeployState, write_state

    write_state(lab.state_file, DeployState(
        env="test", previous_tag="", current_tag="v1", alembic_revision="0001",
        migration_reversible=True, triggered_by="ops-lab", triggered_at="2026-12-04T21:10:00+0800",
        deploy_id="seed-v1", fence=1, last_result="success", duration_seconds=38.4,
        smoke={"passed": 5, "total": 5},
    ))
    try:
        lab.start()
        wanted = {args.only} if args.only else {"rolling", "health-fail", "prod-gate"}
        if "rolling" in wanted:
            scenario_rolling(lab)
        if "health-fail" in wanted:
            scenario_health_fail(lab)
        if "prod-gate" in wanted:
            scenario_prod_gate(lab)
        log("all scenarios passed")
        return 0
    except ScenarioError as exc:
        log(f"SCENARIO FAILED: {exc}")
        return 1
    finally:
        lab.stop()


if __name__ == "__main__":
    raise SystemExit(main())
