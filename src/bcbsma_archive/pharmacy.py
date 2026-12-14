"""Pharmacy prior-authorization letters (schema 12).

What the portal does (observed 2026-12-14): a medication's
"View Progress" on the Authorizations & Referrals page requests

    GET …/digital/user-claims/v1/my-prior-auth-rx-docs?priorAuthNumber=<n>&member-suffix=<s>

with the usual portal headers, and gets ``{"PriorAuthDocumentsList": [{name, title, size, url, urlExpiryTs}, ...]}``.
Each ``url`` is a signed, expiring Google Cloud Storage URL. Opening a document fetches it with **no** portal
credentials (no Authorization or X-Client headers were sent); the bytes are the PDF, and their length equalled the
listed ``size``.

So the collector:

* requests the list through the portal session, only for pharmacy authorizations the listing marks
  ``docAvailable`` (``priorAuthNumber`` = the listing's ``authorizationNumber``, as the page's code passes it);
* fetches each listed URL with a bare request (:func:`fetch_signed`): no portal token, cookie or client header, no
  redirects followed;
* never stores or logs a signed URL: it is a temporary credential. URL columns keep scheme, host and path; the query
  keys alone are kept in metadata. The list response stored as evidence does contain the signed URLs as delivered;
  they expire (``urlExpiryTs``).

Letters are requested on every run, like medical letters: identical bytes are recorded, not stored again; a changed
PDF is kept beside the earlier one. Each fetch logs received and prior hashes (``pharmacy_letter_retrieved``).
Identity: a document is matched across runs by the portal's ``title`` within its authorization (portal-given, not a
documented identifier); content identity is the PDF's SHA-256.
"""

import json
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .archive import ArchiveFS
from .documents import new_id, store_content
from .hashing import parse_json

LIST_KEY = "PriorAuthDocumentsList"
RESPONSE_HEADER_KEEP = ("content-type", "content-length", "etag", "last-modified", "x-goog-generation",
                        "x-goog-hash", "x-goog-stored-content-length", "date")


def has_pharmacy(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'auth_rx_document_lists'"
                        ).fetchone() is not None


def safe_url(url: str) -> str:
    """scheme://host/path: never the query (a signed URL's query is its credential)."""
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def query_keys(url: str) -> list[str]:
    return sorted({k for k, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)})


def list_url(base: str, authorization_number: str, member_suffix: str | None) -> str:
    params = {"priorAuthNumber": authorization_number}
    if member_suffix is not None:
        params["member-suffix"] = member_suffix
    return f"{base}?{urlencode(params)}"


def targets(parsed) -> list:
    """Pharmacy authorizations the listing marks docAvailable, one per authorization number."""
    seen: set[str] = set()
    out = []
    for e in parsed.entries:
        raw = e.raw if isinstance(e.raw, dict) else {}
        if (e.section != "pharmacy_authorization" or e.authorization_number is None or raw.get("docAvailable")
                is not True or e.authorization_number in seen):
            continue
        seen.add(e.authorization_number)
        out.append(e)
    return out


@dataclass(frozen=True)
class ListedDocument:
    position: int
    name: str | None
    title: str | None
    size: int | None
    url: str | None
    expiry: str | None


def parse_list(doc: Any) -> list[ListedDocument]:
    items = doc.get(LIST_KEY) if isinstance(doc, dict) else None
    if not isinstance(items, list):
        raise ValueError(f"no {LIST_KEY} array")
    out = []
    for i, x in enumerate(items):
        x = x if isinstance(x, dict) else {}
        size = x.get("size")
        try:
            size = int(size) if size is not None and not isinstance(size, bool) else None
        except (TypeError, ValueError):
            size = None
        url = x.get("url") if isinstance(x.get("url"), str) and x.get("url") else None
        out.append(ListedDocument(i, x.get("name") if isinstance(x.get("name"), str) else None,
                                  x.get("title") if isinstance(x.get("title"), str) else None, size, url,
                                  x.get("urlExpiryTs") if isinstance(x.get("urlExpiryTs"), str) else None))
    return out


def record_list(conn: sqlite3.Connection, fs: ArchiveFS, *, scope: str, run_id: str | None, segment_id: str | None,
                discovery_session: str | None, listing_id: str | None, authorization_number: str,
                member_suffix: str | None, requested_at: str, retrieved_at: str | None, acquisition: str,
                status: int | None, url: str, request_metadata: dict, response_metadata: dict, body: bytes | None,
                error: str | None = None) -> tuple[str, list[ListedDocument]]:
    sha = store_content(conn, fs, body, "application/json") if body is not None else None
    docs: list[ListedDocument] = []
    parse_error = None
    if body is not None and status == 200:
        try:
            docs = parse_list(parse_json(body))
        except ValueError as exc:
            parse_error = str(exc)[:300]
    list_id = new_id()
    conn.execute(
        "INSERT INTO auth_rx_document_lists(list_id, run_id, segment_id, discovery_session, scope, listing_id,"
        " authorization_number, member_suffix, requested_at, retrieved_at, acquisition, http_status, url,"
        " request_metadata, response_metadata, content_sha256, parse_error, document_count, error)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (list_id, run_id, segment_id, discovery_session, scope, listing_id, authorization_number, member_suffix,
         requested_at, retrieved_at, acquisition, status, safe_url(url), json.dumps(request_metadata, sort_keys=True),
         json.dumps(response_metadata, sort_keys=True), sha, parse_error,
         len(docs) if status == 200 and parse_error is None else None, error[:500] if error else None))
    return list_id, docs


class SignedFetchError(RuntimeError):
    """A bare fetch failed. The message never contains the signed URL."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def fetch_signed(url: str, timeout: float = 120.0) -> tuple[int, dict[str, str], bytes]:
    """GET a signed storage URL with no portal credentials: no Authorization, cookie or X-Client header, no
    redirect followed. Returns (status, headers, body); a non-2xx status is returned, not raised."""
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "bcbsma-claims-archive"})
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, body
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None)
        msg = f"{type(exc).__name__}: {type(reason).__name__}" if reason is not None else type(exc).__name__
        raise SignedFetchError(msg) from None


def previous_document(conn: sqlite3.Connection, scope: str, authorization_number: str, title: str | None
                      ) -> str | None:
    row = conn.execute(
        "SELECT document_sha256 FROM auth_rx_document_retrievals WHERE scope = ? AND authorization_number = ?"
        " AND doc_title IS ? AND outcome = 'stored' ORDER BY requested_at DESC, rowid DESC LIMIT 1",
        (scope, authorization_number, title)).fetchone()
    return row[0] if row else None


def record_document(conn: sqlite3.Connection, fs: ArchiveFS, *, list_id: str, scope: str, run_id: str | None,
                    discovery_session: str | None, authorization_number: str, doc: ListedDocument,
                    requested_at: str, retrieved_at: str | None, acquisition: str, status: int | None,
                    headers: dict | None, body: bytes | None, error: str | None = None) -> tuple[str, str, str | None]:
    """Preserve one fetched document. Returns (retrieval_id, outcome, content_relation)."""
    response_sha = document_sha = relation = None
    size_ok = None
    if doc.url is None:
        outcome = "no_url"
    elif body is None:
        outcome = "network_error"
    else:
        ctype = str((headers or {}).get("content-type", "")).lower()
        is_pdf = body[:5] == b"%PDF-"
        response_sha = store_content(conn, fs, body, "application/pdf" if is_pdf else
                                     ("application/json" if "json" in ctype else "application/octet-stream"))
        size_ok = None if doc.size is None else int(len(body) == doc.size)
        if status != 200:
            outcome, error = "http_error", error or f"HTTP {status}"
        elif not is_pdf:
            outcome = "not_pdf"
        elif b"%%EOF" not in body[-2048:]:
            outcome = "pdf_incomplete"
        elif size_ok == 0:
            outcome, error = "size_mismatch", f"received {len(body)} bytes, list says {doc.size}"
        else:
            outcome, document_sha = "stored", response_sha
    prev = previous_document(conn, scope, authorization_number, doc.title)
    if document_sha is not None:
        relation = ("first" if prev is None else "identical_to_previous" if prev == document_sha
                    else "differs_from_previous")
    meta = {"headers": {k: v for k, v in (headers or {}).items() if k in RESPONSE_HEADER_KEEP},
            "body_bytes": len(body) if body is not None else None, "query_keys": query_keys(doc.url or ""),
            "credentials_sent": False}
    retrieval_id = new_id()
    conn.execute(
        "INSERT INTO auth_rx_document_retrievals(retrieval_id, list_id, run_id, discovery_session, scope,"
        " authorization_number, position, doc_name, doc_title, listed_size, url_expiry, requested_at, retrieved_at,"
        " acquisition, http_status, url, response_metadata, response_sha256, document_sha256, size_matches_listed,"
        " outcome, content_relation, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (retrieval_id, list_id, run_id, discovery_session, scope, authorization_number, doc.position, doc.name,
         doc.title, doc.size, doc.expiry, requested_at, retrieved_at, acquisition, status,
         safe_url(doc.url) if doc.url else "", json.dumps(meta, sort_keys=True), response_sha, document_sha, size_ok,
         outcome, relation, error[:500] if error else None))
    from .authorizations import log_hashes

    log_hashes(conn, "pharmacy_letter_retrieved", run_id, retrieval_id=retrieval_id, outcome=outcome,
               http_status=status, response_sha256=response_sha, document_sha256=document_sha,
               previous_document_sha256=prev, content_relation=relation, listed_size=doc.size,
               size_matches_listed=size_ok, discovery_session=discovery_session)
    return retrieval_id, outcome, relation


def hash_summary(conn: sqlite3.Connection, retrieval_id: str) -> str:
    from .authorizations import hash_summary as _hs

    return _hs(conn, retrieval_id, "pharmacy_letter_retrieved")
