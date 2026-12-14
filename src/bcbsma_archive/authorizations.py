"""Authorizations & Referrals evidence (schema 11).

What the portal does (observed 2026-12-06): the
page ``member.bluecrossma.com/my-authorizations-and-referrals`` makes one request,
``GET …/digital/user-claims/v3/my-authorizations-and-referrals`` (no query, no identifier header), and renders every
tab from that one JSON object::

    {"medicalAuthorizations": [...] | null, "medicalReferrals": [...] | null,
     "pharmacyAuthorizations": [...] | null, "eligibleMembers": [...], "filterIntakeSource": [...]}

A section that is ``null`` is shown by the page as an error for that section, distinct from an empty list; it is
recorded as *unavailable*, never as "no authorizations".

The decision letter of a medical authorization is offered (read from the page's code; confirmed 2026-12-07) as
``GET …/digital/user-claims/v1/my-authorization-document?medhokID-rxCaseNum=<medhokId>``, a JSON body with the PDF in
``encodedDoc`` (base64). The page offers it only on an *authorization* card whose status is approved, denied or
partially approved and whose intake source is not one of ``filterIntakeSource``; :func:`letter_targets` applies
exactly that rule. Pharmacy letters use a different path (``my-prior-auth-rx-docs``, links to other hosts) and are not
requested.

Identity, kept apart: the authorization number (BCBSMA's case number for medical authorizations) identifies an
authorization; ``medhokId`` is only the address a letter is requested by; the SHA-256 of the decoded PDF identifies
letter content. Portal strings, dates included (``MM/DD/YY``), are stored exactly as given.
"""

import json
import sqlite3
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .archive import ArchiveFS
from .documents import decode_document_response, new_id, store_content
from .hashing import canonical_sha256, json_text, parse_json

# Response key -> stored section name.
SECTIONS = {"medicalAuthorizations": "medical_authorization", "medicalReferrals": "medical_referral",
            "pharmacyAuthorizations": "pharmacy_authorization"}
LETTER_FIELD = "encodedDoc"
LETTER_QUERY_KEY = "medhokID-rxCaseNum"
LETTER_STATUSES = ("approved", "denied", "partially approved")


def has_authorizations(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'auth_listings'"
                        ).fetchone() is not None


def api_version(url: str) -> str | None:
    for seg in urlsplit(url).path.split("/"):
        if len(seg) > 1 and seg[0] == "v" and seg[1:].isdigit():
            return seg
    return None


def _s(v: Any) -> str | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (str, int)):
        return str(v) if str(v).strip() else None
    return None


@dataclass(frozen=True)
class Entry:
    section: str
    position: int
    authorization_number: str | None
    medhok_id: str | None
    member_suffix: str | None
    status: str | None
    approved_from: str | None
    approved_to: str | None
    decision_date: str | None
    intake_source: str | None
    raw: Any


def _entry(section: str, i: int, raw: Any) -> Entry:
    x = raw if isinstance(raw, dict) else {}
    member = x.get("member") if isinstance(x.get("member"), dict) else {}
    return Entry(section, i, _s(x.get("authorizationNumber")), _s(x.get("medhokId")), _s(member.get("memberSuffix")),
                 _s(x.get("status")), _s(x.get("approvedEffectiveDate", x.get("approvedStartDate"))),
                 _s(x.get("approvedEndDate")), _s(x.get("decisionDate")), _s(x.get("intakeSource")), raw)


@dataclass(frozen=True)
class Parsed:
    entries: list[Entry]
    available: list[str]
    unavailable: list[str]
    completeness: str
    basis: str
    filter_intake_sources: tuple[str, ...]


def parse_listing(doc: Any) -> Parsed:
    if not isinstance(doc, dict):
        return Parsed([], [], list(SECTIONS.values()), "incomplete", "listing body is not a JSON object", ())
    entries: list[Entry] = []
    available, unavailable = [], []
    for key, section in SECTIONS.items():
        val = doc.get(key)
        if isinstance(val, list):
            available.append(section)
            entries.extend(_entry(section, i, x) for i, x in enumerate(val))
        else:
            unavailable.append(section)
    fis = doc.get("filterIntakeSource")
    filters = tuple(str(f) for f in fis if isinstance(f, str)) if isinstance(fis, list) else ()
    if unavailable:
        missing = [k for k, s in SECTIONS.items() if s in unavailable and k not in doc]
        return Parsed(entries, available, unavailable, "incomplete",
                      "section(s) unavailable (null or not a list; the page shows an error): " + ", ".join(unavailable)
                      + (f"; absent keys: {', '.join(missing)}" if missing else ""), filters)
    unnumbered = sum(1 for e in entries if e.authorization_number is None)
    if unnumbered:
        return Parsed(entries, available, unavailable, "undetermined",
                      f"{unnumbered} entr(y/ies) without authorizationNumber", filters)
    return Parsed(entries, available, unavailable, "complete",
                  "single unpaged JSON object; all three sections are lists; every entry has an authorizationNumber",
                  filters)


def record_listing(conn: sqlite3.Connection, fs: ArchiveFS, *, scope: str, run_id: str | None,
                   segment_id: str | None, discovery_session: str | None, retrieved_at: str, acquisition: str,
                   method: str, status: int | None, url: str, request_metadata: dict, response_metadata: dict,
                   body: bytes | None) -> tuple[str, Parsed | None]:
    """Preserve one listing response (bytes first) and its entries. Returns (listing_id, parsed or None)."""
    sha = store_content(conn, fs, body, "application/json") if body is not None else None
    parsed: Parsed | None = None
    parse_error = None
    if body is None:
        completeness, basis = "incomplete", "no body"
    elif status != 200:
        completeness, basis = "incomplete", f"HTTP {status}"
    else:
        try:
            parsed = parse_listing(parse_json(body))
            completeness, basis = parsed.completeness, parsed.basis
        except ValueError as exc:
            parse_error = str(exc)[:500]
            completeness, basis = "incomplete", "listing body is not valid JSON"
    entries = parsed.entries if parsed else []
    listing_id = new_id()
    conn.execute(
        "INSERT INTO auth_listings(listing_id, run_id, segment_id, discovery_session, scope, retrieved_at, acquisition,"
        " http_method, http_status, url, api_version, request_metadata, response_metadata, content_sha256,"
        " parse_error, entry_count, sections_available, sections_unavailable, completeness, completeness_basis)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (listing_id, run_id, segment_id, discovery_session, scope, retrieved_at, acquisition, method, status, url,
         api_version(url), json.dumps(request_metadata, sort_keys=True), json.dumps(response_metadata, sort_keys=True),
         sha, parse_error, len(entries) if parsed else None, json.dumps(parsed.available if parsed else []),
         json.dumps(parsed.unavailable if parsed else list(SECTIONS.values())), completeness, basis))
    for e in entries:
        conn.execute(
            "INSERT INTO auth_listing_entries(listing_id, section, position, authorization_number, medhok_id,"
            " member_suffix, status, approved_from, approved_to, decision_date, intake_source, entry_canonical_sha256,"
            " entry_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (listing_id, e.section, e.position, e.authorization_number, e.medhok_id, e.member_suffix, e.status,
             e.approved_from, e.approved_to, e.decision_date, e.intake_source, canonical_sha256(e.raw),
             json_text(e.raw)))
    return listing_id, parsed


# --- decision letters -----------------------------------------------------------


def letter_offered(e: Entry, filter_intake_sources: tuple[str, ...]) -> bool:
    """The page's own rule (downloadLetterCondition): an authorization card, a decided status, and an intake source
    the page does not filter out. A letter also needs the medhokId it is requested by."""
    return (e.section == "medical_authorization" and e.medhok_id is not None
            and (e.status or "").lower() in LETTER_STATUSES
            and not (e.intake_source and e.intake_source in filter_intake_sources))


def letter_targets(parsed: Parsed) -> list[Entry]:
    """Every letter the page offers, one per medhokId, oldest decision first.

    Letters are requested on every run: a letter can change without its listing entry changing. Bytes identical to
    a stored letter are not written again (content-addressed); the retrieval is still recorded, as
    ``identical_to_previous``, so each run shows the letter was checked."""
    seen: set[str] = set()
    targets: list[Entry] = []
    for e in sorted(parsed.entries, key=lambda e: (e.decision_date or "9999", e.position)):
        if not letter_offered(e, parsed.filter_intake_sources) or e.medhok_id in seen:
            continue
        seen.add(e.medhok_id)
        targets.append(e)
    return targets


def letter_url(base: str, medhok_id: str) -> str:
    from urllib.parse import urlencode

    return f"{base}?{urlencode({LETTER_QUERY_KEY: medhok_id})}"


def previous_letter(conn: sqlite3.Connection, scope: str, medhok_id: str) -> str | None:
    row = conn.execute(
        "SELECT document_sha256 FROM auth_letter_retrievals WHERE scope = ? AND medhok_id = ? AND outcome = 'stored'"
        " ORDER BY requested_at DESC, rowid DESC LIMIT 1", (scope, medhok_id)).fetchone()
    return row[0] if row else None


def record_letter(conn: sqlite3.Connection, fs: ArchiveFS, *, scope: str, run_id: str | None,
                  segment_id: str | None, discovery_session: str | None, section: str,
                  authorization_number: str | None, medhok_id: str, listing_id: str | None, requested_at: str,
                  retrieved_at: str | None, acquisition: str, method: str, status: int | None, url: str,
                  request_metadata: dict, response_metadata: dict, body: bytes | None,
                  error: str | None = None) -> tuple[str, str, str | None]:
    """Preserve one letter response. Returns (retrieval_id, outcome, content_relation)."""
    response_sha = document_sha = relation = None
    if body is None:
        outcome = "network_error"
    else:
        ctype = str(response_metadata.get("headers", {}).get("content-type", "")).lower()
        response_sha = store_content(conn, fs, body, "application/json" if "json" in ctype else "application/octet-stream")
        if status != 200:
            outcome, error = "http_error", error or f"HTTP {status}"
        else:
            d = decode_document_response(body, LETTER_FIELD)
            outcome, error = d.outcome, (f"{d.error}; {error}" if d.error and error else d.error or error)
            if d.pdf is not None:
                derived = store_content(conn, fs, d.pdf, "application/pdf")
                if outcome == "stored":
                    document_sha = derived
                else:
                    error = f"{error}; derived bytes stored as {derived}"
    prev = previous_letter(conn, scope, medhok_id)
    if document_sha is not None:
        relation = ("first" if prev is None else "identical_to_previous" if prev == document_sha
                    else "differs_from_previous")
    retrieval_id = new_id()
    conn.execute(
        "INSERT INTO auth_letter_retrievals(retrieval_id, run_id, segment_id, discovery_session, scope, section,"
        " authorization_number, medhok_id, listing_id, requested_at, retrieved_at, acquisition, http_method,"
        " http_status, url, request_metadata, response_metadata, response_sha256, document_sha256, outcome,"
        " content_relation, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (retrieval_id, run_id, segment_id, discovery_session, scope, section, authorization_number, medhok_id,
         listing_id, requested_at, retrieved_at, acquisition, method, status, url,
         json.dumps(request_metadata, sort_keys=True), json.dumps(response_metadata, sort_keys=True), response_sha,
         document_sha, outcome, relation, error[:500] if error else None))
    log_hashes(conn, "authorization_letter_retrieved", run_id, retrieval_id=retrieval_id, outcome=outcome,
               http_status=status, response_sha256=response_sha, document_sha256=document_sha,
               previous_document_sha256=prev, content_relation=relation, discovery_session=discovery_session)
    return retrieval_id, outcome, relation


def log_hashes(conn: sqlite3.Connection, event_type: str, run_id: str | None, **detail: Any) -> None:
    """Append the hashes of one retrieval to the audit log: what was received (the response as delivered and the
    document decoded from it) and the stored document it was compared with. The audit log is append-only, so this is
    a durable record of each comparison. No claim, case or medhok number is written here; ``retrieval_id`` links to
    the retrieval row."""
    from .repository import audit

    audit(conn, event_type, run_id, **detail)


def hash_summary(conn: sqlite3.Connection, retrieval_id: str, event_type: str = "authorization_letter_retrieved"
                 ) -> str:
    """'received <12>…, prior <12>…' for progress output."""
    row = conn.execute("SELECT detail FROM audit_events WHERE event_type = ? AND detail LIKE ? ORDER BY event_id DESC"
                       " LIMIT 1", (event_type, f'%"retrieval_id": "{retrieval_id}"%')).fetchone()
    if row is None:
        return ""
    d = json.loads(row[0])
    got, prev = d.get("document_sha256"), d.get("previous_document_sha256")
    return f"received {got[:12] if got else 'no document'}, prior {prev[:12] if prev else 'none'}"


# --- reading back ------------------------------------------------------------------


def _available(row) -> set[str]:
    try:
        return set(json.loads(row["sections_available"]))
    except (TypeError, ValueError):
        return set()


def _flatten(v: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(v, dict):
        out: dict[str, Any] = {}
        for k in sorted(v):
            out.update(_flatten(v[k], f"{prefix}.{k}" if prefix else str(k)))
        return out
    return {prefix: v}


def history(conn: sqlite3.Connection, scope: str | None = None) -> list[dict]:
    """Per (scope, section, authorization number), in listing order: every listing whose section was available,
    with the entry (or None when that listing did not list it). Listings without the section say nothing."""
    if not has_authorizations(conn):
        return []
    listings = conn.execute(
        "SELECT * FROM auth_listings WHERE http_status = 200 AND parse_error IS NULL"
        + (" AND scope = ?" if scope else "") + " ORDER BY scope, retrieved_at, rowid",
        (scope,) if scope else ()).fetchall()
    entries: dict[str, list] = {}
    for r in conn.execute("SELECT * FROM auth_listing_entries WHERE authorization_number IS NOT NULL"
                          " ORDER BY listing_id, section, position"):
        entries.setdefault(r["listing_id"], []).append(r)
    keys: dict[tuple, list] = {}
    for lst in listings:
        for e in entries.get(lst["listing_id"], []):
            keys.setdefault((lst["scope"], e["section"], e["authorization_number"]), [])
    for (sc, section, number), seq in keys.items():
        for lst in listings:
            if lst["scope"] != sc or section not in _available(lst):
                continue
            hit = next((e for e in entries.get(lst["listing_id"], [])
                        if e["section"] == section and e["authorization_number"] == number), None)
            seq.append((lst, hit))
    return [{"scope": k[0], "section": k[1], "authorization_number": k[2], "sequence": v}
            for k, v in sorted(keys.items())]


def changes(conn: sqlite3.Connection, scope: str | None = None) -> list[dict]:
    """Transitions between consecutive listings (of the same scope, where the section was available): first listed,
    a field changed, no longer listed, listed again. Absence is what the page showed, not evidence of deletion."""
    out = []
    for h in history(conn, scope):
        seen, prev_lst, prev = False, None, None
        for lst, e in h["sequence"]:
            base = {"scope": h["scope"], "section": h["section"], "authorization_number": h["authorization_number"],
                    "previous_listed_at": prev_lst["retrieved_at"] if prev_lst else None,
                    "listed_at": lst["retrieved_at"], "run_id": lst["run_id"]}
            if not seen:
                if e is None:
                    continue  # listings before the first one that lists it say nothing about it
                seen = True
                out.append(dict(base, change="first_listed", field=None, previous_value=None, value=None))
            elif e is None and prev is not None:
                out.append(dict(base, change="no_longer_listed", field=None, previous_value=None, value=None))
            elif e is not None and prev is None:
                out.append(dict(base, change="listed_again", field=None, previous_value=None, value=None))
            elif e is not None and e["entry_canonical_sha256"] != prev["entry_canonical_sha256"]:
                a, b = _flatten(json.loads(prev["entry_json"])), _flatten(json.loads(e["entry_json"]))
                for k in sorted(set(a) | set(b)):
                    if a.get(k, "<absent>") != b.get(k, "<absent>"):
                        out.append(dict(base, change="field_changed", field=k, previous_value=a.get(k, "<absent>"),
                                        value=b.get(k, "<absent>")))
            prev_lst, prev = lst, e
    return out


def current(conn: sqlite3.Connection, scope: str | None = None) -> list[dict]:
    """Latest known state of each authorization, whether the latest listing (section available) still lists it,
    and its decision letters."""
    rows = []
    for h in history(conn, scope):
        seq = h["sequence"]
        listed = [(lst, e) for lst, e in seq if e is not None]
        if not listed:
            continue
        lst, e = listed[-1]
        last_lst = seq[-1][0]
        raw = json.loads(e["entry_json"])
        row = {"scope": h["scope"], "section": h["section"], "authorization_number": h["authorization_number"],
               "member_suffix": e["member_suffix"],
               "service": _s(raw.get("displayService") or raw.get("service") or raw.get("drugName")),
               "status": e["status"], "approved_from": e["approved_from"], "approved_to": e["approved_to"],
               "decision_date": e["decision_date"], "first_listed_at": listed[0][0]["retrieved_at"],
               "last_listed_at": lst["retrieved_at"], "listed_in_latest": last_lst["listing_id"] == lst["listing_id"],
               "latest_listing_at": last_lst["retrieved_at"],
               "versions": len({x["entry_canonical_sha256"] for _, x in listed}),
               "letters_stored": 0, "last_letter_outcome": None, "letter_sha256": None}
        if h["section"] == "pharmacy_authorization" and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'auth_rx_document_retrievals'").fetchone():
            pr = conn.execute(
                "SELECT outcome, document_sha256, (SELECT COUNT(DISTINCT document_sha256) FROM"
                " auth_rx_document_retrievals WHERE scope = ? AND authorization_number = ? AND outcome = 'stored')"
                " AS n FROM auth_rx_document_retrievals WHERE scope = ? AND authorization_number = ?"
                " ORDER BY requested_at DESC, rowid DESC LIMIT 1",
                (h["scope"], h["authorization_number"], h["scope"], h["authorization_number"])).fetchone()
            if pr:
                row.update(letters_stored=pr["n"], last_letter_outcome=pr["outcome"],
                           letter_sha256=(pr["document_sha256"] or "")[:16] or None)
        if e["medhok_id"]:
            lr = conn.execute(
                "SELECT outcome, document_sha256, (SELECT COUNT(DISTINCT document_sha256) FROM auth_letter_retrievals"
                " WHERE scope = ? AND medhok_id = ? AND outcome = 'stored') AS n FROM auth_letter_retrievals"
                " WHERE scope = ? AND medhok_id = ? ORDER BY requested_at DESC, rowid DESC LIMIT 1",
                (h["scope"], e["medhok_id"], h["scope"], e["medhok_id"])).fetchone()
            if lr:
                last_doc = previous_letter(conn, h["scope"], e["medhok_id"])
                row.update(letters_stored=lr["n"], last_letter_outcome=lr["outcome"],
                           letter_sha256=(last_doc or "")[:16] or None)
        rows.append(row)
    return rows


def _v(v: Any) -> str:
    return v if isinstance(v, str) else json.dumps(v)


def run_change_lines(conn: sqlite3.Connection, run_id: str) -> list[str]:
    """Plain-text summary of what this run's listing changed against the previous listing of the same scope.
    Empty when the run has no usable listing. Never raises."""
    try:
        if not has_authorizations(conn):
            return []
        lst = conn.execute(
            "SELECT listing_id, scope, retrieved_at FROM auth_listings WHERE run_id = ? AND http_status = 200"
            " AND parse_error IS NULL ORDER BY retrieved_at DESC, rowid DESC LIMIT 1", (run_id,)).fetchone()
        if lst is None:
            return []
        prev = conn.execute(
            "SELECT retrieved_at FROM auth_listings WHERE scope = ? AND http_status = 200 AND parse_error IS NULL"
            " AND (retrieved_at < ? OR (retrieved_at = ? AND rowid < (SELECT rowid FROM auth_listings"
            " WHERE listing_id = ?))) ORDER BY retrieved_at DESC, rowid DESC LIMIT 1",
            (lst["scope"], lst["retrieved_at"], lst["retrieved_at"], lst["listing_id"])).fetchone()
        if prev is None:
            n = conn.execute("SELECT COUNT(*) FROM auth_listing_entries WHERE listing_id = ?",
                             (lst["listing_id"],)).fetchone()[0]
            return [f"Authorization changes: first listing of this scope ({n} entr(y/ies) recorded); nothing to"
                    " compare"]
        ch = [c for c in changes(conn, lst["scope"]) if c["listed_at"] == lst["retrieved_at"]
              and c["run_id"] == run_id]
        fields = [c for c in ch if c["change"] == "field_changed"]
        new = [c for c in ch if c["change"] == "first_listed"]
        gone = [c for c in ch if c["change"] == "no_longer_listed"]
        back = [c for c in ch if c["change"] == "listed_again"]
        changed_auths = {(c["section"], c["authorization_number"]) for c in fields}
        head = (f"Authorization changes: {len(changed_auths)} changed ({len(fields)} field(s)), {len(new)} newly"
                f" listed, {len(gone)} no longer listed" + (f", {len(back)} listed again" if back else "")
                + f"; compared with the listing of {prev['retrieved_at']}")
        if not ch:
            return [f"Authorization changes: none since the listing of {prev['retrieved_at']}"]
        entries = {(r["section"], r["authorization_number"]): r for r in conn.execute(
            "SELECT * FROM auth_listing_entries WHERE listing_id = ?", (lst["listing_id"],))}
        lines = [head]
        for c in new + back:
            e = entries.get((c["section"], c["authorization_number"]))
            what = (f"{e['status'] or 'no status'}, {e['approved_from'] or '?'} to {e['approved_to'] or '?'}"
                    if e is not None else "")
            mark = "+" if c["change"] == "first_listed" else "="
            lines.append(f"  {mark} {c['authorization_number']}  {c['section'].replace('_', ' ')}: {what}"
                         + ("  (listed again)" if mark == "=" else ""))
        for c in fields:
            lines.append(f"  ~ {c['authorization_number']}  {c['field']}: {_v(c['previous_value'])} ->"
                         f" {_v(c['value'])}")
        for c in gone:
            lines.append(f"  - {c['authorization_number']}  {c['section'].replace('_', ' ')}: no longer listed"
                         " (what the page showed, not evidence of deletion)")
        lines.append("  see 'bcbsma report authorizations --changes'")
        return lines
    except Exception as exc:  # noqa: BLE001 - reporting only
        return [f"Authorization changes: unavailable ({type(exc).__name__})"]
