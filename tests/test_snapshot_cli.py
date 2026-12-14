"""Snapshots for the synced case folder, reports and the CLI surface."""

import json
import sqlite3
from pathlib import Path

import pytest
import synthetic as syn
from fakes import SECRET_TOKEN, FakePortal, factory

from bcbsma_archive import cli
from bcbsma_archive.config import load_settings
from bcbsma_archive.hashing import sha256_hex
from bcbsma_archive.snapshot import write_snapshot


def _two_captures(make_collector):
    def portal(details):
        claims = list(details)
        return FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in claims])),
                          {c: syn.dumps(d) for c, d in details.items()})

    r1 = make_collector(factory(portal({"A1": syn.detail("A1", status="PENDING"), "B2": syn.detail("B2")}))).capture()
    r2 = make_collector(factory(portal({"A1": syn.detail("A1", status="DENIED", amountOwed=125)}))).capture()
    return r1, r2


def test_snapshot_is_complete_readonly_and_hash_verified(make_collector, conn, fs, tmp_path):
    r1, _ = _two_captures(make_collector)
    dest = tmp_path / "Dropbox" / "BCBSMA-Claims-Snapshots"
    snap = write_snapshot(conn, fs, dest, r1.run_id)
    assert snap.parent == dest and not any(p.name.startswith(".") for p in dest.iterdir())
    manifest = json.loads((snap / "SNAPSHOT_MANIFEST.json").read_text())
    for entry in manifest["files"]:
        f = snap / entry["path"]
        assert sha256_hex(f.read_bytes()) == entry["sha256"]
        assert oct(f.stat().st_mode & 0o777) == "0o400"
    assert (snap / f"captures/{r1.run_id}/claims/A1.json").read_bytes() == \
        (fs.run_dir(r1.run_id) / "claims" / "A1.json").read_bytes()
    db = sqlite3.connect(snap / "archive.sqlite3")
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert db.execute("SELECT COUNT(*) FROM raw_responses").fetchone()[0] >= 3
    db.close()
    assert not list(snap.glob("*-wal"))
    # a second snapshot never replaces the first
    snap2 = write_snapshot(conn, fs, dest, r1.run_id)
    assert snap2 != snap and snap.exists()


def run_cli(archive_root, *args):
    return cli.main(["--archive", str(archive_root), *args])


def test_cli_reports(make_collector, archive_root, capsys):
    r1, r2 = _two_captures(make_collector)
    assert run_cli(archive_root, "history") == 0
    out = capsys.readouterr().out
    assert r1.run_id[:8] in out and "complete" in out

    assert run_cli(archive_root, "claims") == 0
    assert "A1" in capsys.readouterr().out

    assert run_cli(archive_root, "claim", "A1") == 0
    out = capsys.readouterr().out
    assert "DENIED" in out and "$.claimStatus" in out

    assert run_cli(archive_root, "diff") == 0
    out = capsys.readouterr().out
    assert "absent from the later index" in out and "B2" in out and "[status]" in out

    assert run_cli(archive_root, "diff", "--from", r1.run_id, "--to", r2.run_id, "--json") == 0
    d = json.loads(capsys.readouterr().out)
    assert d["index_membership"]["absent_from_to_index"] == ["B2"]

    assert run_cli(archive_root, "report", "denials", "--json") == 0
    rows = json.loads(capsys.readouterr().out)
    assert {r["claim_status"] for r in rows} == {"PENDING", "DENIED"}

    assert run_cli(archive_root, "report", "amounts", "--json") == 0
    assert any(r["json_path"] == "$.amountOwed" for r in json.loads(capsys.readouterr().out))

    assert run_cli(archive_root, "report", "absent") == 0
    assert "absent_from_index" in capsys.readouterr().out


def test_cli_verify_exit_codes(make_collector, archive_root, fs, capsys):
    r1, _ = _two_captures(make_collector)
    assert run_cli(archive_root, "verify", "--all") == 0
    f = fs.run_dir(r1.run_id) / "claims" / "A1.json"
    f.chmod(0o600)
    f.write_bytes(b"{}")
    assert run_cli(archive_root, "verify", "--all") == 20
    assert "file_hash_mismatch" in capsys.readouterr().out


def test_cli_export(make_collector, archive_root, tmp_path, capsys):
    _two_captures(make_collector)
    assert run_cli(archive_root, "export", "--format", "csv") == 0
    path = capsys.readouterr().out.strip()
    text = Path(path).read_text()
    assert text.startswith("scope,member_name,member_role,claim_number,") and "A1" in text
    out = tmp_path / "x.json"
    assert run_cli(archive_root, "export", "--format", "json", "--output", str(out)) == 0
    doc = json.loads(out.read_text())
    assert {"claims", "changes", "runs"} <= set(doc)
    assert run_cli(archive_root, "export", "--format", "json", "--output", str(out)) == 1  # never overwrite


def test_cli_doctor_without_browser(archive_root, capsys):
    code = run_cli(archive_root, "doctor", "--skip-browser")
    out = capsys.readouterr().out
    assert "python" in out and "sqlite" in out
    assert code in (0, 30)


def test_cli_capture_without_gui_exits_auth_required(archive_root, monkeypatch, capsys):
    import bcbsma_archive.browser as browser

    monkeypatch.setattr(browser, "gui_session_available", lambda: False)
    assert run_cli(archive_root, "capture") == 12
    assert run_cli(archive_root, "history") == 0
    assert "interrupted" in capsys.readouterr().out


def test_config_file_and_validation(tmp_path):
    root = tmp_path / "a"
    root.mkdir()
    (root / "config.toml").write_text('scope = "household"\nsnapshot_dir = "~/snap"\n[retry]\nmax_attempts = 3\n')
    s = load_settings(root)
    assert s.scope == "household" and s.retry.max_attempts == 3 and s.snapshot_dir.name == "snap"
    with pytest.raises(ValueError):
        load_settings(root, {"request_interval_seconds": 0.1})
    (root / "config.toml").write_text('bogus = 1\n')
    with pytest.raises(ValueError):
        load_settings(root)


def test_scrub_removes_header_lines_and_tokens():
    from bcbsma_archive.credentials import SessionSecrets, scrub

    s = SessionSecrets({"Authorization": SECRET_TOKEN})
    text = f"call log:\n  - authorization: {SECRET_TOKEN}\n  - cookie: a=b\n"
    out = s.scrub(text)
    assert SECRET_TOKEN not in out and SECRET_TOKEN.split()[1] not in out and "a=b" not in out
    assert "REDACTED" in scrub("Bearer abc.def.ghi")
    with pytest.raises(TypeError):
        import pickle
        pickle.dumps(s)
