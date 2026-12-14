"""Database reads and writes. Callers own the transaction boundaries."""

import json
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any

from .diff import MISSING, Change, diff_claims
from .hashing import CANONICAL_VERSION, canonical_sha256, json_text, parse_json, sha256_hex
from .models import ClaimDetail, ClaimsIndex
from .portal import HttpResult
from .timeutil import iso, now_iso

RUN_STATUSES = ("running", "complete", "incomplete", "interrupted", "failed", "lookups_only")
# lookups_only (schema 10): a --lookups-only run that did what was asked. Not resumable: it never set out to request
# the listed claims, and a normal capture does that.
RESUMABLE = ("running", "incomplete", "interrupted", "failed")


def new_id() -> str:
    return str(uuid.uuid4())


def audit(conn: sqlite3.Connection, event_type: str, run_id: str | None = None, **detail: Any) -> None:
    """Record an application action. ``detail`` must never carry PHI or secrets."""
    conn.execute(
        "INSERT INTO audit_events(occurred_at, event_type, run_id, detail) VALUES (?,?,?,?)",
        (now_iso(), event_type, run_id, json.dumps(detail, sort_keys=True, default=str)),
    )


# --- capture runs ------------------------------------------------------------


def create_run(conn: sqlite3.Connection, *, scope: str, collector_version: str, browser: str, transport: str,
               claim_limit: int | None) -> str:
    run_id = new_id()
    conn.execute(
        "INSERT INTO capture_runs(run_id, started_at, scope, collector_version, status, browser, transport,"
        " claim_limit) VALUES (?,?,?,?, 'running', ?,?,?)",
        (run_id, now_iso(), scope, collector_version, browser, transport, claim_limit),
    )
    audit(conn, "run_created", run_id, scope=scope, claim_limit=claim_limit)
    return run_id


def update_run(conn: sqlite3.Connection, run_id: str, **fields: Any) -> None:
    allowed = {"completed_at", "status", "expected_claim_count", "successful_claim_count", "failed_claim_count",
               "is_complete", "error_summary", "index_response_id", "resume_count", "last_resumed_at"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"cannot update {bad}")
    if "status" in fields and fields["status"] not in RUN_STATUSES:
        raise ValueError("invalid status")
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE capture_runs SET {cols} WHERE run_id = ?", (*fields.values(), run_id))


def get_run(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM capture_runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None and len(run_id) >= 4:
        rows = conn.execute("SELECT * FROM capture_runs WHERE run_id LIKE ?", (run_id + "%",)).fetchall()
        if len(rows) == 1:
            row = rows[0]
    return row


def list_runs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM capture_runs ORDER BY started_at").fetchall()


# --- acquisition segments ------------------------------------------------------


def start_segment(conn: sqlite3.Connection, run_id: str) -> str:
    n = conn.execute("SELECT COUNT(*) FROM capture_segments WHERE run_id = ?", (run_id,)).fetchone()[0] + 1
    segment_id = new_id()
    conn.execute(
        "INSERT INTO capture_segments(segment_id, run_id, segment_no, kind, started_at) VALUES (?,?,?,?,?)",
        (segment_id, run_id, n, "initial" if n == 1 else "resume", now_iso()),
    )
    return segment_id


def mark_segment_session(conn: sqlite3.Connection, segment_id: str) -> None:
    conn.execute("UPDATE capture_segments SET session_established_at = ? WHERE segment_id = ?",
                 (now_iso(), segment_id))


def end_segment(conn: sqlite3.Connection, segment_id: str, outcome: str) -> None:
    conn.execute("UPDATE capture_segments SET ended_at = COALESCE(ended_at, ?), outcome = ? WHERE segment_id = ?",
                 (now_iso(), outcome, segment_id))


def run_segments(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    """Each acquisition session of a run with its own observation window."""
    rows = conn.execute(
        "SELECT s.*, (SELECT COUNT(*) FROM claim_observations o WHERE o.segment_id = s.segment_id) AS observations,"
        " (SELECT MIN(observed_at) FROM claim_observations o WHERE o.segment_id = s.segment_id) AS first_observed_at,"
        " (SELECT MAX(observed_at) FROM claim_observations o WHERE o.segment_id = s.segment_id) AS last_observed_at"
        " FROM capture_segments s WHERE s.run_id = ? ORDER BY s.segment_no",
        (run_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def observation_window(conn: sqlite3.Connection, run_id: str) -> tuple[str | None, str | None]:
    """Earliest and latest observation of a number listed in the run's index (days apart after a resume).

    Probe observations of unlisted numbers are excluded; see ``probe_window``.
    """
    row = conn.execute(
        "SELECT MIN(o.observed_at), MAX(o.observed_at) FROM claim_observations o JOIN capture_runs r"
        " ON r.run_id = o.run_id WHERE o.run_id = ? AND EXISTS (SELECT 1 FROM index_entries e"
        " WHERE e.response_id = r.index_response_id AND e.claim_number = o.claim_number)",
        (run_id,)).fetchone()
    return row[0], row[1]


def probe_window(conn: sqlite3.Connection, run_id: str) -> dict:
    """Time span and outcome counts of the run's predecessor probe (issue 0002)."""
    rows = conn.execute("SELECT outcome, requested_at FROM probe_requests WHERE run_id = ?", (run_id,)).fetchall()
    times = sorted(r[1] for r in rows)
    outcomes: dict[str, int] = {}
    for r in rows:
        outcomes[r[0]] = outcomes.get(r[0], 0) + 1
    return {"requests": len(rows), "matched": outcomes.get("matched", 0), "outcomes": outcomes,
            "first_requested_at": times[0] if times else None, "last_requested_at": times[-1] if times else None}


def insert_probe_request(conn: sqlite3.Connection, *, run_id: str, segment_id: str, scope: str, claim_number: str,
                         trigger_claim_number: str, requested_at: str, outcome: str,
                         response_id: str | None = None, failed_response_id: str | None = None) -> str:
    probe_id = new_id()
    conn.execute(
        "INSERT INTO probe_requests(probe_id, run_id, segment_id, scope, claim_number, trigger_claim_number,"
        " requested_at, response_id, failed_response_id, outcome) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (probe_id, run_id, segment_id, scope, claim_number, trigger_claim_number, requested_at, response_id,
         failed_response_id, outcome))
    return probe_id


# --- raw evidence ------------------------------------------------------------


@dataclass(frozen=True)
class StoredResponse:
    response_id: str
    raw_sha256: str
    canonical_sha256: str | None
    parsed: Any
    parse_error: str | None


def insert_raw_response(conn: sqlite3.Connection, *, run_id: str, segment_id: str, endpoint: str,
                        claim_number: str | None, result: HttpResult, archive_path: str,
                        raw_sha256: str) -> StoredResponse:
    parsed: Any = None
    parse_error = None
    canon = None
    try:
        parsed = parse_json(result.body)
        canon = canonical_sha256(parsed)
    except ValueError as exc:
        parse_error = str(exc)[:500]
    response_id = new_id()
    conn.execute(
        "INSERT INTO raw_responses(response_id, run_id, segment_id, endpoint, claim_number, retrieved_at, http_method,"
        " http_status, url, acquisition, request_metadata, response_metadata, body, body_size, raw_sha256,"
        " canonical_sha256, canonical_version, parse_error, archive_path)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            response_id, run_id, segment_id, endpoint, claim_number, iso(result.retrieved_at), result.method, result.status,
            _url_without_query_values(result.url), result.acquisition, json.dumps(result.request_metadata(), sort_keys=True),
            json.dumps(result.response_metadata(), sort_keys=True), sqlite3.Binary(result.body), len(result.body),
            raw_sha256, canon, CANONICAL_VERSION if canon else None, parse_error, archive_path,
        ),
    )
    return StoredResponse(response_id, raw_sha256, canon, parsed, parse_error)


def insert_failed_response(conn: sqlite3.Connection, *, run_id: str, segment_id: str, endpoint: str,
                           claim_number: str | None, result: HttpResult, body: bytes, archive_path: str,
                           original_sha256: str | None) -> str:
    """Preserve a non-200 response. ``body`` is the stored bytes; if secrets had to be redacted from the
    original, ``original_sha256`` records the hash of what was actually received."""
    response_id = new_id()
    conn.execute(
        "INSERT INTO failed_responses(response_id, run_id, segment_id, endpoint, claim_number, retrieved_at,"
        " http_method, http_status, url, request_metadata, response_metadata, body, body_size, raw_sha256, redacted,"
        " original_sha256, archive_path) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (response_id, run_id, segment_id, endpoint, claim_number, iso(result.retrieved_at), result.method,
         result.status, _url_without_query_values(result.url), json.dumps(result.request_metadata(), sort_keys=True),
         json.dumps(result.response_metadata(), sort_keys=True), sqlite3.Binary(body), len(body), sha256_hex(body),
         int(original_sha256 is not None), original_sha256, archive_path),
    )
    return response_id


def _url_without_query_values(url: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    p = urlsplit(url)
    q = "&".join(kv.split("=", 1)[0] + "=[omitted]" for kv in p.query.split("&") if kv)
    return urlunsplit((p.scheme, p.netloc, p.path, q, ""))


def record_attempt(conn: sqlite3.Connection, *, run_id: str, endpoint: str, claim_number: str | None, attempt_no: int,
                   http_status: int | None, outcome: str, retry_after: float | None = None,
                   error: str | None = None, segment_id: str | None = None,
                   failed_response_id: str | None = None) -> None:
    conn.execute(
        "INSERT INTO fetch_attempts(run_id, segment_id, failed_response_id, endpoint, claim_number, attempt_no,"
        " attempted_at, http_status, outcome, retry_after_seconds, error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, segment_id, failed_response_id, endpoint, claim_number, attempt_no, now_iso(), http_status, outcome,
         retry_after, error[:500] if error else None),
    )


def insert_index_entries(conn: sqlite3.Connection, run_id: str, response_id: str, index: ClaimsIndex) -> None:
    seen: set[str] = set()
    for e in index.entries:
        dup = e.claim_number is not None and e.claim_number in seen
        if e.claim_number is not None:
            seen.add(e.claim_number)
        conn.execute(
            "INSERT INTO index_entries(run_id, response_id, position, claim_number, claim_number_was_string,"
            " is_duplicate, member_suffix, claim_type, status, display_status, date_of_service, amount_charged,"
            " amount_owed, entry_canonical_sha256, entry_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, response_id, e.position, e.claim_number, int(e.claim_number_was_string), int(dup),
             e.member_suffix, e.claim_type, e.status, e.display_status, e.date_of_service, e.amount_charged,
             e.amount_owed, canonical_sha256(e.raw), json_text(e.raw)),
        )


def index_claims_for_run(conn: sqlite3.Connection, run_id: str) -> list[str]:
    """Unique claim numbers of the run's primary index, in first-seen order."""
    run = get_run(conn, run_id)
    if run is None or run["index_response_id"] is None:
        return []
    rows = conn.execute(
        "SELECT claim_number FROM index_entries WHERE response_id = ? AND claim_number IS NOT NULL"
        " AND is_duplicate = 0 ORDER BY position",
        (run["index_response_id"],),
    ).fetchall()
    return [r[0] for r in rows]


def index_entries_for_run(conn: sqlite3.Connection, run_id: str) -> dict[str, sqlite3.Row]:
    run = get_run(conn, run_id)
    if run is None or run["index_response_id"] is None:
        return {}
    rows = conn.execute(
        "SELECT * FROM index_entries WHERE response_id = ? AND claim_number IS NOT NULL AND is_duplicate = 0",
        (run["index_response_id"],),
    ).fetchall()
    return {r["claim_number"]: r for r in rows}


# --- observations and versions ----------------------------------------------


def observed_claims_in_run(conn: sqlite3.Connection, run_id: str) -> set[str]:
    return {r[0] for r in conn.execute("SELECT claim_number FROM claim_observations WHERE run_id = ?", (run_id,))}


def latest_observation(conn: sqlite3.Connection, scope: str, claim_number: str) -> sqlite3.Row | None:
    """Latest observation of a claim *within one scope*; scopes never share history."""
    return conn.execute(
        "SELECT o.*, r.raw_sha256 FROM claim_observations o JOIN raw_responses r USING (response_id)"
        " WHERE o.scope = ? AND o.claim_number = ? ORDER BY o.observed_at DESC, o.rowid DESC LIMIT 1",
        (scope, claim_number),
    ).fetchone()


def version_row(conn: sqlite3.Connection, version_id: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM claim_versions WHERE version_id = ?", (version_id,)).fetchone()


def version_document(conn: sqlite3.Connection, version_id: str) -> Any:
    row = conn.execute(
        "SELECT r.body FROM claim_versions v JOIN raw_responses r ON r.response_id = v.first_response_id"
        " WHERE v.version_id = ?",
        (version_id,),
    ).fetchone()
    return parse_json(bytes(row[0]))


@dataclass(frozen=True)
class ObservationOutcome:
    observation_id: str
    version_id: str
    new_version: bool
    raw_changed: bool
    changes: list[Change]


def record_validation_issue(conn: sqlite3.Connection, run_id: str, claim_number: str, response_id: str,
                            severity: str, reason: str, detail: str | None = None) -> None:
    conn.execute(
        "INSERT INTO claim_validation_issues(run_id, claim_number, response_id, severity, reason, detail)"
        " VALUES (?,?,?,?,?,?)",
        (run_id, claim_number, response_id, severity, reason, detail),
    )


def record_observation(conn: sqlite3.Connection, *, run_id: str, segment_id: str, claim_number: str,
                       stored: StoredResponse, detail: ClaimDetail, observed_at: str) -> ObservationOutcome:
    scope = get_run(conn, run_id)["scope"]
    prev = latest_observation(conn, scope, claim_number)
    prev_version = version_row(conn, prev["version_id"]) if prev else None
    raw_changed = prev is None or prev["raw_sha256"] != stored.raw_sha256
    canonical_changed = prev_version is None or prev_version["canonical_sha256"] != stored.canonical_sha256
    changes: list[Change] = []
    if canonical_changed:
        version_id = new_id()
        seq = 1 if prev_version is None else prev_version["version_seq"] + 1
        v = detail.values
        conn.execute(
            "INSERT INTO claim_versions(version_id, scope, claim_number, version_seq, canonical_sha256, canonical_version,"
            " previous_version_id, first_response_id, first_run_id, first_observed_at, member_suffix, claim_type,"
            " claim_status, display_claim_status, claim_status_description, eob_claim_number, date_of_service,"
            " first_date_of_service, last_date_of_service, received_date, completed_date, claim_process_date,"
            " provider_npi, amount_charged, amount_allowed, amount_covered, amount_covered_other, copayment,"
            " applied_to_deductible, coinsurance, amount_not_covered, amount_owed, blue_cross_discount, service_count)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (version_id, scope, claim_number, seq, stored.canonical_sha256, CANONICAL_VERSION,
             prev_version["version_id"] if prev_version else None, stored.response_id, run_id, observed_at,
             v["member_suffix"], v["claim_type"], v["claim_status"], v["display_claim_status"],
             v["claim_status_description"], v["eob_claim_number"], v["date_of_service"], v["first_date_of_service"],
             v["last_date_of_service"], v["received_date"], v["completed_date"], v["claim_process_date"],
             v["provider_npi"], v["amount_charged"], v["amount_allowed"], v["amount_covered"],
             v["amount_covered_other"], v["copayment"], v["applied_to_deductible"], v["coinsurance"],
             v["amount_not_covered"], v["amount_owed"], v["blue_cross_discount"], len(detail.services)),
        )
        for s in detail.services:
            sv = s.values
            conn.execute(
                "INSERT INTO claim_services(version_id, position, service_type, procedure_code, procedure_code_desc,"
                " diagnostic_code, diagnostic_code_desc, first_date_of_service, last_date_of_service, unit_of_service,"
                " provider_npi, line_message_code, line_message_code_desc, amount_charged, amount_allowed,"
                " amount_covered, amount_covered_other, copayment, applied_to_deductible, coinsurance,"
                " amount_not_covered, amount_owed, blue_cross_discount, service_json)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (version_id, s.position, sv["service_type"], sv["procedure_code"], sv["procedure_code_desc"],
                 sv["diagnostic_code"], sv["diagnostic_code_desc"], sv["first_date_of_service"],
                 sv["last_date_of_service"], sv["unit_of_service"], sv["provider_npi"], sv["line_message_code"],
                 sv["line_message_code_desc"], sv["amount_charged"], sv["amount_allowed"], sv["amount_covered"],
                 sv["amount_covered_other"], sv["copayment"], sv["applied_to_deductible"], sv["coinsurance"],
                 sv["amount_not_covered"], sv["amount_owed"], sv["blue_cross_discount"], json_text(s.raw)),
            )
    else:
        version_id = prev_version["version_id"]

    observation_id = new_id()
    conn.execute(
        "INSERT INTO claim_observations(observation_id, run_id, segment_id, scope, claim_number, response_id,"
        " version_id, observed_at, member_suffix, raw_changed, canonical_changed, previous_observation_id)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (observation_id, run_id, segment_id, scope, claim_number, stored.response_id, version_id, observed_at,
         detail.values["member_suffix"], int(raw_changed), int(canonical_changed),
         prev["observation_id"] if prev else None),
    )
    if canonical_changed and prev_version is not None:
        changes = diff_claims(version_document(conn, prev_version["version_id"]), stored.parsed)
        for c in changes:
            conn.execute(
                "INSERT INTO claim_changes(scope, claim_number, from_version_id, to_version_id, from_observation_id,"
                " to_observation_id, detected_at, detected_run_id, json_path, change_type, category, is_material,"
                " previous_value, current_value, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (scope, claim_number, prev_version["version_id"], version_id, prev["observation_id"], observation_id,
                 observed_at, run_id, c.path, c.change_type, c.category, int(c.is_material),
                 None if c.previous is MISSING else json_text(c.previous),
                 None if c.current is MISSING else json_text(c.current), c.note),
            )
    return ObservationOutcome(observation_id, version_id, canonical_changed, raw_changed, changes)


def record_membership_changes(conn: sqlite3.Connection, run_id: str) -> tuple[list[str], list[str], str | None]:
    """Compare this run's index with the previous run of the same scope that captured an index."""
    run = get_run(conn, run_id)
    prev = conn.execute(
        "SELECT run_id FROM capture_runs WHERE scope = ? AND index_response_id IS NOT NULL AND run_id != ?"
        " AND started_at < ? ORDER BY started_at DESC LIMIT 1",
        (run["scope"], run_id, run["started_at"]),
    ).fetchone()
    if prev is None or run["index_response_id"] is None:
        return [], [], None
    already = conn.execute("SELECT 1 FROM index_membership_changes WHERE run_id = ? LIMIT 1", (run_id,)).fetchone()
    cur = set(index_claims_for_run(conn, run_id))
    old = set(index_claims_for_run(conn, prev[0]))
    appeared = sorted(cur - old)
    absent = sorted(old - cur)
    if not already:
        for claim in appeared:
            conn.execute(
                "INSERT INTO index_membership_changes(run_id, previous_run_id, scope, claim_number, change,"
                " detected_at) VALUES (?,?,?,?, 'appeared_in_index', ?)",
                (run_id, prev[0], run["scope"], claim, now_iso()),
            )
        for claim in absent:
            conn.execute(
                "INSERT INTO index_membership_changes(run_id, previous_run_id, scope, claim_number, change,"
                " detected_at) VALUES (?,?,?,?, 'absent_from_index', ?)",
                (run_id, prev[0], run["scope"], claim, now_iso()),
            )
    return appeared, absent, prev[0]


# --- index visibility (schema 7) ------------------------------------------------


def insert_index_snapshot(conn: sqlite3.Connection, *, run_id: str, scope: str, response_id: str, retrieved_at: str,
                          acquisition: str, fields: dict) -> str:
    snapshot_id = new_id()
    cols = ["snapshot_id", "run_id", "scope", "response_id", "retrieved_at", "acquisition", *fields, "recorded_at"]
    conn.execute(f"INSERT INTO index_snapshots({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                 (snapshot_id, run_id, scope, response_id, retrieved_at, acquisition, *fields.values(), now_iso()))
    return snapshot_id


def insert_operator_lookup(conn: sqlite3.Connection, *, run_id: str, segment_id: str, scope: str, claim_number: str,
                           source: str, requested_at: str, outcome: str, http_status: int | None = None,
                           response_id: str | None = None, failed_response_id: str | None = None,
                           control_response_id: str | None = None, detail_control_claim_number: str | None = None,
                           detail_control_response_id: str | None = None, error: str | None = None) -> str:
    lookup_id = new_id()
    conn.execute(
        "INSERT INTO operator_lookups(lookup_id, run_id, segment_id, scope, claim_number, source, requested_at,"
        " outcome, http_status, response_id, failed_response_id, control_response_id, detail_control_claim_number,"
        " detail_control_response_id, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (lookup_id, run_id, segment_id, scope, claim_number, source[:500], requested_at, outcome, http_status,
         response_id, failed_response_id, control_response_id, detail_control_claim_number,
         detail_control_response_id, error[:500] if error else None))
    return lookup_id


def lookup_outcomes(conn: sqlite3.Connection, run_id: str) -> dict[str, int]:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'operator_lookups'").fetchone() is None:
        return {}
    return {r[0]: r[1] for r in conn.execute(
        "SELECT outcome, COUNT(*) FROM operator_lookups WHERE run_id = ? GROUP BY outcome ORDER BY outcome", (run_id,))}


def insert_direct_retrieval(conn: sqlite3.Connection, *, run_id: str, segment_id: str, scope: str, claim_number: str,
                            absent_snapshot_id: str, requested_at: str, outcome: str, http_status: int | None = None,
                            response_id: str | None = None, failed_response_id: str | None = None,
                            error: str | None = None) -> str:
    retrieval_id = new_id()
    conn.execute(
        "INSERT INTO direct_retrievals(retrieval_id, run_id, segment_id, scope, claim_number, reason,"
        " absent_snapshot_id, requested_at, outcome, http_status, response_id, failed_response_id, error)"
        " VALUES (?,?,?,?,?, 'absent_from_complete_index', ?,?,?,?,?,?,?)",
        (retrieval_id, run_id, segment_id, scope, claim_number, absent_snapshot_id, requested_at, outcome,
         http_status, response_id, failed_response_id, error[:500] if error else None))
    return retrieval_id
