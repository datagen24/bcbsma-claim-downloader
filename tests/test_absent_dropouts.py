"""report absent: date-based dropouts and claims due to age out. Synthetic data only."""

import random
from datetime import UTC, date, datetime

import fakes
import synthetic as syn
from fakes import FakePortal, factory

from bcbsma_archive import reports, retention
from bcbsma_archive.collector import Collector

OLD, NEXT, MID, NEW = "100241112000100", "100241115000200", "100250601000300", "100260101000400"
DOS = {OLD: "2024-11-12", NEXT: "2024-11-15", MID: "2025-06-01", NEW: "2026-01-01"}


def _capture(conn, fs, settings, monkeypatch, when, claims):
    monkeypatch.setattr(fakes, "utc_now", lambda: when)
    details = {c: syn.dumps(syn.detail(c, dateOfService=d, firstDateOfService=d)) for c, d in DOS.items()}
    p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in claims])), details)
    Collector(conn, fs, settings, factory(p), rng=random.Random(1)).capture()


def _absent(conn):
    return {r["claim_number"]: r for r in reports.absences(conn) if r["change"] == "absent_from_index"}


def test_oldest_claim_at_the_mark_is_a_date_based_dropout(conn, fs, settings, monkeypatch):
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 11, 2, 0, tzinfo=UTC), [OLD, NEXT, NEW])
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 12, 18, 0, tzinfo=UTC), [NEXT, NEW])
    r = _absent(conn)[OLD]
    assert r["date_based"] is True and r["oldest_listed"] is True and r["age_days"] == 730
    assert r["explanation"].startswith("date-based dropout") and "not evidence of deletion" in r["explanation"]


def test_dropout_with_older_claims_still_listed_is_unexplained(conn, fs, settings, monkeypatch):
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 11, 2, 0, tzinfo=UTC), [OLD, MID, NEW])
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 12, 18, 0, tzinfo=UTC), [OLD, NEW])
    r = _absent(conn)[MID]
    assert r["date_based"] is False and r["oldest_listed"] is False
    assert r["explanation"].startswith("unexplained") and "still listed" in r["explanation"]


def test_oldest_claim_well_inside_the_window_is_not_date_based(conn, fs, settings, monkeypatch):
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 11, 2, 0, tzinfo=UTC), [MID, NEW])
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 12, 18, 0, tzinfo=UTC), [NEW])
    r = _absent(conn)[MID]
    assert r["oldest_listed"] is True and r["date_based"] is False and "not explained by the window" in r["explanation"]


def test_two_dropouts_in_one_capture_are_both_date_based(conn, fs, settings, monkeypatch):
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 11, 2, 0, tzinfo=UTC), [OLD, NEXT, NEW])
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 17, 18, 0, tzinfo=UTC), [NEW])
    a = _absent(conn)
    assert a[OLD]["date_based"] and a[NEXT]["date_based"]


def test_claims_due_to_age_out_before_the_next_capture(conn, fs, settings, monkeypatch):
    for day in (8, 10):  # captures two days apart: next expected 2026-11-12
        _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, day, 18, 0, tzinfo=UTC), [OLD, NEXT, NEW])
    u = retention.due_to_age_out(conn, "default", tz="America/New_York", months=24, basis="first_date_of_service",
                                 today=date(2026, 11, 10))
    assert u["next_run_estimate"] == "2026-11-12" and "median gap" in u["basis_note"]
    assert [x["claim_number"] for x in u["claims"]] == [OLD]
    later = retention.due_to_age_out(conn, "default", tz="America/New_York", months=24,
                                     basis="first_date_of_service", today=date(2026, 11, 20))
    assert later["next_run_estimate"] == "2026-11-20" and "today is used" in later["basis_note"]
    assert [x["claim_number"] for x in later["claims"]] == [OLD, NEXT]
    assert all("already passed" in x["note"] for x in later["claims"])
    none = retention.due_to_age_out(conn, "default", tz="America/New_York", months=24, basis="unknown")
    assert none["claims"] == []


def test_cli_report_absent(conn, fs, settings, monkeypatch, archive_root, capsys):
    from bcbsma_archive.cli import main

    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 11, 2, 0, tzinfo=UTC), [OLD, NEXT, NEW])
    _capture(conn, fs, settings, monkeypatch, datetime(2026, 11, 12, 18, 0, tzinfo=UTC), [NEXT, NEW])
    assert main(["--archive", str(archive_root), "report", "absent", "--horizon-days", "5"]) == 0
    out = capsys.readouterr().out
    assert "date-based dropout" in out and "1 absence(s) are date-based" in out
    assert "claims due to reach the candidate boundary" in out and NEXT in out
