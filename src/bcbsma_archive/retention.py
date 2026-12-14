"""Retention risk: which claims and documents may soon leave the portal, stated with its uncertainty.

BCBSMA has not documented a retention rule. One claim left the claims index between two complete captures on
2026-11-10/12: its service date was then 728 and 730 days old (ET), and no claim with an equal or
earlier service date remained listed, while claims with earlier received, completed or processed dates did. That is
*consistent with* a window of about 24 months on the date of service. It does not prove the basis, whether the
window counts days or calendar months, its timezone, or that it is inclusive.

So the boundary here is configuration, never a fact:

* ``retention_basis``: ``first_date_of_service`` (candidate) or ``unknown`` (no boundary is computed);
* ``retention_window_months``: the candidate length; both a calendar-month reading and a day reading
  (``months * 365 / 12`` days) are computed, and the *earlier* is used for warnings;
* ``retention_warning_days``: warning tiers, e.g. 90/60/30;
* ``portal_timezone``: the calendar used for "today" and for ages.

``observed_bracket`` derives what the archive's own observations allow: the window exceeds the largest age at which
any claim was still listed, and is at most the smallest age at which a claim was first absent from a complete,
comparable index. A contradiction (a claim listed at an age beyond another's absence) is reported, not hidden.

Nothing here predicts an expiry date, asserts that anything was deleted, or changes evidence.
"""

import calendar
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .visibility import scope_visibility, snapshots

BASES = ("first_date_of_service", "unknown")


def add_months(d: date, months: int) -> date:
    """Calendar-month addition, clamped to the month's end (29 Feb + 24 months = 28 Feb)."""
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def local_date(iso_ts: str, tz: str) -> date:
    return datetime.fromisoformat(iso_ts).astimezone(ZoneInfo(tz)).date()


@dataclass(frozen=True)
class Boundary:
    basis_date: date | None
    month_based: date | None
    day_based: date | None
    earliest: date | None
    days_remaining: int | None
    tier: str
    note: str


def candidate_boundary(basis_date: date | None, today: date, basis: str, months: int,
                       warning_days: tuple[int, ...]) -> Boundary:
    if basis == "unknown":
        return Boundary(basis_date, None, None, None, None, "undetermined",
                        "retention basis set to 'unknown': no boundary computed")
    if basis_date is None:
        return Boundary(None, None, None, None, None, "undetermined", "no usable date of service")
    mb = add_months(basis_date, months)
    from datetime import timedelta

    db = basis_date + timedelta(days=round(months * 365 / 12))
    earliest = min(mb, db)
    remaining = (earliest - today).days
    if remaining < 0:
        tier = "past_candidate_boundary"
    else:
        tier = next((f"within_{w}_days" for w in sorted(warning_days) if remaining <= w), "beyond_warning_window")
    note = "" if mb == db else f"month and day readings differ ({mb} vs {db}); the earlier is used"
    return Boundary(basis_date, mb, db, earliest, remaining, tier, note)


def observed_bracket(conn: sqlite3.Connection, scope: str, tz: str, mass_fraction: float) -> dict:
    """Ages (days since first date of service, in ``tz``) at which claims were last listed and first absent."""
    dos = {r[0]: parse_date(r[1] or r[2]) for r in conn.execute(
        "SELECT claim_number, first_date_of_service, date_of_service FROM claim_versions WHERE scope = ?"
        " ORDER BY version_seq", (scope,))}
    max_listed = None
    for s in snapshots(conn, scope):
        if s.completeness != "complete":
            continue
        day = local_date(s.retrieved_at, tz)
        for c in s.claims:
            d = dos.get(c)
            if d is not None:
                age = (day - d).days
                if max_listed is None or age > max_listed[0]:
                    max_listed = (age, s.retrieved_at)
    absences = []
    for v in scope_visibility(conn, scope, mass_fraction):
        d = dos.get(v.claim_number)
        if v.first_complete_absence_at and d is not None:
            absences.append({"age_last_listed": (local_date(v.last_index_observed_at, tz) - d).days,
                             "age_first_absent": (local_date(v.first_complete_absence_at, tz) - d).days,
                             "first_absent_at": v.first_complete_absence_at})
    min_absent = min((a["age_first_absent"] for a in absences), default=None)
    out = {"scope": scope, "timezone": tz, "observed_disappearances": len(absences),
           "largest_age_listed": max_listed[0] if max_listed else None,
           "smallest_age_first_absent": min_absent, "consistent": None, "statement": None}
    if min_absent is None:
        out["statement"] = "No claim has been seen to leave a complete, comparable index; no bracket yet."
    elif max_listed is not None and max_listed[0] >= min_absent:
        out["consistent"] = False
        out["statement"] = (f"Contradiction: a claim was listed at {max_listed[0]} days while another was absent at"
                            f" {min_absent} days. A single service-date window does not explain the observations.")
    else:
        lo = (max_listed[0] + 1) if max_listed else None
        out["consistent"] = True
        out["statement"] = (f"Observations are consistent with claims leaving search once their date of service is"
                            f" between {lo} and {min_absent} days old ({tz} dates). This is a bracket from"
                            f" {len(absences)} observed disappearance(s), not a documented rule.")
    return out


def _document_indicator(conn: sqlite3.Connection, version_id: str) -> bool | None:
    from .repository import version_document

    try:
        doc = version_document(conn, version_id)
    except Exception:
        return None
    return doc.get("eobContractId") is not None if isinstance(doc, dict) else None


def assess(conn: sqlite3.Connection, scope: str, *, today: date, basis: str, months: int,
           warning_days: tuple[int, ...], tz: str, mass_fraction: float) -> list[dict]:
    """One row per claim known in ``scope``: candidate boundary, tier, visibility and document status."""
    from .documents import has_documents

    has_docs = has_documents(conn)
    latest_listing = None
    if has_docs:
        row = conn.execute("SELECT listing_id FROM document_listings WHERE scope = ? AND completeness = 'complete'"
                           " ORDER BY retrieved_at DESC LIMIT 1", (scope,)).fetchone()
        latest_listing = row[0] if row else None
    out = []
    for v in scope_visibility(conn, scope, mass_fraction):
        ver = conn.execute("SELECT version_id, first_date_of_service, date_of_service FROM claim_versions"
                           " WHERE scope = ? AND claim_number = ? ORDER BY version_seq DESC LIMIT 1",
                           (scope, v.claim_number)).fetchone()
        d = parse_date((ver["first_date_of_service"] or ver["date_of_service"]) if ver else None)
        b = candidate_boundary(d, today, basis, months, warning_days)
        doc = {"document_indicated": _document_indicator(conn, ver["version_id"]) if ver else None,
               "document_listed": None, "document_attempted": False, "document_stored": False,
               "document_last_outcome": None}
        if has_docs:
            if latest_listing:
                doc["document_listed"] = conn.execute(
                    "SELECT 1 FROM document_listing_entries WHERE listing_id = ? AND claim_number = ?",
                    (latest_listing, v.claim_number)).fetchone() is not None
            r = conn.execute("SELECT outcome FROM document_retrievals WHERE scope = ? AND claim_number = ?"
                             " ORDER BY requested_at DESC, rowid DESC LIMIT 1", (scope, v.claim_number)).fetchone()
            doc["document_attempted"] = r is not None
            doc["document_last_outcome"] = r[0] if r else None
            doc["document_stored"] = conn.execute(
                "SELECT 1 FROM document_retrievals WHERE scope = ? AND claim_number = ? AND outcome = 'stored'",
                (scope, v.claim_number)).fetchone() is not None
        at_risk = b.tier.startswith("within_") or b.tier == "past_candidate_boundary"
        if doc["document_stored"]:
            status = "stored"
        elif doc["document_listed"]:
            status = "listed_not_stored"          # acquirable now: capture --documents
        elif doc["document_indicated"]:
            status = "indicated_not_listed"       # the SHP page does not list it: nothing the collector can request
        else:
            status = "none_indicated"
        doc["document_status"] = status
        gap = at_risk and status == "listed_not_stored"
        out.append({
            "scope": scope, "claim_number": v.claim_number, "visibility": v.summary, "index_state": v.index_state,
            "date_of_service": d.isoformat() if d else None,
            "candidate_boundary": b.earliest.isoformat() if b.earliest else None,
            "month_reading": b.month_based.isoformat() if b.month_based else None,
            "day_reading": b.day_based.isoformat() if b.day_based else None,
            "days_to_candidate_boundary": b.days_remaining, "tier": b.tier, "boundary_note": b.note,
            **doc, "document_gap": gap,
        })
    out.sort(key=lambda r: (r["days_to_candidate_boundary"] is None, r["days_to_candidate_boundary"] or 0,
                            r["claim_number"]))
    return out



# --- date-based dropouts (report absent) -------------------------------------------------


def _service_dates(conn: sqlite3.Connection, scope: str) -> dict[str, date | None]:
    out: dict[str, date | None] = {}
    for claim, first, dos in conn.execute(
            "SELECT claim_number, first_date_of_service, date_of_service FROM claim_versions WHERE scope = ?"
            " ORDER BY version_seq", (scope,)):
        out[claim] = parse_date(first or dos)
    return out


def _index_claims(conn: sqlite3.Connection, run_id: str) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT e.claim_number FROM index_entries e JOIN capture_runs r ON r.index_response_id = e.response_id"
        " WHERE r.run_id = ? AND e.claim_number IS NOT NULL", (run_id,))}


def explain_dropout(conn: sqlite3.Connection, scope: str, claim: str, run_id: str, *, tz: str, months: int,
                    basis: str, _cache: dict | None = None) -> dict:
    """Whether a claim missing from ``run_id``'s index fits the date-based window.

    It fits when the claim had the oldest service date of the claims the index still lists (no listed claim has an
    equal or earlier date) and the capture fell on or after its candidate boundary, give or take a day. Fitting is
    consistent with the rolling window; it is not proof of why the portal stopped listing the claim.
    """
    cache = _cache if _cache is not None else {}
    dates = cache.setdefault(("dates", scope), _service_dates(conn, scope))
    listed = cache.setdefault(("listed", run_id), _index_claims(conn, run_id))
    run = conn.execute("SELECT r.started_at, x.retrieved_at FROM capture_runs r LEFT JOIN raw_responses x"
                       " ON x.response_id = r.index_response_id WHERE r.run_id = ?", (run_id,)).fetchone()
    when = local_date(run[1] or run[0], tz)
    d = dates.get(claim)
    out = {"date_of_service": d.isoformat() if d else None, "age_days": (when - d).days if d else None,
           "oldest_listed": None, "candidate_boundary": None, "fits_window": False}
    if d is None:
        out["explanation"] = "no usable date of service; the window cannot be assessed"
        return out
    earlier_still_listed = sum(1 for c in listed if dates.get(c) is not None and dates[c] <= d)
    out["oldest_listed"] = earlier_still_listed == 0
    b = candidate_boundary(d, when, basis, months, ())
    out["candidate_boundary"] = b.earliest.isoformat() if b.earliest else None
    at_mark = b.days_remaining is not None and b.days_remaining <= 1
    if basis == "unknown":
        out["explanation"] = "retention basis set to 'unknown': the window is not assessed"
    elif out["oldest_listed"] and at_mark:
        out["fits_window"] = True
        out["explanation"] = (f"date-based dropout: oldest claim in the list (service {d}, {out['age_days']} days old"
                              f" at this capture, candidate boundary {out['candidate_boundary']}); consistent with the"
                              f" ~{months}-month search window, not evidence of deletion")
    elif out["oldest_listed"]:
        out["explanation"] = (f"oldest claim in the list, but only {out['age_days']} days old (candidate boundary"
                              f" {out['candidate_boundary']}): not explained by the window")
    else:
        out["explanation"] = (f"not explained by the window: {earlier_still_listed} claim(s) with the same or an"
                              f" earlier service date are still listed")
    return out


def due_to_age_out(conn: sqlite3.Connection, scope: str, *, tz: str, months: int, basis: str,
                   horizon_days: int | None = None, today: date | None = None) -> dict:
    """Listed claims whose candidate boundary falls before the next expected capture of ``scope``.

    The next capture is estimated from the median gap between the scope's recent complete indexes (at least one
    day), unless ``horizon_days`` is given. Uses the latest complete index of the scope.
    """
    from statistics import median

    from .visibility import snapshots

    snaps = [s for s in snapshots(conn, scope) if s.completeness == "complete"]
    if not snaps or basis == "unknown":
        return {"scope": scope, "claims": [], "next_run_estimate": None, "basis_note": "no complete index"
                if not snaps else "retention basis 'unknown'"}
    last = local_date(snaps[-1].retrieved_at, tz)
    if horizon_days is None:
        days = sorted({local_date(s.retrieved_at, tz) for s in snaps[-6:]})
        gaps = [(b - a).days for a, b in zip(days, days[1:])]
        horizon_days = max(1, round(median(gaps))) if gaps else 1
        how = f"median gap between recent captures ({horizon_days} day(s))"
    else:
        how = f"{horizon_days} day(s), as requested"
    from datetime import timedelta

    today = today or datetime.now(ZoneInfo(tz)).date()
    next_run = max(last + timedelta(days=horizon_days), today)
    stale = (today - last).days > horizon_days
    dates = _service_dates(conn, scope)
    rows = []
    for claim in snaps[-1].claims:
        d = dates.get(claim)
        b = candidate_boundary(d, last, basis, months, ())
        if b.earliest is not None and b.earliest <= next_run:
            rows.append({"scope": scope, "claim_number": claim, "date_of_service": d.isoformat(),
                         "candidate_boundary": b.earliest.isoformat(), "days_from_last_capture": b.days_remaining,
                         "note": "boundary already passed; may have left search since the last capture"
                         if b.earliest < today else ""})
    rows.sort(key=lambda r: (r["candidate_boundary"], r["claim_number"]))
    return {"scope": scope, "claims": rows, "last_capture": last.isoformat(), "next_run_estimate": next_run.isoformat(),
            "basis_note": (f"next capture estimated as {next_run} from the {how}"
                           + (f"; the last capture ({last}) is older than that gap, so today is used" if stale
                              else ""))}
