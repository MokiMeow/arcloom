"""Offline verification of a detached journal and evidence backup."""

import hashlib
import json
import math
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Sequence
from contextlib import closing, suppress
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory

from arcloom.domain import AuditCheckpoint, DomainError
from arcloom.evidence import SHA256, EvidenceStore, verify_receipt
from arcloom.storage import SCHEMA, canonical, verify_audit_chain


def _snapshot(source: Path, target: Path, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds

    def check_deadline(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("SQLite backup did not finish before its deadline")

    target.touch(mode=0o600, exist_ok=False)
    # Open the live journal read-only, with normal locking and WAL handling.
    with (
        closing(
            sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=min(1, timeout_seconds))
        ) as live,
        closing(sqlite3.connect(target, timeout=1)) as snapshot,
    ):
        live.backup(snapshot, pages=128, progress=check_deadline, sleep=min(0.05, timeout_seconds))
        if snapshot.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise sqlite3.OperationalError("Could not detach backup from WAL")


def create_recovery_backup(
    journal: Path,
    evidence_root: Path,
    destination: Path,
    *,
    checkpoints: Sequence[AuditCheckpoint] = (),
    receipt_signing_key: str | None = None,
    snapshot_timeout: float = 30.0,
) -> dict:
    """Publish a new, verified backup without altering any existing backup."""
    try:
        if not math.isfinite(snapshot_timeout) or snapshot_timeout <= 0:
            return {"status": "invalid", "problems": {"invalid_snapshot_timeout": 1}}
        if not journal.is_file() or not evidence_root.is_dir():
            return {"status": "invalid", "problems": {"source_missing": 1}}
        if destination.exists() or destination.is_symlink():
            return {"status": "invalid", "problems": {"destination_exists": 1}}
        source = journal.resolve(strict=True)
        evidence_root = evidence_root.resolve(strict=True)
        destination = destination.parent.resolve(strict=True) / destination.name
        if destination.is_relative_to(evidence_root):
            return {"status": "invalid", "problems": {"destination_inside_evidence": 1}}
        with TemporaryDirectory(
            prefix=".arcloom-backup-", dir=destination.parent, ignore_cleanup_errors=True
        ) as temporary:
            staged = Path(temporary) / "snapshot"
            staged.mkdir(mode=0o700)
            copied_journal = staged / "journal.sqlite3"
            _snapshot(source, copied_journal, snapshot_timeout)
            original = EvidenceStore(evidence_root, create=False)
            copied = EvidenceStore(staged / "evidence")
            # Derive evidence references only from the frozen journal snapshot.
            with closing(
                sqlite3.connect(f"{copied_journal.as_uri()}?mode=ro&immutable=1", uri=True)
            ) as conn:
                conn.execute("PRAGMA trusted_schema=OFF")
                if not _has_expected_schema(conn):
                    return {"status": "invalid", "problems": {"journal_schema_mismatch": 1}}
                for tenant, sha in conn.execute("SELECT DISTINCT tenant,evidence_hash FROM runs"):
                    original.copy_to(tenant, sha, copied)
            report = check_recovery(
                copied_journal,
                copied.root,
                checkpoints=checkpoints,
                receipt_signing_key=receipt_signing_key,
            )
            if report["status"] != "ok":
                return report
            report["journal_sha256"] = _journal_sha256(copied_journal)
            _write_backup_receipt(staged / "backup-receipt.json", report)

            # Claim a new outer directory exclusively, then expose the entire snapshot at once.
            try:
                destination.mkdir(mode=0o700)
            except FileExistsError:
                return {"status": "invalid", "problems": {"destination_exists": 1}}
            try:
                staged.rename(destination / "snapshot")
            except BaseException:
                # Also release an unpublished destination when the operator interrupts the move.
                with suppress(OSError):
                    destination.rmdir()
                raise
            return report
    except DomainError as exc:
        code = exc.code
    except TimeoutError:
        code = "backup_timeout"
    except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError):
        code = "backup_failed"
    return {"status": "invalid", "problems": {code: 1}}


def _schema(conn: sqlite3.Connection) -> set[tuple[str, str, str | None]]:
    return {
        tuple(row)
        for row in conn.execute(
            "SELECT type,name,sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
        )
    }


def _write_backup_receipt(path: Path, report: dict) -> None:
    data = (canonical({"format": "arcloom-backup-v1", **report}) + "\n").encode("utf-8")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _has_expected_schema(conn: sqlite3.Connection) -> bool:
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(SCHEMA)
        return _schema(conn) == _schema(reference)


def _has_sidecars(journal: Path) -> bool:
    return any(
        journal.with_name(journal.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
    )


def _file_stamp(journal: Path) -> tuple[int, ...]:
    info = journal.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _journal_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check_observed_runs(conn: sqlite3.Connection, problems: Counter[str]) -> None:
    observed_runs: set[str] = set()
    events = conn.execute(
        "SELECT tenant,object_id,payload FROM events WHERE kind='execution.observed'"
    )
    for event in events:
        try:
            payload = json.loads(event["payload"])
        except (ValueError, TypeError, RecursionError):
            payload = None
        run_id = payload.get("run_id") if isinstance(payload, dict) else None
        if not isinstance(run_id, str) or not run_id:
            problems["execution_event_invalid"] += 1
            continue
        if run_id in observed_runs:
            problems["duplicate_execution_event"] += 1
            continue
        run = conn.execute(
            "SELECT tenant,case_id,outcome,evidence_hash FROM runs WHERE id=?", (run_id,)
        ).fetchone()
        if run is None:
            problems["execution_event_without_run"] += 1
            continue
        observed_runs.add(run_id)
        if tuple(run) != (
            event["tenant"],
            event["object_id"],
            payload.get("outcome"),
            payload.get("evidence_hash"),
        ):
            problems["execution_event_run_mismatch"] += 1
    run_count = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    problems["run_without_execution_event"] += run_count - len(observed_runs)


def check_recovery(
    journal: Path,
    evidence_root: Path,
    checkpoint: AuditCheckpoint | None = None,
    *,
    expected_journal_sha256: str | None = None,
    checkpoints: Sequence[AuditCheckpoint] = (),
    receipt_signing_key: str | None = None,
) -> dict:
    """Inspect immutable backup files without starting or modifying a workspace."""
    problems: Counter[str] = Counter()
    checked = {"tenants": 0, "events": 0, "artifacts": 0}
    if receipt_signing_key is not None:
        checked["receipt_signatures"] = 0
    checkpoint_verified = False
    digest_verified = False
    entries = [checkpoint, *checkpoints] if checkpoint is not None else checkpoints
    anchors = {entry.tenant: entry for entry in entries}
    try:
        if len(anchors) != len(entries):
            problems["duplicate_checkpoint_tenant"] += 1
        elif not journal.is_file():
            problems["journal_missing"] += 1
        else:
            journal = journal.resolve(strict=True)
            if _has_sidecars(journal):
                problems["journal_has_sidecars"] += 1
            else:
                stamp = _file_stamp(journal)
                if expected_journal_sha256 is not None:
                    expected = expected_journal_sha256.lower()
                    if not SHA256.fullmatch(expected):
                        problems["invalid_expected_journal_sha256"] += 1
                    elif _journal_sha256(journal) != expected:
                        problems["journal_sha256_mismatch"] += 1
                    else:
                        digest_verified = True
                if not problems:
                    checkpoint_verified = _check_backup(
                        journal, evidence_root, anchors, checked, problems, receipt_signing_key
                    )
                if _has_sidecars(journal) or _file_stamp(journal) != stamp:
                    problems["journal_changed_during_check"] += 1
                    checkpoint_verified = False
                    digest_verified = False
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        problems[
            "unreadable_journal" if isinstance(exc, sqlite3.Error) else "unreadable_backup"
        ] += 1
        checkpoint_verified = False
        digest_verified = False
    errors = {name: count for name, count in sorted(problems.items()) if count}
    report = {
        "status": "invalid" if errors else "ok",
        "checked": checked,
        "checkpoint_verified": checkpoint_verified,
        "problems": errors,
    }
    if expected_journal_sha256 is not None:
        report["journal_sha256_verified"] = digest_verified
    return report


def _check_backup(
    journal: Path,
    evidence_root: Path,
    anchors: dict[str, AuditCheckpoint],
    checked: dict[str, int],
    problems: Counter[str],
    receipt_signing_key: str | None,
) -> bool:
    with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        if [row[0] for row in conn.execute("PRAGMA integrity_check(1)")] != ["ok"]:
            problems["sqlite_integrity"] += 1
            return False
        if not _has_expected_schema(conn):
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
        problems["checkpoint_tenant_missing"] += len(anchors.keys() - tenants)
        verified_anchors = 0
        for tenant in sorted(tenants):
            anchor = anchors.get(tenant)
            audit = verify_audit_chain(conn, tenant, anchor)
            checked["tenants"] += 1
            checked["events"] += audit["checked"]
            if not audit["valid"]:
                problems["audit_chain"] += 1
            elif anchor is not None:
                verified_anchors += 1

        checkpoint_verified = bool(anchors) and verified_anchors == len(anchors)
        _check_observed_runs(conn, problems)

        if not evidence_root.is_dir():
            problems["evidence_directory_missing"] += 1
            return checkpoint_verified
        evidence = EvidenceStore(evidence_root, create=False)
        rows = conn.execute(
            "SELECT id,tenant,case_id,test_id,revision,outcome,evidence_hash,receipt "
            "FROM runs ORDER BY tenant,evidence_hash"
        )
        for (tenant, sha), runs in groupby(
            rows, key=lambda row: (row["tenant"], row["evidence_hash"])
        ):
            checked["artifacts"] += 1
            try:
                receipt = evidence.get(tenant, sha)
                normalized = canonical(receipt)
            except DomainError as exc:
                problems[exc.code] += 1
            except (OSError, RecursionError, TypeError, ValueError):
                problems["unreadable_artifact"] += 1
            else:
                if receipt_signing_key is not None:
                    signature = receipt.get("signature") if isinstance(receipt, dict) else None
                    if (
                        isinstance(signature, str)
                        and SHA256.fullmatch(signature)
                        and verify_receipt(receipt, receipt_signing_key)
                    ):
                        checked["receipt_signatures"] += 1
                    else:
                        problems["receipt_signature_invalid"] += 1
                for run in runs:
                    if (
                        not isinstance(receipt, dict)
                        or normalized != run["receipt"]
                        or receipt.get("run_id") != run["id"]
                        or any(
                            receipt.get(field) != run[field]
                            for field in ("tenant", "case_id", "test_id", "revision", "outcome")
                        )
                    ):
                        problems["journal_receipt_mismatch"] += 1
        return checkpoint_verified
