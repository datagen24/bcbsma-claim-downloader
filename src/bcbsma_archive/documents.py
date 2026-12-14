"""EOB/SHP document evidence (schema 8).

What the portal does (observed 2026-11-12): the SHP page requests ``GET …/v1/my-eobs`` (a JSON array
of statements, each naming an ``eobDataIdentifier`` and a ``claimID``), and downloading one requests
``GET …/v3/eob-document`` with the claim number in ``X-ClaimNumber``. That response is JSON,
``{"eobDocument": "<base64 PDF>"}``. The API calls it EOB; the page calls it SHP. Both names are kept; neither is
asserted to be the other.

Storage. Every byte sequence (listing bodies, document responses, decoded PDFs, failure bodies) is stored once,
content-addressed, at ``documents/<sha[:2]>/<sha><ext>`` (read-only), with a ``document_contents`` row. Identical
bytes are never copied twice; every retrieval is its own row, attributable to its run or discovery session.

Identity, kept apart:

* portal document identity: the listing's ``eobDataIdentifier`` -- an association *stated by the listing*;
* retrieval address: ``(scope, claim_number)``, the ``X-ClaimNumber`` actually sent;
* content identity: SHA-256 of the decoded PDF.

Two claims whose requests return identical bytes keep separate retrievals and associations. A retrieval whose PDF
differs from the previous one for the same claim is marked ``differs_from_previous``; the earlier bytes stay. A
filename, URL or PDF metadata is never used as identity or as evidence of when BCBSMA produced a document.
"""

import base64
import binascii
import json
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any

from .archive import DIR_MODE, ArchiveError, ArchiveFS
from .hashing import canonical_sha256, json_text, parse_json, sha256_hex
from .timeutil import now_iso

CATEGORY = "SHP"
PORTAL_NAMING = "API: my-eobs / v3 eob-document (EOB); page: /myeobs (SHP)"
DOCUMENTS_DIR = "documents"
WRAPPER_FIELD = "eobDocument"


def new_id() -> str:
    return str(uuid.uuid4())


def content_rel(sha: str, media_type: str) -> str:
    ext = ".pdf" if media_type == "application/pdf" else ".json" if media_type == "application/json" else ".bin"
    return f"{DOCUMENTS_DIR}/{sha[:2]}/{sha}{ext}"


def store_content(conn: sqlite3.Connection, fs: ArchiveFS, data: bytes, media_type: str) -> str:
    """Store bytes once (file first, then row). Returns the SHA-256. Existing content is never rewritten."""
    sha = sha256_hex(data)
    if conn.execute("SELECT 1 FROM document_contents WHERE content_sha256 = ?", (sha,)).fetchone():
        return sha
    rel = content_rel(sha, media_type)
    path = fs.root / rel
    if path.exists():
        # A file without a row: left by an interrupted earlier store. Keep it only if it holds exactly these bytes.
        if sha256_hex(path.read_bytes()) != sha:
            raise ArchiveError(f"refusing to replace {rel}: existing file does not match its name")
    else:
        (fs.root / DOCUMENTS_DIR).mkdir(exist_ok=True, mode=DIR_MODE)
        fs.write_new(rel, data)
    conn.execute(
        "INSERT INTO document_contents(content_sha256, size_bytes, media_type, archive_path, pdf_header,"
        " pdf_eof_marker, first_stored_at) VALUES (?,?,?,?,?,?,?)",
        (sha, len(data), media_type, rel, int(data[:5] == b"%PDF-"), int(b"%%EOF" in data[-2048:]), now_iso()))
    return sha


@dataclass(frozen=True)
class Decoded:
    outcome: str
    pdf: bytes | None
    error: str | None = None


def decode_document_response(body: bytes, field: str = WRAPPER_FIELD) -> Decoded:
    """Strictly derive the PDF from a JSON body wrapping it in ``field`` (v3 eob-document: ``eobDocument``). Never
    guesses or repairs."""
    try:
        doc = parse_json(body)
    except ValueError as exc:
        return Decoded("invalid_json", None, str(exc)[:200])
    if not isinstance(doc, dict) or not isinstance(doc.get(field), str) or not doc[field]:
        return Decoded("no_document", None, f"no non-empty string field {field!r}")
    try:
        pdf = base64.b64decode(doc[field], validate=True)
    except (binascii.Error, ValueError) as exc:
        return Decoded("invalid_base64", None, str(exc)[:200])
    if pdf[:5] != b"%PDF-":
        return Decoded("not_pdf", pdf, "decoded bytes do not start with %PDF-")
    if b"%%EOF" not in pdf[-2048:]:
        return Decoded("pdf_incomplete", pdf, "no %%EOF marker near the end (possibly truncated)")
    return Decoded("stored", pdf)


# --- listings -------------------------------------------------------------------


@dataclass(frozen=True)
class ListingEntry:
    position: int
    portal_document_id: str | None
    claim_number: str | None
    statement_date: str | None
    service_from_date: str | None
    service_to_date: str | None
    raw: Any


def _s(v: Any) -> str | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (str, int)):
        return str(v) if str(v).strip() else None
    return None


def parse_listing(parsed: Any) -> tuple[list[ListingEntry], str, str]:
    """Entries, completeness, basis. The listing is one unpaged JSON array in every observation."""
    if not isinstance(parsed, list):
        return [], "incomplete", "listing body is not a JSON array"
    entries = []
    for i, x in enumerate(parsed):
        x = x if isinstance(x, dict) else {}
        entries.append(ListingEntry(i, _s(x.get("eobDataIdentifier")), _s(x.get("claimID")),
                                    _s(x.get("eobStatementDate")), _s(x.get("serviceFromDate")),
                                    _s(x.get("serviceToDate")), parsed[i]))
    missing = sum(1 for e in entries if e.claim_number is None or e.portal_document_id is None)
    if missing:
        return entries, "undetermined", f"{missing} entr(y/ies) without claimID or eobDataIdentifier"
    return entries, "complete", "single unpaged JSON array; every entry names a claim and a document identifier"


def record_listing(conn: sqlite3.Connection, fs: ArchiveFS, *, scope: str, run_id: str | None,
                   segment_id: str | None, discovery_session: str | None, retrieved_at: str, acquisition: str,
                   method: str, status: int | None, url: str, request_metadata: dict, response_metadata: dict,
                   body: bytes | None) -> tuple[str, list[ListingEntry]]:
    sha = store_content(conn, fs, body, "application/json") if body is not None else None
    entries: list[ListingEntry] = []
    parse_error = None
    if body is None:
        completeness, basis = "incomplete", "no body"
    elif status != 200:
        completeness, basis = "incomplete", f"HTTP {status}"
    else:
        try:
            entries, completeness, basis = parse_listing(parse_json(body))
        except ValueError as exc:
            parse_error = str(exc)[:500]
            completeness, basis = "incomplete", "listing body is not valid JSON"
    listing_id = new_id()
    conn.execute(
        "INSERT INTO document_listings(listing_id, run_id, segment_id, discovery_session, scope, retrieved_at,"
        " acquisition, http_method, http_status, url, request_metadata, response_metadata, content_sha256,"
        " parse_error, entry_count, completeness, completeness_basis) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (listing_id, run_id, segment_id, discovery_session, scope, retrieved_at, acquisition, method, status, url,
         json.dumps(request_metadata, sort_keys=True), json.dumps(response_metadata, sort_keys=True), sha,
         parse_error, len(entries) if status == 200 and parse_error is None else None, completeness, basis))
    for e in entries:
        conn.execute(
            "INSERT INTO document_listing_entries(listing_id, position, portal_document_id, claim_number,"
            " statement_date, service_from_date, service_to_date, entry_canonical_sha256, entry_json)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (listing_id, e.position, e.portal_document_id, e.claim_number, e.statement_date, e.service_from_date,
             e.service_to_date, canonical_sha256(e.raw), json_text(e.raw)))
    return listing_id, entries


# --- retrievals -----------------------------------------------------------------


def previous_document(conn: sqlite3.Connection, scope: str, claim_number: str) -> str | None:
    row = conn.execute(
        "SELECT document_sha256 FROM document_retrievals WHERE scope = ? AND claim_number = ? AND outcome = 'stored'"
        " ORDER BY requested_at DESC, rowid DESC LIMIT 1", (scope, claim_number)).fetchone()
    return row[0] if row else None


def record_retrieval(conn: sqlite3.Connection, fs: ArchiveFS, *, scope: str, run_id: str | None,
                     segment_id: str | None, discovery_session: str | None, claim_number: str | None,
                     claim_number_basis: str, listing_id: str | None, portal_document_id: str | None,
                     requested_at: str, retrieved_at: str | None, acquisition: str, method: str,
                     status: int | None, url: str, request_metadata: dict, response_metadata: dict,
                     body: bytes | None, error: str | None = None) -> tuple[str, str, str | None]:
    """Preserve one document response. Returns (retrieval_id, outcome, content_relation)."""
    response_sha = document_sha = relation = None
    if body is None:
        outcome = "network_error"
    else:
        ctype = str(response_metadata.get("headers", {}).get("content-type", "")).lower()
        response_sha = store_content(conn, fs, body, "application/json" if "json" in ctype else "application/octet-stream")
        if status != 200:
            outcome = "http_error"
            error = error or f"HTTP {status}"
        else:
            d = decode_document_response(body)
            outcome, error = d.outcome, d.error
            if d.pdf is not None:
                derived = store_content(conn, fs, d.pdf, "application/pdf")
                if outcome == "stored":
                    document_sha = derived
                else:  # keep the derived bytes as content even when they are not a usable PDF
                    error = f"{error}; derived bytes stored as {derived}"
    prev = previous_document(conn, scope, claim_number) if claim_number is not None else None
    if document_sha is not None and claim_number is not None:
        relation = ("first" if prev is None else "identical_to_previous" if prev == document_sha
                    else "differs_from_previous")
    retrieval_id = new_id()
    conn.execute(
        "INSERT INTO document_retrievals(retrieval_id, run_id, segment_id, discovery_session, scope, claim_number,"
        " claim_number_basis, listing_id, portal_document_id, category, portal_naming, requested_at, retrieved_at,"
        " acquisition, http_method, http_status, url, request_metadata, response_metadata, response_sha256,"
        " document_sha256, outcome, content_relation, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (retrieval_id, run_id, segment_id, discovery_session, scope, claim_number, claim_number_basis, listing_id,
         portal_document_id, CATEGORY, PORTAL_NAMING, requested_at, retrieved_at, acquisition, method, status, url,
         json.dumps(request_metadata, sort_keys=True), json.dumps(response_metadata, sort_keys=True), response_sha,
         document_sha, outcome, relation, error[:500] if error else None))
    from .authorizations import log_hashes

    log_hashes(conn, "document_retrieved", run_id, retrieval_id=retrieval_id, outcome=outcome, http_status=status,
               response_sha256=response_sha, document_sha256=document_sha, previous_document_sha256=prev,
               content_relation=relation, discovery_session=discovery_session)
    return retrieval_id, outcome, relation


def has_documents(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'document_retrievals'"
                        ).fetchone() is not None


def document_targets(conn: sqlite3.Connection, scope: str, entries: list[ListingEntry], refetch_days: float,
                     now_iso_value: str) -> tuple[list[ListingEntry], int]:
    """Claims the listing names, oldest service first (closest to any retention boundary); claims stored recently
    are skipped. Returns (targets, skipped_recent)."""
    from datetime import datetime, timedelta

    cutoff = (datetime.fromisoformat(now_iso_value) - timedelta(days=refetch_days)).isoformat()
    recent = {r[0] for r in conn.execute(
        "SELECT claim_number FROM document_retrievals WHERE scope = ? AND outcome = 'stored' AND requested_at > ?",
        (scope, cutoff))}
    seen: set[str] = set()
    out = []
    for e in sorted(entries, key=lambda e: (e.service_from_date or "9999", e.position)):
        if e.claim_number is None or e.claim_number in seen:
            continue
        seen.add(e.claim_number)
        out.append(e)
    targets = [e for e in out if e.claim_number not in recent]
    return targets, len(out) - len(targets)


def referenced_paths(conn: sqlite3.Connection) -> set[str]:
    if not has_documents(conn):
        return set()
    return {r[0] for r in conn.execute("SELECT archive_path FROM document_contents")}


def list_document_files(fs: ArchiveFS) -> list[str]:
    d = fs.root / DOCUMENTS_DIR
    if not d.is_dir():
        return []
    return sorted(p.relative_to(fs.root).as_posix() for p in d.rglob("*") if p.is_file())



# --- ingesting a discovery session (observed acquisition) --------------------------------

LISTING_PATH = "/digital/user-claims/v1/my-eobs"
DOCUMENT_PATH = "/digital/user-claims/v3/eob-document"


class IngestError(RuntimeError):
    pass


def ingest_discovery(conn: sqlite3.Connection, fs: ArchiveFS, folder, scope: str) -> dict:
    """Bring the listing and document responses a discovery session preserved into the evidence store.

    Provenance stays ``observed`` with the session's own logged metadata. The claim number of a document request is
    known only as a hash prefix; it is attributed to a claim only when that hash equals the hash of exactly one
    ``claimID`` in a listing preserved by the same session. Browser downloads (``blob:`` URLs) are derived copies;
    they are checked against the decoded responses but not stored separately.
    """
    from pathlib import Path

    folder = Path(folder).expanduser()
    session = folder.name
    manifest = json.loads((folder / "DISCOVERY_MANIFEST.json").read_text("utf-8"))
    for f in manifest["files"]:
        data = (folder / f["path"]).read_bytes()
        if sha256_hex(data) != f["sha256"] or len(data) != f["size_bytes"]:
            raise IngestError(f"{f['path']} does not match the discovery manifest; nothing ingested")
    if conn.execute("SELECT 1 FROM document_listings WHERE discovery_session = ? UNION ALL SELECT 1 FROM"
                    " document_retrievals WHERE discovery_session = ?", (session, session)).fetchone():
        raise IngestError(f"discovery session {session} was already ingested")
    log = json.loads((folder / "network-log.json").read_text("utf-8"))

    def meta(e):
        req = {"method": e["method"], "host": e["host"], "path": e["path"], "query_keys": e["query_keys"],
               "header_names": e["request_header_names"], "acquisition": "observed",
               "identifier_hashes": e.get("request_identifier_hashes", {}), "discovery_session": session,
               "discovery_seq": e["seq"]}
        resp = {"headers": e["response_headers"], "body_representation": "decoded-entity-body",
                "body_bytes": (e.get("body") or {}).get("size_bytes"),
                "note": "logged by discover-documents; retrieved_at is when the log entry was written"}
        return req, resp

    def body_of(e):
        b = e.get("body") or {}
        return (folder / b["file"]).read_bytes() if b.get("preserved") else None

    out = {"listings": 0, "retrievals": 0, "attributed": 0, "unattributed": 0, "downloads_matched": 0,
           "downloads_unmatched": 0, "outcomes": {}}
    listed: dict[str, tuple[str, ListingEntry]] = {}
    pdfs: set[str] = set()
    for e in log["entries"]:
        if e.get("kind") == "response" and e.get("path") == LISTING_PATH:
            req, resp = meta(e)
            lid, entries = record_listing(conn, fs, scope=scope, run_id=None, segment_id=None,
                                          discovery_session=session, retrieved_at=e["at"], acquisition="observed",
                                          method=e["method"], status=e["status"], url=f"https://{e['host']}{e['path']}",
                                          request_metadata=req, response_metadata=resp, body=body_of(e))
            out["listings"] += 1
            for x in entries:
                if x.claim_number:
                    listed.setdefault(sha256_hex(x.claim_number.encode("utf-8"))[:16], (lid, x))
    for e in log["entries"]:
        if e.get("kind") != "response" or e.get("path") != DOCUMENT_PATH:
            continue
        req, resp = meta(e)
        h = (e.get("request_identifier_hashes") or {}).get("x-claimnumber")
        lid, x = listed.get(h, (None, None))
        rid, outcome, _ = record_retrieval(
            conn, fs, scope=scope, run_id=None, segment_id=None, discovery_session=session,
            claim_number=x.claim_number if x else None,
            claim_number_basis=("observed_request_header_hash_matches_listing_claim" if x
                                else "unattributed: header hash matches no listed claim"),
            listing_id=lid, portal_document_id=x.portal_document_id if x else None, requested_at=e["at"],
            retrieved_at=e["at"], acquisition="observed", method=e["method"], status=e["status"],
            url=f"https://{e['host']}{e['path']}", request_metadata=req, response_metadata=resp, body=body_of(e))
        out["retrievals"] += 1
        out["attributed" if x else "unattributed"] += 1
        out["outcomes"][outcome] = out["outcomes"].get(outcome, 0) + 1
        doc = conn.execute("SELECT document_sha256 FROM document_retrievals WHERE retrieval_id = ?", (rid,)).fetchone()
        if doc and doc[0]:
            pdfs.add(doc[0])
    for e in log["entries"]:
        if e.get("kind") == "download" and (e.get("body") or {}).get("preserved"):
            if e["body"]["sha256"] in pdfs:
                out["downloads_matched"] += 1
            else:  # bytes no recorded response explains: keep them, content-addressed, and say so
                data = (folder / e["body"]["file"]).read_bytes()
                out.setdefault("unmatched_download_sha256", []).append(
                    store_content(conn, fs, data, "application/pdf" if data[:5] == b"%PDF-" else "application/octet-stream"))
                out["downloads_unmatched"] += 1
    return out
