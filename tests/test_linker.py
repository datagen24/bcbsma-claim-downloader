"""Issue 0001 acceptance tests: reprocessing linker. Synthetic claim numbers only."""

import json

import pytest
import synthetic as syn
from fakes import FakePortal, Reply, factory

from bcbsma_archive import linker
from bcbsma_archive.config import load_settings
from bcbsma_archive.db import connect
from bcbsma_archive.migrations import migrate
from bcbsma_archive.models import parse_claim_number

BASE = "1002607012345"  # fictional 13-digit base; digits 4-8 "26070" = 2026, day 70
B00, B01, B02, B03, B04 = (BASE + s for s in ("00", "01", "02", "03", "04"))


def capture(make_collector, details: dict, *, fail: tuple = (), settings=None, claim_type="MEDICAL"):
    entries = []
    for c in details:
        e = syn.index_entry(c)
        e["claimType"] = claim_type
        entries.append(e)
    p = FakePortal(syn.dumps(syn.index_doc(entries)), {c: syn.dumps(d) for c, d in details.items()})
    for c in fail:
        p.script(c, Reply(status=404, body=b"{}"))
    return make_collector(factory(p), settings).capture()


def D(claim, **kw):
    kw.setdefault("claimType", "MEDICAL")
    return syn.detail(claim, **kw)


def links(conn, status=None):
    sql = "SELECT * FROM claim_links" + (" WHERE status = ?" if status else "") + " ORDER BY detected_at, rowid"
    return [dict(r) for r in conn.execute(sql, (status,) if status else ())]


def pairs(conn, status="active"):
    return {(r["from_claim_number"], r["to_claim_number"], r["link_type"]) for r in links(conn, status)}


def test_parser():
    k = parse_claim_number(B02, "Medical")
    assert (k.base, k.adjustment_seq, k.embedded_date) == (BASE, 2, "2026-03-11")
    assert parse_claim_number(B02, "MEDICAL") and parse_claim_number(B02, " medical ")
    assert parse_claim_number(B02, "Pharmacy") is None and parse_claim_number(B02, "Dental") is None
    assert parse_claim_number(BASE + "0", "Medical") is None
    assert parse_claim_number("10026070123AB", "Medical") is None
    assert parse_claim_number("100269991234500", "Medical").embedded_date is None  # day 999


def test_superseded_with_status_and_amount_diff(make_collector, conn, archive_root, capsys):
    capture(make_collector, {B00: D(B00, status="DENIED", amountOwed=900)})
    r2 = capture(make_collector, {B02: D(B02, status="COMPLETED", amountOwed=40)})
    assert pairs(conn) == {(B00, B02, "superseded")}
    link = links(conn)[0]
    assert link["reference_run_id"] == r2.run_id and link["from_version_id"] and link["to_version_id"]
    ch = {r["json_path"]: r for r in conn.execute("SELECT * FROM claim_link_changes")}
    assert json.loads(ch["$.claimStatus"]["previous_value"]) == "DENIED"
    assert json.loads(ch["$.claimStatus"]["current_value"]) == "COMPLETED"
    assert ch["$.claimStatus"]["is_material"] == 1 and ch["$.amountOwed"]["is_material"] == 1
    assert ch["$.claimNumber"]["is_material"] == 0 and ch["$.eobClaimNumber"]["is_material"] == 0
    assert ch["$.claimNumber"]["note"] == linker.EXPECTED_ID_NOTE
    assert conn.execute("SELECT COUNT(*) FROM claim_changes").fetchone()[0] == 0  # per-number history untouched


def test_same_number_identifier_change_still_material(make_collector, conn):
    capture(make_collector, {B00: D(B00)})
    capture(make_collector, {B00: D(B00, eobClaimNumber="CHANGED")})
    row = conn.execute("SELECT is_material FROM claim_changes WHERE json_path = '$.eobClaimNumber'").fetchone()
    assert row[0] == 1


def test_coexisting(make_collector, conn):
    capture(make_collector, {B00: D(B00), B02: D(B02)})
    assert pairs(conn) == {(B00, B02, "coexisting")}


def test_coexisting_after_gap(make_collector, conn):
    capture(make_collector, {B00: D(B00)})
    capture(make_collector, {})
    capture(make_collector, {B00: D(B00), B02: D(B02)})
    assert pairs(conn) == {(B00, B02, "coexisting")}


def test_reference_run_is_first_listing_and_diff_waits_for_observation(make_collector, conn):
    capture(make_collector, {B00: D(B00, status="DENIED")})
    rn = capture(make_collector, {B02: D(B02)}, fail=(B02,))
    link = links(conn)[0]
    assert (link["link_type"], link["reference_run_id"], link["to_version_id"]) == ("superseded", rn.run_id, None)
    assert conn.execute("SELECT COUNT(*) FROM claim_link_changes").fetchone()[0] == 0
    capture(make_collector, {B02: D(B02)})
    link = links(conn)[0]
    assert link["reference_run_id"] == rn.run_id and link["to_version_id"] is not None
    assert conn.execute("SELECT COUNT(*) FROM claim_link_changes WHERE json_path = '$.claimStatus'").fetchone()[0] == 1


def test_coexisting_predecessor_changing_later_does_not_move_link_diff(make_collector, conn):
    capture(make_collector, {B00: D(B00, status="PENDING"), B02: D(B02)})
    before = [tuple(r) for r in conn.execute("SELECT json_path, previous_value, current_value FROM claim_link_changes")]
    capture(make_collector, {B00: D(B00, status="DENIED"), B02: D(B02)})
    after = [tuple(r) for r in conn.execute("SELECT json_path, previous_value, current_value FROM claim_link_changes")]
    assert before == after


def test_chain_over_three_runs(make_collector, conn):
    capture(make_collector, {B00: D(B00)})
    capture(make_collector, {B02: D(B02)})
    capture(make_collector, {B04: D(B04)})
    assert pairs(conn) == {(B00, B02, "superseded"), (B02, B04, "superseded")}


def test_odd_sequences_ordered_numerically(make_collector, conn):
    capture(make_collector, {B03: D(B03), B01: D(B01)})
    assert (B01, B03, "coexisting") in pairs(conn)


def test_predecessor_unobserved(make_collector, conn):
    capture(make_collector, {B02: D(B02)})
    assert pairs(conn) == {(None, B02, "predecessor_unobserved")}
    assert conn.execute("SELECT COUNT(*) FROM claim_link_changes").fetchone()[0] == 0


def test_predecessor_seen_runs_earlier_still_linked(make_collector, conn):
    capture(make_collector, {B00: D(B00)})
    capture(make_collector, {})
    capture(make_collector, {})
    capture(make_collector, {B02: D(B02)})
    assert pairs(conn) == {(B00, B02, "superseded")}


def test_predecessor_observed_later_replaces_unobserved_link(make_collector, conn):
    capture(make_collector, {B02: D(B02)})
    capture(make_collector, {B00: D(B00), B02: D(B02)})
    # Reference run = first run listing B02, whose index did not list B00.
    assert pairs(conn) == {(B00, B02, "superseded")}
    old = links(conn, "replaced")
    assert len(old) == 1 and old[0]["link_type"] == "predecessor_unobserved"
    new = links(conn, "active")[0]
    assert old[0]["replaced_by_link_id"] == new["link_id"]


def test_number_between_linked_numbers_replaces_spanning_link(make_collector, conn):
    capture(make_collector, {B00: D(B00)})
    capture(make_collector, {B02: D(B02)})
    capture(make_collector, {B01: D(B01), B02: D(B02)})
    # B01 -> B02's reference run is run 2 (first listing of B02), where B01 was not listed.
    assert pairs(conn) == {(B00, B01, "superseded"), (B01, B02, "superseded")}
    replaced = links(conn, "replaced")
    assert [(r["from_claim_number"], r["to_claim_number"]) for r in replaced] == [(B00, B02)]
    by_id = {r["link_id"]: r for r in links(conn)}
    target = by_id[replaced[0]["replaced_by_link_id"]]
    assert (target["from_claim_number"], target["to_claim_number"]) == (B01, B02)


def test_claim_type_case_and_source(make_collector, conn):
    capture(make_collector, {B02: D(B02)}, claim_type="medical")
    row = conn.execute("SELECT claim_type_source FROM claim_keys WHERE claim_number = ?", (B02,)).fetchone()
    assert row[0] == "index"


def test_details_source_when_never_listed(conn, make_collector):
    # Only issue 0002 creates never-listed observations; simulate one by linking a key directly.
    capture(make_collector, {B02: D(B02)})
    p = linker._pass_for(conn, conn.execute("SELECT run_id FROM capture_runs").fetchone()[0])
    p._listed = {r: set() for r in p.pos}  # pretend no index listed it
    conn.execute("DELETE FROM claim_keys")
    assert linker._key_claim(p, B02) == BASE
    assert conn.execute("SELECT claim_type_source FROM claim_keys").fetchone()[0] == "details"


def test_no_cross_scope_links(make_collector, conn, archive_root):
    s = lambda scope: load_settings(archive_root, {"scope": scope, "request_interval_seconds": 1.0,  # noqa: E731
                                                   "request_jitter_seconds": 0.0})
    capture(make_collector, {B00: D(B00)}, settings=s("subscriber"))
    capture(make_collector, {B02: D(B02)}, settings=s("spouse"))
    assert pairs(conn) == {(None, B02, "predecessor_unobserved")}
    assert {r["scope"] for r in links(conn)} == {"spouse"}


@pytest.mark.parametrize("claim_type,numbers", [("Pharmacy", (B00, B02)), ("Dental", (B00, B02)),
                                                 ("MEDICAL", (BASE + "0", BASE + "002"))])
def test_unkeyed_numbers_never_linked(make_collector, conn, claim_type, numbers):
    capture(make_collector, {numbers[0]: D(numbers[0], claimType=claim_type)}, claim_type=claim_type)
    capture(make_collector, {numbers[1]: D(numbers[1], claimType=claim_type)}, claim_type=claim_type)
    assert links(conn) == [] and conn.execute("SELECT COUNT(*) FROM claim_keys").fetchone()[0] == 0


# --- idempotence, rebuild, locking ---------------------------------------------------


def _snapshot_derived(conn):
    ids = {r["link_id"]: (r["from_claim_number"], r["to_claim_number"]) for r in links(conn)}
    keys = sorted((tuple(r) for r in conn.execute("SELECT * FROM claim_keys")), key=repr)
    ls = sorted(((r["scope"], r["claim_base"], r["from_claim_number"], r["to_claim_number"], r["link_type"],
                 r["reference_run_id"], r["from_version_id"], r["to_version_id"], r["basis"], r["status"],
                 ids.get(r["replaced_by_link_id"]), r["linker_version"]) for r in links(conn)), key=repr)
    changes = sorted(((ids[r["link_id"]], r["scope"], r["claim_number"], r["from_version_id"], r["to_version_id"],
                      r["from_observation_id"], r["to_observation_id"], r["json_path"], r["change_type"],
                      r["category"], r["is_material"], r["previous_value"], r["current_value"], r["note"])
                     for r in conn.execute("SELECT * FROM claim_link_changes")), key=repr)
    return keys, ls, changes


def _history(make_collector):
    capture(make_collector, {B02: D(B02, status="PENDING")})
    capture(make_collector, {B00: D(B00, status="DENIED"), B02: D(B02, status="PENDING")}, fail=(B02,))
    capture(make_collector, {B00: D(B00, status="ADJUSTED"), B02: D(B02, status="PAID")})
    capture(make_collector, {B01: D(B01), B04: D(B04)})


def test_relink_is_idempotent(make_collector, conn):
    _history(make_collector)
    before = linker.derived_counts(conn)
    run_id = conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at DESC").fetchone()[0]
    linker.run_after_capture(conn, run_id)  # "finalize twice"
    linker.relink(conn)
    linker.relink(conn)
    assert linker.derived_counts(conn) == before


def test_rebuild_reproduces_everything(make_collector, conn):
    _history(make_collector)
    before = _snapshot_derived(conn)
    assert any(row[9] == "replaced" for row in before[1])
    linker.relink(conn, rebuild=True)
    assert _snapshot_derived(conn) == before
    assert conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type = 'linker_rebuilt'").fetchone()[0] == 1


def test_relink_respects_archive_lock(make_collector, archive_root):
    from bcbsma_archive import cli
    from bcbsma_archive.lock import ArchiveLock

    capture(make_collector, {B02: D(B02)})
    with ArchiveLock(archive_root):
        assert cli.main(["--archive", str(archive_root), "relink", "--rebuild"]) == 14
    c = connect(archive_root / "archive.sqlite3")
    assert c.execute("SELECT COUNT(*) FROM claim_links").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM audit_events WHERE event_type = 'linker_rebuilt'").fetchone()[0] == 0
    c.close()


# --- isolation ----------------------------------------------------------------------


def test_linker_failure_never_changes_capture_result(make_collector, conn, monkeypatch, fs, tmp_path):
    from bcbsma_archive import snapshot

    ok = capture(make_collector, {B00: D(B00)})

    def boom(*a, **kw):
        raise RuntimeError("simulated linker failure")

    monkeypatch.setattr(linker, "link_run", boom)
    res = capture(make_collector, {B02: D(B02)})
    assert (res.status, res.exit_code, res.successful, res.failed) == (ok.status, ok.exit_code, 1, 0)
    assert conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type = 'linker_failed' AND run_id = ?",
                        (res.run_id,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM claim_links").fetchone()[0] == 0
    snap = snapshot.write_snapshot(conn, fs, tmp_path / "snaps", res.run_id)
    assert "linker did not complete" in (snap / "SNAPSHOT_STATUS.txt").read_text()


def test_linker_writes_only_derived_tables_and_audit(make_collector, conn):
    from bcbsma_archive.migrations import DERIVED_TABLES

    capture(make_collector, {B00: D(B00)})
    r2 = capture(make_collector, {B02: D(B02)}, )
    conn.execute("DELETE FROM claim_link_changes")
    conn.execute("DELETE FROM claim_links")
    conn.execute("DELETE FROM claim_keys")
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    linker.run_after_capture(conn, r2.run_id)
    linker.relink(conn, rebuild=True)
    conn.set_trace_callback(None)
    writes = [s for s in statements if s.split(None, 1)[0].upper() in ("INSERT", "UPDATE", "DELETE")]
    assert writes
    for s in writes:
        words = s.replace("(", " ").split()
        table = words[2] if words[0].upper() in ("INSERT", "DELETE") else words[1]
        assert table in DERIVED_TABLES or (words[0].upper() == "INSERT" and table == "audit_events"), s


def test_no_evidence_table_references_derived_tables(conn):
    from bcbsma_archive.migrations import DERIVED_TABLES

    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for t in tables:
        if t in DERIVED_TABLES:
            continue
        for fk in conn.execute(f"PRAGMA foreign_key_list({t})"):
            assert fk["table"] not in DERIVED_TABLES, (t, fk["table"])


# --- migration 4 on a populated schema-3 archive ---------------------------------------


def test_migration_4_on_populated_schema_3(tmp_path, fs, settings, monkeypatch):
    import random

    from bcbsma_archive.archive import ArchiveFS
    from bcbsma_archive.collector import Collector
    from bcbsma_archive.verify import verify_all

    db = settings.db_path
    if db.exists():
        db.unlink()
    conn = connect(db, apply_migrations=False)
    migrate(conn, target=3)
    archive = ArchiveFS(settings.archive_root)
    from bcbsma_archive import repository

    empty_probe = {"requests": 0, "matched": 0, "outcomes": {}, "first_requested_at": None, "last_requested_at": None}
    monkeypatch.setattr(repository, "probe_window", lambda c, r: empty_probe)  # schema 3 has no probe table
    for details in ({B00: D(B00, status="DENIED")}, {B02: D(B02)}):
        p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in details])),
                       {c: syn.dumps(d) for c, d in details.items()})
        Collector(conn, archive, settings, factory(p), rng=random.Random(1), run_linker=False).capture()
    snap = tmp_path / "snaps"
    from bcbsma_archive.snapshot import verify_snapshot, write_snapshot

    run_id = conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at DESC").fetchone()[0]
    import bcbsma_archive.snapshot as snapmod

    with monkeypatch.context() as mp:  # v0.2 CSV export needs schema 4; a v0.1 snapshot had v0.1 CSVs
        mp.setattr(snapmod, "csv_bytes", lambda c, t: b"")
        folder = write_snapshot(conn, archive, snap, run_id)

    def state():
        tabs = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
                if r[0] not in ("sqlite_sequence", "schema_migrations", "claim_keys", "claim_links",
                                "claim_link_changes")]
        rows = {t: sorted(map(tuple, conn.execute(f"SELECT * FROM {t}"))) for t in tabs}
        trig = sorted(r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger'"))
        hashes = sorted(map(tuple, conn.execute("SELECT raw_sha256, canonical_sha256 FROM raw_responses")))
        return rows, trig, hashes

    before = state()
    verify_before = [(p.kind, p.path) for p in verify_all(conn, archive).problems]
    migrate(conn, target=4)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    rows_after, trig_after, hashes_after = state()
    assert rows_after == before[0] and trig_after == before[1] and hashes_after == before[2]
    assert [(p.kind, p.path) for p in verify_all(conn, archive).problems] == verify_before
    assert verify_snapshot(folder) == []
    migrate(conn)  # the current linker writes columns added by later migrations
    r = linker.relink(conn)
    assert r["predecessor_unobserved"] == 0 and r["superseded"] == 1
    conn.close()


# --- surfacing (0001 section 7) ------------------------------------------------------


def test_reports_present_reprocess_as_one_family(make_collector, conn, archive_root, capsys):
    import csv
    import io

    from bcbsma_archive import cli, reports
    from bcbsma_archive.export import csv_bytes

    r1 = capture(make_collector, {B00: D(B00, status="DENIED", amountOwed=900)})
    r2 = capture(make_collector, {B02: D(B02, status="COMPLETED", amountOwed=40)})
    run = lambda *a: cli.main(["--archive", str(archive_root), *a])  # noqa: E731

    d = reports.diff_runs(conn, r1.run_id, r2.run_id)
    assert d["index_membership"] == {"absent_from_to_index": [], "appeared_in_to_index": []}
    assert [(p["from_claim_number"], p["to_claim_number"]) for p in d["reprocessed"]] == [(B00, B02)]
    ch = {c["path"]: c for c in d["reprocessed"][0]["changes"]}
    assert ch["$.claimStatus"]["previous"] == "DENIED" and not ch["$.claimNumber"]["is_material"]
    assert d["observed_only_in_from"] == [] and d["observed_only_in_to"] == []
    assert run("diff") == 0
    out = capsys.readouterr().out
    assert f"Reprocessed: {B00} -> {B02}" in out and "suspected supersession; predecessor retrieved from index; relationship inferred" in out and "run diff" in out

    absent = [r for r in reports.absences(conn) if r["change"] == "absent_from_index"]
    assert absent[0]["explanation"].startswith(f"superseded by {B02}")

    rep = reports.reprocessed(conn)
    assert rep["links"][0]["owed_delta"] == "-860.00" and rep["links"][0]["to_status"] == "COMPLETED"
    assert run("report", "reprocessed") == 0
    out = capsys.readouterr().out
    assert "Reprocessed claims, linked by claim-number pattern." in out and "inferred" in out

    denials = reports.denial_history(conn)
    assert {r["claim_number"] for r in denials} == {B00, B02}  # the reversal is shown with the denial
    amounts = reports.changes_by_category(conn, ("financial",))
    assert any(r.get("from_claim_number") == B00 and r["json_path"] == "$.amountOwed" for r in amounts)

    claims = {r["claim_number"]: r for r in csv.DictReader(io.StringIO(csv_bytes(conn, "claims").decode()))}
    assert claims[B02]["supersedes"] == B00 and claims[B00]["superseded_by"] == B02
    assert claims[B02]["claim_base"] == BASE and claims[B02]["adjustment_seq"] == "2"
    changes = list(csv.DictReader(io.StringIO(csv_bytes(conn, "changes").decode())))
    linked = [r for r in changes if r["change_source"].startswith("reprocessing link")]
    assert linked and all(r["link_type"] == "superseded" and r["from_claim_number"] == B00 for r in linked)

    assert run("claim", B02) == 0
    out = capsys.readouterr().out
    assert "Claim family" in out and f"{B00} -> {B02}: suspected supersession" in out


def test_snapshot_status_reports_links(make_collector, conn, fs, tmp_path):
    from bcbsma_archive.snapshot import write_snapshot

    capture(make_collector, {B00: D(B00)})
    r2 = capture(make_collector, {B02: D(B02)})
    text = (write_snapshot(conn, fs, tmp_path / "s", r2.run_id) / "SNAPSHOT_STATUS.txt").read_text()
    assert "Reprocessing links detected in this run: 1" in text


def test_cli_relink_reports_counts(make_collector, archive_root, capsys):
    from bcbsma_archive import cli

    capture(make_collector, {B02: D(B02)})
    assert cli.main(["--archive", str(archive_root), "relink", "--rebuild"]) == 0
    out = capsys.readouterr().out
    assert "predecessor_unobserved 1" in out and "Rebuilt over 1 run(s)" in out


def test_resumed_run_completes_links_of_later_runs(make_collector, conn):
    """Incremental linking after a late resume matches a rebuild."""
    p1 = FakePortal(syn.dumps(syn.index_doc([dict(syn.index_entry(B00), claimType="MEDICAL")])),
                    {B00: syn.dumps(D(B00, status="DENIED"))})
    p1.script(B00, Reply(status=401))
    r1 = make_collector(factory(p1)).capture()
    assert r1.status == "interrupted"
    capture(make_collector, {B02: D(B02)})
    assert links(conn)[0]["to_version_id"] is None  # B00 not yet observed
    p1b = FakePortal(syn.dumps(syn.index_doc([dict(syn.index_entry(B00), claimType="MEDICAL")])),
                     {B00: syn.dumps(D(B00, status="DENIED"))})
    make_collector(factory(p1b)).resume(r1.run_id)
    link = links(conn)[0]
    assert link["to_version_id"] is not None and link["link_type"] == "superseded"
    before = _snapshot_derived(conn)
    linker.relink(conn, rebuild=True)
    assert _snapshot_derived(conn) == before
