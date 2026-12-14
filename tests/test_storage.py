"""Spec tests 15 and 24, plus append-only and archive-writer guarantees."""

import sqlite3

import pytest
import synthetic as syn
from fakes import FakePortal, factory

from bcbsma_archive.archive import ArchiveError
from bcbsma_archive.db import connect
from bcbsma_archive.migrations import LATEST_VERSION, SchemaTooNewError, current_version, migrate
from bcbsma_archive.verify import verify_all, verify_run


def _capture(make_collector, claims=("A1", "B2")):
    portal = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in claims])),
                        {c: syn.dumps(syn.detail(c)) for c in claims})
    return make_collector(factory(portal)).capture()


def test_15_verify_detects_modified_and_missing_files(make_collector, conn, fs):
    res = _capture(make_collector)
    assert verify_run(conn, fs, res.run_id).ok
    a1 = fs.run_dir(res.run_id) / "claims" / "A1.json"
    a1.chmod(0o600)
    a1.write_bytes(a1.read_bytes().replace(b"COMPLETED", b"DENIED"))
    b2 = fs.run_dir(res.run_id) / "claims" / "B2.json"
    b2.rename(b2.with_name("moved-away"))
    kinds = {p.kind for p in verify_all(conn, fs).errors}
    assert {"file_hash_mismatch", "missing_file", "orphan_file"} <= kinds


def test_15_verify_detects_modified_manifest_and_db_blob(make_collector, conn, fs, settings):
    res = _capture(make_collector)
    m = fs.run_dir(res.run_id) / "manifest.json"
    m.chmod(0o600)
    m.write_bytes(m.read_bytes() + b" ")
    # Tamper with the BLOB directly, bypassing the append-only trigger.
    raw = sqlite3.connect(settings.db_path)
    raw.execute("DROP TRIGGER raw_responses_no_update")
    raw.execute("UPDATE raw_responses SET body = X'00' WHERE claim_number = 'A1'")
    raw.commit()
    raw.close()
    kinds = {p.kind for p in verify_all(conn, fs).errors}
    assert {"manifest_hash_mismatch", "db_body_hash_mismatch", "canonical_hash_mismatch"} <= kinds


def test_verify_all_flags_capture_dir_without_run(conn, fs):
    (fs.root / "captures" / "not-a-run").mkdir()
    assert "orphan_capture_dir" in {p.kind for p in verify_all(conn, fs).errors}


def test_evidence_tables_are_append_only(make_collector, conn):
    _capture(make_collector)
    for sql in ("UPDATE raw_responses SET http_status = 500", "DELETE FROM raw_responses",
                "DELETE FROM claim_observations", "UPDATE claim_versions SET claim_status='X'",
                "DELETE FROM audit_events"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(sql)


def test_archive_never_overwrites(fs):
    fs.write_new("captures/r1/claims/A1.json", b"one")
    with pytest.raises(ArchiveError):
        fs.write_new("captures/r1/claims/A1.json", b"two")
    assert fs.read("captures/r1/claims/A1.json") == b"one"
    assert fs.allocate("r1", "claims", "A1") == "captures/r1/claims/A1.2.json"


def test_archive_rejects_path_escape(fs):
    with pytest.raises(ArchiveError):
        fs.write_new("../outside.json", b"x")


def test_unsafe_claim_numbers_get_hashed_filenames():
    from bcbsma_archive.archive import safe_component
    assert safe_component("26001AAA00") == "26001AAA00"
    assert safe_component("../../etc").startswith("claim-")
    assert safe_component("A B").startswith("claim-")


def test_24_migration_compatibility(tmp_path):
    db = tmp_path / "old.sqlite3"
    conn = connect(db, apply_migrations=False)
    migrate(conn, target=1)
    assert current_version(conn) == 1
    conn.execute("INSERT INTO capture_runs(run_id, started_at, scope, collector_version, status) VALUES"
                 " ('r-old', '2026-01-01T00:00:00+00:00', 'default', 'old', 'complete')")
    conn.execute("INSERT INTO capture_segments(segment_id, run_id, segment_no, kind, started_at) VALUES"
                 " ('s-old', 'r-old', 1, 'initial', '2026-01-01T00:00:00+00:00')")
    conn.execute("INSERT INTO raw_responses(response_id, run_id, segment_id, endpoint, retrieved_at, http_method,"
                 " http_status, url, acquisition, request_metadata, response_metadata, body, body_size, raw_sha256,"
                 " archive_path) VALUES ('x', 'r-old', 's-old', 'my-claims', '2026-01-01T00:00:00+00:00', 'GET', 200, 'u', 'observed', '{}',"
                 " '{}', X'7B7D', 2, 'h', 'captures/r-old/index/my-claims.json')")
    conn.close()
    conn = connect(db)  # upgrades
    assert current_version(conn) == LATEST_VERSION
    assert conn.execute("SELECT COUNT(*) FROM raw_responses").fetchone()[0] == 1
    assert [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")] == \
        list(range(1, LATEST_VERSION + 1))
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


def test_newer_schema_is_refused(tmp_path):
    db = tmp_path / "new.sqlite3"
    conn = connect(db)
    conn.execute(f"PRAGMA user_version = {LATEST_VERSION + 1}")
    conn.close()
    with pytest.raises(SchemaTooNewError):
        connect(db)


def test_database_file_permissions(settings, conn):
    assert oct(settings.db_path.stat().st_mode & 0o777) == "0o600"
    assert oct(settings.archive_root.stat().st_mode & 0o777) == "0o700"


def test_migration_10_widens_run_status_in_place(tmp_path):
    """Upgrading a schema-9 archive that holds runs: rows untouched, new status accepted after reopening,
    unknown statuses still refused, and the table SQL identical to a fresh archive's."""
    old = tmp_path / "old.sqlite3"
    c = sqlite3.connect(old)
    c.execute("PRAGMA foreign_keys = ON")
    migrate(c, target=9)
    c.execute("INSERT INTO capture_runs(run_id, started_at, scope, collector_version, status) VALUES"
              " ('r1', 't', 'default', 'v', 'incomplete')")
    c.commit()
    assert migrate(c, target=10) == [10]
    c.close()
    c = sqlite3.connect(old)
    assert [r[0] for r in c.execute("PRAGMA integrity_check")] == ["ok"]
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert c.execute("SELECT status FROM capture_runs").fetchall() == [("incomplete",)]
    c.execute("INSERT INTO capture_runs(run_id, started_at, scope, collector_version, status) VALUES"
              " ('r2', 't', 'default', 'v', 'lookups_only')")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO capture_runs(run_id, started_at, scope, collector_version, status) VALUES"
                  " ('r3', 't', 'default', 'v', 'partial')")
    fresh = sqlite3.connect(tmp_path / "fresh.sqlite3")
    migrate(fresh, target=10)
    q = "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
    assert c.execute(q).fetchall() == fresh.execute(q).fetchall()


def test_migration_10_aborts_if_the_status_check_is_not_the_expected_text(tmp_path):
    from bcbsma_archive import migrations

    c = sqlite3.connect(tmp_path / "a.sqlite3")
    migrate(c, target=9)
    c.execute("PRAGMA writable_schema = ON")
    c.execute("UPDATE sqlite_master SET sql = replace(sql, 'interrupted'',''failed', 'interrupted'', ''failed')"
              " WHERE name = 'capture_runs'")
    c.execute("PRAGMA writable_schema = OFF")
    c.commit()
    with pytest.raises(sqlite3.Error):
        migrations.migrate(c)
    assert current_version(c) == 9
