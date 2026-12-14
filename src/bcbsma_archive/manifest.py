"""Per-run capture manifest.

``manifest.json`` lists every archived response of the run with its hashes. A
later finalize (after a resume) writes ``manifest.2.json`` and so on; earlier
manifests are never replaced. Each manifest's own SHA-256 is recorded in
``run_manifests``. The manifest never contains request headers.
"""

import json
import sqlite3

from . import collector_version
from . import repository as repo
from .archive import ArchiveFS
from .db import transaction
from .hashing import CANONICAL_VERSION, sha256_hex
from .timeutil import now_iso


def build_manifest(conn: sqlite3.Connection, run_id: str) -> dict:
    run = repo.get_run(conn, run_id)
    rows = conn.execute(
        "SELECT response_id, endpoint, claim_number, retrieved_at, http_status, acquisition, archive_path, body_size,"
        " raw_sha256, canonical_sha256, parse_error FROM raw_responses WHERE run_id = ? ORDER BY retrieved_at, rowid",
        (run_id,),
    ).fetchall()
    failures = conn.execute(
        "SELECT response_id, endpoint, claim_number, retrieved_at, http_status, archive_path, body_size, raw_sha256,"
        " redacted, original_sha256 FROM failed_responses WHERE run_id = ? ORDER BY retrieved_at, rowid",
        (run_id,),
    ).fetchall()
    first, last = repo.observation_window(conn, run_id)
    has7 = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'index_snapshots'").fetchone() is not None
    snap = conn.execute("SELECT * FROM index_snapshots WHERE run_id = ?", (run_id,)).fetchone() if has7 else None
    rechecks = conn.execute("SELECT claim_number, requested_at, outcome, http_status, response_id, failed_response_id"
                            " FROM direct_retrievals WHERE run_id = ? ORDER BY requested_at, rowid",
                            (run_id,)).fetchall() if has7 else []
    has9 = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'operator_lookups'").fetchone() is not None
    lookups = conn.execute("SELECT claim_number, source, requested_at, outcome, http_status, response_id,"
                           " failed_response_id, control_response_id, detail_control_claim_number, detail_control_response_id"
                           " FROM operator_lookups WHERE run_id = ?"
                           " ORDER BY requested_at, rowid", (run_id,)).fetchall() if has9 else []
    segments = repo.run_segments(conn, run_id)
    return {
        "manifest_format": 2,
        "run_id": run_id,
        "scope": run["scope"],
        "started_at": run["started_at"],
        "generated_at": now_iso(),
        "generator": collector_version(),
        "schema_version": conn.execute("PRAGMA user_version").fetchone()[0],
        "canonical_version": CANONICAL_VERSION,
        "primary_index_response_id": run["index_response_id"],
        "observation_window": {
            "first_observed_at": first,
            "last_observed_at": last,
            "acquisition_segments": len(segments),
            "note": ("Claims were observed at their own retrieval times within this window. A run with more than one"
                     " segment was resumed after a new login and is not a simultaneous snapshot."),
        },
        "probe": dict(repo.probe_window(conn, run_id), note=(
            "Predecessor probe (opt-in): claim numbers requested by number that the index did not list. Not part"
            " of the observation window above.")),
        "segments": [
            {k: s[k] for k in ("segment_no", "kind", "started_at", "session_established_at", "ended_at",
                               "observations", "first_observed_at", "last_observed_at")}
            for s in segments
        ],
        "index_snapshot": None if snap is None else {
            k: snap[k] for k in ("snapshot_id", "response_id", "retrieved_at", "completeness", "completeness_basis",
                                 "pagination", "entry_count", "distinct_claim_count", "duplicate_entry_count",
                                 "invalid_entry_count", "comparability_key", "evaluator_version")},
        "direct_retrievals": [dict(r) for r in rechecks],
        "operator_lookups": [dict(r) for r in lookups],
        "documents": _documents(conn, run_id),
        "authorizations": _authorizations(conn, run_id),
        "failed_responses": [
            {"path": f["archive_path"], "response_id": f["response_id"], "endpoint": f["endpoint"],
             "claim_number": f["claim_number"], "retrieved_at": f["retrieved_at"], "http_status": f["http_status"],
             "size_bytes": f["body_size"], "raw_sha256": f["raw_sha256"], "redacted": bool(f["redacted"]),
             "original_sha256": f["original_sha256"]}
            for f in failures
        ],
        "body_representation": (
            "Bodies are the decoded HTTP entity bodies delivered by Playwright (content-encoding such as gzip"
            " already removed). They are not wire bytes or network packets."
        ),
        "files": [
            {
                "path": r["archive_path"],
                "response_id": r["response_id"],
                "endpoint": r["endpoint"],
                "claim_number": r["claim_number"],
                "retrieved_at": r["retrieved_at"],
                "http_status": r["http_status"],
                "acquisition": r["acquisition"],
                "size_bytes": r["body_size"],
                "raw_sha256": r["raw_sha256"],
                "canonical_sha256": r["canonical_sha256"],
                "parse_error": r["parse_error"] is not None,
            }
            for r in rows
        ],
    }


def write_manifest(conn: sqlite3.Connection, fs: ArchiveFS, run_id: str) -> str:
    data = (json.dumps(build_manifest(conn, run_id), indent=2, sort_keys=True) + "\n").encode("utf-8")
    rel = fs.allocate(run_id, "", "manifest")
    fs.write_new(rel, data)
    with transaction(conn):
        conn.execute("INSERT INTO run_manifests(run_id, generated_at, archive_path, sha256) VALUES (?,?,?,?)",
                     (run_id, now_iso(), rel, sha256_hex(data)))
    return rel


def _documents(conn, run_id: str) -> dict:
    from .documents import has_documents

    if not has_documents(conn):
        return {"listings": [], "retrievals": []}
    listings = conn.execute(
        "SELECT listing_id, retrieved_at, http_status, content_sha256, entry_count, completeness"
        " FROM document_listings WHERE run_id = ? ORDER BY retrieved_at, rowid", (run_id,)).fetchall()
    retrievals = conn.execute(
        "SELECT r.retrieval_id, r.claim_number, r.portal_document_id, r.category, r.requested_at, r.retrieved_at,"
        " r.http_status, r.outcome, r.content_relation, r.response_sha256, r.document_sha256,"
        " rc.archive_path AS response_path, dc.archive_path AS document_path, dc.size_bytes AS document_size"
        " FROM document_retrievals r LEFT JOIN document_contents rc ON rc.content_sha256 = r.response_sha256"
        " LEFT JOIN document_contents dc ON dc.content_sha256 = r.document_sha256 WHERE r.run_id = ?"
        " ORDER BY r.requested_at, r.rowid", (run_id,)).fetchall()
    return {"note": ("EOB/SHP documents: the response is the portal's JSON; the document is the PDF derived from it"
                     " by strict base64 decoding. Hashes show consistency, not insurer origin."),
            "listings": [dict(r) for r in listings], "retrievals": [dict(r) for r in retrievals]}


def _authorizations(conn, run_id: str) -> dict:
    from .authorizations import has_authorizations

    if not has_authorizations(conn):
        return {"listings": [], "letters": [], "pharmacy_document_lists": [], "pharmacy_letters": []}
    listings = conn.execute(
        "SELECT l.listing_id, l.retrieved_at, l.api_version, l.http_status, l.content_sha256,"
        " c.archive_path AS response_path, l.entry_count, l.sections_available, l.sections_unavailable,"
        " l.completeness, l.completeness_basis FROM auth_listings l"
        " LEFT JOIN document_contents c ON c.content_sha256 = l.content_sha256 WHERE l.run_id = ?"
        " ORDER BY l.retrieved_at, l.rowid", (run_id,)).fetchall()
    letters = conn.execute(
        "SELECT r.retrieval_id, r.section, r.authorization_number, r.medhok_id, r.requested_at, r.retrieved_at,"
        " r.http_status, r.outcome, r.content_relation, r.response_sha256, r.document_sha256,"
        " rc.archive_path AS response_path, dc.archive_path AS document_path, dc.size_bytes AS document_size"
        " FROM auth_letter_retrievals r LEFT JOIN document_contents rc ON rc.content_sha256 = r.response_sha256"
        " LEFT JOIN document_contents dc ON dc.content_sha256 = r.document_sha256 WHERE r.run_id = ?"
        " ORDER BY r.requested_at, r.rowid", (run_id,)).fetchall()
    from .pharmacy import has_pharmacy

    rx_lists, rx_docs = [], []
    if has_pharmacy(conn):
        rx_lists = [dict(r) for r in conn.execute(
            "SELECT list_id, authorization_number, requested_at, http_status, content_sha256, document_count"
            " FROM auth_rx_document_lists WHERE run_id = ? ORDER BY requested_at, rowid", (run_id,))]
        rx_docs = [dict(r) for r in conn.execute(
            "SELECT r.retrieval_id, r.authorization_number, r.doc_title, r.listed_size, r.url, r.requested_at,"
            " r.http_status, r.outcome, r.content_relation, r.document_sha256, r.size_matches_listed,"
            " c.archive_path AS document_path FROM auth_rx_document_retrievals r LEFT JOIN document_contents c"
            " ON c.content_sha256 = r.document_sha256 WHERE r.run_id = ? ORDER BY r.requested_at, r.rowid",
            (run_id,))]
    return {"pharmacy_document_lists": rx_lists, "pharmacy_letters": rx_docs,
            "note": ("Authorizations & Referrals: the listing is the portal's JSON as received; entries are parsed"
                     " from it. A letter is the PDF derived from the portal's JSON response by strict base64"
                     " decoding. Hashes show consistency, not insurer origin."),
            "listings": [dict(r) for r in listings], "letters": [dict(r) for r in letters]}
