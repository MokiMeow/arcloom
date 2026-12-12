import errno
import json
import os
import sqlite3
import sys
from contextlib import closing
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from arcloom.cli import main
from arcloom.domain import AuditCheckpoint
from arcloom.evidence import EvidenceStore, sign_receipt
from arcloom.recovery import check_recovery, create_recovery_backup, restore_recovery_backup
from arcloom.storage import Store, canonical, digest, verify_audit_chain

FIXTURE_SIGNING_KEY = "synthetic receipt signing material for tests only"


def _observe_fixture_run(conn, sha):
    Store.event(
        conn,
        "tenant-a",
        "execution.observed",
        "worker",
        "case-a",
        {"run_id": "run-a", "outcome": "fixture", "evidence_hash": sha},
    )


def _replace_fixture_observation(conn, sha):
    conn.execute("DELETE FROM outbox WHERE tenant='tenant-a'")
    conn.execute("DELETE FROM events WHERE tenant='tenant-a'")
    _observe_fixture_run(conn, sha)


@pytest.fixture
def backup(tmp_path):
    store = Store(tmp_path / "source")
    evidence = EvidenceStore(tmp_path / "evidence")
    receipt = {
        "run_id": "run-a",
        "tenant": "tenant-a",
        "case_id": "case-a",
        "test_id": "test",
        "revision": "r",
        "outcome": "fixture",
    }
    receipt["signature"] = sign_receipt(receipt, FIXTURE_SIGNING_KEY)
    sha = evidence.put("tenant-a", receipt)
    with store.transaction() as conn:
        conn.execute("INSERT INTO tenants(id,revision,created_at) VALUES ('tenant-a','r',0)")
        conn.execute("INSERT INTO tenants(id,revision,created_at) VALUES ('tenant-b','r',0)")
        _observe_fixture_run(conn, sha)
        Store.event(conn, "tenant-b", "fixture", "owner", "case-b", {})
        conn.execute(
            "INSERT INTO cases(id,tenant,title,test_id,asset_id,revision,origin,state,researcher,"
            "created_by,reason,created_at,updated_at) VALUES "
            "('case-a','tenant-a','fixture','test','asset','r','report','reported','sample','owner','fixture',0,0)"
        )
        conn.execute(
            "INSERT INTO runs VALUES ('run-a','tenant-a','case-a','job-a','test','r','fixture',?,?,0)",
            (sha, canonical(receipt)),
        )
    journal = tmp_path / "backup #1.sqlite3"
    with closing(store.connect()) as source, closing(sqlite3.connect(journal)) as dest:
        source.backup(dest)
    checkpoint = AuditCheckpoint.model_validate(store.verify_audit("tenant-a")["checkpoint"])
    artifact = next(evidence.root.glob("*/*.json"))
    return journal, evidence.root, checkpoint, artifact


def test_cli_checks_backup_without_workspace_initialization(backup, monkeypatch, capsys, tmp_path):
    journal, evidence, checkpoint, artifact = backup
    anchor = tmp_path / "checkpoint.json"
    anchor.write_text(checkpoint.model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(
        "arcloom.config.Settings", lambda: pytest.fail("Settings must stay offline")
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "arcloom",
            "recovery-check",
            "--journal",
            str(journal),
            "--evidence",
            str(evidence),
            "--checkpoint",
            str(anchor),
        ],
    )
    original = (journal.read_bytes(), artifact.read_bytes())
    files = sorted(tmp_path.rglob("*"))
    main()
    assert json.loads(capsys.readouterr().out) == {
        "status": "ok",
        "checked": {"tenants": 2, "events": 2, "artifacts": 1},
        "checkpoint_verified": True,
        "problems": {},
    }
    assert original == (journal.read_bytes(), artifact.read_bytes())
    assert files == sorted(tmp_path.rglob("*"))


def test_rejects_rewritten_audit_and_modified_evidence(backup):
    journal, evidence, checkpoint, artifact = backup
    with closing(sqlite3.connect(journal)) as conn, conn:
        conn.execute("UPDATE events SET actor='changed' WHERE tenant='tenant-b'")
    artifact.write_text('{"fixture":"changed"}', encoding="utf-8")
    result = check_recovery(journal, evidence, checkpoint)
    assert result["status"] == "invalid"
    assert result["checkpoint_verified"] is True
    assert result["problems"] == {"audit_chain": 1, "evidence_integrity": 1}


def test_rejects_truncated_checkpoint_and_missing_evidence_without_creating_files(backup):
    journal, evidence, checkpoint, artifact = backup
    with closing(sqlite3.connect(journal)) as conn, conn:
        conn.execute("DELETE FROM events WHERE tenant='tenant-a'")
    artifact.unlink()
    artifact.parent.rmdir()
    result = check_recovery(journal, evidence, checkpoint)
    assert result["status"] == "invalid"
    assert result["checkpoint_verified"] is False
    assert result["problems"] == {
        "audit_chain": 1,
        "evidence_missing": 1,
        "run_without_execution_event": 1,
    }
    assert not artifact.parent.exists()


def test_anchored_execution_without_run_refuses_backup(backup, tmp_path):
    journal, evidence, checkpoint, artifact = backup
    with closing(sqlite3.connect(journal)) as conn, conn:
        conn.execute("DELETE FROM runs WHERE id='run-a'")
    artifact.unlink()

    result = check_recovery(journal, evidence, checkpoint)
    assert result["checkpoint_verified"]
    assert result["problems"] == {"execution_event_without_run": 1}
    destination = tmp_path / "rejected"
    assert create_recovery_backup(journal, evidence, destination, checkpoints=[checkpoint])[
        "problems"
    ] == {"execution_event_without_run": 1}
    assert not destination.exists()


def test_duplicate_execution_event_fails_recovery_check(backup):
    journal, evidence, checkpoint, _ = backup
    with closing(sqlite3.connect(journal)) as conn, conn:
        sha = conn.execute("SELECT evidence_hash FROM runs").fetchone()[0]
        _observe_fixture_run(conn, sha)

    result = check_recovery(journal, evidence, checkpoint)
    assert result["checkpoint_verified"]
    assert result["problems"] == {"duplicate_execution_event": 1}


def test_rejects_journal_with_sidecars_or_missing_schema(backup, tmp_path):
    journal, evidence, _, _ = backup
    journal.with_name(journal.name + "-wal").touch()
    assert check_recovery(journal, evidence)["problems"] == {"journal_has_sidecars": 1}
    unrelated = tmp_path / "unrelated.sqlite3"
    with closing(sqlite3.connect(unrelated)) as conn:
        conn.execute("CREATE TABLE unrelated(id INTEGER)")
    assert check_recovery(unrelated, evidence)["problems"] == {"journal_schema_mismatch": 1}


def test_detects_broken_foreign_keys_after_sqlite_integrity_passes(backup):
    journal, evidence, checkpoint, _ = backup
    with closing(sqlite3.connect(journal)) as conn, conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DELETE FROM cases")
    result = check_recovery(journal, evidence, checkpoint)
    assert result["status"] == "invalid"
    assert result["problems"] == {"foreign_key": 1}
    assert result["checked"]["artifacts"] == 1


def test_rejects_a_real_open_wal_without_touching_it(backup):
    journal, evidence, _, _ = backup
    with closing(sqlite3.connect(journal)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("UPDATE tenants SET revision='new' WHERE id='tenant-a'")
        writer.commit()
        wal = journal.with_name(journal.name + "-wal")
        before = wal.read_bytes()
        assert before
        assert check_recovery(journal, evidence)["problems"] == {"journal_has_sidecars": 1}
        assert wal.read_bytes() == before


def test_rejects_a_journal_changed_during_check(backup, monkeypatch):
    journal, evidence, checkpoint, _ = backup
    get = EvidenceStore.get

    def change_during_read(store, tenant, sha):
        before = journal.stat()
        os.utime(journal, ns=(before.st_atime_ns, before.st_mtime_ns + 5_000_000_000))
        return get(store, tenant, sha)

    monkeypatch.setattr(EvidenceStore, "get", change_during_read)
    result = check_recovery(journal, evidence, checkpoint)
    assert result["problems"] == {"journal_changed_during_check": 1}
    assert result["checkpoint_verified"] is False


def test_missing_backup_paths_and_uninitialized_journal(tmp_path):
    missing_journal = tmp_path / "absent.sqlite3"
    missing_evidence = tmp_path / "missing-evidence"
    assert check_recovery(missing_journal, missing_evidence)["problems"] == {"journal_missing": 1}
    empty = Store(tmp_path / "empty")
    assert check_recovery(empty.path, missing_evidence)["problems"] == {
        "evidence_directory_missing": 1,
        "journal_has_no_tenants": 1,
    }
    assert not missing_journal.exists() and not missing_evidence.exists()


def test_backup_cli_publishes_one_wal_snapshot_and_only_its_evidence(
    backup, monkeypatch, capsys, tmp_path
):
    journal, evidence, checkpoint, artifact = backup
    EvidenceStore(evidence).put("tenant-a", {"fixture": "unreferenced"})
    destination = tmp_path / "new-backup"
    monkeypatch.setattr(
        "arcloom.config.Settings", lambda: pytest.fail("Settings must stay offline")
    )
    args = [
        "arcloom",
        "recovery-backup",
        "--journal",
        str(journal),
        "--evidence",
        str(evidence),
        "--destination",
        str(destination),
    ]
    monkeypatch.setattr("sys.argv", args)
    with closing(sqlite3.connect(journal)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        Store.event(writer, "tenant-a", "fixture", "owner", "before", {})
        writer.commit()
        original_copy = EvidenceStore.copy_to

        def write_during_copy(source, tenant, sha, target):
            Store.event(writer, "tenant-a", "fixture", "owner", "during", {})
            writer.commit()
            assert not destination.exists()
            original_copy(source, tenant, sha, target)

        monkeypatch.setattr(EvidenceStore, "copy_to", write_during_copy)
        main()
        assert json.loads(capsys.readouterr().out)["checked"] == {
            "tenants": 2,
            "events": 3,
            "artifacts": 1,
        }
        assert writer.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 4

    snapshot = destination / "snapshot"
    result = check_recovery(snapshot / "journal.sqlite3", snapshot / "evidence", checkpoint)
    assert result["status"] == "ok" and result["checkpoint_verified"]
    assert [path.read_bytes() for path in (snapshot / "evidence").glob("*/*.json")] == [
        artifact.read_bytes()
    ]
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1
    assert json.loads(capsys.readouterr().out)["problems"] == {"destination_exists": 1}
    assert check_recovery(snapshot / "journal.sqlite3", snapshot / "evidence") == {
        **result,
        "checkpoint_verified": False,
    }


@pytest.mark.parametrize("code", ["evidence_missing", "evidence_integrity"])
def test_backup_rejects_damaged_source_without_publishing(backup, tmp_path, code):
    journal, evidence, _, artifact = backup
    if code == "evidence_missing":
        artifact.unlink()
    else:
        artifact.write_text("{}", encoding="utf-8")
    destination = tmp_path / "new-backup"
    assert create_recovery_backup(journal, evidence, destination)["problems"] == {code: 1}
    assert not destination.exists()
    assert not list(tmp_path.glob(".arcloom-backup-*"))


def test_backup_does_not_replace_a_destination_created_mid_copy(backup, monkeypatch, tmp_path):
    journal, evidence, _, _ = backup
    destination = tmp_path / "competitor"
    copy = EvidenceStore.copy_to

    def create_competitor(source, tenant, sha, target):
        destination.mkdir()
        copy(source, tenant, sha, target)

    monkeypatch.setattr(EvidenceStore, "copy_to", create_competitor)
    assert create_recovery_backup(journal, evidence, destination)["problems"] == {
        "destination_exists": 1,
    }
    assert list(destination.iterdir()) == []


def test_backup_preserves_hash_valid_evidence_bytes(backup, tmp_path):
    journal, evidence, _, artifact = backup
    receipt = json.loads(artifact.read_bytes())
    data = json.dumps(receipt, indent=2).encode("utf-8")
    sha = digest(data)
    artifact.with_name(f"{sha}.json").write_bytes(data)
    with closing(sqlite3.connect(journal)) as conn, conn:
        conn.execute("UPDATE runs SET evidence_hash=?", (sha,))
        _replace_fixture_observation(conn, sha)
    destination = tmp_path / "new-backup"
    assert create_recovery_backup(journal, evidence, destination)["status"] == "ok"
    stored = list((destination / "snapshot" / "evidence").glob("*/*.json"))
    assert len(stored) == 1
    assert stored[0].name == f"{sha}.json" and stored[0].read_bytes() == data


def test_backup_rejects_unexpected_schema_before_copying_evidence(backup, monkeypatch, tmp_path):
    journal, evidence, _, _ = backup
    with closing(sqlite3.connect(journal)) as conn, conn:
        conn.execute("ALTER TABLE runs RENAME TO unexpected_runs")
        conn.execute("CREATE VIEW runs AS SELECT * FROM unexpected_runs")
    monkeypatch.setattr(
        EvidenceStore, "copy_to", lambda *args: pytest.fail("Evidence read too early")
    )
    destination = tmp_path / "new-backup"
    assert create_recovery_backup(journal, evidence, destination)["problems"] == {
        "journal_schema_mismatch": 1,
    }
    assert not destination.exists()


def test_trusted_journal_digest_detects_changes_outside_audit_chain(
    backup, monkeypatch, capsys, tmp_path
):
    journal, evidence, checkpoint, _ = backup
    result = create_recovery_backup(journal, evidence, tmp_path / "new-backup")
    root = tmp_path / "new-backup" / "snapshot"
    detached = root / "journal.sqlite3"
    trusted = result["journal_sha256"]
    assert digest(detached.read_bytes()) == trusted
    args = [
        "arcloom",
        "recovery-check",
        "--journal",
        str(detached),
        "--evidence",
        str(root / "evidence"),
        "--expected-journal-sha256",
        trusted.upper(),
    ]
    monkeypatch.setattr("sys.argv", args)
    main()
    assert json.loads(capsys.readouterr().out)["journal_sha256_verified"] is True

    with closing(sqlite3.connect(detached)) as conn, conn:
        conn.execute("UPDATE tenants SET revision='later' WHERE id='tenant-a'")
    assert check_recovery(detached, root / "evidence", checkpoint)["checkpoint_verified"]
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1
    assert json.loads(capsys.readouterr().out)["problems"] == {"journal_sha256_mismatch": 1}


def test_backup_checks_all_saved_prefixes_before_publication(backup, monkeypatch, capsys, tmp_path):
    journal, evidence, a, _ = backup
    with closing(sqlite3.connect(journal)) as conn:
        conn.row_factory = sqlite3.Row
        b = AuditCheckpoint.model_validate(verify_audit_chain(conn, "tenant-b")["checkpoint"])
    a_path, b_path = tmp_path / "a.json", tmp_path / "b.json"
    a_path.write_text(a.model_dump_json(), encoding="utf-8")
    b_path.write_text(b.model_dump_json(), encoding="utf-8")
    destination = tmp_path / "valid"
    args = [
        "arcloom",
        "recovery-backup",
        "--journal",
        str(journal),
        "--evidence",
        str(evidence),
        "--checkpoint",
        str(a_path),
        "--checkpoint",
        str(b_path),
        "--destination",
        str(destination),
    ]
    monkeypatch.setattr("sys.argv", args)
    main()
    assert json.loads(capsys.readouterr().out)["checkpoint_verified"] is True

    with closing(sqlite3.connect(journal)) as conn, conn:
        conn.execute("DELETE FROM events WHERE tenant='tenant-b'")
    rejected = tmp_path / "rejected"
    args[-1] = str(rejected)
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1 and not rejected.exists()
    report = json.loads(capsys.readouterr().out)
    assert report["checkpoint_verified"] is False and report["problems"] == {"audit_chain": 1}
    assert create_recovery_backup(journal, evidence, rejected, checkpoints=[a, a])["problems"] == {
        "duplicate_checkpoint_tenant": 1,
    }


@pytest.mark.parametrize(
    "update",
    [
        "UPDATE runs SET receipt=?",
        "UPDATE runs SET revision=?",
        "UPDATE runs SET outcome=?",
    ],
)
def test_valid_evidence_hash_cannot_hide_a_conflicting_run_row(backup, tmp_path, update):
    journal, evidence, checkpoint, _ = backup
    with closing(sqlite3.connect(journal)) as conn, conn:
        conn.execute(update, ("changed",))
    result = check_recovery(journal, evidence, checkpoint)
    assert result["checkpoint_verified"] and result["checked"]["artifacts"] == 1
    assert result["status"] == "invalid" and result["problems"]["journal_receipt_mismatch"] == 1
    assert result["problems"].get("execution_event_run_mismatch", 0) == (
        1 if "outcome" in update else 0
    )
    destination = tmp_path / "rejected"
    assert create_recovery_backup(journal, evidence, destination)["status"] == "invalid"
    assert not destination.exists()


def test_backup_signature_check_accepts_right_key_and_refuses_wrong_input(
    backup, monkeypatch, capsys, tmp_path
):
    journal, evidence, _, _ = backup
    args = [
        "arcloom",
        "recovery-backup",
        "--verify-receipt-signatures",
        "--journal",
        str(journal),
        "--evidence",
        str(evidence),
        "--destination",
        str(tmp_path / "signed"),
    ]
    monkeypatch.setattr("sys.argv", args)
    monkeypatch.setattr("sys.stdin", StringIO(FIXTURE_SIGNING_KEY + "\n"))
    main()
    assert json.loads(capsys.readouterr().out)["checked"]["receipt_signatures"] == 1

    rejected = tmp_path / "wrong"
    args[-1] = str(rejected)
    for value, status, reason in (
        ("another synthetic value", 1, "receipt_signature_invalid"),
        ("", 2, "invalid_receipt_key_input"),
    ):
        monkeypatch.setattr("sys.stdin", StringIO(value + "\n"))
        with pytest.raises(SystemExit) as error:
            main()
        assert error.value.code == status and not rejected.exists()
        output = capsys.readouterr().out
        assert json.loads(output)["problems"] == {reason: 1}
        assert not value or value not in output


def test_hash_and_row_consistency_do_not_substitute_for_receipt_signature(backup):
    journal, evidence, _, old = backup
    altered = json.loads(old.read_bytes())
    altered["signature"] = "f" * 64
    altered_digest = EvidenceStore(evidence).put("tenant-a", altered)
    with closing(sqlite3.connect(journal)) as conn, conn:
        conn.execute(
            "UPDATE runs SET receipt=?,evidence_hash=?", (canonical(altered), altered_digest)
        )
        _replace_fixture_observation(conn, altered_digest)
    assert check_recovery(journal, evidence)["status"] == "ok"
    verified = check_recovery(journal, evidence, receipt_signing_key=FIXTURE_SIGNING_KEY)
    assert verified["problems"] == {"receipt_signature_invalid": 1}


def test_publication_failure_leaves_no_destination_or_staged_files(backup, monkeypatch, tmp_path):
    journal, evidence, _, _ = backup
    destination = tmp_path / "rejected"
    rename = Path.rename

    def fail_copy_publish(path, target):
        if target == destination / "snapshot":
            raise OSError("simulated publication failure")
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_copy_publish)
    assert create_recovery_backup(journal, evidence, destination)["problems"] == {
        "backup_failed": 1
    }
    assert not destination.exists() and not list(tmp_path.glob(".arcloom-backup-*"))


def test_publication_interrupt_releases_empty_destination(backup, monkeypatch, tmp_path):
    journal, evidence, _, _ = backup
    destination = tmp_path / "interrupted"

    def interrupt(_path, _target):
        raise KeyboardInterrupt

    monkeypatch.setattr(Path, "rename", interrupt)
    with pytest.raises(KeyboardInterrupt):
        create_recovery_backup(journal, evidence, destination)
    assert not destination.exists() and not list(tmp_path.glob(".arcloom-backup-*"))


def test_sqlite_snapshot_deadline_refuses_publication_and_cleans_staging(
    backup, monkeypatch, capsys, tmp_path
):
    journal, evidence, _, _ = backup
    destination = tmp_path / "timed-out"
    ticks = iter([0.0, 2.0])
    monkeypatch.setattr("arcloom.recovery.time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(
        "sys.argv",
        [
            "arcloom",
            "recovery-backup",
            "--journal",
            str(journal),
            "--evidence",
            str(evidence),
            "--destination",
            str(destination),
            "--snapshot-timeout",
            "1",
        ],
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1
    assert json.loads(capsys.readouterr().out)["problems"] == {"backup_timeout": 1}
    assert not destination.exists() and not list(tmp_path.glob(".arcloom-backup-*"))


@pytest.fixture
def saved_snapshot(backup, tmp_path):
    journal, evidence, checkpoint, _ = backup
    first = tmp_path / "first-backup"
    report = create_recovery_backup(
        journal, evidence, first, checkpoints=[checkpoint], receipt_signing_key=FIXTURE_SIGNING_KEY
    )
    assert report["status"] == "ok" and report["checkpoint_verified"]
    snapshot = first / "snapshot"
    expected_receipt = {"format": "arcloom-backup-v1", **report}
    assert json.loads((snapshot / "backup-receipt.json").read_bytes()) == expected_receipt
    return snapshot, report["journal_sha256"], checkpoint


@pytest.fixture(params=["backup", "restore"])
def sync_operation(request, backup, saved_snapshot):
    if request.param == "backup":
        journal, evidence, _checkpoint, _artifact = backup
        return "snapshot", [
            "recovery-backup",
            "--journal",
            str(journal),
            "--evidence",
            str(evidence),
        ]
    snapshot, checksum, _checkpoint = saved_snapshot
    return "workspace", [
        "recovery-restore",
        "--snapshot",
        str(snapshot),
        "--expected-journal-sha256",
        checksum,
    ]


def _run_sync(monkeypatch, capsys, options, target, error=None):
    monkeypatch.setattr(
        "sys.argv", ["arcloom", *options, "--sync-publication", "--destination", str(target)]
    )
    if error:
        with pytest.raises(SystemExit) as exited:
            main()
        assert exited.value.code == error
    else:
        main()
    return json.loads(capsys.readouterr().out)


def test_native_publication_sync_succeeds(sync_operation, tmp_path, monkeypatch, capsys):
    marker, options = sync_operation
    target = tmp_path / "flushed"
    report = _run_sync(monkeypatch, capsys, options, target)
    assert report["status"] == "ok"
    assert report["publication_visible"] is report["publication_synced"] is True
    assert report["publication_sync_method"] == (
        "FlushFileBuffers" if sys.platform == "win32" else "fsync"
    )
    copy = target / marker
    assert (
        check_recovery(
            copy / "journal.sqlite3",
            copy / "evidence",
            expected_journal_sha256=report["journal_sha256"],
        )["status"]
        == "ok"
    )


@pytest.mark.parametrize("after_rename", [False, True])
def test_publication_sync_failure_reports_visibility_and_safe_retry(
    sync_operation, tmp_path, monkeypatch, capsys, after_rename
):
    from arcloom.recovery import _sync_directory

    marker, options = sync_operation
    target = tmp_path / "first-sync"
    problem = "publication_sync_failed" if after_rename else "staging_sync_failed"

    def fail_sync(path):
        if (after_rename and path == target) or (not after_rename and path.name == "evidence"):
            assert (target / marker).is_dir() is after_rename
            raise OSError(errno.EIO, "simulated filesystem sync error")
        _sync_directory(path)

    with monkeypatch.context() as failure:
        failure.setattr("arcloom.recovery._sync_directory", fail_sync)
        report = _run_sync(monkeypatch, capsys, options, target, error=1)
    assert report["status"] == ("uncertain" if after_rename else "invalid")
    assert report["problems"] == {problem: 1}
    assert report["publication_visible"] is after_rename
    assert report["publication_synced"] is False
    assert report["publication_sync_error"] == errno.EIO
    assert target.exists() is after_rename
    if after_rename:
        copy = target / marker
        before = (copy / "journal.sqlite3").read_bytes()
        assert (
            check_recovery(
                copy / "journal.sqlite3",
                copy / "evidence",
                expected_journal_sha256=report["journal_sha256"],
            )["status"]
            == "ok"
        )
        refused = _run_sync(monkeypatch, capsys, options, target, error=1)
        assert refused["problems"] == {"destination_exists": 1}
        assert (copy / "journal.sqlite3").read_bytes() == before
        target = tmp_path / "fresh-sync"
    retried = _run_sync(monkeypatch, capsys, options, target)
    assert retried["publication_synced"] is True


def test_restored_copy_can_resume_and_preserve_the_saved_history(
    saved_snapshot, tmp_path, monkeypatch, capsys
):
    snapshot, journal_sha256, checkpoint = saved_snapshot
    anchor = tmp_path / "checkpoint.json"
    anchor.write_text(checkpoint.model_dump_json(), encoding="utf-8")
    destination = tmp_path / "restored-package"
    original = {
        path.relative_to(snapshot): path.read_bytes()
        for path in snapshot.rglob("*")
        if path.is_file()
    }
    monkeypatch.setattr(
        "arcloom.config.Settings", lambda: pytest.fail("Settings must stay offline")
    )
    monkeypatch.setattr("sys.stdin", StringIO(FIXTURE_SIGNING_KEY + "\n"))
    monkeypatch.setattr(
        "sys.argv",
        [
            "arcloom",
            "recovery-restore",
            "--snapshot",
            str(snapshot),
            "--destination",
            str(destination),
            "--expected-journal-sha256",
            journal_sha256,
            "--checkpoint",
            str(anchor),
            "--verify-receipt-signatures",
        ],
    )
    main()
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok" and report["journal_sha256_verified"]
    assert report["checkpoint_verified"] and report["checked"]["receipt_signatures"] == 1
    restored = destination / "workspace"
    assert (restored / "journal.sqlite3").read_bytes() == original[Path("journal.sqlite3")]
    assert json.loads((restored / "restore-receipt.json").read_bytes()) == {
        "format": "arcloom-restore-v1",
        **report,
    }

    # The actual Store constructor opens the recovered journal for the next run.
    store = Store(restored)
    assert store.verify_audit("tenant-a", checkpoint)["valid"]
    with store.transaction() as connection:
        Store.event(connection, "tenant-a", "restore.drill", "owner", "fixture", {})
    resumed = store.verify_audit("tenant-a", checkpoint)
    assert resumed["valid"] and resumed["checked"] == 2

    second = create_recovery_backup(
        store.path,
        restored / "evidence",
        tmp_path / "second-backup",
        checkpoints=[checkpoint],
        receipt_signing_key=FIXTURE_SIGNING_KEY,
    )
    assert second["status"] == "ok" and second["checkpoint_verified"]
    assert second["checked"] == {"tenants": 2, "events": 3, "artifacts": 1, "receipt_signatures": 1}
    assert digest((snapshot / "journal.sqlite3").read_bytes()) == journal_sha256
    assert all((snapshot / path).read_bytes() == data for path, data in original.items())


def test_restore_rejects_wrong_digest_and_missing_evidence(saved_snapshot, tmp_path):
    snapshot, journal_sha256, _ = saved_snapshot
    destination = tmp_path / "rejected-restore"
    assert restore_recovery_backup(snapshot, destination, expected_journal_sha256="0" * 64)[
        "problems"
    ] == {"journal_sha256_mismatch": 1}
    next((snapshot / "evidence").glob("*/*.json")).unlink()
    assert restore_recovery_backup(snapshot, destination, expected_journal_sha256=journal_sha256)[
        "problems"
    ] == {"evidence_missing": 1}
    assert not destination.exists()


def test_restore_rejects_wal_committed_during_the_copy(saved_snapshot, tmp_path, monkeypatch):
    snapshot, journal_sha256, _ = saved_snapshot
    journal = snapshot / "journal.sqlite3"
    destination = tmp_path / "rejected-restore"
    original_copy = EvidenceStore.copy_to
    with closing(sqlite3.connect(journal)) as writer:

        def write_during_copy(source, tenant, sha, target):
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            Store.event(writer, "tenant-a", "fixture", "owner", "during", {})
            writer.commit()
            original_copy(source, tenant, sha, target)

        monkeypatch.setattr(EvidenceStore, "copy_to", write_during_copy)
        assert restore_recovery_backup(
            snapshot, destination, expected_journal_sha256=journal_sha256
        )["problems"] == {"journal_changed_during_restore": 1}
        assert journal.with_name(journal.name + "-wal").is_file()
    assert not destination.exists()


def test_restore_checks_schema_version_before_evidence(saved_snapshot, tmp_path, monkeypatch):
    snapshot, _, _ = saved_snapshot
    journal = snapshot / "journal.sqlite3"
    with closing(sqlite3.connect(journal)) as conn, conn:
        conn.execute("UPDATE schema_version SET version=2")
    monkeypatch.setattr(
        EvidenceStore, "copy_to", lambda *_args: pytest.fail("Unexpected evidence access")
    )
    destination = tmp_path / "rejected-version"
    result = restore_recovery_backup(
        snapshot, destination, expected_journal_sha256=digest(journal.read_bytes())
    )
    assert result["problems"] == {"journal_schema_version": 1}
    assert not destination.exists()


def test_restore_interrupt_during_evidence_read_can_retry_same_path(
    saved_snapshot, tmp_path, monkeypatch
):
    snapshot, journal_sha256, _ = saved_snapshot
    destination = tmp_path / "interrupted-restore"
    original_copy = EvidenceStore.copy_to

    def interrupt_after_copy(source, tenant, sha, target):
        original_copy(source, tenant, sha, target)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(EvidenceStore, "copy_to", interrupt_after_copy)
        with pytest.raises(KeyboardInterrupt):
            restore_recovery_backup(snapshot, destination, expected_journal_sha256=journal_sha256)
    assert not destination.exists() and not list(tmp_path.glob(".arcloom-restore-*"))
    assert (
        restore_recovery_backup(snapshot, destination, expected_journal_sha256=journal_sha256)[
            "status"
        ]
        == "ok"
    )


def test_restore_leaves_competing_destination_intact(saved_snapshot, tmp_path, monkeypatch):
    snapshot, journal_sha256, _ = saved_snapshot
    destination = tmp_path / "contended-restore"
    original_copy = EvidenceStore.copy_to

    def create_competitor(source, tenant, sha, target):
        original_copy(source, tenant, sha, target)
        destination.mkdir()
        (destination / "sentinel").write_bytes(b"existing destination")

    monkeypatch.setattr(EvidenceStore, "copy_to", create_competitor)
    assert restore_recovery_backup(snapshot, destination, expected_journal_sha256=journal_sha256)[
        "problems"
    ] == {"destination_exists": 1}
    assert sorted(path.name for path in destination.iterdir()) == ["sentinel"]
    assert (destination / "sentinel").read_bytes() == b"existing destination"


@pytest.mark.parametrize("name", ["journal.sqlite3", "evidence", "artifact"])
def test_restore_refuses_linked_snapshot_components(saved_snapshot, tmp_path, name):
    snapshot, journal_sha256, _ = saved_snapshot
    source_path = (
        next((snapshot / "evidence").rglob("*.json")) if name == "artifact" else snapshot / name
    )
    detached = source_path.rename(tmp_path / f"detached-{source_path.name}")
    try:
        source_path.symlink_to(detached, target_is_directory=detached.is_dir())
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink creation requires Developer Mode or elevated privilege")
        raise
    destination = tmp_path / "linked-restore"
    result = restore_recovery_backup(snapshot, destination, expected_journal_sha256=journal_sha256)
    problem = "evidence_integrity" if name == "artifact" else "unsafe_snapshot_path"
    assert result["problems"] == {problem: 1}
    assert not destination.exists() and detached.exists()


def test_dangling_sidecar_still_marks_backup_as_non_detached(saved_snapshot, tmp_path):
    snapshot, journal_sha256, _ = saved_snapshot
    journal = snapshot / "journal.sqlite3"
    sidecar = journal.with_name(journal.name + "-wal")
    try:
        sidecar.symlink_to(tmp_path / "absent")
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink creation requires Developer Mode or elevated privilege")
        raise
    assert not sidecar.exists() and sidecar.is_symlink()
    report = check_recovery(journal, snapshot / "evidence", expected_journal_sha256=journal_sha256)
    assert report["problems"] == {"journal_has_sidecars": 1}
    destination = tmp_path / "linked-restore"
    result = restore_recovery_backup(snapshot, destination, expected_journal_sha256=journal_sha256)
    assert result["problems"] == {"journal_has_sidecars": 1}
    assert not destination.exists()


def test_receipt_write_failure_prevents_publication(backup, monkeypatch, tmp_path):
    journal, evidence, _, _ = backup
    destination = tmp_path / "receipt-failed"

    def fail_receipt(*_args):
        raise OSError("simulated receipt write error")

    monkeypatch.setattr("arcloom.recovery._write_recovery_receipt", fail_receipt)
    assert create_recovery_backup(journal, evidence, destination)["problems"] == {
        "backup_failed": 1
    }
    assert not destination.exists() and not list(tmp_path.glob(".arcloom-backup-*"))


def test_complete_checkpoint_coverage_before_publication(backup, tmp_path):
    journal, evidence, first, _ = backup
    destination = tmp_path / "strict"
    assert check_recovery(journal, evidence, require_all_checkpoints=True)["problems"] == {
        "tenant_without_checkpoint": 2
    }
    partial = create_recovery_backup(
        journal, evidence, destination, checkpoints=[first], require_all_checkpoints=True
    )
    assert partial["problems"] == {"tenant_without_checkpoint": 1}
    assert not partial["checkpoint_verified"]
    assert not destination.exists()
    with closing(sqlite3.connect(journal)) as conn:
        conn.row_factory = sqlite3.Row
        second = AuditCheckpoint.model_validate(verify_audit_chain(conn, "tenant-b")["checkpoint"])
    complete = create_recovery_backup(
        journal, evidence, destination, checkpoints=[first, second], require_all_checkpoints=True
    )
    assert complete["status"] == "ok" and complete["checkpoint_verified"]
    restored = tmp_path / "restored"
    result = restore_recovery_backup(
        destination / "snapshot",
        restored,
        expected_journal_sha256=complete["journal_sha256"],
        checkpoints=[first],
        require_all_checkpoints=True,
    )
    assert result["problems"] == {"tenant_without_checkpoint": 1}
    assert not restored.exists()


def test_rehearsal_matches_published_sizes_and_leaves_destination_free(
    backup, saved_snapshot, tmp_path, monkeypatch, capsys
):
    snapshot, checksum, checkpoint = saved_snapshot
    second_anchor = tmp_path / "tenant-b.json"
    with closing(sqlite3.connect(backup[0])) as conn:
        conn.row_factory = sqlite3.Row
        second = verify_audit_chain(conn, "tenant-b")["checkpoint"]
    second_anchor.write_text(json.dumps(second), encoding="utf-8")
    target = tmp_path / "recovered"
    anchor = tmp_path / "checkpoint.json"
    anchor.write_text(checkpoint.model_dump_json(), encoding="utf-8")
    args = [
        "arcloom",
        "recovery-restore",
        "--snapshot",
        str(snapshot),
        "--expected-journal-sha256",
        checksum,
        "--destination",
        str(target),
        "--checkpoint",
        str(anchor),
        "--checkpoint",
        str(second_anchor),
        "--require-all-checkpoints",
        "--verify-receipt-signatures",
    ]
    monkeypatch.setattr("sys.stdin", StringIO((FIXTURE_SIGNING_KEY + "\n") * 2))
    monkeypatch.setattr("sys.argv", [*args, "--rehearse"])
    main()
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok" and report["rehearsal"]
    assert report["publication_visible"] is False
    assert report["checkpoint_verified"] and report["checked"]["receipt_signatures"] == 1
    assert not target.exists() and not list(tmp_path.glob(".arcloom-restore-*"))

    monkeypatch.setattr("sys.argv", args)
    main()
    assert "rehearsal" not in json.loads(capsys.readouterr().out)
    workspace = target / "workspace"
    assert report["file_bytes"] == {
        "journal": (workspace / "journal.sqlite3").stat().st_size,
        "receipt": (workspace / "restore-receipt.json").stat().st_size,
        "evidence": sum(
            f.stat().st_size for f in (workspace / "evidence").rglob("*") if f.is_file()
        ),
    }
    assert report["total_bytes"] == sum(report["file_bytes"].values())


def test_rehearsal_cannot_publish_or_skip_verification(saved_snapshot, tmp_path, monkeypatch):
    snapshot, checksum, _ = saved_snapshot
    target = tmp_path / "recovered"

    def rehearse(**kwargs):
        return restore_recovery_backup(
            snapshot, target, expected_journal_sha256=checksum, rehearse=True, **kwargs
        )

    monkeypatch.setattr(
        "arcloom.recovery._publish_recovery_directory", lambda *_: pytest.fail("published")
    )
    assert rehearse(sync_publication=True)["problems"] == {"conflicting_restore_modes": 1}
    assert rehearse(require_all_checkpoints=True)["problems"]["tenant_without_checkpoint"]
    assert rehearse()["status"] == "ok"
    next(f for f in (snapshot / "evidence").rglob("*") if f.is_file()).unlink()
    assert rehearse()["status"] == "invalid"
    assert not target.exists() and not list(tmp_path.glob(".arcloom-restore-*"))


def test_space_check_precedes_staging_and_allows_retry(
    sync_operation, tmp_path, monkeypatch, capsys
):
    marker, options = sync_operation
    target = tmp_path / "low-space"
    options = [*options, "--min-free-bytes", "2048"]
    with monkeypatch.context() as low:
        low.setattr("arcloom.recovery.disk_usage", lambda _: SimpleNamespace(free=2047))
        low.setattr("arcloom.recovery.TemporaryDirectory", lambda **_: pytest.fail("staged"))
        report = _run_sync(low, capsys, options, target, error=1)
    assert report["problems"] == {"insufficient_free_space": 1}
    assert report["free_bytes"] == 2047
    assert report["min_free_bytes"] == 2048
    assert not target.exists()

    report = _run_sync(monkeypatch, capsys, options, target)
    assert report["status"] == "ok" and report["publication_synced"]
    assert (target / marker / "journal.sqlite3").is_file()


def test_space_drop_after_sync_prevents_publication(sync_operation, tmp_path, monkeypatch, capsys):
    from arcloom.recovery import _sync_staged_tree

    marker, options = sync_operation
    target = tmp_path / "lost-space"
    free = 10**9

    def finish_sync(staged):
        nonlocal free
        _sync_staged_tree(staged)
        free = 0

    monkeypatch.setattr("arcloom.recovery._sync_staged_tree", finish_sync)
    monkeypatch.setattr("arcloom.recovery.disk_usage", lambda _: SimpleNamespace(free=free))
    report = _run_sync(monkeypatch, capsys, [*options, "--min-free-bytes", "1"], target, error=1)
    assert report["problems"] == {"insufficient_free_space": 1}
    assert report["free_bytes"] == 0 and report["publication_visible"] is False
    assert not target.exists() and not list(tmp_path.glob(".arcloom-*-*"))


def test_rehearsal_requires_room_for_detached_journal(saved_snapshot, tmp_path, monkeypatch):
    snapshot, checksum, _ = saved_snapshot
    target = tmp_path / "rehearsal"
    journal_size = (snapshot / "journal.sqlite3").stat().st_size
    monkeypatch.setattr(
        "arcloom.recovery.disk_usage", lambda _: SimpleNamespace(free=journal_size + 99)
    )
    monkeypatch.setattr("arcloom.recovery._copy_journal_file", lambda *_: pytest.fail("copied"))
    result = restore_recovery_backup(
        snapshot, target, expected_journal_sha256=checksum, rehearse=True, min_free_bytes=100
    )
    assert result["problems"] == {"insufficient_free_space": 1}
    assert result["required_free_bytes"] == journal_size + 100
    assert not target.exists()


def test_negative_or_unavailable_space_limit_fails_closed(backup, tmp_path, monkeypatch):
    journal, evidence, _, _ = backup
    target = tmp_path / "reserve"
    for value in (-1, 1.5, True):
        report = create_recovery_backup(journal, evidence, target, min_free_bytes=value)
        assert report["problems"] == {"invalid_min_free_bytes": 1}

    def unavailable(_):
        raise OSError("simulated disk usage failure")

    monkeypatch.setattr("arcloom.recovery.disk_usage", unavailable)
    report = create_recovery_backup(journal, evidence, target, min_free_bytes=10)
    assert report["problems"] == {"free_space_unavailable": 1}
    assert not target.exists()
    assert create_recovery_backup(journal, evidence, target)["status"] == "ok"


def test_space_drop_during_journal_copy_stops_before_evidence(
    sync_operation, tmp_path, monkeypatch, capsys
):
    _, options = sync_operation
    target = tmp_path / "during-copy"
    samples = iter([10**9, 0])
    monkeypatch.setattr(
        "arcloom.recovery.disk_usage", lambda _: SimpleNamespace(free=next(samples))
    )
    monkeypatch.setattr(EvidenceStore, "copy_to", lambda *_: pytest.fail("continued copying"))
    result = _run_sync(monkeypatch, capsys, [*options, "--min-free-bytes", "1"], target, error=1)
    assert result["problems"] == {"insufficient_free_space": 1}
    assert not target.exists() and not list(tmp_path.glob(".arcloom-*-*"))


def test_rehearsal_samples_actual_staged_space_and_cleans_up(saved_snapshot, tmp_path, monkeypatch):
    snapshot, checksum, _ = saved_snapshot
    target = tmp_path / "trial"
    from shutil import disk_usage

    measurements = []

    def record_sample(path):
        sample = disk_usage(path)
        if (path / "restore-receipt.json").is_file():
            measurements.append(sample.free)
        return sample

    monkeypatch.setattr("arcloom.recovery.disk_usage", record_sample)
    report = restore_recovery_backup(
        snapshot, target, expected_journal_sha256=checksum, min_free_bytes=1, rehearse=True
    )
    assert report["status"] == "ok"
    assert measurements == [report["staged_free_bytes"]]
    assert not target.exists() and not list(tmp_path.glob(".arcloom-restore-*"))


def test_out_of_space_during_receipt_write(sync_operation, tmp_path, monkeypatch, capsys):
    _, options = sync_operation
    target = tmp_path / "full"

    def no_room(*_):
        raise OSError(errno.ENOSPC, "example private storage path")

    monkeypatch.setattr("arcloom.recovery._write_recovery_receipt", no_room)
    report = _run_sync(monkeypatch, capsys, options, target, error=1)
    assert report == {"status": "invalid", "problems": {"storage_full": 1}}
    assert not target.exists() and not list(tmp_path.glob(".arcloom-*-*"))


def test_sqlite_reports_full_during_backup(backup, tmp_path, monkeypatch):
    journal, evidence, _, _ = backup
    target = tmp_path / "full"

    def full(*_):
        exc = sqlite3.OperationalError("simulated full database")
        exc.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise exc

    monkeypatch.setattr("arcloom.recovery._snapshot", full)
    report = create_recovery_backup(journal, evidence, target)
    assert report == {"status": "invalid", "problems": {"storage_full": 1}}
    assert not target.exists() and not list(tmp_path.glob(".arcloom-backup-*"))
