"""Offline copy, verification, and restoration of journals and evidence."""

import errno
import hashlib
import json
import math
import os
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Sequence
from contextlib import closing, suppress
from itertools import groupby
from pathlib import Path
from shutil import disk_usage
from tempfile import TemporaryDirectory

from arcloom.domain import AuditCheckpoint, DomainError
from arcloom.evidence import SHA256, EvidenceStore, verify_receipt
from arcloom.storage import SCHEMA, canonical, verify_audit_chain


def _copy_error(exc: Exception, fallback: str) -> str:
    # Filesystem quotas and SQLite limits may be stricter than disk_usage.
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
        return "storage_full"
    if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
        return "storage_full"
    return fallback


class _SpaceShortfall(Exception):
    def __init__(self, minimum: int, free: int, required: int):
        self.report = {
            "status": "invalid",
            "problems": {"insufficient_free_space": 1},
            "publication_visible": False,
            "min_free_bytes": minimum,
            "free_bytes": free,
            "required_free_bytes": required,
        }


def _check_space(directory: Path, minimum: int, additional: int = 0) -> int | None:
    """Sample the staging filesystem. Other writers can still consume space."""
    if type(minimum) is not int or minimum < 0:
        raise DomainError("invalid_min_free_bytes", "Expected a nonnegative number of bytes")
    if minimum == 0:
        return None
    try:
        free = disk_usage(directory).free
    except OSError as exc:
        raise DomainError("free_space_unavailable", "Could not measure disk space") from exc
    if free < minimum + additional:
        raise _SpaceShortfall(minimum, free, minimum + additional)
    return free


def _snapshot(source: Path, target: Path, timeout_seconds: float, min_free_bytes: int) -> None:
    deadline = time.monotonic() + timeout_seconds

    def check_progress(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("SQLite backup did not finish before its deadline")
        if min_free_bytes:
            _check_space(target.parent, min_free_bytes)

    target.touch(mode=0o600, exist_ok=False)
    # Open the live journal read-only, with normal locking and WAL handling.
    with (
        closing(
            sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=min(1, timeout_seconds))
        ) as live,
        closing(sqlite3.connect(target, timeout=1)) as snapshot,
    ):
        live.backup(snapshot, pages=128, progress=check_progress, sleep=min(0.05, timeout_seconds))
        if snapshot.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise sqlite3.OperationalError("Could not detach backup from WAL")


def create_recovery_backup(
    journal: Path,
    evidence_root: Path,
    destination: Path,
    *,
    checkpoints: Sequence[AuditCheckpoint] = (),
    require_all_checkpoints: bool = False,
    receipt_signing_key: str | None = None,
    snapshot_timeout: float = 30.0,
    sync_publication: bool = False,
    min_free_bytes: int = 0,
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
        _check_space(destination.parent, min_free_bytes)
        with TemporaryDirectory(
            prefix=".arcloom-backup-", dir=destination.parent, ignore_cleanup_errors=True
        ) as temporary:
            staged = Path(temporary) / "snapshot"
            staged.mkdir(mode=0o700)
            copied_journal = staged / "journal.sqlite3"
            _snapshot(source, copied_journal, snapshot_timeout, min_free_bytes)
            copied = EvidenceStore(staged / "evidence")
            problem = _copy_referenced_evidence(
                copied_journal, evidence_root, copied, min_free_bytes
            )
            if problem:
                return {"status": "invalid", "problems": {problem: 1}}
            report = check_recovery(
                copied_journal,
                copied.root,
                checkpoints=checkpoints,
                require_all_checkpoints=require_all_checkpoints,
                receipt_signing_key=receipt_signing_key,
            )
            if report["status"] != "ok":
                return report
            report["journal_sha256"] = _journal_sha256(copied_journal)
            _write_recovery_receipt(staged / "backup-receipt.json", "arcloom-backup-v1", report)
            return _publish_recovery_directory(
                staged, destination, report, sync_publication, min_free_bytes
            )
    except _SpaceShortfall as exc:
        return exc.report
    except DomainError as exc:
        code = exc.code
    except TimeoutError:
        code = "backup_timeout"
    except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError) as exc:
        code = _copy_error(exc, "backup_failed")
    return {"status": "invalid", "problems": {code: 1}}


def restore_recovery_backup(
    snapshot: Path,
    destination: Path,
    *,
    expected_journal_sha256: str,
    checkpoints: Sequence[AuditCheckpoint] = (),
    require_all_checkpoints: bool = False,
    receipt_signing_key: str | None = None,
    sync_publication: bool = False,
    min_free_bytes: int = 0,
    rehearse: bool = False,
) -> dict:
    """Verify a private restore, then publish it unless rehearsing."""
    if rehearse and sync_publication:
        return {"status": "invalid", "problems": {"conflicting_restore_modes": 1}}
    try:
        expected = expected_journal_sha256.lower()
        if not SHA256.fullmatch(expected):
            return {"status": "invalid", "problems": {"invalid_expected_journal_sha256": 1}}
        if not snapshot.is_dir():
            return {"status": "invalid", "problems": {"source_missing": 1}}
        snapshot = snapshot.resolve(strict=True)
        journal, evidence_root = snapshot / "journal.sqlite3", snapshot / "evidence"
        if not journal.is_file() or not evidence_root.is_dir():
            return {"status": "invalid", "problems": {"source_missing": 1}}
        if journal.resolve() != journal or evidence_root.resolve() != evidence_root:
            return {"status": "invalid", "problems": {"unsafe_snapshot_path": 1}}
        if _has_sidecars(journal):
            return {"status": "invalid", "problems": {"journal_has_sidecars": 1}}
        if destination.exists() or destination.is_symlink():
            return {"status": "invalid", "problems": {"destination_exists": 1}}
        destination = destination.parent.resolve(strict=True) / destination.name
        if destination.is_relative_to(snapshot):
            return {"status": "invalid", "problems": {"destination_inside_snapshot": 1}}
        source_stamp = _file_stamp(journal)
        # A detached journal is copied byte for byte. A live SQLite snapshot
        # can change size, so backup checks its progress instead.
        _check_space(
            destination.parent, min_free_bytes, journal.stat().st_size if min_free_bytes else 0
        )
        with TemporaryDirectory(
            prefix=".arcloom-restore-", dir=destination.parent, ignore_cleanup_errors=not rehearse
        ) as temporary:
            staged = Path(temporary) / "workspace"
            staged.mkdir(mode=0o700)
            copied_journal = staged / "journal.sqlite3"
            if _copy_journal_file(journal, copied_journal, min_free_bytes) != expected:
                return {"status": "invalid", "problems": {"journal_sha256_mismatch": 1}}
            copied = EvidenceStore(staged / "evidence")
            problem = _copy_referenced_evidence(
                copied_journal, evidence_root, copied, min_free_bytes
            )
            if problem:
                return {"status": "invalid", "problems": {problem: 1}}
            report = check_recovery(
                copied_journal,
                copied.root,
                checkpoints=checkpoints,
                require_all_checkpoints=require_all_checkpoints,
                receipt_signing_key=receipt_signing_key,
                expected_journal_sha256=expected,
            )
            if report["status"] != "ok":
                return report
            if _has_sidecars(journal) or _file_stamp(journal) != source_stamp:
                return {"status": "invalid", "problems": {"journal_changed_during_restore": 1}}
            report["journal_sha256"] = expected
            receipt = staged / "restore-receipt.json"
            _write_recovery_receipt(receipt, "arcloom-restore-v1", report)
            if rehearse:
                # Include precisely the files a normal restore would publish.
                # Let TemporaryDirectory finish cleanup before returning success.
                sizes = {
                    "journal": copied_journal.stat().st_size,
                    "evidence": sum(
                        artifact.stat().st_size
                        for directory in copied.root.iterdir()
                        for artifact in directory.iterdir()
                    ),
                    "receipt": receipt.stat().st_size,
                }
                if min_free_bytes:
                    report["staged_free_bytes"] = _check_space(staged, min_free_bytes)
                return {
                    **report,
                    "rehearsal": True,
                    "publication_visible": False,
                    "file_bytes": sizes,
                    "total_bytes": sum(sizes.values()),
                }
            return _publish_recovery_directory(
                staged, destination, report, sync_publication, min_free_bytes
            )
    except _SpaceShortfall as exc:
        return exc.report
    except DomainError as exc:
        code = exc.code
    except (OSError, sqlite3.Error, ValueError, TypeError, RuntimeError) as exc:
        code = _copy_error(exc, "restore_failed")
    return {"status": "invalid", "problems": {code: 1}}


def _copy_journal_file(source: Path, target: Path, min_free_bytes: int) -> str:
    digest = hashlib.sha256()
    target.touch(mode=0o600, exist_ok=False)
    with source.open("rb") as reader, target.open("wb") as writer:
        for block in iter(lambda: reader.read(1024 * 1024), b""):
            if min_free_bytes:
                _check_space(target.parent, min_free_bytes, len(block))
            digest.update(block)
            writer.write(block)
        writer.flush()
        os.fsync(writer.fileno())
    return digest.hexdigest()


def _copy_referenced_evidence(
    journal: Path, evidence_root: Path, target: EvidenceStore, min_free_bytes: int
) -> str | None:
    original = EvidenceStore(evidence_root, create=False)
    # Inspect only the private journal copy when deciding which evidence to copy.
    with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        problem = _journal_schema_problem(conn)
        if problem:
            return problem
        for tenant, sha in conn.execute("SELECT DISTINCT tenant,evidence_hash FROM runs"):
            original.copy_to(tenant, sha, target)
            if min_free_bytes:
                _check_space(target.root, min_free_bytes)
    return None


def _sync_directory(path: Path) -> None:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        native = ctypes.WinDLL("kernel32", use_last_error=True)
        native.CreateFileW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        native.CreateFileW.restype = wintypes.HANDLE
        native.FlushFileBuffers.argtypes = (wintypes.HANDLE,)
        native.FlushFileBuffers.restype = wintypes.BOOL
        native.CloseHandle.argtypes = (wintypes.HANDLE,)
        native.CloseHandle.restype = wintypes.BOOL
        generic_write, share_all, open_existing, backup_semantics = 0x40000000, 7, 3, 0x02000000
        handle = native.CreateFileW(
            str(path), generic_write, share_all, None, open_existing, backup_semantics, None
        )
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not native.FlushFileBuffers(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            native.CloseHandle(handle)
    else:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _sync_staged_tree(staged: Path) -> None:
    with (staged / "journal.sqlite3").open("r+b") as journal:
        os.fsync(journal.fileno())
    # The receipt and evidence file writers already sync their own contents.
    evidence = staged / "evidence"
    for tenant in evidence.iterdir():
        _sync_directory(tenant)
    _sync_directory(evidence)
    _sync_directory(staged)


def _publish_recovery_directory(
    staged: Path, destination: Path, report: dict, sync_publication: bool, min_free_bytes: int
) -> dict:
    method = "FlushFileBuffers" if sys.platform == "win32" else "fsync"
    if sync_publication:
        try:
            _sync_staged_tree(staged)
        except OSError as exc:
            return {
                "status": "invalid",
                "problems": {"staging_sync_failed": 1},
                "publication_visible": False,
                "publication_synced": False,
                "publication_sync_method": method,
                "publication_sync_error": getattr(exc, "winerror", None) or exc.errno,
            }
    # Reserve the outer name exclusively before exposing the complete directory.
    try:
        destination.mkdir(mode=0o700)
    except FileExistsError:
        return {"status": "invalid", "problems": {"destination_exists": 1}}
    try:
        if min_free_bytes:
            report["staged_free_bytes"] = _check_space(staged, min_free_bytes)
        staged.rename(destination / staged.name)
    except BaseException:
        with suppress(OSError):
            destination.rmdir()
        raise
    if sync_publication:
        try:
            _sync_directory(destination)
            _sync_directory(staged.parent)
            _sync_directory(destination.parent)
        except OSError as exc:
            return {
                **report,
                "status": "uncertain",
                "problems": {"publication_sync_failed": 1},
                "publication_visible": True,
                "publication_synced": False,
                "publication_sync_method": method,
                "publication_sync_error": getattr(exc, "winerror", None) or exc.errno,
            }
        report.update(
            publication_visible=True, publication_synced=True, publication_sync_method=method
        )
    return report


def _schema(conn: sqlite3.Connection) -> set[tuple[str, str, str | None]]:
    return {
        tuple(row)
        for row in conn.execute(
            "SELECT type,name,sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*'"
        )
    }


def _write_recovery_receipt(path: Path, format_id: str, report: dict) -> None:
    data = (canonical({"format": format_id, **report}) + "\n").encode("utf-8")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _has_expected_schema(conn: sqlite3.Connection) -> bool:
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(SCHEMA)
        return _schema(conn) == _schema(reference)


def _journal_schema_problem(conn: sqlite3.Connection) -> str | None:
    if not _has_expected_schema(conn):
        return "journal_schema_mismatch"
    if [row[0] for row in conn.execute("SELECT version FROM schema_version")] != [1]:
        return "journal_schema_version"
    return None


def _has_sidecars(journal: Path) -> bool:
    sidecars = (journal.with_name(journal.name + suffix) for suffix in ("-wal", "-shm", "-journal"))
    return any(path.is_symlink() or path.exists() for path in sidecars)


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
    require_all_checkpoints: bool = False,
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
                        journal,
                        evidence_root,
                        anchors,
                        checked,
                        problems,
                        receipt_signing_key,
                        require_all_checkpoints,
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
    require_all_checkpoints: bool,
) -> bool:
    with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        if [row[0] for row in conn.execute("PRAGMA integrity_check(1)")] != ["ok"]:
            problems["sqlite_integrity"] += 1
            return False
        schema_problem = _journal_schema_problem(conn)
        if schema_problem:
            problems[schema_problem] += 1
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
        if require_all_checkpoints:
            problems["tenant_without_checkpoint"] += len(tenants - anchors.keys())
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

        checkpoint_verified = (
            bool(anchors)
            and verified_anchors == len(anchors)
            and (not require_all_checkpoints or len(anchors) == len(tenants))
        )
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
