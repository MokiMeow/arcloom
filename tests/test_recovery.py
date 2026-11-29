import json
import os
import sqlite3
from contextlib import closing

import pytest

from arcloom.cli import main
from arcloom.domain import AuditCheckpoint
from arcloom.evidence import EvidenceStore
from arcloom.recovery import check_recovery
from arcloom.storage import Store


@pytest.fixture
def backup(tmp_path):
    store = Store(tmp_path / "source")
    evidence = EvidenceStore(tmp_path / "evidence")
    sha = evidence.put("tenant-a", {"fixture": "synthetic"})
    with store.transaction() as conn:
        conn.execute("INSERT INTO tenants(id,revision,created_at) VALUES ('tenant-a','r',0)")
        conn.execute("INSERT INTO tenants(id,revision,created_at) VALUES ('tenant-b','r',0)")
        Store.event(conn, "tenant-a", "fixture", "owner", "case-a", {})
        Store.event(conn, "tenant-b", "fixture", "owner", "case-b", {})
        conn.execute(
            "INSERT INTO cases(id,tenant,title,test_id,asset_id,revision,origin,state,researcher,"
            "created_by,reason,created_at,updated_at) VALUES "
            "('case-a','tenant-a','fixture','test','asset','r','report','reported','sample','owner','fixture',0,0)"
        )
        conn.execute(
            "INSERT INTO runs VALUES ('run-a','tenant-a','case-a','job-a','test','r','fixture',?,'{}',0)",
            (sha,),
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
        conn.execute("UPDATE events SET payload='{}' WHERE tenant='tenant-a'")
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
    assert result["problems"] == {"audit_chain": 1, "evidence_missing": 1}
    assert not artifact.parent.exists()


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
