"""Database migration step: backup first, then ``alembic upgrade head`` once.

Two hard rules from the brief are enforced here, not in the docs:

* **backup before migration** -- the backup command runs first and its non-zero
  exit aborts the deployment before any DDL is applied;
* **forward-compatible migrations only** -- the runner inspects the Alembic
  revision graph in the repository, refuses a head whose ``downgrade()`` is a
  no-op (that is the footprint of a destructive migration, fine only behind an
  explicit ``DEPLOY_ALLOW_IRREVERSIBLE=1``).

The migration itself runs on exactly **one** node (the first one), with the new
image, before any application container is replaced.  The migrate command must
print one machine readable line ``revision=<rev>``; that value is what lands in
``state/{env}.json``.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .errors import ConfigError, StepFailed

REVISION_LINE = re.compile(r"^revision=(\S+)\s*$", re.MULTILINE)


@dataclass
class Revision:
    rev: str
    down: tuple[str, ...]
    path: Path
    reversible: bool


def _module_assign(node: ast.AST, name: str):
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == name:
                try:
                    return ast.literal_eval(node.value)
                except Exception:  # pragma: no cover - dynamic values are not expected
                    return None
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
        try:
            return ast.literal_eval(node.value)
        except Exception:  # pragma: no cover
            return None
    return None


def _stmt_has_ddl(stmt: ast.AST) -> bool:
    """True when a statement actually reverses something (``op.*`` / ``execute``)."""
    for node in ast.walk(stmt):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "op":
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in (
            "execute", "exec_driver_sql",
        ):
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in (
            "execute", "exec_driver_sql",
        ):
            return True
    return False


def _downgrade_is_noop(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "downgrade":
            body = [n for n in node.body if not isinstance(n, ast.Pass)]
            if not body:
                return True
            return not any(_stmt_has_ddl(stmt) for stmt in body)
    return True


def load_revisions(alembic_dir: Path) -> dict[str, Revision]:
    versions = Path(alembic_dir) / "versions"
    if not versions.is_dir():
        raise ConfigError(f"alembic versions directory not found: {versions}")
    out: dict[str, Revision] = {}
    for path in sorted(versions.glob("*.py")):
        if path.name.startswith("_"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        rev = None
        down: tuple[str, ...] = ()
        for node in tree.body:
            rev = rev or _module_assign(node, "revision")
            if _module_assign(node, "down_revision") not in (None, ()):
                raw = _module_assign(node, "down_revision")
                down = tuple(raw) if isinstance(raw, (list, tuple)) else (raw,)
        if not rev:
            raise ConfigError(f"no 'revision' variable in {path}")
        out[str(rev)] = Revision(rev=str(rev), down=down, path=path,
                                 reversible=not _downgrade_is_noop(tree))
    if not out:
        raise ConfigError(f"no revision scripts in {versions}")
    return out


def head_revision(revisions: dict[str, Revision]) -> Revision:
    parents = {d for r in revisions.values() for d in r.down}
    heads = [r for rev, r in revisions.items() if rev not in parents]
    if len(heads) != 1:
        raise ConfigError(f"expected exactly one head revision, found {[h.rev for h in heads]}")
    return heads[0]


def lineage(revisions: dict[str, Revision], head: Revision) -> list[Revision]:
    chain: list[Revision] = []
    current: Revision | None = head
    seen: set[str] = set()
    while current is not None:
        if current.rev in seen:  # pragma: no cover - cycle guard
            raise ConfigError(f"cycle detected in alembic revision graph at {current.rev}")
        seen.add(current.rev)
        chain.append(current)
        parent = current.down[0] if current.down else None
        current = revisions[parent] if parent and parent in revisions else None
    return chain


DESTRUCTIVE_OPS = ("drop_column", "drop_table", "drop_constraint", "alter_column")
RAW_DESTRUCTIVE = ("DROP COLUMN", "DROP TABLE", "ALTER COLUMN", "SET NOT NULL")


def _destructive_in_upgrade(path: Path) -> list[str]:
    """Detect "remove or narrow something" DDL inside ``upgrade()``.

    The brief says migrations must be backward compatible: *only add*; dropping a
    column belongs to the next release.  Inspecting only ``upgrade()`` keeps the
    legitimate ``downgrade()`` (which must drop what it created) out of the gate.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    findings: list[str] = []
    for node in tree.body:
        if not (isinstance(node, ast.FunctionDef) and node.name == "upgrade"):
            continue
        for stmt in node.body:
            for call in ast.walk(stmt):
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
                    name = call.func.attr
                    if name in DESTRUCTIVE_OPS:
                        findings.append(name)
                    if name in ("execute", "exec_driver_sql"):
                        for arg in call.args:
                            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                                upper = arg.value.upper()
                                for token in RAW_DESTRUCTIVE:
                                    if token in upper:
                                        findings.append(f"raw DDL {token}")
    return findings


def inspect_migration_tree(alembic_dir: Path) -> tuple[Revision, bool, list[str]]:
    """Return ``(head, reversible, notes)`` for the migration tree in the repo."""
    revisions = load_revisions(alembic_dir)
    head = head_revision(revisions)
    chain = lineage(revisions, head)
    notes = []
    reversible = True
    for rev in chain:
        if not rev.reversible:
            reversible = False
            notes.append(f"{rev.rev} ({rev.path.name}) has a no-op downgrade() -> not reversible")
        destructive = _destructive_in_upgrade(rev.path)
        if destructive:
            notes.append(f"{rev.rev} ({rev.path.name}) upgrade() is destructive: {', '.join(sorted(set(destructive)))}")
    return head, reversible, notes


def parse_revision(stdout: str) -> str:
    match = REVISION_LINE.search(stdout or "")
    if not match:
        raise StepFailed("migration command did not print a 'revision=<rev>' line",
                         step="migrate", detail=(stdout or "")[-300:])
    return match.group(1)


def verify_expected_revision(actual: str, head: Revision) -> None:
    if actual != head.rev:
        raise StepFailed(
            f"database is at revision {actual} but the repository head is {head.rev}",
            step="migrate",
            detail="the image and the migration tree disagree; refusing to roll out application containers",
        )


def run_migration(config: Config, transport, node, *, log) -> dict:
    """Backup, then migrate, then report the revision that is now live."""
    head, reversible, notes = inspect_migration_tree(config.alembic_dir)
    log(f"migrate: repo head is {head.rev} ({head.path.name}), reversible={str(reversible).lower()}")
    for note in notes:
        log(f"migrate: {note}")
    if not reversible and not config.allow_irreversible:
        raise StepFailed(
            f"head {head.rev} is not reversible and DEPLOY_ALLOW_IRREVERSIBLE is not set",
            step="migrate",
            detail="split the migration into an additive step (this release) and a cleanup step (next release)",
        )
    destructive = [
        note for note in notes if "upgrade() is destructive" in note
    ]
    if destructive and not config.allow_irreversible:
        raise StepFailed(
            "the migration chain removes or narrows a database object; this release must be additive only",
            step="migrate",
            detail="; ".join(destructive) + " | move the removal into the next release (only-add rule)",
        )

    backup_cmd = config.render(config.backup_cmd, node=node.name, alembic_dir=str(config.alembic_dir))
    log(f"migrate: backup on {node.name}: {backup_cmd}")
    backup = transport.run(backup_cmd, timeout=1800)
    log(f"migrate: backup exit={backup.exit_code} duration={backup.duration:.2f}s")
    if backup.stdout.strip():
        log("migrate: backup stdout: " + backup.stdout.strip()[-800:])
    if not backup.ok:
        raise StepFailed("manual backup failed; migration and rollout aborted",
                         step="backup", detail=backup.tail())

    migrate_cmd = config.render(config.migrate_cmd, node=node.name)
    log(f"migrate: upgrade head on {node.name}: {migrate_cmd}")
    result = transport.run(migrate_cmd, timeout=1800)
    log(f"migrate: exit={result.exit_code} duration={result.duration:.2f}s")
    if not result.ok:
        raise StepFailed("alembic upgrade head failed", step="migrate", detail=result.tail())
    revision = parse_revision(result.stdout)
    log(f"migrate: database is now at {revision}")
    verify_expected_revision(revision, head)
    return {
        "revision": revision,
        "reversible": reversible,
        "backup_exit": backup.exit_code,
        "backup_command": backup.command,
        "head": head.rev,
    }
