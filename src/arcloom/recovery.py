"""Offline verification of a detached journal and evidence backup."""

import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from arcloom.domain import AuditCheckpoint, DomainError
from arcloom.evidence import EvidenceStore
from arcloom.storage import SCHEMA, verify_audit_chain


def _schema(conn: sqlite3.Connection) -> set[tuple[str, str, str | None]]:
    return {
        tuple(row)
        for row in conn.execute(
            "SELECT type,name,sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
        )
    }


def _has_sidecars(journal: Path) -> bool:
    return any(
        journal.with_name(journal.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
    )


def _file_stamp(journal: Path) -> tuple[int, ...]:
    info = journal.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def check_recovery(
    journal: Path, evidence_root: Path, checkpoint: AuditCheckpoint | None = None
) -> dict:
    """Inspect immutable backup files without starting or modifying a workspace."""
    problems: Counter[str] = Counter()
    checked = {"tenants": 0, "events": 0, "artifacts": 0}
    checkpoint_verified = False
    try:
        if not journal.is_file():
            problems["journal_missing"] += 1
        else:
            journal = journal.resolve(strict=True)
            if _has_sidecars(journal):
                problems["journal_has_sidecars"] += 1
            else:
                stamp = _file_stamp(journal)
                checkpoint_verified = _check_backup(
                    journal, evidence_root, checkpoint, checked, problems
                )
                if _has_sidecars(journal) or _file_stamp(journal) != stamp:
                    problems["journal_changed_during_check"] += 1
                    checkpoint_verified = False
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        problems[
            "unreadable_journal" if isinstance(exc, sqlite3.Error) else "unreadable_backup"
        ] += 1
        checkpoint_verified = False
    errors = {name: count for name, count in sorted(problems.items()) if count}
    return {
        "status": "invalid" if errors else "ok",
        "checked": checked,
        "checkpoint_verified": checkpoint_verified,
        "problems": errors,
    }


def _check_backup(
    journal: Path,
    evidence_root: Path,
    checkpoint: AuditCheckpoint | None,
    checked: dict[str, int],
    problems: Counter[str],
) -> bool:
    with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        if [row[0] for row in conn.execute("PRAGMA integrity_check(1)")] != ["ok"]:
            problems["sqlite_integrity"] += 1
            return False
        with closing(sqlite3.connect(":memory:")) as reference:
            reference.executescript(SCHEMA)
            if _schema(conn) != _schema(reference):
                problems["journal_schema_mismatch"] += 1
                return False
        if [row[0] for row in conn.execute("SELECT version FROM schema_version")] != [1]:
            problems["journal_schema_version"] += 1
            return False
        problems.update({"foreign_key": sum(1 for _ in conn.execute("PRAGMA foreign_key_check"))})
        problems["event_without_tenant"] += conn.execute(
            "SELECT COUNT(*) FROM events LEFT JOIN tenants ON events.tenant=tenants.id "
            "WHERE tenants.id IS NULL"
        ).fetchone()[0]
        problems["outbox_tenant_mismatch"] += conn.execute(
            "SELECT COUNT(*) FROM outbox JOIN events USING(event_id) WHERE outbox.tenant<>events.tenant"
        ).fetchone()[0]
        tenants = {row[0] for row in conn.execute("SELECT id FROM tenants")}
        if not tenants:
            problems["journal_has_no_tenants"] += 1
        if checkpoint is not None and checkpoint.tenant not in tenants:
            problems["checkpoint_tenant_missing"] += 1
        checkpoint_verified = False
        for tenant in sorted(tenants):
            anchor = checkpoint if checkpoint is not None and checkpoint.tenant == tenant else None
            audit = verify_audit_chain(conn, tenant, anchor)
            checked["tenants"] += 1
            checked["events"] += audit["checked"]
            if not audit["valid"]:
                problems["audit_chain"] += 1
            elif anchor is not None:
                checkpoint_verified = True

        if not evidence_root.is_dir():
            problems["evidence_directory_missing"] += 1
            return checkpoint_verified
        evidence = EvidenceStore(evidence_root, create=False)
        for tenant, sha in conn.execute("SELECT DISTINCT tenant,evidence_hash FROM runs"):
            checked["artifacts"] += 1
            try:
                evidence.get(tenant, sha)
            except DomainError as exc:
                problems[exc.code] += 1
            except (OSError, RecursionError, TypeError, ValueError):
                problems["unreadable_artifact"] += 1
        return checkpoint_verified
