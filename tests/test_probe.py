"""Issue 0002 acceptance tests: opt-in predecessor probe. Synthetic claim numbers only."""

import csv
import io
import json
import random

import pytest
import synthetic as syn
from fakes import FakePortal, Reply, factory

from bcbsma_archive import linker, reports
from bcbsma_archive import repository as repo
from bcbsma_archive.collector import Collector
from bcbsma_archive.config import load_settings
from bcbsma_archive.exitcodes import ExitCode

BASE = "1002607012345"
B00, B01, B02, B03, B04 = (BASE + s for s in ("00", "01", "02", "03", "04"))
OTHER = "2002608054321"  # second fictional base
O00, O02 = OTHER + "00", OTHER + "02"


def D(claim, **kw):
    kw.setdefault("claimType", "MEDICAL")
    return syn.detail(claim, **kw)


def entry(claim):
    return dict(syn.index_entry(claim), claimType="MEDICAL")


def run(conn, fs, settings, listed, *, served=None, scripts=None, probe=True, linker_on=True, limit=None,
        resume=None):
    """One capture. ``listed`` -> index + details; ``served`` -> unlisted numbers the portal still answers."""
    details = {c: syn.dumps(d) for c, d in {**listed, **(served or {})}.items()}
    portal = FakePortal(syn.dumps(syn.index_doc([entry(c) for c in listed])), details)
    for claim, replies in (scripts or {}).items():
        portal.script(claim, *replies)
    col = Collector(conn, fs, settings, factory(portal), rng=random.Random(3), run_linker=linker_on,
                    probe_predecessors=probe)
    res = col.resume(resume) if resume else col.capture(limit=limit)
    return res, portal, col


def requested(portal):
    return [c for e, c in portal.requests if e == "claim-details"]


def probes(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM probe_requests ORDER BY requested_at, rowid")]


def outcomes(conn):
    return {r["claim_number"]: r["outcome"] for r in probes(conn)}


# --- gating and targets -----------------------------------------------------------


def test_without_flag_no_unlisted_request(conn, fs, settings):
    _, portal, _ = run(conn, fs, settings, {B02: D(B02)}, served={B00: D(B00)}, probe=False)
    assert requested(portal) == [B02] and probes(conn) == []


@pytest.mark.parametrize("case", ["stopped", "failed", "limited"])
def test_incomplete_loop_makes_no_probe_requests(conn, fs, settings, case):
    listed = {O00: D(O00), B02: D(B02)}
    scripts = {"stopped": {B02: [Reply(status=401)]}, "failed": {B02: [Reply(status=404, body=b"{}")]},
               "limited": {}}[case]
    _, portal, _ = run(conn, fs, settings, listed, served={B00: D(B00)}, scripts=scripts,
                       limit=1 if case == "limited" else None)
    assert B00 not in requested(portal) and B01 not in requested(portal)
    assert probes(conn) == []


def test_resumed_run_that_completes_the_set_probes(conn, fs, settings):
    first, _, _ = run(conn, fs, settings, {B02: D(B02)}, scripts={B02: [Reply(status=401)]})
    _, portal, _ = run(conn, fs, settings, {B02: D(B02)}, served={B00: D(B00)}, resume=first.run_id)
    assert requested(portal) == [B02, B00, B01]


def test_targets_are_every_lower_sequence(conn, fs, settings):
    _, portal, _ = run(conn, fs, settings, {B04: D(B04), O02: D(O02)}, linker_on=False)
    assert requested(portal) == [B04, O02, B00, B01, B02, B03, O00, OTHER + "01"]
    assert conn.execute("SELECT COUNT(*) FROM claim_links").fetchone()[0] == 0  # linker off: tables empty
    assert conn.execute("SELECT COUNT(*) FROM claim_keys").fetchone()[0] == 0


def test_listed_observed_or_answered_numbers_are_not_requested(conn, fs, settings):
    run(conn, fs, settings, {B01: D(B01)}, probe=False)  # B01 listed and observed in an earlier run
    run(conn, fs, settings, {O02: D(O02)}, scripts={O00: [Reply(status=404, body=b"{}")]})  # O00 not_found
    # Run 2 also answered O01 with the fake portal's default 404 (not_found), so it is definitive too.
    _, portal, _ = run(conn, fs, settings, {B02: D(B02), O02: D(O02)})
    assert requested(portal)[2:] == [B00]  # B01 listed/observed, O00 and O01 already answered


def test_cap_exceeded_probes_nothing(conn, fs, archive_root):
    s = load_settings(archive_root, {"request_interval_seconds": 1.0, "request_jitter_seconds": 0.0,
                                     "probe_max_requests": 3})
    _, portal, _ = run(conn, fs, s, {B04: D(B04)})
    assert requested(portal) == [B04] and probes(conn) == []
    detail = json.loads(conn.execute("SELECT detail FROM audit_events WHERE event_type = 'probe_finished'")
                        .fetchone()[0])
    assert "exceeds probe_max_requests" in detail["reason"]


# --- responses ---------------------------------------------------------------------


def test_matched_predecessor_is_observed_and_linked(conn, fs, settings):
    # As on the live archive: an earlier run already recorded B02 with no captured predecessor.
    run(conn, fs, settings, {B02: D(B02, status="COMPLETED", amountOwed=40)}, probe=False)
    res, _, _ = run(conn, fs, settings, {B02: D(B02, status="COMPLETED", amountOwed=40)},
                    served={B00: D(B00, status="DENIED", amountOwed=900)},
                    scripts={B01: [Reply(status=404, body=b"{}")]})
    assert outcomes(conn) == {B00: "matched", B01: "not_found"}
    assert conn.execute("SELECT COUNT(*) FROM claim_observations WHERE claim_number = ?", (B00,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM claim_link_changes").fetchone()[0] > 0
    links = {(r["from_claim_number"], r["to_claim_number"], r["link_type"], r["status"])
             for r in conn.execute("SELECT * FROM claim_links")}
    assert links == {(None, B02, "predecessor_unobserved", "replaced"), (B00, B02, "superseded", "active")}
    key = conn.execute("SELECT claim_type_source FROM claim_keys WHERE claim_number = ?", (B00,)).fetchone()[0]
    assert key == "details"
    ch = conn.execute("SELECT previous_value, current_value FROM claim_link_changes"
                      " WHERE json_path = '$.claimStatus'").fetchone()
    assert (json.loads(ch[0]), json.loads(ch[1])) == ("DENIED", "COMPLETED")
    assert res.status == "complete"


def test_404_and_mismatch(conn, fs, settings):
    run(conn, fs, settings, {B02: D(B02)}, served={B01: D(B02)},  # B01 answered with B02's body
        scripts={B00: [Reply(status=404, body=b'{"error":"none"}')]})
    assert outcomes(conn) == {B00: "not_found", B01: "mismatch"}
    assert conn.execute("SELECT COUNT(*) FROM claim_observations WHERE claim_number IN (?, ?)",
                        (B00, B01)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM failed_responses WHERE claim_number = ?", (B00,)).fetchone()[0] == 1
    assert conn.execute("SELECT reason FROM claim_validation_issues WHERE claim_number = ?",
                        (B01,)).fetchone()[0] == "claim_number_mismatch"


@pytest.mark.parametrize("reply,outcome,ends", [
    (Reply(status=401), "auth_error", True),
    (Reply(status=429, headers={"Retry-After": "120"}), "rate_limited", True),
    (Reply(status=503), "http_error", False),
    (Reply(error="connection reset"), "network_error", False),
])
def test_ending_and_inconclusive_responses(conn, fs, settings, reply, outcome, ends):
    baseline, _, _ = run(conn, fs, settings, {O00: D(O00)}, probe=False)
    res, portal, col = run(conn, fs, settings, {B02: D(B02), O00: D(O00)}, scripts={B00: [reply]})
    assert outcomes(conn)[B00] == outcome
    assert (B01 in requested(portal)) is (not ends)
    assert 120 not in portal.sleeps  # never waits on Retry-After
    assert (res.status, res.exit_code, res.successful, res.failed) == (baseline.status, baseline.exit_code, 2, 0)
    assert col._consecutive_forbidden == 0 and col._consecutive_failures == 0


def test_two_consecutive_403_end_probe_and_stay_eligible(conn, fs, settings):
    scripts = {B00: [Reply(status=403)], B01: [Reply(status=403)]}
    res, portal, col = run(conn, fs, settings, {B03: D(B03)}, scripts=scripts)
    assert requested(portal) == [B03, B00, B01]  # B02 never requested
    assert outcomes(conn) == {B00: "forbidden_unconfirmed", B01: "forbidden_unconfirmed"}
    assert res.status == "complete" and col._consecutive_forbidden == 0
    _, portal2, _ = run(conn, fs, settings, {B03: D(B03)})
    assert requested(portal2) == [B03, B00, B01, B02]  # re-probed


def test_403_confirmed_by_next_response(conn, fs, settings):
    run(conn, fs, settings, {B02: D(B02)}, scripts={B00: [Reply(status=403)], B01: [Reply(status=404, body=b"{}")]})
    assert outcomes(conn) == {B00: "forbidden", B01: "not_found"}
    _, portal, _ = run(conn, fs, settings, {B02: D(B02)})
    assert requested(portal) == [B02]  # both definitive: never asked again


@pytest.mark.parametrize("follow", [None, Reply(status=401), Reply(status=500), Reply(error="reset")])
def test_403_unconfirmed(conn, fs, settings, follow):
    listed = {B01: D(B01)} if follow is None else {B02: D(B02)}  # B01 -> only target B00 (403 is last)
    scripts = {B00: [Reply(status=403)]}
    if follow is not None:
        scripts[B01] = [follow]
    run(conn, fs, settings, listed, scripts=scripts)
    assert outcomes(conn)[B00] == "forbidden_unconfirmed"


def test_crash_after_403_leaves_number_eligible(conn, fs, settings, monkeypatch):
    listed = {B02: D(B02)}
    portal = FakePortal(syn.dumps(syn.index_doc([entry(B02)])), {B02: syn.dumps(D(B02))})
    portal.script(B00, Reply(status=403))
    real_get = portal.get

    def dying_get(endpoint, headers=None):
        if headers and headers.get("X-ClaimNumber") == B01:
            raise SystemExit("process killed")
        return real_get(endpoint, headers)

    portal.get = dying_get
    col = Collector(conn, fs, settings, factory(portal), rng=random.Random(3), probe_predecessors=True)
    with pytest.raises(SystemExit):
        col.capture()
    assert conn.execute("SELECT COUNT(*) FROM failed_responses WHERE claim_number = ?", (B00,)).fetchone()[0] == 1
    assert outcomes(conn).get(B00) in (None, "forbidden_unconfirmed")  # never a definitive answer
    _, portal2, _ = run(conn, fs, settings, listed)
    assert B00 in requested(portal2)


# --- integrity and schema ------------------------------------------------------------


def test_verify_and_snapshot_with_probe_evidence(conn, fs, settings, tmp_path):
    from bcbsma_archive.snapshot import verify_snapshot, write_snapshot
    from bcbsma_archive.verify import verify_run

    res, _, _ = run(conn, fs, settings, {B02: D(B02)}, served={B00: D(B00)},
                    scripts={B01: [Reply(status=404, body=b"{}")]})
    assert verify_run(conn, fs, res.run_id).ok
    snap = write_snapshot(conn, fs, tmp_path / "s", res.run_id)
    assert verify_snapshot(snap) == []
    status = (snap / "SNAPSHOT_STATUS.txt").read_text()
    assert "Predecessor probe:  2 request(s), 1 matched" in status
    manifest = json.loads((fs.run_dir(res.run_id) / "manifest.json").read_text())
    assert manifest["probe"]["requests"] == 2


def test_probe_file_altered_before_finalize_is_integrity_failure(conn, fs, settings, monkeypatch):
    real = Collector._probe

    def tamper(self, run_id):
        real(self, run_id)
        rel = conn.execute("SELECT archive_path FROM failed_responses WHERE claim_number = ?", (B00,)).fetchone()[0]
        f = fs.root / rel
        f.chmod(0o600)
        f.write_bytes(b"tampered")

    monkeypatch.setattr(Collector, "_probe", tamper)
    res, _, _ = run(conn, fs, settings, {B01: D(B01)}, scripts={B00: [Reply(status=404, body=b"{}")]})
    assert (res.status, res.exit_code) == ("incomplete", ExitCode.INTEGRITY_FAILURE)


def test_migration_5_on_populated_schema_4(tmp_path, settings):
    from bcbsma_archive.archive import ArchiveFS
    from bcbsma_archive.db import connect
    from bcbsma_archive.migrations import migrate

    c = connect(settings.db_path, apply_migrations=False)
    migrate(c, target=4)
    archive = ArchiveFS(settings.archive_root)
    archive.ensure_layout()
    import bcbsma_archive.repository as r
    empty = {"requests": 0, "matched": 0, "outcomes": {}, "first_requested_at": None, "last_requested_at": None}
    orig = r.probe_window
    r.probe_window = lambda conn, run_id: empty
    try:
        run(c, archive, settings, {B00: D(B00)}, probe=False)
        run(c, archive, settings, {B02: D(B02)}, probe=False)
    finally:
        r.probe_window = orig

    def state():
        tabs = [x[0] for x in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN"
                                        " ('sqlite_sequence','schema_migrations','probe_requests') ORDER BY name")]
        return ({t: sorted(map(tuple, c.execute(f"SELECT * FROM {t}")), key=repr) for t in tabs},
                sorted(x[0] for x in c.execute("SELECT sql FROM sqlite_master WHERE type='trigger'"
                                               " AND name NOT LIKE 'probe_requests%'")))

    before = state()
    migrate(c, target=5)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 5
    assert state() == before
    c.close()


def test_rebuild_after_probe(conn, fs, settings):
    run(conn, fs, settings, {B02: D(B02)}, served={B00: D(B00)})
    before_probes = probes(conn)
    before_links = sorted((r["from_claim_number"] or "", r["to_claim_number"], r["link_type"], r["status"])
                          for r in conn.execute("SELECT * FROM claim_links"))
    linker.relink(conn, rebuild=True)
    assert probes(conn) == before_probes
    after = sorted((r["from_claim_number"] or "", r["to_claim_number"], r["link_type"], r["status"])
                   for r in conn.execute("SELECT * FROM claim_links"))
    assert after == before_links


def test_two_recovered_numbers_in_one_family(conn, fs, settings):
    run(conn, fs, settings, {B02: D(B02)}, served={B00: D(B00), B01: D(B01)})
    active = {(r["from_claim_number"], r["to_claim_number"]): r for r in
              conn.execute("SELECT * FROM claim_links WHERE status = 'active'")}
    assert set(active) == {(B00, B01), (B01, B02)}
    first_obs_run = conn.execute("SELECT run_id FROM claim_observations WHERE claim_number = ?", (B01,)).fetchone()[0]
    assert active[(B00, B01)]["reference_run_id"] == first_obs_run


# --- surfacing ------------------------------------------------------------------------


def test_recovered_numbers_are_labelled_not_current(conn, fs, settings, archive_root, capsys):
    from bcbsma_archive import cli
    from bcbsma_archive.export import csv_bytes

    r1, _, _ = run(conn, fs, settings, {B02: D(B02, status="COMPLETED")},
                   served={B00: D(B00, status="DENIED", amountOwed=900)})
    r2, _, _ = run(conn, fs, settings, {B02: D(B02, status="COMPLETED")})

    assert {r["claim_number"] for r in reports.current_claims(conn, listing="index")} == {B02}
    rows = {r["claim_number"]: r for r in csv.DictReader(io.StringIO(csv_bytes(conn, "claims").decode()))}
    assert rows[B00]["listing"] == "probe" and rows[B02]["listing"] == "index"
    assert cli.main(["--archive", str(archive_root), "claims"]) == 0
    assert B00 not in capsys.readouterr().out
    assert cli.main(["--archive", str(archive_root), "claims", "--all"]) == 0
    assert B00 in capsys.readouterr().out

    d = reports.diff_runs(conn, r1.run_id, r2.run_id)
    assert d["observed_only_in_from"] == []

    denials = {r["claim_number"]: r for r in reports.denial_history(conn)}
    assert denials[B00]["listing"] == "probe" and B02 in denials[B00]["listing_note"]
    assert reports.PROBE_LABEL in denials[B00]["listing_note"]
    rep = reports.reprocessed(conn)
    assert rep["links"][0]["from_listing"] == "probe"
    fam = reports.claim_family(conn, B02)[0]
    assert {m["claim_number"]: m["listing"] for m in fam["members"]} == {B00: "probe", B02: "index"}


def test_observation_window_excludes_probe(conn, fs, settings):
    res, _, _ = run(conn, fs, settings, {B02: D(B02)}, served={B00: D(B00)})
    first, last = repo.observation_window(conn, res.run_id)
    b02_at = conn.execute("SELECT observed_at FROM claim_observations WHERE claim_number = ?", (B02,)).fetchone()[0]
    assert first == last == b02_at
    pw = repo.probe_window(conn, res.run_id)
    assert pw["requests"] == 2 and pw["first_requested_at"] > last


def test_capture_summary_reports_probe(archive_root, monkeypatch, capsys):
    import bcbsma_archive.browser as browser
    from bcbsma_archive import cli

    portal = FakePortal(syn.dumps(syn.index_doc([entry(B02)])), {B02: syn.dumps(D(B02)), B00: syn.dumps(D(B00))})
    monkeypatch.setattr(browser, "gui_session_available", lambda: True)
    monkeypatch.setattr(browser, "open_portal", lambda settings, progress=None: portal)
    code = cli.main(["--archive", str(archive_root), "capture", "--probe-predecessors", "--interval", "1",
                     "--no-snapshot"])
    err = capsys.readouterr().err
    assert code == 0
    assert "[probe  1/2] matched" in err and "[probe  2/2] not_found" in err
    assert "probe:      2 request(s): 1 matched, 1 not_found (completed)" in err


# --- reversals, basis wording, money display, version (post-probe review) ------------

MONEY_KEYS = ("amountCharged", "amountAllowedByInsurance", "amountCoveredByInsurance", "amountCoveredByOtherInsurance",
              "coPayment", "appliedToDeductible", "coInsurance", "amountNotCovered", "amountOwed", "blueCrossDiscount")


def negate(doc, claim):
    def neg(v):
        if isinstance(v, syn._Num):
            return syn._num(v[1:] if v.startswith("-") else "-" + v)
        return -v if isinstance(v, (int, float)) and not isinstance(v, bool) else v

    out = dict(doc, claimNumber=claim, eobClaimNumber="EOB" + claim)
    for k in MONEY_KEYS:
        out[k] = neg(doc[k])
    out["services"] = [{**s, **{k: neg(s[k]) for k in MONEY_KEYS}} for s in doc["services"]]
    return out


def chain(conn, fs, settings):
    original = D(B00, status="DENIED", amountOwed=syn._num("1913.0"))
    run(conn, fs, settings, {B04: D(B04, status="COMPLETED", amountOwed=syn._num("25.0"))}, probe=False)
    run(conn, fs, settings, {B04: D(B04, status="COMPLETED", amountOwed=syn._num("25.0"))},
        served={B00: original, B01: negate(original, B01), B02: D(B02, status="COMPLETED", amountOwed=100),
                B03: negate(D(B02, status="COMPLETED", amountOwed=100), B03)})


def test_reversal_entries_are_flagged_and_stepped_over(conn, fs, settings):
    chain(conn, fs, settings)
    rep = reports.reprocessed(conn)
    steps = {(r["from_claim_number"], r["to_claim_number"]): r for r in rep["steps"]}
    assert [k for k, r in steps.items() if r["reversal"]] == [(B00, B01), (B02, B03)]
    assert not steps[(B01, B02)]["reversal"] and not steps[(B03, B04)]["reversal"]
    adj = [(r["from_claim_number"], r["to_claim_number"], r["via_reversal"]) for r in rep["adjudications"]]
    assert adj == [(B00, B02, B01), (B02, B04, B03)]
    first = rep["adjudications"][0]
    assert (first["from_status"], first["to_status"], first["from_owed"], first["to_owed"], first["owed_delta"]) == \
        ("DENIED", "COMPLETED", "1913.00", "100.00", "-1813.00")
    assert steps[(B00, B01)]["owed_delta"] == "-3826.00"  # the distorted step, visible only with --steps
    assert all(r["retrieval_status"] == "predecessor_retrieved_by_probe" for r in rep["adjudications"])
    assert all(r["relationship_basis"] == "claim_number_pattern" for r in rep["adjudications"])
    # B00 and B02 were both recovered in run 2: contemporaneous. B04's record is from run 1, B02's from run 2.
    assert [r["retrospective_comparison"] for r in rep["adjudications"]] == [False, True]
    assert rep["adjudications"][1]["from_observed_at"] > rep["adjudications"][1]["to_observed_at"]


def test_partial_negation_is_not_a_reversal(conn, fs, settings):
    original = D(B00, amountOwed=50)
    almost = negate(original, B01)
    almost["services"][0]["amountOwed"] = 7  # one line not negated
    run(conn, fs, settings, {B02: D(B02)}, probe=False)
    run(conn, fs, settings, {B02: D(B02)}, served={B00: original, B01: almost})
    assert not any(r["reversal"] for r in reports.reprocessed(conn)["steps"])


def test_inferred_links_stay_inferred(conn, fs, settings):
    run(conn, fs, settings, {B00: D(B00)}, probe=False)
    run(conn, fs, settings, {B02: D(B02)}, probe=False)
    row = reports.reprocessed(conn)["adjudications"][0]
    assert row["retrieval_status"] == "predecessor_retrieved_from_index"
    assert row["basis"] == "predecessor retrieved from index; relationship inferred"
    assert row["retrospective_comparison"] is False


def test_report_output_and_status_wording(conn, fs, settings, archive_root, tmp_path, capsys):
    from bcbsma_archive import cli
    from bcbsma_archive.snapshot import write_snapshot

    chain(conn, fs, settings)
    assert cli.main(["--archive", str(archive_root), "report", "reprocessed"]) == 0
    out = capsys.readouterr().out
    assert "Adjudication to adjudication" in out and "1913.00" in out and "1913.0 " not in out
    assert "predecessor retrieved by probe; relationship inferred" in out and "confirmed" not in out
    assert cli.main(["--archive", str(archive_root), "report", "reprocessed", "--steps"]) == 0
    assert "REVERSAL" in capsys.readouterr().out
    run_id = conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at DESC").fetchone()[0]
    status = (write_snapshot(conn, fs, tmp_path / "s", run_id) / "SNAPSHOT_STATUS.txt").read_text()
    assert "relationship inferred from claim-number pattern in every case; predecessor retrieved by probe for 4" \
        in status


def test_display_money():
    assert reports.display_money("1913.0") == "1913.00"
    assert reports.display_money("-860") == "-860.00"
    assert reports.display_money("0.125") == "0.125"  # never rounds away precision
    assert reports.display_money(None) is None


def test_manifests_record_version_and_schema(conn, fs, settings, tmp_path):
    from bcbsma_archive import collector_version
    from bcbsma_archive.migrations import LATEST_VERSION
    from bcbsma_archive.snapshot import write_snapshot

    res, _, _ = run(conn, fs, settings, {B00: D(B00)}, probe=False)
    m = json.loads((fs.run_dir(res.run_id) / "manifest.json").read_text())
    assert m["schema_version"] == LATEST_VERSION and m["generator"] == collector_version()
    assert "0.1.0" not in m["generator"]
    snap = json.loads((write_snapshot(conn, fs, tmp_path / "s", res.run_id) / "SNAPSHOT_MANIFEST.json").read_text())
    assert snap["schema_version"] == LATEST_VERSION


def test_family_ending_on_reversal_is_surfaced(conn, fs, settings, archive_root, tmp_path, capsys):
    """BCBSMA reversed the claim and has not re-adjudicated: shown, never stepped over into nothing."""
    from bcbsma_archive import cli
    from bcbsma_archive.snapshot import write_snapshot

    original = D(B00, status="COMPLETED", amountOwed=syn._num("1913.0"))
    reversal = negate(original, B01)
    run(conn, fs, settings, {B01: reversal}, probe=False)  # the portal lists only the reversal
    run(conn, fs, settings, {B01: reversal}, served={B00: original})
    rep = reports.reprocessed(conn)
    assert [r["reversal"] for r in rep["steps"]] == [True]
    rows = rep["adjudications"]
    assert len(rows) == 1
    r = rows[0]
    assert (r["from_claim_number"], r["to_claim_number"], r["state"]) == (B00, B01, "reversed, no re-adjudication")
    assert r["from_owed"] == "1913.00" and r["owed_delta"] is None and r["net_owed_after_reversal"] == "0.00"

    assert cli.main(["--archive", str(archive_root), "report", "reprocessed"]) == 0
    out = capsys.readouterr().out
    assert "reversed, no re-adjudication" in out and "Reversed with no re-adjudication yet: 1" in out
    run_id = conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at DESC").fetchone()[0]
    status = (write_snapshot(conn, fs, tmp_path / "s", run_id) / "SNAPSHOT_STATUS.txt").read_text()
    assert "Reversed with no re-adjudication (archive-wide): 1" in status
    assert "earlier adjudication was never captured (archive-wide): 0" in status


def test_reversal_then_readjudication_is_not_open(conn, fs, settings):
    chain(conn, fs, settings)  # ends on a re-adjudication (04)
    assert all(r["state"] == "re-adjudicated" for r in reports.reprocessed(conn)["adjudications"])


def test_immediate_and_latest_successor_are_distinct(conn, fs, settings):
    """B00 recovered by probe; B02 listed earlier; B04 now listed: immediate successor B02, latest B04."""
    run(conn, fs, settings, {B02: D(B02)}, probe=False)
    run(conn, fs, settings, {B04: D(B04)}, probe=False)
    run(conn, fs, settings, {B04: D(B04)}, served={B00: D(B00, status="DENIED")},
        scripts={B01: [Reply(status=404, body=b"{}")], B03: [Reply(status=404, body=b"{}")]})
    assert reports.successors(conn, "default", B00) == (B02, B04)
    row = next(r for r in reports.denial_history(conn) if r["claim_number"] == B00)
    assert row["immediate_successor"] == B02 and row["latest_successor"] == B04
    assert f"immediate successor {B02}, latest successor {B04}" in row["listing_note"]
    claims = {r["claim_number"]: r for r in reports.current_claims(conn)}
    assert claims[B00]["latest_successor"] == B04 and claims[B02]["latest_successor"] == B04


def test_link_records_compared_observations(conn, fs, settings):
    run(conn, fs, settings, {B02: D(B02)}, probe=False)
    run(conn, fs, settings, {B02: D(B02)}, served={B00: D(B00)})
    link = dict(conn.execute("SELECT * FROM claim_links WHERE status = 'active' AND from_claim_number = ?",
                             (B00,)).fetchone())
    assert link["from_observation_id"] and link["to_observation_id"]
    assert link["retrospective_comparison"] == 1 and link["from_observed_at"] > link["to_observed_at"]
    assert link["linker_version"] == "adjustment-suffix-v2"
