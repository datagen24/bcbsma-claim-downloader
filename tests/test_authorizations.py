"""Authorizations & Referrals listing and medical decision letters (schema 11). Synthetic data only.

Shapes follow the page as observed on 2026-12-06: one v3 listing object with three sections, and a v1
my-authorization-document JSON wrapping a base64 PDF in encodedDoc, addressed by ?medhokID-rxCaseNum=<medhokId>.
"""

import base64
import json
import random
import sqlite3

import pytest
import synthetic as syn
from fakes import SECRET_TOKEN, FakePortal, Reply, factory

from bcbsma_archive import authorizations as auth
from bcbsma_archive.collector import Collector
from bcbsma_archive.config import load_settings
from bcbsma_archive.manifest import build_manifest
from bcbsma_archive.verify import verify_all, verify_run

C1 = "100260101000100"
# Fictional authorization numbers and medhokIds.
N1, N2, N3, N4 = "70001AAA00", "70002BBB00", "70003CCC00", "70004DDD00"
RX = "5550001"


def med(number, medhok, status="Approved", *, start="01/02/26", end="03/04/26", intake="Fax",
        decided="2026-01-05T10:00:00-0500", suffix="01"):
    return {"authorizationNumber": number, "admissionDate": None, "service": "Outpatient Service",
            "displayService": "Outpatient Service", "totalApproved": None, "approvedLOS": None,
            "servicingName": "Sample, Pat", "requestorName": "Sample, Pat", "facilityName": "Example Clinic",
            "approvedEffectiveDate": start, "approvedEndDate": end, "status": status, "displayStatus": status,
            "medhokId": medhok, "member": {"dob": "01/01/90", "name": "Jordan Sample", "memberSuffix": suffix,
                                           "type": "Spouse"},
            "decisionDate": decided, "intakeSource": intake, "company": "COMMERCIAL"}


def rx(number, status="Approved", doc=False):
    return {"authorizationNumber": number, "drugName": "Example 5 MG", "drugQuantity": 2.0,
            "approvedStartDate": "01/01/26", "approvedEndDate": "12/31/26", "requestingProvider": "Dr. Sample",
            "status": status, "statusDescription": status, "displayStatus": None,
            "member": {"dob": None, "name": "Null Null", "memberSuffix": "01", "type": "Spouse/Partner"},
            "decisionDate": None, "quantityApproved": None, "quantityRequested": None, "paSource": "X",
            "docAvailable": doc}


def listing(medical=(), referrals=(), pharmacy=(), *, drop=(), filters=("Vendor-AIM",)) -> bytes:
    doc = {"medicalAuthorizations": list(medical), "medicalReferrals": list(referrals),
           "pharmacyAuthorizations": list(pharmacy),
           "eligibleMembers": [{"dob": "01/01/90", "name": "Jordan Sample", "memberSuffix": "01", "type": "Spouse"}],
           "filterIntakeSource": list(filters)}
    for k in drop:
        doc[k] = None
    return json.dumps(doc).encode()


def pdf(tag: str) -> bytes:
    return b"%PDF-1.7\n% synthetic " + tag.encode() + b"\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def wrap(data: bytes) -> bytes:
    return json.dumps({"encodedDoc": base64.b64encode(data).decode(), "docName": "x"}).encode()


def portal(body: bytes | None = None, letters=None) -> FakePortal:
    p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(C1)])), {C1: syn.dumps(syn.detail(C1))})
    p.auth_listing = body
    p.letters = dict(letters or {})
    return p


def settings_(root, **kw):
    return load_settings(root, {"request_interval_seconds": 1.0, "request_jitter_seconds": 0.0, **kw})


def run(conn, fs, s, p, **kw):
    return Collector(conn, fs, s, factory(p), rng=random.Random(1), **kw).capture()


def audit(conn, run_id, event):
    row = conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type = ? ORDER BY event_id DESC"
                       " LIMIT 1", (run_id, event)).fetchone()
    return json.loads(row[0]) if row else None


# --- listing ------------------------------------------------------------------------


def test_listing_captured_before_claims_and_verified(conn, fs, settings):
    p = portal(listing([med(N1, 11), med(N2, 12, "Partially Approved")], [], [rx(RX)]))
    res = run(conn, fs, settings, p)
    assert res.status == "complete" and (res.successful, res.failed) == (1, 0)
    # One listing request, before the claim loop; the page's own request shape (no identifier).
    assert p.requests[0] == ("my-authorizations-and-referrals", None)
    assert [r for r in p.requests if r[0] == "my-authorizations-and-referrals"] == [p.requests[0]]
    lst = conn.execute("SELECT * FROM auth_listings").fetchone()
    assert (lst["completeness"], lst["entry_count"], lst["api_version"], lst["acquisition"]) == (
        "complete", 3, "v3", "requested")
    assert json.loads(lst["sections_unavailable"]) == []
    body = (fs.root / conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                                   (lst["content_sha256"],)).fetchone()[0]).read_bytes()
    assert body == p.auth_listing  # byte for byte
    rows = conn.execute("SELECT * FROM auth_listing_entries ORDER BY section, position").fetchall()
    assert [(r["section"], r["authorization_number"], r["medhok_id"], r["status"]) for r in rows] == [
        ("medical_authorization", N1, "11", "Approved"),
        ("medical_authorization", N2, "12", "Partially Approved"),
        ("pharmacy_authorization", RX, None, "Approved")]
    assert rows[0]["approved_from"] == "01/02/26" and rows[0]["approved_to"] == "03/04/26"  # as given
    meta = json.loads(lst["request_metadata"])
    assert meta["query_keys"] == [] and "authorization" not in meta["headers"]
    assert audit(conn, res.run_id, "authorizations_finished")["medical_authorization"] == 2
    m = build_manifest(conn, res.run_id)["authorizations"]
    assert len(m["listings"]) == 1 and m["listings"][0]["response_path"].startswith("documents/")
    assert verify_run(conn, fs, res.run_id).ok and verify_all(conn, fs).ok


def test_null_section_is_unavailable_not_empty(conn, fs, settings):
    run(conn, fs, settings, portal(listing([med(N1, 11)], drop=("pharmacyAuthorizations",))))
    lst = conn.execute("SELECT * FROM auth_listings").fetchone()
    assert lst["completeness"] == "incomplete" and "pharmacy_authorization" in lst["completeness_basis"]
    assert json.loads(lst["sections_unavailable"]) == ["pharmacy_authorization"]
    assert lst["entry_count"] == 1


@pytest.mark.parametrize("reply", [Reply(status=500, body=b'{"error":"down"}'), Reply(error="net::ERR_FAILED"),
                                   Reply(body=b"<html>not json</html>", headers={"content-type": "text/html"})])
def test_listing_failure_never_affects_the_claims_run(conn, fs, settings, reply):
    p = portal(listing([med(N1, 11)]))
    p.script_auth(reply)
    res = run(conn, fs, settings, p)
    assert res.status == "complete" and (res.successful, res.failed) == (1, 0)
    assert audit(conn, res.run_id, "authorizations_finished")["reason"] != "completed" or reply.status == 200
    if reply.error:
        assert conn.execute("SELECT COUNT(*) FROM auth_listings").fetchone()[0] == 0
    else:
        lst = conn.execute("SELECT * FROM auth_listings").fetchone()
        assert lst["completeness"] == "incomplete" and lst["content_sha256"]  # the failure body is preserved
    assert verify_all(conn, fs).ok


def test_error_body_echoing_a_secret_is_redacted(conn, fs, settings):
    p = portal()
    p.script_auth(Reply(status=403, body=json.dumps({"echo": SECRET_TOKEN}).encode()))
    run(conn, fs, settings, p)
    lst = conn.execute("SELECT content_sha256 FROM auth_listings").fetchone()
    path = conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                        (lst[0],)).fetchone()[0]
    assert SECRET_TOKEN.split()[-1] not in (fs.root / path).read_text()


def test_not_requested_when_disabled_or_lookups_only(conn, fs, archive_root):
    p = portal(listing([med(N1, 11)]))
    run(conn, fs, settings_(archive_root, capture_authorizations=False), p)
    p2 = portal(listing([med(N1, 11)]))
    run(conn, fs, settings_(archive_root), p2, lookups_only=True, lookups=[(C1, "paper EOB")])
    assert not [r for r in p.requests + p2.requests if r[0] == "my-authorizations-and-referrals"]
    assert conn.execute("SELECT COUNT(*) FROM auth_listings").fetchone()[0] == 0


def test_resume_does_not_request_a_listing_already_captured(conn, fs, settings):
    p = portal(listing([med(N1, 11)]))
    res = Collector(conn, fs, settings, factory(p), rng=random.Random(1)).capture(limit=0)
    assert res.status == "incomplete"
    p2 = portal(listing([med(N1, 11)]))
    Collector(conn, fs, settings, factory(p2), rng=random.Random(1)).resume(res.run_id)
    assert not [r for r in p2.requests if r[0] == "my-authorizations-and-referrals"]
    assert audit(conn, res.run_id, "authorizations_finished")["reason"] == "already captured in this run"


def test_tables_are_append_only(conn, fs, settings):
    run(conn, fs, settings, portal(listing([med(N1, 11)])))
    for sql in ("UPDATE auth_listings SET completeness = 'complete'", "DELETE FROM auth_listing_entries",
                "UPDATE auth_listing_entries SET status = 'Denied'"):
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(sql)


def test_tampered_entry_is_detected_by_verify(conn, fs, settings):
    run(conn, fs, settings, portal(listing([med(N1, 11)])))
    conn.execute("DROP TRIGGER IF EXISTS auth_listing_entries_no_update")
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name ="
                                " 'auth_listing_entries'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("UPDATE auth_listing_entries SET entry_canonical_sha256 = 'x'")
    assert any(p.kind == "auth_listing_derivation_mismatch" for p in verify_all(conn, fs).problems)


# --- history and changes -------------------------------------------------------------


def test_changes_between_listings(conn, fs, settings):
    run(conn, fs, settings, portal(listing([med(N1, 11), med(N2, 12, "In Progress")])))
    run(conn, fs, settings, portal(listing([med(N2, 12, "Denied")])))                    # N1 gone, N2 decided
    run(conn, fs, settings, portal(listing([], drop=("medicalAuthorizations",))))        # section unavailable
    run(conn, fs, settings, portal(listing([med(N1, 11), med(N2, 12, "Denied"), med(N3, 13)])))
    ch = [(c["authorization_number"], c["change"], c["field"], c["previous_value"], c["value"])
          for c in auth.changes(conn)]
    assert (N1, "first_listed", None, None, None) in ch
    assert (N1, "no_longer_listed", None, None, None) in ch
    assert (N1, "listed_again", None, None, None) in ch
    assert (N2, "field_changed", "status", "In Progress", "Denied") in ch
    assert (N2, "field_changed", "displayStatus", "In Progress", "Denied") in ch
    assert (N3, "first_listed", None, None, None) in ch
    # The listing whose section was unavailable says nothing: N2 is not reported absent or listed again.
    assert [c for c in ch if c[0] == N2 and c[1] in ("no_longer_listed", "listed_again")] == []
    cur = {r["authorization_number"]: r for r in auth.current(conn)}
    assert cur[N2]["status"] == "Denied" and cur[N2]["versions"] == 2 and cur[N2]["listed_in_latest"]
    assert cur[N1]["listed_in_latest"] and cur[N3]["first_listed_at"] == cur[N3]["last_listed_at"]


def test_current_marks_authorizations_no_longer_listed(conn, fs, settings):
    run(conn, fs, settings, portal(listing([med(N1, 11), med(N2, 12)])))
    run(conn, fs, settings, portal(listing([med(N2, 12)])))
    cur = {r["authorization_number"]: r for r in auth.current(conn)}
    assert cur[N1]["listed_in_latest"] is False and cur[N2]["listed_in_latest"] is True
    assert cur[N1]["last_listed_at"] < cur[N1]["latest_listing_at"]


# --- decision letters --------------------------------------------------------------------


def test_letters_follow_the_pages_rule(conn, fs, settings):
    body = listing([med(N1, 11, decided="2026-02-01T00:00:00-0500"), med(N2, 12, "Partially Approved",
                                                                         decided="2026-01-01T00:00:00-0500"),
                    med(N3, 13, "In Progress"), med(N4, 14, intake="Vendor-AIM")],
                   [med("REF1", 15)], [rx(RX, doc=True)])
    p = portal(body, {"11": wrap(pdf("one")), "12": wrap(pdf("two"))})
    res = run(conn, fs, settings, p, acquire_documents=True)
    letters = [r for r in p.requests if r[0] == "my-authorization-document"]
    # Decided, not vendor-filtered, medical authorizations only; oldest decision first.
    assert letters == [("my-authorization-document", "12"), ("my-authorization-document", "11")]
    rows = conn.execute("SELECT * FROM auth_letter_retrievals ORDER BY requested_at, rowid").fetchall()
    assert [(r["authorization_number"], r["outcome"], r["content_relation"]) for r in rows] == [
        (N2, "stored", "first"), (N1, "stored", "first")]
    meta = json.loads(rows[0]["request_metadata"])
    assert meta["query_keys"] == ["medhokID-rxCaseNum"] and "?" not in rows[0]["url"]
    pdf_path = conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                            (rows[1]["document_sha256"],)).fetchone()[0]
    assert (fs.root / pdf_path).read_bytes() == pdf("one")
    assert audit(conn, res.run_id, "authorization_letters_finished") == {"reason": "completed", "stored": 2,
                                                                        "first": 2}
    assert len(build_manifest(conn, res.run_id)["authorizations"]["letters"]) == 2
    assert verify_run(conn, fs, res.run_id).ok and verify_all(conn, fs).ok
    cur = {r["authorization_number"]: r for r in auth.current(conn)}
    assert cur[N1]["last_letter_outcome"] == "stored" and cur[N1]["letters_stored"] == 1


def test_letters_are_requested_without_the_documents_flag(conn, fs, settings):
    p = portal(listing([med(N1, 11)]), {"11": wrap(pdf("one"))})
    run(conn, fs, settings, p)
    assert [r for r in p.requests if r[0] == "my-authorization-document"] == [("my-authorization-document", "11")]


def test_no_letters_when_authorizations_are_off(conn, fs, archive_root):
    p = portal(listing([med(N1, 11)]), {"11": wrap(pdf("one"))})
    run(conn, fs, settings_(archive_root, capture_authorizations=False), p)
    assert not [r for r in p.requests if r[0] in ("my-authorization-document", "my-authorizations-and-referrals")]


@pytest.mark.parametrize("reply,outcome", [
    (Reply(body=b'{"encodedDoc": "not base64!!"}'), "invalid_base64"),
    (Reply(body=b'{"somethingElse": "x"}'), "no_document"),
    (Reply(status=404, body=b'{"error":"none"}'), "http_error"),
    (Reply(body=json.dumps({"encodedDoc": base64.b64encode(b"<html>").decode()}).encode()), "not_pdf"),
])
def test_unusable_letter_responses_are_preserved(conn, fs, settings, reply, outcome):
    p = portal(listing([med(N1, 11)]))
    p.script_letter("11", reply)
    run(conn, fs, settings, p, acquire_documents=True)
    r = conn.execute("SELECT * FROM auth_letter_retrievals").fetchone()
    assert r["outcome"] == outcome and r["response_sha256"] and r["document_sha256"] is None
    assert verify_all(conn, fs).ok


def test_letters_are_requested_every_run_and_identical_bytes_are_not_stored_again(conn, fs, archive_root):
    s = settings_(archive_root)  # the 7-day document window no longer applies to letters
    for v in ("v1", "v1", "v2"):
        p = portal(listing([med(N1, 11)]), {"11": wrap(pdf(v))})
        run(conn, fs, s, p)
        assert [r for r in p.requests if r[0] == "my-authorization-document"] == [("my-authorization-document", "11")]
    rows = conn.execute("SELECT * FROM auth_letter_retrievals ORDER BY requested_at, rowid").fetchall()
    assert [r["content_relation"] for r in rows] == ["first", "identical_to_previous", "differs_from_previous"]
    pdfs = conn.execute("SELECT COUNT(*) FROM document_contents WHERE media_type = 'application/pdf'").fetchone()[0]
    assert pdfs == 2  # v1 stored once though received twice; v2 kept beside it
    assert auth.current(conn)[0]["letters_stored"] == 2


def test_each_letter_logs_received_and_prior_hashes(conn, fs, archive_root):
    from bcbsma_archive.hashing import sha256_hex

    s = settings_(archive_root)
    msgs = []
    for v in ("v1", "v1", "v2"):
        p = portal(listing([med(N1, 11)]), {"11": wrap(pdf(v))})
        Collector(conn, fs, s, factory(p), rng=random.Random(1), progress=msgs.append).capture()
    ev = [json.loads(r[0]) for r in conn.execute(
        "SELECT detail FROM audit_events WHERE event_type = 'authorization_letter_retrieved' ORDER BY event_id")]
    h1, h2 = sha256_hex(pdf("v1")), sha256_hex(pdf("v2"))
    assert [(e["document_sha256"], e["previous_document_sha256"], e["content_relation"]) for e in ev] == [
        (h1, None, "first"), (h1, h1, "identical_to_previous"), (h2, h1, "differs_from_previous")]
    assert all(e["response_sha256"] and e["retrieval_id"] for e in ev)
    assert N1 not in json.dumps(ev) and '"11"' not in json.dumps(ev)  # no case or medhok number in the log
    assert any(f"differs_from_previous (received {h2[:12]}, prior {h1[:12]})" in m for m in msgs)
    # The audit log is append-only: the record of each comparison cannot be edited later.
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE audit_events SET detail = '{}' WHERE event_type = 'authorization_letter_retrieved'")


def test_failed_letter_logs_prior_hash_and_no_received_document(conn, fs, archive_root):
    s = settings_(archive_root)
    run(conn, fs, s, portal(listing([med(N1, 11)]), {"11": wrap(pdf("v1"))}))
    p = portal(listing([med(N1, 11)]))
    p.script_letter("11", Reply(status=500, body=b"busy"))
    run(conn, fs, s, p)
    e = json.loads(conn.execute("SELECT detail FROM audit_events WHERE event_type = 'authorization_letter_retrieved'"
                                " ORDER BY event_id DESC").fetchone()[0])
    assert e["outcome"] == "http_error" and e["document_sha256"] is None and e["previous_document_sha256"]
    assert e["response_sha256"]  # the error body received is hashed and preserved too


def test_run_summary_flags_authorization_changes(conn, fs, settings):
    from bcbsma_archive import reports

    first = run(conn, fs, settings, portal(listing([med(N1, 11), med(N2, 12), med(N3, 13)])))
    assert auth.run_change_lines(conn, first.run_id) == [
        "Authorization changes: first listing of this scope (3 entr(y/ies) recorded); nothing to compare"]
    same = run(conn, fs, settings, portal(listing([med(N1, 11), med(N2, 12), med(N3, 13)])))
    assert auth.run_change_lines(conn, same.run_id)[0].startswith("Authorization changes: none since the listing")
    res = run(conn, fs, settings, portal(listing([med(N1, 11, end="02/01/26"), med(N2, 12),
                                                  med(N4, 14, "In Progress", start="03/01/26", end="06/01/26")])))
    lines = reports.run_change_lines(conn, res.run_id)  # claims lines first, then authorizations
    text = "\n".join(lines)
    assert "Authorization changes: 1 changed (1 field(s)), 1 newly listed, 1 no longer listed" in text
    assert f"  ~ {N1}  approvedEndDate: 03/04/26 -> 02/01/26" in lines
    assert f"  + {N4}  medical authorization: In Progress, 03/01/26 to 06/01/26" in lines
    assert any(line.startswith(f"  - {N3}  medical authorization: no longer listed") for line in lines)
    assert N2 not in text
    assert lines.index(next(x for x in lines if x.startswith("Field changes:"))) < lines.index(
        next(x for x in lines if x.startswith("Authorization changes:")))


def test_run_summary_without_a_listing_says_nothing(conn, fs, settings):
    res = run(conn, fs, settings, portal(None))
    assert auth.run_change_lines(conn, res.run_id) == []


def test_letters_need_a_listing_from_this_run(conn, fs, settings):
    p = portal(None)  # listing endpoint answers 404
    res = run(conn, fs, settings, p, acquire_documents=True)
    assert audit(conn, res.run_id, "authorization_letters_finished")["reason"] == (
        "no authorizations listing in this run")
    assert not [r for r in p.requests if r[0] == "my-authorization-document"]


# --- CLI ------------------------------------------------------------------------------


def test_cli_report_authorizations(conn, fs, settings, archive_root, capsys):
    from bcbsma_archive.cli import main

    run(conn, fs, settings, portal(listing([med(N1, 11), med(N2, 12, "In Progress")])))
    run(conn, fs, settings, portal(listing([med(N2, 12, "Denied")])))
    assert main(["--archive", str(archive_root), "report", "authorizations"]) == 0
    out = capsys.readouterr().out
    assert "not evidence that BCBSMA withdrew or deleted it" in out
    assert N1 in out and N2 in out and "Denied" in out and "1 no longer listed" in out
    assert main(["--archive", str(archive_root), "report", "authorizations", "--changes"]) == 0
    out = capsys.readouterr().out
    assert "no_longer_listed" in out and "field_changed" in out and "In Progress" in out
    assert main(["--archive", str(archive_root), "report", "authorizations", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert {r["authorization_number"] for r in data["authorizations"]} == {N1, N2}


def test_cli_capture_summary_shows_authorization_changes_and_letters(archive_root, monkeypatch, capsys):
    import bcbsma_archive.browser as browser
    import bcbsma_archive.sessionstore as sessionstore
    from bcbsma_archive import cli

    monkeypatch.setattr(sessionstore, "default_store", lambda: None)
    monkeypatch.setattr(browser, "gui_session_available", lambda: True)
    args = ["--archive", str(archive_root), "capture", "--interval", "1", "--no-snapshot", "--documents"]
    first = {"11": wrap(pdf("a")), "12": wrap(pdf("b"))}
    second = {"11": wrap(pdf("a2")), "12": wrap(pdf("b"))}
    for body, letters in ((listing([med(N1, 11), med(N2, 12)]), first),
                          (listing([med(N1, 11, end="02/01/26"), med(N2, 12)]), second)):
        p = portal(body, letters)
        monkeypatch.setattr(browser, "open_portal", lambda settings, progress=None, _p=p, **kw: _p)
        assert cli.main(args) == 0
    err = capsys.readouterr().err.split("Run ")[-1]
    assert f"  ~ {N1}  approvedEndDate: 03/04/26 -> 02/01/26" in err
    assert "letters:    2 stored; 1 unchanged (not stored again), 1 changed (kept beside the earlier one)" in err


def test_cli_no_authorizations_flag_sets_the_setting(archive_root):
    from bcbsma_archive.cli import _settings, build_parser

    args = build_parser().parse_args(["--archive", str(archive_root), "capture", "--no-authorizations"])
    assert _settings(args).capture_authorizations is False
    args = build_parser().parse_args(["--archive", str(archive_root), "capture"])
    assert _settings(args).capture_authorizations is True
