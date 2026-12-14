"""Upgrades with automatic backup, upgrade preview, and verifying snapshots made by older versions.

``tests/fixtures/v0.1.0`` was produced by the tagged v0.1.0 code itself (synthetic claims): a schema-3 archive
and the snapshot it published.
"""

import hashlib
import shutil
import sqlite3
from pathlib import Path

import pytest
import synthetic as syn
from fakes import FakePortal, factory

from bcbsma_archive import cli
from bcbsma_archive.backup import backup_database, verify_backup
from bcbsma_archive.db import connect
from bcbsma_archive.migrations import LATEST_VERSION
from bcbsma_archive.snapshot import snapshot_info, verify_snapshot, write_snapshot

FIXTURE = Path(__file__).parent / "fixtures" / "v0.1.0"


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture
def old_archive(tmp_path) -> Path:
    root = tmp_path / "old-archive"
    shutil.copytree(FIXTURE / "archive", root)
    return root


def evidence_hashes(db: Path) -> list:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return sorted(c.execute("SELECT response_id, raw_sha256, canonical_sha256, archive_path FROM raw_responses"))
    finally:
        c.close()


def main(root, *args):
    return cli.main(["--archive", str(root), *args])


# --- old snapshots ------------------------------------------------------------------


def test_v010_snapshot_verifies_with_current_code():
    snap = FIXTURE / "snapshot"
    assert verify_snapshot(snap) == []
    info = snapshot_info(snap)
    assert info["schema_version"] == 3 and info["generator"].endswith("/0.1.0")
    assert info["label"] == "COMPLETE-VERIFIED"


def test_v010_snapshot_tampering_is_still_detected(tmp_path):
    snap = tmp_path / "snap"
    shutil.copytree(FIXTURE / "snapshot", snap)
    claim = next((snap / "captures").rglob("claims/*.json"))
    claim.write_bytes(claim.read_bytes().replace(b"DENIED", b"PAID"))
    assert any("hash mismatch" in p for p in verify_snapshot(snap))


def test_verify_all_snapshots_of_mixed_versions(tmp_path, make_collector, conn, fs, archive_root, capsys):
    snaps = tmp_path / "snaps"
    shutil.copytree(FIXTURE / "snapshot", snaps / (FIXTURE / "snapshot").name)
    p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry("A1")])), {"A1": syn.dumps(syn.detail("A1"))})
    res = make_collector(factory(p)).capture()
    write_snapshot(conn, fs, snaps, res.run_id)
    (archive_root / "config.toml").write_text(f'snapshot_dir = "{snaps}"\n')
    assert main(archive_root, "verify-snapshot", "--all") == 0
    out = capsys.readouterr().out
    from bcbsma_archive import collector_version

    assert "2 of 2 snapshot(s) verified" in out and "/0.1.0" in out and collector_version() in out
    (snaps / ".20990101T000000Z_deadbeef_COMPLETE-VERIFIED.partial-abcd1234").mkdir()
    assert main(archive_root, "verify-snapshot", "--all") == 20
    assert "never published" in capsys.readouterr().out


# --- upgrade preview ----------------------------------------------------------------


def test_dry_run_shows_changes_and_touches_nothing(old_archive, capsys):
    db = old_archive / "archive.sqlite3"
    before_sha, before_files = sha(db), sorted(p.name for p in old_archive.rglob("*"))
    assert main(old_archive, "upgrade", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "Archive schema 3; this version of bcbsma uses schema" in out
    from bcbsma_archive.migrations import MIGRATIONS

    for m in MIGRATIONS[3:]:
        assert f"migration {m.version} ({m.release})" in out
    assert "evidence rows unchanged: yes" in out and "claim keys added 2" in out
    assert sha(db) == before_sha and sorted(p.name for p in old_archive.rglob("*")) == before_files
    assert not list(old_archive.glob(".upgrade-preview-*")) and not (old_archive / "backups").exists() or \
        not any((old_archive / "backups").iterdir())


def test_dry_run_reports_link_changes_from_linker_upgrade(make_collector, conn, settings, archive_root, capsys):
    base = "1002607012345"
    for claims in ({base + "00": "DENIED"}, {base + "02": "COMPLETED"}):
        entries = [dict(syn.index_entry(c), claimType="MEDICAL") for c in claims]
        p = FakePortal(syn.dumps(syn.index_doc(entries)),
                       {c: syn.dumps(syn.detail(c, status=s, claimType="MEDICAL")) for c, s in claims.items()})
        make_collector(factory(p)).capture()
    conn.execute("UPDATE claim_links SET linker_version = 'adjustment-suffix-v1', retrospective_comparison = NULL")
    assert main(archive_root, "upgrade", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "links built by adjustment-suffix-v1" in out
    assert "changed 1" in out and "retrospective_comparison: None -> 0" in out
    assert conn.execute("SELECT linker_version FROM claim_links").fetchone()[0] == "adjustment-suffix-v1"


# --- upgrade with automatic backup -------------------------------------------------------


def test_upgrade_makes_verified_backup_first(old_archive, capsys):
    db = old_archive / "archive.sqlite3"
    evidence = evidence_hashes(db)
    assert main(old_archive, "upgrade") == 0
    out = capsys.readouterr().out
    assert f"Upgraded schema 3 -> {LATEST_VERSION}" in out and "verify: 0 error(s)" in out
    backups = sorted((old_archive / "backups").glob("*.sqlite3"))
    assert len(backups) == 1 and f"pre-upgrade-schema3-to-{LATEST_VERSION}" in backups[0].name
    assert verify_backup(backups[0]) == []
    assert oct(backups[0].stat().st_mode & 0o777) == "0o400"
    b = sqlite3.connect(f"file:{backups[0]}?mode=ro", uri=True)
    assert b.execute("PRAGMA user_version").fetchone()[0] == 3
    b.close()
    assert evidence_hashes(db) == evidence
    c = connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == LATEST_VERSION
    ev = c.execute("SELECT detail FROM audit_events WHERE event_type = 'schema_upgraded'").fetchone()
    assert backups[0].name in ev[0]
    c.close()
    assert main(old_archive, "upgrade") == 0
    assert "Already current." in capsys.readouterr().out
    assert len(list((old_archive / "backups").glob("*.sqlite3"))) == 1


def test_any_command_on_old_archive_backs_up_before_migrating(old_archive, capsys):
    assert main(old_archive, "history") == 0
    err = capsys.readouterr().err
    assert f"Upgraded archive schema 3 -> {LATEST_VERSION}" in err and "Backup of the previous archive" in err
    assert len(list((old_archive / "backups").glob("*.sqlite3"))) == 1


def test_new_archive_needs_no_backup(archive_root):
    connect(archive_root / "archive.sqlite3").close()
    assert not (archive_root / "backups").exists()


def test_failed_migration_leaves_backup_and_old_schema(old_archive, monkeypatch):
    import bcbsma_archive.db as dbmod

    def broken(conn, target=None):
        raise RuntimeError("simulated migration failure")

    monkeypatch.setattr(dbmod, "migrate", broken)
    with pytest.raises(RuntimeError):
        connect(old_archive / "archive.sqlite3")
    assert len(list((old_archive / "backups").glob("*.sqlite3"))) == 1
    c = sqlite3.connect(old_archive / "archive.sqlite3")
    assert c.execute("PRAGMA user_version").fetchone()[0] == 3
    c.close()


def test_manual_backup_command(old_archive, tmp_path, capsys):
    assert main(old_archive, "upgrade") == 0
    capsys.readouterr()
    out_dir = tmp_path / "elsewhere"
    assert main(old_archive, "backup", "--output-dir", str(out_dir)) == 0
    assert main(old_archive, "backup", "--output-dir", str(out_dir)) == 0  # same second: never overwrites
    made = sorted(out_dir.glob("*.sqlite3"))
    assert len(made) == 2 and all(verify_backup(p) == [] for p in made)
    assert "sha256" in capsys.readouterr().out


def test_backup_detects_tampering(old_archive):
    c = connect(old_archive / "archive.sqlite3", apply_migrations=False)
    info = backup_database(c, old_archive / "backups", "manual")
    c.close()
    info.path.chmod(0o600)
    data = bytearray(info.path.read_bytes())
    data[-1] ^= 0xFF
    info.path.write_bytes(bytes(data))
    assert "hash does not match .sha256 file" in verify_backup(info.path)


def test_stale_linker_is_rebuilt_with_backup(make_collector, conn, archive_root, capsys):
    p = FakePortal(syn.dumps(syn.index_doc([dict(syn.index_entry("100260701234502"), claimType="MEDICAL")])),
                   {"100260701234502": syn.dumps(syn.detail("100260701234502", claimType="MEDICAL"))})
    make_collector(factory(p)).capture()
    conn.execute("UPDATE claim_links SET linker_version = 'adjustment-suffix-v1'")
    assert main(archive_root, "upgrade") == 0
    out = capsys.readouterr().out
    assert "Backup before rebuilding links" in out and "derived links rebuilt" in out
    assert {r[0] for r in conn.execute("SELECT linker_version FROM claim_links")} == {"adjustment-suffix-v2"}
    assert len(list((archive_root / "backups").glob("*pre-relink*.sqlite3"))) == 1


def test_version_note_for_prerelease_snapshots():
    from bcbsma_archive.snapshot import _version_note

    assert _version_note("bcbsma-claims-archive/0.1.0", 3) is None
    assert "pre-release" in _version_note("bcbsma-claims-archive/0.1.0", 5)
    assert _version_note("bcbsma-claims-archive/0.2.0", 6) is None
    assert _version_note(None, 5) is None


def test_relink_only_upgrade_wording(make_collector, conn, archive_root, capsys):
    p = FakePortal(syn.dumps(syn.index_doc([dict(syn.index_entry("100260701234502"), claimType="MEDICAL")])),
                   {"100260701234502": syn.dumps(syn.detail("100260701234502", claimType="MEDICAL"))})
    make_collector(factory(p)).capture()
    conn.execute("UPDATE claim_links SET linker_version = 'adjustment-suffix-v1'")
    assert main(archive_root, "upgrade") == 0
    out = capsys.readouterr().out
    assert f"Schema already {LATEST_VERSION}; nothing migrated." in out and "->" not in out.split("Schema already")[0]
