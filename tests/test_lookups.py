"""Operator-supplied claim numbers (schema 9): input parsing, outcomes, 403 control requests, labels, evidence."""

import json
import random

import pytest
import synthetic as syn
from fakes import FakePortal, Reply, factory

from bcbsma_archive import reports
from bcbsma_archive.collector import Collector
from bcbsma_archive.lookups import DEFAULT_SOURCE, LOOKUP_MAX_REQUESTS, LookupInputError, parse_lookups
from bcbsma_archive.manifest import build_manifest
from bcbsma_archive.verify import verify_run

OLD1, OLD2, OLD3, OLD4 = "023123400000100", "023123500000200", "023123600000300", "023123700000400"


def portal(listed, extra=None):
    details = {c: syn.dumps(syn.detail(c)) for c in listed}
    details.update({c: syn.dumps(syn.detail(c)) for c in (extra or [])})
    return FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in listed])), details)


def run(conn, fs, settings, p, lookups, progress=None, lookups_only=False, recheck_lookups=False):
    c = Collector(conn, fs, settings, factory(p), rng=random.Random(7), lookups=lookups,
                  progress=progress or (lambda m: None), lookups_only=lookups_only, recheck_lookups=recheck_lookups)
    return c.capture()


def rows(conn, run_id):
    return [dict(r) for r in conn.execute("SELECT * FROM operator_lookups WHERE run_id = ? ORDER BY rowid", (run_id,))]


# --- input -------------------------------------------------------------------------------------------------------


def test_parse_cli_and_file(tmp_path):
    f = tmp_path / "numbers.txt"
    f.write_text(f"# Hospital 2023\n{OLD2}   paper EOB dated 2024-02-01\n\n{OLD3}\t# comment only\n{OLD1}\n", "utf-8")
    got = parse_lookups([OLD1], f, "provider records")
    assert got == [(OLD1, "provider records"), (OLD2, "provider records; paper EOB dated 2024-02-01"), (OLD3, "provider records")]
    assert parse_lookups([OLD1], None, None) == [(OLD1, DEFAULT_SOURCE)]


@pytest.mark.parametrize("bad", ["12345", "0231-234", "x" * 25, "123456789 0"])
def test_parse_rejects_non_claim_numbers(bad):
    with pytest.raises(LookupInputError):
        parse_lookups([bad], None, None)


def test_parse_caps_the_list(tmp_path):
    f = tmp_path / "n.txt"
    f.write_text("\n".join(f"0231{n:011d}" for n in range(LOOKUP_MAX_REQUESTS + 1)), "utf-8")
    with pytest.raises(LookupInputError, match="at most"):
        parse_lookups(None, f, None)
    with pytest.raises(LookupInputError, match="cannot read"):
        parse_lookups(None, tmp_path / "missing.txt", None)


def test_cli_rejects_bad_input_before_login(archive_root, monkeypatch):
    from bcbsma_archive import cli

    def no_browser(*a, **kw):
        raise AssertionError("must not open a browser")
    monkeypatch.setattr("bcbsma_archive.browser.open_portal", no_browser)
    assert cli.main(["--archive", str(archive_root), "capture", "--lookup", "bad!"]) == 2


# --- outcomes ------------------------------------------------------------------------------------------------------


def test_retrieved_not_found_and_already_observed(conn, fs, settings):
    p = portal(["A1"], extra=[OLD1])
    seen: list[str] = []
    res = run(conn, fs, settings, p, [(OLD1, "hospital paper EOB"), (OLD2, "hospital paper EOB")], progress=seen.append)
    assert res.status == "complete" and (res.expected, res.successful) == (1, 1)
    got = {r["claim_number"]: r for r in rows(conn, res.run_id)}
    assert got[OLD1]["outcome"] == "retrieved" and got[OLD1]["response_id"]
    assert got[OLD1]["source"] == "hospital paper EOB"
    assert got[OLD2]["outcome"] == "not_found" and got[OLD2]["http_status"] == 404 and got[OLD2]["failed_response_id"]
    assert not any(OLD1 in m or OLD2 in m for m in seen), "claim numbers must not reach progress output"
    claims = {r["claim_number"]: r for r in reports.current_claims(conn)}
    assert claims[OLD1]["listing"] == "lookup" and claims["A1"]["listing"] == "index"
    assert [r["claim_number"] for r in reports.current_claims(conn, listing="index")] == ["A1"]
    assert verify_run(conn, fs, res.run_id).ok
    m = build_manifest(conn, res.run_id)
    assert {r["claim_number"] for r in m["operator_lookups"]} == {OLD1, OLD2}
    report = {r["claim_number"]: r for r in reports.lookups(conn)}
    assert report[OLD1]["date_of_service"] and report[OLD1]["days_since_service"] is not None
    assert report[OLD2]["outcome"] == "not_found"


def test_listed_number_is_not_requested_again(conn, fs, settings):
    p = portal(["A1"])
    res = run(conn, fs, settings, p, [("A1", "operator-supplied")])
    assert [r["outcome"] for r in rows(conn, res.run_id)] == ["already_observed"]
    assert p.requests.count(("claim-details", "A1")) == 1


def test_403_confirmed_by_control_request(conn, fs, settings):
    p = portal(["A1"], extra=[OLD2])
    p.scripted[OLD1].append(Reply(status=403, body=b'{"error":"forbidden"}'))
    res = run(conn, fs, settings, p, [(OLD1, "s"), (OLD2, "s")])
    got = {r["claim_number"]: r for r in rows(conn, res.run_id)}
    assert got[OLD1]["outcome"] == "forbidden" and got[OLD1]["control_response_id"]
    assert got[OLD1]["detail_control_claim_number"] == "A1" and got[OLD1]["detail_control_response_id"]
    assert got[OLD2]["outcome"] == "retrieved"
    assert p.requests[-4:] == [("claim-details", OLD1), ("my-claims", None), ("claim-details", "A1"),
                               ("claim-details", OLD2)]
    assert verify_run(conn, fs, res.run_id).ok
    assert res.status == "complete"
    # the control is preserved evidence but not a second observation of A1
    assert conn.execute("SELECT COUNT(*) FROM claim_observations WHERE claim_number = 'A1'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM raw_responses WHERE claim_number = 'A1'").fetchone()[0] == 2
    rep = {r["claim_number"]: r for r in reports.lookups(conn)}
    assert "served claim A1" in rep[OLD1]["control"]
    from bcbsma_archive.snapshot import verify_snapshot, write_snapshot

    folder = write_snapshot(conn, fs, fs.root.parent / "snaps", res.run_id)
    assert "Operator lookups:   2 supplied" in (folder / "SNAPSHOT_STATUS.txt").read_text()
    assert verify_snapshot(folder) == []


def test_403_with_failed_detail_control_is_unconfirmed_and_stops(conn, fs, settings):
    p = portal(["A1"])
    p.scripted[OLD1].append(Reply(status=403, body=b"{}"))
    p.scripted["A1"].extend([Reply(body=syn.dumps(syn.detail("A1"))), Reply(status=403, body=b"{}")])
    res = run(conn, fs, settings, p, [(OLD1, "s"), (OLD2, "s")])
    got = rows(conn, res.run_id)
    assert [(r["claim_number"], r["outcome"]) for r in got] == [(OLD1, "forbidden_unconfirmed")]
    assert got[0]["control_response_id"] and got[0]["detail_control_response_id"] is None
    assert "HTTP 403" in got[0]["error"]
    assert ("claim-details", OLD2) not in p.requests
    assert verify_run(conn, fs, res.run_id).ok


def test_detail_control_returning_another_claim_is_unconfirmed(conn, fs, settings):
    p = portal(["A1"])
    p.scripted[OLD1].append(Reply(status=403, body=b"{}"))
    p.scripted["A1"].extend([Reply(body=syn.dumps(syn.detail("A1"))), Reply(body=syn.dumps(syn.detail("B9")))])
    res = run(conn, fs, settings, p, [(OLD1, "s")])
    got = rows(conn, res.run_id)[0]
    assert got["outcome"] == "forbidden_unconfirmed" and "did not return" in got["error"]
    assert verify_run(conn, fs, res.run_id).ok


def test_every_lookup_403_with_working_session(conn, fs, settings):
    p = portal(["A1"])
    for c in (OLD1, OLD2, OLD3):
        p.scripted[c].append(Reply(status=403, body=b"{}"))
    res = run(conn, fs, settings, p, [(OLD1, "s"), (OLD2, "s"), (OLD3, "s")])
    assert [r["outcome"] for r in rows(conn, res.run_id)] == ["forbidden"] * 3
    assert all(r["detail_control_response_id"] for r in rows(conn, res.run_id))
    assert verify_run(conn, fs, res.run_id).ok


def test_403_with_failed_control_is_unconfirmed_and_stops(conn, fs, settings):
    p = portal(["A1"])
    p.scripted[OLD1].append(Reply(status=403, body=b"{}"))
    p.scripted["__index__"].append(Reply(status=403, body=b"{}"))
    res = run(conn, fs, settings, p, [(OLD1, "s"), (OLD2, "s")])
    assert [(r["claim_number"], r["outcome"]) for r in rows(conn, res.run_id)] == [(OLD1, "forbidden_unconfirmed")]
    assert ("claim-details", OLD2) not in p.requests
    ev = conn.execute("SELECT detail FROM audit_events WHERE event_type = 'lookup_finished'").fetchone()
    assert "control request" in json.loads(ev[0])["reason"]
    assert res.status == "complete"  # lookups never change the run's status


def test_401_stops_lookups(conn, fs, settings):
    p = portal(["A1"])
    p.scripted[OLD1].append(Reply(status=401, body=b"{}"))
    res = run(conn, fs, settings, p, [(OLD1, "s"), (OLD2, "s")])
    assert [r["outcome"] for r in rows(conn, res.run_id)] == ["auth_error"]
    assert ("claim-details", OLD2) not in p.requests


def test_skipped_when_a_listed_claim_was_not_observed(conn, fs, settings):
    p = portal(["A1", "B2"], extra=[OLD1])
    p.scripted["B2"].extend(Reply(status=404, body=b"{}") for _ in range(5))
    res = run(conn, fs, settings, p, [(OLD1, "s")])
    assert res.status != "complete" and rows(conn, res.run_id) == []
    assert ("claim-details", OLD1) not in p.requests
    assert conn.execute("SELECT 1 FROM audit_events WHERE event_type = 'lookup_skipped'").fetchone()


def test_operator_lookups_is_append_only(conn, fs, settings):
    import sqlite3

    res = run(conn, fs, settings, portal(["A1"]), [(OLD1, "s")])
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE operator_lookups SET outcome = 'retrieved' WHERE run_id = ?", (res.run_id,))
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM operator_lookups")


def test_200_that_is_not_the_claim_is_recorded_and_not_archived_as_one(conn, fs, settings):
    p = portal(["A1"])
    p.scripted[OLD1].append(Reply(body=b"{}"))  # empty object: no claim number, so the existing check says mismatch
    p.scripted[OLD2].append(Reply(body=syn.dumps(syn.detail("A1"))))  # another claim's detail
    p.scripted[OLD3].append(Reply(body=b'{"error": "claim not available"'))  # not even JSON
    res = run(conn, fs, settings, p, [(OLD1, "s"), (OLD2, "s"), (OLD3, "s")])
    got = {r["claim_number"]: r["outcome"] for r in rows(conn, res.run_id)}
    assert got == {OLD1: "mismatch", OLD2: "mismatch", OLD3: "invalid"}
    assert res.status == "complete" and verify_run(conn, fs, res.run_id).ok
    assert {r["claim_number"] for r in reports.current_claims(conn)} == {"A1"}


def test_old_lookup_claim_in_visibility_and_retention(conn, fs, settings):
    from datetime import date

    from bcbsma_archive import retention, visibility

    p = portal(["A1"])
    p.details[OLD1] = syn.dumps(syn.detail(OLD1, dateOfService="2023-12-20", firstDateOfService="2023-12-20",
                                           lastDateOfService="2023-12-20"))
    res = run(conn, fs, settings, p, [(OLD1, "hospital paper EOB")])
    assert rows(conn, res.run_id)[0]["outcome"] == "retrieved"
    vis = {v.claim_number: v for v in visibility.scope_visibility(conn, settings.scope)}
    assert vis[OLD1].index_state == "never_listed"
    out = {r["claim_number"]: r for r in retention.assess(
        conn, settings.scope, today=date(2026, 11, 23), basis="date_of_service", months=24,
        warning_days=(30, 60, 90), tz="America/New_York", mass_fraction=0.5)}
    assert OLD1 in out
    report = reports.lookups(conn)[0]
    assert report["date_of_service"].startswith("2023-12-20") and report["days_since_service"] > 1000


# --- lookups only --------------------------------------------------------------------------------------------------

def test_lookups_only_run_has_its_own_status_and_is_not_partial(conn, fs, settings):
    p = portal(["A1", "B2"], extra=[OLD1])
    res = run(conn, fs, settings, p, [(OLD1, "s"), ("A1", "s")], lookups_only=True)
    assert [r for r in p.requests if r[0] == "claim-details"] == [("claim-details", OLD1), ("claim-details", "A1")]
    got = {r["claim_number"]: r["outcome"] for r in rows(conn, res.run_id)}
    assert got == {OLD1: "retrieved", "A1": "retrieved"}  # a listed number asked for explicitly is still requested
    assert res.status == "lookups_only" and res.exit_code == 0 and res.expected == 2 and res.successful == 1
    assert "not requested by design" in res.message
    r = conn.execute("SELECT status, is_complete, index_response_id, error_summary FROM capture_runs"
                     " WHERE run_id = ?", (res.run_id,)).fetchone()
    assert (r[0], r[1], r[3]) == ("lookups_only", 0, None) and r[2] is not None
    assert verify_run(conn, fs, res.run_id).ok
    # not resumable: it did what it was asked
    with pytest.raises(ValueError, match="cannot be resumed"):
        Collector(conn, fs, settings, factory(p)).resume(res.run_id)
    from bcbsma_archive.snapshot import verify_snapshot, write_snapshot

    folder = write_snapshot(conn, fs, fs.root.parent / "snaps", res.run_id)
    assert folder.name.endswith("_LOOKUPS-ONLY") and "PARTIAL" not in folder.name
    text = (folder / "SNAPSHOT_STATUS.txt").read_text()
    assert "SNAPSHOT STATUS: LOOKUPS-ONLY" in text and "Run status:         lookups_only" in text
    assert verify_snapshot(folder) == []


def test_lookups_only_run_stopped_by_a_401_is_incomplete(conn, fs, settings):
    p = portal(["A1"])
    p.scripted[OLD1].append(Reply(status=401, body=b"{}"))
    res = run(conn, fs, settings, p, [(OLD1, "s"), (OLD2, "s")], lookups_only=True)
    assert res.status == "incomplete" and res.exit_code != 0
    assert "lookups only, stopped early (HTTP 401)" in res.message


def test_cli_lookups_only_prints_no_resume_hint(archive_root, monkeypatch, capsys):
    import bcbsma_archive.browser as browser
    import bcbsma_archive.sessionstore as sessionstore
    from bcbsma_archive import cli

    p = portal(["A1"], extra=[OLD1])
    monkeypatch.setattr(sessionstore, "default_store", lambda: None)
    monkeypatch.setattr(browser, "gui_session_available", lambda: True)
    monkeypatch.setattr(browser, "open_portal", lambda settings, progress=None, **kw: p)
    code = cli.main(["--archive", str(archive_root), "capture", "--interval", "1", "--no-snapshot",
                     "--lookups-only", "--lookup", OLD1])
    err = capsys.readouterr().err
    assert code == 0 and "status:     lookups_only" in err and "resume with" not in err


def test_lookups_only_403_uses_a_claim_archived_by_an_earlier_run_as_detail_control(conn, fs, settings):
    first = run(conn, fs, settings, portal(["A1"]), [])
    assert first.status == "complete"
    p = portal(["A1"], extra=[OLD2])
    p.scripted[OLD1].append(Reply(status=403, body=b'{"error":"forbidden"}'))
    res = run(conn, fs, settings, p, [(OLD1, "s"), (OLD2, "s")], lookups_only=True)
    got = {r["claim_number"]: r for r in rows(conn, res.run_id)}
    assert got[OLD1]["outcome"] == "forbidden" and got[OLD1]["detail_control_claim_number"] == "A1"
    assert got[OLD2]["outcome"] == "retrieved"
    # the control is evidence, not an observation of A1 in this run
    assert conn.execute("SELECT COUNT(*) FROM claim_observations WHERE run_id = ? AND claim_number = 'A1'",
                        (res.run_id,)).fetchone()[0] == 0
    assert verify_run(conn, fs, res.run_id).ok


def test_lookups_only_403_without_any_archived_listed_claim_is_unconfirmed(conn, fs, settings):
    p = portal(["A1"])
    p.scripted[OLD1].append(Reply(status=403, body=b"{}"))
    res = run(conn, fs, settings, p, [(OLD1, "s"), (OLD2, "s")], lookups_only=True)
    got = rows(conn, res.run_id)
    assert [r["outcome"] for r in got] == ["forbidden_unconfirmed"]
    assert "no listed claim already captured" in got[0]["error"]


@pytest.mark.parametrize("extra, message", [([], "needs --lookup"), (["--lookup", OLD1, "--limit", "1"], "--limit"),
                                            (["--lookup", OLD1, "--resume", "x"], "--resume")])
def test_cli_lookups_only_usage(archive_root, monkeypatch, capsys, extra, message):
    from bcbsma_archive import cli
    from bcbsma_archive.exitcodes import ExitCode

    def no_browser(*a, **k):
        raise AssertionError("must fail before any login")

    monkeypatch.setattr("bcbsma_archive.browser.open_portal", no_browser)
    code = cli.main(["--archive", str(archive_root), "capture", "--lookups-only", "--no-snapshot", *extra])
    assert code == int(ExitCode.USAGE) and message in capsys.readouterr().err


# --- recheck of claims earlier recovered by lookup ------------------------------------------------------------------

def _recovered(conn, fs, settings, numbers):
    res = run(conn, fs, settings, portal(["A1"], extra=numbers), [(n, "hospital paper EOB") for n in numbers],
              lookups_only=True)
    assert {r["outcome"] for r in rows(conn, res.run_id)} == {"retrieved"}
    return res


def test_recheck_lookups_requests_earlier_recovered_claims_from_the_archive(conn, fs, settings):
    from bcbsma_archive.collector import RECHECK_LOOKUP_SOURCE

    _recovered(conn, fs, settings, [OLD1, OLD2])
    p = portal(["A1"], extra=[OLD1, OLD2])
    seen: list[str] = []
    res = run(conn, fs, settings, p, [], progress=seen.append, lookups_only=True, recheck_lookups=True)
    got = rows(conn, res.run_id)
    assert {r["claim_number"] for r in got} == {OLD1, OLD2}
    assert {r["outcome"] for r in got} == {"retrieved"} and {r["source"] for r in got} == {RECHECK_LOOKUP_SOURCE}
    assert res.status == "lookups_only" and "2 number(s) requested" in res.message
    assert not any(OLD1 in m or OLD2 in m for m in seen), "claim numbers must not reach progress output"
    # each recheck is an ordinary new observation of the claim
    n = conn.execute("SELECT COUNT(*) FROM claim_observations WHERE claim_number = ?", (OLD1,)).fetchone()[0]
    assert n == 2
    assert verify_run(conn, fs, res.run_id).ok


def test_recheck_lookups_least_recently_observed_first_and_capped(conn, fs, settings):
    import dataclasses

    _recovered(conn, fs, settings, [OLD1])
    _recovered(conn, fs, settings, [OLD2])
    _recovered(conn, fs, settings, [OLD3])
    capped = dataclasses.replace(settings, lookup_recheck_max_requests=2)
    p = portal(["A1"], extra=[OLD1, OLD2, OLD3])
    res = run(conn, fs, capped, p, [], lookups_only=True, recheck_lookups=True)
    assert [r["claim_number"] for r in rows(conn, res.run_id)] == [OLD1, OLD2]
    started = json.loads(conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type ="
                                      " 'lookup_started'", (res.run_id,)).fetchone()[0])
    assert started["rechecks"] == 2 and started["recheck_beyond_cap"] == 1
    assert res.status == "lookups_only"  # the cap is by design, not a failure
    # the next run starts with the one left over
    res2 = run(conn, fs, capped, portal(["A1"], extra=[OLD1, OLD2, OLD3]), [], lookups_only=True,
               recheck_lookups=True)
    assert rows(conn, res2.run_id)[0]["claim_number"] == OLD3


def test_recheck_lookups_backs_off_a_claim_now_refused_and_skips_listed_and_supplied(conn, fs, settings):
    _recovered(conn, fs, settings, [OLD1, OLD2, OLD3])
    p = portal(["A1"], extra=[OLD2, OLD3])
    p.scripted[OLD1].append(Reply(status=404, body=b"{}"))
    first = run(conn, fs, settings, p, [], lookups_only=True, recheck_lookups=True)
    assert {r["claim_number"]: r["outcome"] for r in rows(conn, first.run_id)}[OLD1] == "not_found"
    # OLD1 is backed off; OLD2 is supplied again explicitly (requested once, as supplied); OLD3 is now listed
    p2 = portal(["A1", OLD3], extra=[OLD1, OLD2])
    res = run(conn, fs, settings, p2, [(OLD2, "provider records")], lookups_only=True, recheck_lookups=True)
    got = rows(conn, res.run_id)
    assert [(r["claim_number"], r["source"]) for r in got] == [(OLD2, "provider records")]
    assert ("claim-details", OLD1) not in p2.requests
    started = json.loads(conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type ="
                                      " 'lookup_started'", (res.run_id,)).fetchone()[0])
    assert started["recheck_backed_off"] == 1


def test_recheck_lookups_alone_satisfies_lookups_only_on_the_cli(archive_root, monkeypatch, capsys):
    import bcbsma_archive.browser as browser
    import bcbsma_archive.sessionstore as sessionstore
    from bcbsma_archive import cli

    p = portal(["A1"])
    monkeypatch.setattr(sessionstore, "default_store", lambda: None)
    monkeypatch.setattr(browser, "gui_session_available", lambda: True)
    monkeypatch.setattr(browser, "open_portal", lambda settings, progress=None, **kw: p)
    code = cli.main(["--archive", str(archive_root), "capture", "--interval", "1", "--no-snapshot",
                     "--lookups-only", "--recheck-lookups"])
    err = capsys.readouterr().err
    assert code == 0 and "status:     lookups_only" in err and "0 supplied, 0 rechecked" in err
