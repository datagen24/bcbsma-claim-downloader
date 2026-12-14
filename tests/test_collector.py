"""Spec tests 9-14, 21-23, 25, 26: acquisition, preservation and recovery."""

import json
import os

import pytest
import synthetic as syn
from fakes import SECRET_SESSION_ID, SECRET_TOKEN, FakePortal, Reply, claim_requests, factory, unavailable

from bcbsma_archive import repository as repo
from bcbsma_archive.config import load_settings
from bcbsma_archive.exitcodes import ExitCode
from bcbsma_archive.hashing import sha256_hex
from bcbsma_archive.verify import verify_run


def portal_for(claims, details=None, **kw):
    entries = [syn.index_entry(c) for c in claims]
    details = details if details is not None else {c: syn.dumps(syn.detail(c)) for c in claims}
    return FakePortal(syn.dumps(syn.index_doc(entries)), details, **kw)


def count(conn, table, where="1=1", params=()):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


def test_complete_capture(make_collector, conn, fs):
    portal = portal_for(["A1", "B2", "C3"])
    res = make_collector(factory(portal)).capture()
    assert res.status == "complete" and res.exit_code == ExitCode.OK
    assert (res.expected, res.successful, res.failed) == (3, 3, 0)
    assert portal.closed
    run = repo.get_run(conn, res.run_id)
    assert run["is_complete"] == 1
    assert count(conn, "claim_observations") == 3
    assert (fs.run_dir(res.run_id) / "index" / "my-claims.json").is_file()
    assert (fs.run_dir(res.run_id) / "claims" / "A1.json").is_file()
    assert (fs.run_dir(res.run_id) / "manifest.json").is_file()
    # one claim-detail request at a time, in index order, never the index re-requested (observed instead)
    assert claim_requests(portal) == [("claim-details", "A1"), ("claim-details", "B2"), ("claim-details", "C3")]
    # conservative pacing between requests
    assert portal.sleeps == [1.0, 1.0, 1.0]  # paced: the authorizations listing, then between the claims


def test_index_is_requested_when_not_observed(make_collector):
    portal = portal_for(["A1"])
    portal.observed_index_status = 500
    res = make_collector(factory(portal)).capture()
    assert res.status == "complete"
    assert portal.requests[0] == ("my-claims", None)


def test_empty_index_is_complete_with_zero_claims(make_collector):
    res = make_collector(factory(FakePortal(b'{"claimsSummary":null,"claims":[]}'))).capture()
    assert res.status == "complete" and res.expected == 0


def test_invalid_index_fails_but_is_preserved(make_collector, conn):
    res = make_collector(factory(FakePortal(b'{"claimsSummary":null}'))).capture()
    assert res.status == "failed" and res.exit_code == ExitCode.CAPTURE_FAILED
    row = conn.execute("SELECT body FROM raw_responses WHERE endpoint='my-claims'").fetchone()
    assert bytes(row[0]) == b'{"claimsSummary":null}'


def test_03_duplicates_requested_once(make_collector, conn):
    entries = [syn.index_entry("A1"), syn.index_entry("A1"), syn.index_entry("B2")]
    portal = FakePortal(syn.dumps(syn.index_doc(entries)),
                        {c: syn.dumps(syn.detail(c)) for c in ("A1", "B2")})
    res = make_collector(factory(portal)).capture()
    assert res.status == "complete" and res.expected == 2
    assert [c for _, c in claim_requests(portal)] == ["A1", "B2"]
    assert count(conn, "index_entries", "is_duplicate = 1") == 1


def test_09_claim_number_mismatch_is_preserved_but_not_successful(make_collector, conn):
    portal = portal_for(["A1", "B2"], {"A1": syn.dumps(syn.detail("A1")), "B2": syn.dumps(syn.detail("ZZ9"))})
    res = make_collector(factory(portal)).capture()
    assert res.status == "incomplete" and res.exit_code == ExitCode.CAPTURE_INCOMPLETE
    assert (res.successful, res.failed) == (1, 1)
    assert count(conn, "claim_validation_issues", "reason='claim_number_mismatch'") == 1
    assert count(conn, "raw_responses", "claim_number='B2'") == 1  # evidence kept
    assert count(conn, "claim_observations", "claim_number='B2'") == 0


def test_10_partial_retrieval_failure(make_collector, conn):
    portal = portal_for(["A1", "B2", "C3"])
    portal.script("B2", Reply(status=404, body=b"{}"))
    res = make_collector(factory(portal)).capture()
    assert res.status == "incomplete" and not repo.get_run(conn, res.run_id)["is_complete"]
    assert (res.successful, res.failed) == (2, 1)
    assert ("claim-details", "C3") in portal.requests  # continued past the failure


def test_11_http_401_interrupts_without_retry(make_collector, conn):
    portal = portal_for(["A1", "B2", "C3"])
    portal.script("B2", Reply(status=401))
    res = make_collector(factory(portal)).capture()
    assert res.status == "interrupted" and res.exit_code == ExitCode.CAPTURE_INTERRUPTED
    assert [c for _, c in claim_requests(portal)] == ["A1", "B2"]
    assert "401" in repo.get_run(conn, res.run_id)["error_summary"]


def test_11_http_403_single_is_per_claim_consecutive_interrupts(make_collector):
    portal = portal_for(["A1", "B2", "C3", "D4"])
    portal.script("B2", Reply(status=403))
    res = make_collector(factory(portal)).capture()
    assert res.status == "incomplete" and res.failed == 1  # one 403 is a per-claim failure

    portal = portal_for(["A1", "B2", "C3", "D4"])
    portal.script("B2", Reply(status=403))
    portal.script("C3", Reply(status=403))
    res = make_collector(factory(portal)).capture()
    assert res.status == "interrupted"
    assert [c for _, c in claim_requests(portal)] == ["A1", "B2", "C3"]


def test_12_http_429_honors_retry_after_then_succeeds(make_collector, conn):
    portal = portal_for(["A1"])
    portal.script("A1", Reply(status=429, headers={"Retry-After": "7"}), Reply(status=503))
    res = make_collector(factory(portal)).capture()
    assert res.status == "complete"
    assert 7.0 in portal.sleeps
    assert len(claim_requests(portal)) == 3
    outcomes = [r[0] for r in conn.execute(
        "SELECT outcome FROM fetch_attempts WHERE claim_number='A1' ORDER BY attempt_id")]
    assert outcomes == ["rate_limited", "transient_http_error", "archived"]


def test_12_retry_after_beyond_cap_interrupts(make_collector):
    portal = portal_for(["A1"])
    portal.script("A1", Reply(status=429, headers={"Retry-After": "86400"}))
    res = make_collector(factory(portal)).capture()
    assert res.status == "interrupted"
    assert len(claim_requests(portal)) == 1


def test_bounded_backoff_for_network_errors(make_collector, settings):
    portal = portal_for(["A1"])
    portal.script("A1", *[Reply(error="connection reset")] * 4)
    res = make_collector(factory(portal)).capture()
    assert res.status == "incomplete" and res.failed == 1
    assert len(claim_requests(portal)) == settings.retry.max_attempts
    backoffs = [s for s in portal.sleeps if s != 1.0]
    assert backoffs == sorted(backoffs) and max(backoffs) <= settings.retry.backoff_max_seconds * 1.25


def test_13_interrupted_collection_and_resume_without_duplicates(make_collector, conn, fs):
    claims = ["A1", "B2", "C3", "D4"]
    portal = portal_for(claims)
    portal.script("C3", Reply(status=401))
    first = make_collector(factory(portal)).capture()
    assert first.status == "interrupted" and first.successful == 2

    portal2 = portal_for(claims)
    res = make_collector(factory(portal2)).resume(first.run_id)
    assert res.run_id == first.run_id and res.status == "complete"
    assert [c for _, c in claim_requests(portal2)] == ["C3", "D4"]
    assert count(conn, "claim_observations", "run_id=?", (first.run_id,)) == 4
    run = repo.get_run(conn, first.run_id)
    assert run["resume_count"] == 1 and run["is_complete"] == 1
    # the newly observed index during resume is preserved as supplementary evidence
    assert count(conn, "raw_responses", "endpoint='my-claims' AND run_id=?", (first.run_id,)) == 2
    assert (fs.run_dir(first.run_id) / "manifest.2.json").is_file()  # earlier manifest kept
    assert verify_run(conn, fs, first.run_id).ok


def test_limit_run_is_incomplete_and_resumable(make_collector):
    portal = portal_for(["A1", "B2", "C3"])
    res = make_collector(factory(portal)).capture(limit=1)
    assert res.status == "incomplete" and res.successful == 1 and res.failed == 0
    res2 = make_collector(factory(portal_for(["A1", "B2", "C3"]))).resume(res.run_id)
    assert res2.status == "complete" and res2.successful == 3


def test_auth_required_run_is_recorded(make_collector, conn):
    res = make_collector(unavailable("no GUI session is available")).capture()
    assert res.exit_code == ExitCode.AUTH_REQUIRED and res.status == "interrupted"
    assert "authentication not completed" in repo.get_run(conn, res.run_id)["error_summary"]


def test_14_raw_bytes_preserved_exactly_in_db_and_file(make_collector, conn, fs):
    odd = b'{  "claimNumber":"A1" ,\n\t"amountOwed": 10.50, "services": [], "unknownX": {"k": [1.000]} }\r\n'
    portal = portal_for(["A1"], {"A1": odd})
    res = make_collector(factory(portal)).capture()
    assert res.status == "complete"
    row = conn.execute("SELECT body, raw_sha256, archive_path FROM raw_responses WHERE claim_number='A1'").fetchone()
    assert bytes(row["body"]) == odd
    assert fs.read(row["archive_path"]) == odd
    assert row["raw_sha256"] == sha256_hex(odd)
    assert oct(os.stat(fs.root / row["archive_path"]).st_mode & 0o777) == "0o400"


def test_repeat_capture_adds_observations_and_versions_only_on_change(make_collector, conn):
    make_collector(factory(portal_for(["A1", "B2"]))).capture()
    # Second capture: A1 identical content but different serialization; B2 status changed.
    details = {"A1": syn.dumps(syn.detail("A1"), indent=2, sort_keys=True),
               "B2": syn.dumps(syn.detail("B2", status="ADJUSTED"))}
    res = make_collector(factory(portal_for(["A1", "B2"], details))).capture()
    assert res.status == "complete"
    assert count(conn, "claim_observations") == 4
    assert count(conn, "claim_versions", "claim_number='A1'") == 1
    assert count(conn, "claim_versions", "claim_number='B2'") == 2
    a1 = conn.execute("SELECT raw_changed, canonical_changed FROM claim_observations WHERE claim_number='A1'"
                      " AND run_id=?", (res.run_id,)).fetchone()
    assert tuple(a1) == (1, 0)
    ch = conn.execute("SELECT * FROM claim_changes WHERE claim_number='B2' AND json_path='$.claimStatus'").fetchone()
    assert json.loads(ch["previous_value"]) == "COMPLETED" and json.loads(ch["current_value"]) == "ADJUSTED"


def test_21_claim_disappearance_reported_as_absence(make_collector, conn):
    make_collector(factory(portal_for(["A1", "B2"]))).capture()
    res = make_collector(factory(portal_for(["A1", "C3"]))).capture()
    rows = {(r["claim_number"], r["change"]) for r in conn.execute("SELECT * FROM index_membership_changes"
                                                                    " WHERE run_id=?", (res.run_id,))}
    assert rows == {("B2", "absent_from_index"), ("C3", "appeared_in_index")}
    # earlier evidence for B2 untouched
    assert count(conn, "claim_observations", "claim_number='B2'") == 1


def test_22_transaction_rollback_leaves_no_partial_rows(make_collector, conn, fs, monkeypatch):
    calls = {"n": 0}
    real = repo.record_observation

    def boom(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            real(*a, **kw)  # rows inserted, then the transaction must roll back
            raise RuntimeError("simulated crash mid-transaction")
        return real(*a, **kw)

    monkeypatch.setattr(repo, "record_observation", boom)
    res = make_collector(factory(portal_for(["A1", "B2", "C3"]))).capture()
    assert res.status == "interrupted" and res.exit_code == ExitCode.ERROR
    assert count(conn, "raw_responses", "claim_number='B2'") == 0
    assert count(conn, "claim_observations", "claim_number='B2'") == 0
    assert count(conn, "claim_versions", "claim_number='B2'") == 0
    # The file written before the transaction is not deleted; verification reports it as an orphan.
    assert (fs.run_dir(res.run_id) / "claims" / "B2.json").is_file()
    kinds = [p.kind for p in verify_run(conn, fs, res.run_id).problems]
    assert "orphan_file" in kinds


def test_23_orphan_file_recovery_on_resume(make_collector, conn, fs, monkeypatch):
    real = repo.record_observation
    state = {"fail": True}

    def flaky(*a, **kw):
        if state["fail"] and kw["claim_number"] == "B2":
            raise RuntimeError("simulated crash")
        return real(*a, **kw)

    monkeypatch.setattr(repo, "record_observation", flaky)
    first = make_collector(factory(portal_for(["A1", "B2"]))).capture()
    orphan = fs.run_dir(first.run_id) / "claims" / "B2.json"
    orphan_bytes = orphan.read_bytes()
    # also simulate an interrupted write
    tmp = fs.run_dir(first.run_id) / "claims" / ".C9.json.tmp-deadbeef"
    tmp.write_bytes(b"partial")
    state["fail"] = False

    res = make_collector(factory(portal_for(["A1", "B2"]))).resume(first.run_id)
    assert res.status == "complete"
    quarantined = sorted(p.name for p in (fs.run_dir(first.run_id) / "quarantine").iterdir())
    assert len(quarantined) == 2 and any(n.startswith("B2.json.orphan") for n in quarantined)
    q = next(p for p in (fs.run_dir(first.run_id) / "quarantine").iterdir() if p.name.startswith("B2.json"))
    assert q.read_bytes() == orphan_bytes  # moved, not deleted
    path = conn.execute("SELECT archive_path FROM raw_responses WHERE claim_number='B2'").fetchone()[0]
    assert path.endswith("claims/B2.2.json")  # never reuses a quarantined name
    report = verify_run(conn, fs, first.run_id)
    assert report.ok and {p.kind for p in report.problems} == {"quarantined_file"}


def test_25_tokens_never_persisted(make_collector, conn, fs, settings, capsys):
    portal = portal_for(["A1", "B2", "C3"])
    portal.script("B2", Reply(error=f"Error: request failed\n  - authorization: {SECRET_TOKEN}\n"
                                    f"  - x-clientsessionid: {SECRET_SESSION_ID}"))
    portal.script("C3", Reply(status=401))
    res = make_collector(factory(portal)).capture()
    assert res.status == "interrupted"
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    needles = [SECRET_TOKEN.encode(), SECRET_TOKEN.split()[1].encode(), SECRET_SESSION_ID.encode()]
    for path in settings.archive_root.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            for n in needles:
                assert n not in data, f"secret found in {path.name}"
    out = capsys.readouterr()
    for n in needles:
        assert n.decode() not in out.out + out.err
    assert SECRET_TOKEN not in repr(portal.secrets) and SECRET_TOKEN not in str(res)
    meta = json.loads(conn.execute("SELECT request_metadata FROM raw_responses LIMIT 1").fetchone()[0])
    assert "authorization" in meta["header_names"] and "authorization" not in meta["headers"]
    resp_meta = conn.execute("SELECT response_metadata FROM raw_responses WHERE endpoint='my-claims'").fetchone()[0]
    assert "set-cookie" not in resp_meta


def test_26_scope_separation(make_collector, conn, settings, archive_root):
    member_a = syn.FAKE_MEMBER
    member_b = syn.FAKE_DEPENDENT
    pa = FakePortal(syn.dumps(syn.index_doc([syn.index_entry("A1", member=member_a)])),
                    {"A1": syn.dumps(syn.detail("A1", member=member_a))})
    make_collector(factory(pa)).capture()
    sb = load_settings(archive_root, {"scope": "spouse", "request_interval_seconds": 1.0,
                                      "request_jitter_seconds": 0.0})
    pb = FakePortal(syn.dumps(syn.index_doc([syn.index_entry("B1", member=member_b)])),
                    {"B1": syn.dumps(syn.detail("B1", member=member_b))})
    res_b = make_collector(factory(pb), sb).capture()
    # A different scope's index is never compared: A1 is not reported absent.
    assert count(conn, "index_membership_changes") == 0
    assert repo.get_run(conn, res_b.run_id)["scope"] == "spouse"
    from bcbsma_archive.reports import current_claims, default_diff_runs
    assert default_diff_runs(conn) is None
    assert [r["claim_number"] for r in current_claims(conn, member="02")] == ["B1"]
    # resume refuses to cross scopes
    with pytest.raises(ValueError):
        make_collector(factory(pa)).resume(res_b.run_id)


def test_session_expiry_without_401_trips_the_breaker(make_collector, settings):
    claims = [f"C{i}" for i in range(10)]
    portal = portal_for(claims)
    for c in claims[2:]:
        portal.script(c, Reply(status=302, headers={"location": "/login"}))
    portal.script("C1", Reply(status=200, body=b"<html>Sign in</html>"))
    res = make_collector(factory(portal)).capture()
    assert res.status == "interrupted" and "session may have expired" in res.message
    assert len(claim_requests(portal)) == 1 + settings.retry.consecutive_failure_limit


def test_completed_run_cannot_be_resumed(make_collector):
    res = make_collector(factory(portal_for(["A1"]))).capture()
    with pytest.raises(ValueError):
        make_collector(factory(portal_for(["A1"]))).resume(res.run_id)


def test_invalid_json_detail_preserved_and_counted_failed(make_collector, conn):
    portal = portal_for(["A1"], {"A1": b"<html>maintenance</html>"})
    res = make_collector(factory(portal)).capture()
    assert res.status == "incomplete" and res.failed == 1
    row = conn.execute("SELECT body, parse_error FROM raw_responses WHERE claim_number='A1'").fetchone()
    assert bytes(row["body"]) == b"<html>maintenance</html>" and row["parse_error"]


def test_new_index_claim_is_reported_in_changes_csv_and_run_summary(make_collector, conn):
    """A claim that first appears in the index is a change even though it has no earlier version to diff."""
    import csv
    import io

    from bcbsma_archive import reports
    from bcbsma_archive.export import csv_bytes

    make_collector(factory(portal_for(["A1"]))).capture()
    res = make_collector(factory(portal_for(["A1", "C3"]))).capture()

    rows = list(csv.DictReader(io.StringIO(csv_bytes(conn, "changes").decode())))
    new = [r for r in rows if r["change_source"] == "index membership"]
    assert [(r["claim_number"], r["change_type"], r["detected_run_id"]) for r in new] == [
        ("C3", "appeared_in_index", res.run_id)]
    assert "charged 250" in new[0]["note"] and "Fictional status text" in new[0]["note"]
    assert new[0]["to_observation_id"]

    summary = reports.run_changes(conn, res.run_id)
    assert summary["field_changes"] == 0
    assert [r["claim_number"] for r in summary["appeared"]] == ["C3"]
    assert summary["first_observed_claims"] == 1
    lines = "\n".join(reports.run_change_lines(conn, res.run_id))
    assert "New in index:       1 claim(s)" in lines and "+ C3" in lines


def test_absences_stay_out_of_changes_csv_and_summary_never_raises(make_collector, conn, monkeypatch):
    import csv
    import io

    from bcbsma_archive import reports
    from bcbsma_archive.export import csv_bytes

    make_collector(factory(portal_for(["A1", "B2"]))).capture()
    res = make_collector(factory(portal_for(["A1"]))).capture()
    rows = list(csv.DictReader(io.StringIO(csv_bytes(conn, "changes").decode())))
    assert not [r for r in rows if r["change_source"] == "index membership"]
    assert "Absent from index:  1 claim(s)" in "\n".join(reports.run_change_lines(conn, res.run_id))

    def boom(*a, **kw):
        raise RuntimeError("x")
    monkeypatch.setattr(reports, "run_changes", boom)
    assert reports.run_change_lines(conn, res.run_id) == ["Change summary:     unavailable (RuntimeError)"]


def test_claims_csv_carries_claim_status_description(make_collector, conn):
    import csv
    import io

    from bcbsma_archive.export import csv_bytes

    make_collector(factory(portal_for(["A1"]))).capture()
    rows = list(csv.DictReader(io.StringIO(csv_bytes(conn, "claims").decode())))
    assert rows[0]["claim_status_description"] == "Fictional status text"
    assert rows[0]["display_claim_status"] == "Completed"
