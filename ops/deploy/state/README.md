# `ops/deploy/state/{env}.json` — deployment record format

One file per environment (`test.json`, `staging.json`, `prod.json`). The file is
the deployment history ledger: it answers "what is running, at which database
revision, and what do we roll back to" without touching the cluster.

* Written by: `ops/deploy/deploy.sh` (via `deploylib.state`), never by hand.
* Written twice per deployment: once in step ② (before the migration), once after
  the smoke test (success) or after the rollback (failed).
* Written atomically (temp file + `os.replace` + `fsync`): a runner killed mid-write
  leaves the previous file intact.
* Committed to git only for `test`, so the deployment history is reviewable; the
  `prod` file is produced on the runner and uploaded as a CI artifact.

## Fields

| field | type | meaning |
| --- | --- | --- |
| `env` | string | `test` / `staging` / `prod`; the file name must match |
| `previous_tag` | string | tag that was running before this deployment (empty on the very first deploy); this is the rollback target |
| `current_tag` | string | tag this deployment is pushing (immutable, never `latest`) |
| `alembic_revision` | string | revision live in the database: the repository head at step ②, updated to the value printed by `alembic upgrade head` after the migration |
| `migration_reversible` | bool | whether the whole Alembic lineage to head has a real `downgrade()` (a no-op downgrade aborts a deployment unless `DEPLOY_ALLOW_IRREVERSIBLE=1`) |
| `triggered_by` | string | operator account (GitHub actor, or `DEPLOY_TRIGGERED_BY`) |
| `triggered_at` | string | ISO-8601 timestamp with the runner's UTC offset |
| `deploy_id` | string | random id of this run; identical to `deploy_id` inside the Redis lock value |
| `fence` | int | monotonic Redis `INCR` counter for the environment; a stale holder can never be mistaken for the newest one |
| `last_result` | string | `in_progress` / `success` / `failed` / `rolled_back` |
| `last_error` | string | step and message of the failure, empty on success |
| `duration_seconds` | float | wall-clock duration of the run |
| `smoke` | object | `{passed, total}` of the smoke endpoints |
| `rolled_back_to` | string | tag the nodes were restored to, empty when no rollback ran |

## Example (`test.json` after a successful deploy)

```json
{
  "alembic_revision": "0002_add_member_resource_index",
  "current_tag": "2026.12.05-1",
  "deploy_id": "6f1c2a9b7d34",
  "duration_seconds": 41.8,
  "env": "test",
  "fence": 7,
  "last_error": "",
  "last_result": "success",
  "migration_reversible": true,
  "previous_tag": "2026.12.04-3",
  "rolled_back_to": "",
  "smoke": {"passed": 5, "total": 5},
  "triggered_at": "2026-12-05T00:41:12+08:00",
  "triggered_by": "ops-zhang"
}
```

## Reading it during an incident

```bash
python -c "import json,sys;d=json.load(open('ops/deploy/state/prod.json'));print(d['current_tag'], d['previous_tag'], d['alembic_revision'], d['last_result'])"
```

`previous_tag` is authoritative for the rollback: the rollback routine never
guesses a tag from the registry, it re-reads this file.
