"""Regression tests for the 2026-11-10 review: scoped history, acquisition segments,
preserved failure bodies, and standalone snapshot verification."""

import json
import shutil

import pytest
import synthetic as syn
from fakes import SECRET_TOKEN, FakePortal, Reply, factory

from bcbsma_archive import cli
from bcbsma_archive import repository as repo
from bcbsma_archive.config import load_settings
from bcbsma_archive.reports import claim_history, current_claims, diff_runs
from bcbsma_archive.snapshot import SnapshotError, verify_snapshot, write_snapshot
from bcbsma_archive.verify import verify_run


def portal(details: dict, member=None):
    return FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c, member=member) for c in details])),
                      {c: syn.dumps(d) for c, d in details.items()})


def scoped(archive_root, scope):
    return load_settings(archive_root, {"scope": scope, "request_interval_seconds": 1.0,
                                        "request_jitter_seconds": 0.0})


def count(conn, table, where="1=1", params=()):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


# --- P1: claim history scoped to coverage --------------------------------------


def test_same_claim_number_in_two_scopes_never_shares_history(make_collector, conn, archive_root):
    a, b = scoped(archive_root, "subscriber"), scoped(archive_root, "spouse")
    ra = make_collector(factory(portal({"C1": syn.detail("C1", status="PENDING")})), a).capture()
    rb = make_collector(factory(portal({"C1": syn.detail("C1", status="DENIED", member=syn.FAKE_DEPENDENT)},
                                       member=syn.FAKE_DEPENDENT)), b).capture()
    assert ra.status == rb.status == "complete"
    versions = conn.execute("SELECT scope, version_seq, claim_status FROM claim_versions ORDER BY scope").fetchall()
    assert [tuple(v) for v in versions] == [("spouse", 1, "DENIED"), ("subscriber", 1, "PENDING")]
    assert count(conn, "claim_changes") == 0  # no cross-scope "PENDING -> DENIED"
    assert {(r["scope"], r["claim_status"]) for r in current_claims(conn)} == {("subscriber", "PENDING"),
                                                                                ("spouse", "DENIED")}

    # A later subscriber capture compares only against the subscriber history.
    make_collector(factory(portal({"C1": syn.detail("C1", status="COMPLETED")})), a).capture()
    ch = conn.execute("SELECT scope, previous_value, current_value FROM claim_changes"
                      " WHERE json_path = '$.claimStatus'").fetchall()
    assert [(r[0], json.loads(r[1]), json.loads(r[2])) for r in ch] == [("subscriber", "PENDING", "COMPLETED")]
    h = claim_history(conn, "C1", scope="spouse")
    assert [v["version_seq"] for v in h["versions"]] == [1] and h["changes"] == []
    assert len(claim_history(conn, "C1")["versions"]) == 3

    # Explicit cross-scope diffs never pair claims.
    d = diff_runs(conn, ra.run_id, rb.run_id)
    assert d["same_scope"] is False and d["claims"] == [] and d["claims_compared"] == 0


def test_claim_absence_only_reported_within_its_scope(make_collector, conn, archive_root, capsys):
    make_collector(factory(portal({"C1": syn.detail("C1")})), scoped(archive_root, "subscriber")).capture()
    make_collector(factory(portal({"C9": syn.detail("C9")})), scoped(archive_root, "spouse")).capture()
    assert cli.main(["--archive", str(archive_root), "claim", "C1"]) == 0
    assert "Absent from" not in capsys.readouterr().out


# --- P1: resumed captures span several acquisition sessions ---------------------


def test_resume_records_separate_segments_and_window(make_collector, conn, fs, archive_root, capsys):
    claims = {c: syn.detail(c) for c in ("A1", "B2", "C3")}
    p1 = portal(claims)
    p1.script("B2", Reply(status=401))
    first = make_collector(factory(p1)).capture()
    res = make_collector(factory(portal(claims))).resume(first.run_id)
    assert res.status == "complete"
    segs = repo.run_segments(conn, first.run_id)
    assert [(s["segment_no"], s["kind"], s["observations"]) for s in segs] == [(1, "initial", 1), (2, "resume", 2)]
    assert all(s["started_at"] and s["ended_at"] and s["session_established_at"] for s in segs)
    assert segs[0]["outcome"].startswith("interrupted") and segs[1]["outcome"] == "complete"
    obs = {r[0]: r[1] for r in conn.execute(
        "SELECT o.claim_number, s.segment_no FROM claim_observations o JOIN capture_segments s USING (segment_id)")}
    assert obs == {"A1": 1, "B2": 2, "C3": 2}
    first_at, last_at = repo.observation_window(conn, first.run_id)
    assert first_at < last_at
    m = json.loads((fs.run_dir(first.run_id) / "manifest.2.json").read_text())
    assert m["observation_window"]["acquisition_segments"] == 2 and len(m["segments"]) == 2
    assert cli.main(["--archive", str(archive_root), "history"]) == 0
    assert "not simultaneously" in capsys.readouterr().out


# --- P1: unsuccessful bodies preserved as separate evidence ----------------------


def test_non_200_bodies_are_preserved_but_never_observations(make_collector, conn, fs):
    p = portal({c: syn.detail(c) for c in ("A1", "B2")})
    p.script("A1", Reply(status=503, body=b"<html>busy</html>"))
    p.script("B2", Reply(status=404, body=b'{"error":"CLAIM_NOT_FOUND"}'))
    res = make_collector(factory(p)).capture()
    assert res.status == "incomplete" and (res.successful, res.failed) == (1, 1)
    rows = conn.execute("SELECT claim_number, http_status, body, archive_path, redacted FROM failed_responses"
                        " ORDER BY claim_number").fetchall()
    assert [(r[0], r[1], bytes(r[2])) for r in rows] == [("A1", 503, b"<html>busy</html>"),
                                                         ("B2", 404, b'{"error":"CLAIM_NOT_FOUND"}')]
    assert rows[1]["archive_path"].endswith("failures/B2.http404.body")
    assert fs.read(rows[1]["archive_path"]) == b'{"error":"CLAIM_NOT_FOUND"}'
    assert count(conn, "fetch_attempts", "failed_response_id IS NOT NULL") == 2
    assert count(conn, "claim_observations", "claim_number = 'B2'") == 0
    assert count(conn, "raw_responses", "claim_number = 'B2'") == 0
    assert verify_run(conn, fs, res.run_id).ok
    m = json.loads((fs.run_dir(res.run_id) / "manifest.json").read_text())
    assert {f["http_status"] for f in m["failed_responses"]} == {503, 404}

    f = fs.root / rows[1]["archive_path"]
    f.chmod(0o600)
    f.write_bytes(b"{}")
    assert "file_hash_mismatch" in {pr.kind for pr in verify_run(conn, fs, res.run_id).errors}


def test_failure_body_echoing_a_secret_is_redacted(make_collector, conn, settings):
    p = portal({"A1": syn.detail("A1")})
    p.script("A1", Reply(status=401, body=f'{{"error":"bad token","echo":"{SECRET_TOKEN}"}}'.encode()))
    make_collector(factory(p)).capture()
    row = conn.execute("SELECT body, redacted, original_sha256, raw_sha256 FROM failed_responses").fetchone()
    assert row["redacted"] == 1 and row["original_sha256"] and row["original_sha256"] != row["raw_sha256"]
    assert b"REDACTED" in bytes(row["body"])
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    for path in settings.archive_root.rglob("*"):
        if path.is_file():
            assert SECRET_TOKEN.split()[1].encode() not in path.read_bytes()


# --- P1: snapshots labelled, gated and independently verifiable ------------------


def test_partial_snapshot_is_labelled_and_verifies_standalone(make_collector, conn, fs, tmp_path, capsys):
    p = portal({c: syn.detail(c) for c in ("A1", "B2")})
    p.script("B2", Reply(status=404, body=b"{}"))
    res = make_collector(factory(p)).capture()
    snap = write_snapshot(conn, fs, tmp_path / "snaps", res.run_id)
    assert snap.name.endswith("_PARTIAL-incomplete")
    status = (snap / "SNAPSHOT_STATUS.txt").read_text()
    assert status.startswith("SNAPSHOT STATUS: PARTIAL-incomplete") and "Claims failed:      1" in status
    assert (snap / f"captures/{res.run_id}/failures/B2.http404.body").is_file()

    # Verify a copy far away from the live archive, which is then moved aside entirely.
    copy = tmp_path / "elsewhere" / snap.name
    shutil.copytree(snap, copy)
    fs.root.rename(tmp_path / "live-archive-moved")
    assert verify_snapshot(copy) == []
    assert cli.main(["--archive", str(tmp_path / "nowhere"), "verify-snapshot", str(copy)]) == 0
    assert "PARTIAL-incomplete" in capsys.readouterr().out

    claim_file = copy / f"captures/{res.run_id}/claims/A1.json"
    claim_file.chmod(0o600)
    claim_file.write_bytes(b"{}")
    (copy / "extra.txt").write_text("x")
    problems = verify_snapshot(copy)
    assert any("hash mismatch" in p and "A1.json" in p for p in problems)
    assert any("file copy differs" in p for p in problems)
    assert "unlisted file extra.txt" in problems
    assert cli.main(["--archive", str(tmp_path / "nowhere"), "verify-snapshot", str(copy)]) == 20


def test_complete_snapshot_label(make_collector, conn, fs, tmp_path):
    res = make_collector(factory(portal({"A1": syn.detail("A1")}))).capture()
    assert write_snapshot(conn, fs, tmp_path / "s", res.run_id).name.endswith("_COMPLETE-VERIFIED")


def test_snapshot_gate_blocks_publication(make_collector, conn, fs, tmp_path, monkeypatch):
    import bcbsma_archive.snapshot as snapmod

    res = make_collector(factory(portal({"A1": syn.detail("A1")}))).capture()
    monkeypatch.setattr(snapmod, "verify_snapshot", lambda folder: ["simulated problem"])
    with pytest.raises(SnapshotError):
        write_snapshot(conn, fs, tmp_path / "s", res.run_id)
    published = [p for p in (tmp_path / "s").iterdir() if not p.name.startswith(".")]
    assert published == []  # only the hidden .partial staging folder remains, for inspection


def test_validation_issues_are_scoped(make_collector, conn, archive_root):
    """Same claim number in two scopes with different validation problems: neither leaks into the other."""
    a, b = scoped(archive_root, "subscriber"), scoped(archive_root, "spouse")
    pa = portal({"C1": syn.detail("C1")})
    pa.details["C1"] = b"<html>maintenance</html>"  # invalid_json in scope a
    make_collector(factory(pa), a).capture()
    pb = portal({"C1": syn.detail("C1")})
    pb.details["C1"] = syn.dumps(syn.detail("ZZ9"))  # claim_number_mismatch in scope b
    make_collector(factory(pb), b).capture()
    assert {i["reason"] for i in claim_history(conn, "C1", scope="subscriber")["validation_issues"]} == {"invalid_json"}
    assert {i["reason"] for i in claim_history(conn, "C1", scope="spouse")["validation_issues"]} == \
        {"claim_number_mismatch"}
    assert {(i["scope"], i["reason"]) for i in claim_history(conn, "C1")["validation_issues"]} == \
        {("subscriber", "invalid_json"), ("spouse", "claim_number_mismatch")}
