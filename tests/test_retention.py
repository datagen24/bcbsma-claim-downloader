"""Retention risk: candidate boundaries, tiers, observed bracket, document gaps. Synthetic data only."""

import random
from datetime import UTC, date, datetime

import fakes
import synthetic as syn
from fakes import FakePortal, factory

from bcbsma_archive import retention
from bcbsma_archive.collector import Collector

A, B, C = "100241112000100", "100241115000200", "100241101000300"
DOS = {A: "2024-11-12", B: "2024-11-15", C: "2024-11-01"}


def test_calendar_month_addition_and_leap_days():
    assert retention.add_months(date(2024, 2, 29), 24) == date(2026, 2, 28)
    assert retention.add_months(date(2024, 2, 29), 48) == date(2028, 2, 29)
    assert retention.add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert retention.add_months(date(2027, 12, 15), 1) == date(2028, 1, 15)


def test_month_and_day_readings_agree_without_a_leap_day_and_differ_across_one():
    b = retention.candidate_boundary(date(2024, 11, 12), date(2026, 11, 12), "first_date_of_service", 24, (90, 60, 30))
    assert b.month_based == b.day_based == date(2026, 11, 12) and b.days_remaining == 0 and b.note == ""
    b = retention.candidate_boundary(date(2026, 3, 1), date(2026, 3, 1), "first_date_of_service", 24, (90,))
    assert b.month_based == date(2028, 3, 1) and b.day_based == date(2028, 2, 29)
    assert b.earliest == date(2028, 2, 29) and "differ" in b.note


def test_tiers_unknown_basis_and_missing_date():
    cb = retention.candidate_boundary
    today = date(2026, 11, 12)
    assert cb(date(2024, 12, 12), today, "first_date_of_service", 24, (90, 60, 30)).tier == "within_30_days"
    assert cb(date(2025, 1, 31), today, "first_date_of_service", 24, (90, 60, 30)).tier == "within_90_days"
    assert cb(date(2025, 6, 1), today, "first_date_of_service", 24, (90, 60, 30)).tier == "beyond_warning_window"
    assert cb(date(2024, 11, 1), today, "first_date_of_service", 24, (90, 60, 30)).tier == "past_candidate_boundary"
    unknown = cb(date(2024, 11, 1), today, "unknown", 24, (90,))
    assert unknown.tier == "undetermined" and unknown.earliest is None
    assert cb(None, today, "first_date_of_service", 24, (90,)).tier == "undetermined"
    assert retention.parse_date("not a date") is None and retention.parse_date("2024-02-29T00:00:00") == date(2024, 2, 29)


def test_timezone_decides_the_local_date():
    assert retention.local_date("2026-11-12T03:30:00+00:00", "America/New_York") == date(2026, 11, 11)
    assert retention.local_date("2026-11-12T03:30:00+00:00", "UTC") == date(2026, 11, 12)


def _capture(conn, fs, settings, monkeypatch, when, claims, **overrides):
    monkeypatch.setattr(fakes, "utc_now", lambda: when)
    details = {c: syn.dumps(syn.detail(c, dateOfService=DOS[c], firstDateOfService=DOS[c], **overrides.get(c, {})))
               for c in (A, B, C)}
    p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in claims])), details)
    return Collector(conn, fs, settings, factory(p), rng=random.Random(1)).capture()


def test_observed_bracket_from_a_disappearance(conn, fs, settings, monkeypatch):
    # Mirrors the first live disappearance: listed at age 728 (ET), absent at age 730.
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 11, 2, 28, tzinfo=UTC), [A, B])
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 12, 17, 50, tzinfo=UTC), [B])
    b = retention.observed_bracket(conn, "default", "America/New_York", 0.5)
    assert b["observed_disappearances"] == 1 and b["largest_age_listed"] == 728
    assert b["smallest_age_first_absent"] == 730 and b["consistent"] is True
    assert "between 729 and 730 days" in b["statement"] and "not a documented rule" in b["statement"]


def test_observed_bracket_reports_contradiction(conn, fs, settings, monkeypatch):
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 11, 2, 28, tzinfo=UTC), [A, B, C])
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 12, 17, 50, tzinfo=UTC), [B, C])
    b = retention.observed_bracket(conn, "default", "America/New_York", 0.5)
    assert b["consistent"] is False and "Contradiction" in b["statement"]


def test_no_bracket_without_a_disappearance(conn, fs, settings, monkeypatch):
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 11, 2, 28, tzinfo=UTC), [A, B])
    b = retention.observed_bracket(conn, "default", "America/New_York", 0.5)
    assert b["consistent"] is None and "no bracket yet" in b["statement"]


def test_assess_document_status_without_a_listing(conn, fs, settings, monkeypatch):
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 11, 2, 28, tzinfo=UTC), [A, B],
             **{B: {"eobContractId": "SYNTHETIC"}})
    rows = {r["claim_number"]: r for r in retention.assess(
        conn, "default", today=date(2026, 11, 11), basis="first_date_of_service", months=24,
        warning_days=(90, 60, 30), tz="America/New_York", mass_fraction=0.5)}
    assert rows[B]["tier"] == "within_30_days" and rows[B]["days_to_candidate_boundary"] == 4
    # Indicated but the SHP page does not list it: not an acquirable gap, reported separately.
    assert rows[B]["document_indicated"] is True and rows[B]["document_status"] == "indicated_not_listed"
    assert rows[B]["document_gap"] is False
    assert rows[A]["document_status"] == "none_indicated" and rows[A]["document_gap"] is False
    assert rows[A]["days_to_candidate_boundary"] == 1  # earliest first in the sorted output
    assert list(rows)[0] == A


def test_reprocessed_claims_near_the_boundary_are_assessed_independently(conn, fs, settings, monkeypatch):
    succ = A[:-2] + "01"
    DOS[succ] = DOS[A]
    try:
        monkeypatch.setattr(fakes, "utc_now", lambda: datetime(2026, 11, 11, 2, 28, tzinfo=UTC))
        details = {c: syn.dumps(syn.detail(c, dateOfService=DOS[c], firstDateOfService=DOS[c], amountOwed=10))
                   for c in (A, succ)}
        p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in (A, succ)])), details)
        Collector(conn, fs, settings, factory(p), rng=random.Random(1)).capture()
        rows = [r for r in retention.assess(conn, "default", today=date(2026, 11, 11), basis="first_date_of_service",
                                            months=24, warning_days=(30,), tz="America/New_York", mass_fraction=0.5)]
        assert sorted(r["claim_number"] for r in rows) == sorted([A, succ])
        assert {r["candidate_boundary"] for r in rows} == {"2026-11-12"}
        assert all("amount" not in k for r in rows for k in r)  # no financial aggregation across a family
    finally:
        DOS.pop(succ)


def test_cli_retention_report(conn, fs, settings, monkeypatch, archive_root, capsys):
    from bcbsma_archive.cli import main

    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 11, 2, 28, tzinfo=UTC), [A, B])
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 12, 17, 50, tzinfo=UTC), [B])
    assert main(["--archive", str(archive_root), "report", "retention", "--today", "2026-11-12"]) == 0
    out = capsys.readouterr().out
    assert "not a BCBSMA rule" in out and "between 729 and 730 days" in out and B in out


def test_listed_but_not_stored_is_a_gap_until_stored(conn, fs, settings, monkeypatch):
    import base64
    import json

    monkeypatch.setattr(fakes, "utc_now", lambda: datetime(2026, 11, 11, 2, 28, tzinfo=UTC))
    details = {c: syn.dumps(syn.detail(c, dateOfService=DOS[c], firstDateOfService=DOS[c])) for c in (A, B)}
    listing = json.dumps([{"eobDataIdentifier": "900000001", "claimID": B, "serviceFromDate": DOS[B]}]).encode()
    p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in (A, B)])), details)
    p.eob_listing = listing
    p.script_doc(B, fakes.Reply(status=503, body=b"busy"))
    Collector(conn, fs, settings, factory(p), rng=random.Random(1), acquire_documents=True).capture()

    def row():
        return {r["claim_number"]: r for r in retention.assess(
            conn, "default", today=date(2026, 11, 11), basis="first_date_of_service", months=24,
            warning_days=(30,), tz="America/New_York", mass_fraction=0.5)}[B]

    assert row()["document_status"] == "listed_not_stored" and row()["document_gap"] is True
    assert row()["document_last_outcome"] == "http_error"
    p2 = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in (A, B)])), details)
    p2.eob_listing = listing
    p2.documents = {B: json.dumps({"eobDocument": base64.b64encode(b"%PDF-1.7\n%%EOF\n").decode()}).encode()}
    Collector(conn, fs, settings, factory(p2), rng=random.Random(1), acquire_documents=True).capture()
    assert row()["document_status"] == "stored" and row()["document_gap"] is False
