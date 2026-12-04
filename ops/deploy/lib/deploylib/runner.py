"""The deployment pipeline itself.

Steps (exactly the five steps of the brief, plus the bookkeeping around them):

0. inputs + pre-flight gates (registry tag, environment health, no other deploy);
1. ``deploy:lock:{env}`` acquired for the whole run, released in ``finally``;
2. current version written to ``ops/deploy/state/{env}.json``;
3. database migration: manual backup first, then ``alembic upgrade head`` on one
   node with the new image;
4. rolling rollout, one node at a time, health-gated;
5. smoke test (five read-only endpoints), then success/rollback bookkeeping and
   the ops-group notification.

Any failure after step 3 stops the run and calls :mod:`deploylib.rollback`.  The
process exit code tells the CI job what happened: 0 success, 1 failed (rolled
back), 2 configuration error, 3 lock held by another deployment.
"""

from __future__ import annotations

import time
import uuid

from . import gates, lock, migrate, notify, probes, rollback as rollback_mod, rolling, smoke
from .config import Config
from .deploylog import DeployLog
from .errors import ConfigError, DeployError, LockHeldError, StepFailed
from .state import new_state_for, read_state, summarize, write_state


class DeployRunner:
    def __init__(self, config: Config, *, transport, log: DeployLog | None = None) -> None:
        self.config = config
        self.transport = transport
        self.log = log or DeployLog(None)

    # -- pieces ----------------------------------------------------------
    def _gate_or_fail(self, results: list[gates.GateResult]) -> None:
        self.log(gates.report(results))
        fatal = [g for g in results if not g.ok and g.fatal]
        if fatal:
            raise StepFailed("pre-flight gate failed: " + ", ".join(g.name for g in fatal),
                             step="preflight", detail="; ".join(g.detail for g in fatal))

    def _preflight(self, previous, *, approved: bool) -> None:
        self.log("step 1/5: pre-flight")
        inputs = gates.gate_inputs(self.config, approved=approved)
        self._gate_or_fail(inputs)
        reg = gates.gate_registry(self.config)
        self._gate_or_fail([reg])
        self.log(f"preflight: registry ok — {reg.detail}")
        healthy = gates.gate_environment_healthy(self.config)
        self._gate_or_fail([healthy])
        self.log(f"preflight: environment healthy — {healthy.detail}")
        target = gates.gate_state_rollbackable(previous, self.config)
        self._gate_or_fail([target])
        self.log(f"preflight: {target.detail}")

    def _write_state(self, state) -> None:
        write_state(self.config.state_file, state)
        self.log(f"state: wrote {self.config.state_file} ({summarize(state)})")

    # -- main ------------------------------------------------------------
    def run(self) -> int:
        cfg = self.config
        started = time.monotonic()
        approved = cfg.env != "prod" or bool(cfg.approved_by)
        self.log(f"deploy start env={cfg.env} tag={cfg.image_tag} image={cfg.image_ref} "
                 f"operator={cfg.triggered_by} nodes={','.join(n.name for n in cfg.nodes)}")
        self.log(f"deploy: state_dir={cfg.state_dir} log_dir={cfg.log_dir} transport={cfg.transport} "
                 f"drain={cfg.drain_seconds}s health_streak={cfg.health_streak} lock_ttl={cfg.lock_ttl}s")

        previous = read_state(cfg.state_file)
        if previous is None:
            self.log(f"state: no {cfg.state_file} yet (first deploy for {cfg.env})")
        else:
            self.log(f"state: previous {summarize(previous)}")

        client = lock.connect(cfg.redis_url)
        handle = lock.acquire(
            client,
            key=cfg.lock_key,
            env=cfg.env,
            ttl=cfg.lock_ttl,
            triggered_by=cfg.triggered_by,
            image_tag=cfg.image_tag,
        )
        self.log(f"lock: acquired {cfg.lock_key} deploy_id={handle.holder['deploy_id']} "
                 f"fence={handle.fence} ttl={cfg.lock_ttl}s")

        state = None
        deployer = None
        try:
            with lock.heartbeat(handle, cfg.lock_ttl) as beat:
                self._preflight(previous, approved=approved)

                head, reversible, _notes = migrate.inspect_migration_tree(cfg.alembic_dir)
                state = new_state_for(
                    env=cfg.env,
                    image_tag=cfg.image_tag,
                    triggered_by=cfg.triggered_by,
                    previous=previous,
                    alembic_revision=head.rev,
                    migration_reversible=reversible,
                    deploy_id=handle.holder["deploy_id"],
                    fence=handle.fence,
                )
                self.log("step 2/5: record current version")
                self._write_state(state)

                self.log("step 3/5: database migration (backup first)")
                migration = migrate.run_migration(cfg, self.transport, cfg.nodes[0], log=self.log)
                state.alembic_revision = migration["revision"]
                state.migration_reversible = migration["reversible"]
                self._write_state(state)
                self.log(f"migrate: done revision={migration['revision']} "
                         f"reversible={str(migration['reversible']).lower()} "
                         f"backup_exit={migration['backup_exit']}")

                self.log("step 4/5: rolling rollout")
                deployer = rolling.RollingDeployer(cfg, self.transport, self.log)
                deployer.rollout(cfg.image_tag)
                for res in deployer.results:
                    self.log(f"rollout: {res.node} restarted={res.restarted} healthy={res.healthy} "
                             f"attached={res.attached} duration={res.duration:.2f}s")

                self.log("step 5/5: smoke test")
                smoke_results = smoke.run_smoke(cfg, base_url=cfg.nodes[0].base_url, log=self.log)
                state.smoke = {
                    "passed": sum(1 for r in smoke_results if r.ok),
                    "total": len(smoke_results),
                }
                if not smoke.all_ok(smoke_results):
                    raise StepFailed("smoke test failed: " + smoke.failures(smoke_results), step="smoke")

                duration = time.monotonic() - started
                state.last_result = "success"
                state.duration_seconds = round(duration, 2)
                self._write_state(state)
                if beat.lost:
                    self.log("lock: WARNING heartbeat lost the lock during the run (deploy still completed)")
                self.log(f"deploy: SUCCESS env={cfg.env} tag={cfg.image_tag} duration={duration:.1f}s")
                notify.send(cfg, notify.build_payload(cfg, result="success", duration_seconds=duration), log=self.log)
                return 0

        except LockHeldError:
            raise
        except DeployError as exc:
            duration = time.monotonic() - started
            step = getattr(exc, "step", None) or "unknown"
            self.log(f"deploy: FAILED at step={step}: {exc}")
            touched = deployer.touched if deployer is not None else []
            rolled = None
            if touched:
                self.log(f"rollback: {len(touched)} node(s) had been restarted, rolling back")
                rolled = rollback_mod.rollback(
                    cfg, self.transport, touched,
                    to_tag=(previous.current_tag if previous else ""),
                    log=self.log,
                )
                self.log(f"rollback: ok={rolled.ok} to={rolled.to_tag or '-'} notes={rolled.notes}")
            else:
                self.log("rollback: not needed (no application container had been replaced)")
            if state is not None:
                state.last_result = "rolled_back" if (rolled and rolled.ok) else "failed"
                state.last_error = f"{step}: {exc}"
                state.duration_seconds = round(duration, 2)
                state.rolled_back_to = rolled.to_tag if rolled else ""
                if rolled and rolled.ok and rolled.to_tag:
                    # What is running now is the rollback target, not the tag we tried.
                    state.current_tag = rolled.to_tag
                try:
                    self._write_state(state)
                except Exception as state_exc:  # pragma: no cover - disk full etc.
                    self.log(f"state: could not write failure record: {state_exc}")
            notify.send(cfg, notify.build_payload(cfg, result="failed", duration_seconds=duration), log=self.log)
            if isinstance(exc, ConfigError):
                return exc.exit_code
            return 2 if step == "preflight" else 1
        except Exception as exc:  # unexpected: still notify, still release the lock
            duration = time.monotonic() - started
            self.log(f"deploy: UNEXPECTED ERROR {type(exc).__name__}: {exc}")
            notify.send(cfg, notify.build_payload(cfg, result="failed", duration_seconds=duration), log=self.log)
            return 1
        finally:
            released = handle.release()
            self.log(f"lock: released {cfg.lock_key} -> {released}")


def run(config: Config, *, transport, log_path=None) -> int:
    log = DeployLog(log_path) if log_path else DeployLog(None)
    runner = DeployRunner(config, transport=transport, log=log)
    try:
        return runner.run()
    except LockHeldError as exc:
        log(str(exc))
        log("deploy: refused to start (exit 3)")
        return exc.exit_code
    except ConfigError as exc:
        log(f"config error: {exc}")
        return exc.exit_code
