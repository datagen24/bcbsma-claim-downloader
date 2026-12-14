"""Integrity verification and filesystem/database reconciliation.

Checks, per run:

* every ``raw_responses`` BLOB still hashes to its recorded ``raw_sha256``;
* the archived file exists and hashes to the same value (so SQLite and the
  filesystem agree byte for byte);
* the canonical hash recomputes from the stored bytes;
* every recorded manifest exists and matches its recorded hash;
* no unreferenced files (orphans) or temporary files from interrupted writes
  remain outside ``quarantine/``.

Verification reads only; it never repairs or deletes anything.
"""

import sqlite3
from dataclasses import dataclass, field

from .archive import ArchiveFS, is_quarantined, is_temp_file
from .hashing import canonical_sha256, parse_json, sha256_hex


@dataclass(frozen=True)
class Problem:
    severity: str  # error | warning
    kind: str
    run_id: str | None
    path: str | None
    detail: str


@dataclass
class VerifyReport:
    runs_checked: list[str] = field(default_factory=list)
    responses_checked: int = 0
    files_checked: int = 0
    problems: list[Problem] = field(default_factory=list)

    @property
    def errors(self) -> list[Problem]:
        return [p for p in self.problems if p.severity == "error"]

    @property
    def ok(self) -> bool:
        return not self.errors


def verify_run(conn: sqlite3.Connection, fs: ArchiveFS, run_id: str, report: VerifyReport | None = None) -> VerifyReport:
    report = report or VerifyReport()
    report.runs_checked.append(run_id)
    referenced: set[str] = set()
    rows = conn.execute(
        "SELECT response_id, archive_path, body, raw_sha256, canonical_sha256 FROM raw_responses WHERE run_id = ?",
        (run_id,),
    ).fetchall()
    for r in rows:
        report.responses_checked += 1
        rel = r["archive_path"]
        referenced.add(rel)
        body = bytes(r["body"])
        if sha256_hex(body) != r["raw_sha256"]:
            report.problems.append(Problem("error", "db_body_hash_mismatch", run_id, rel,
                                           f"stored BLOB for response {r['response_id']} no longer matches raw_sha256"))
        if r["canonical_sha256"] is not None:
            try:
                if canonical_sha256(parse_json(body)) != r["canonical_sha256"]:
                    report.problems.append(Problem("error", "canonical_hash_mismatch", run_id, rel,
                                                   "canonical hash does not recompute"))
            except ValueError:
                report.problems.append(Problem("error", "canonical_hash_mismatch", run_id, rel,
                                               "stored body no longer parses as JSON"))
        path = fs.root / rel
        if not path.is_file():
            report.problems.append(Problem("error", "missing_file", run_id, rel, "archived file is missing"))
            continue
        report.files_checked += 1
        data = path.read_bytes()
        if sha256_hex(data) != r["raw_sha256"]:
            report.problems.append(Problem("error", "file_hash_mismatch", run_id, rel,
                                           "archived file does not match recorded raw_sha256"))

    for r in conn.execute("SELECT response_id, archive_path, body, raw_sha256 FROM failed_responses WHERE run_id = ?",
                          (run_id,)):
        report.responses_checked += 1
        rel = r["archive_path"]
        referenced.add(rel)
        if sha256_hex(bytes(r["body"])) != r["raw_sha256"]:
            report.problems.append(Problem("error", "db_body_hash_mismatch", run_id, rel,
                                           f"stored failure body {r['response_id']} no longer matches raw_sha256"))
        path = fs.root / rel
        if not path.is_file():
            report.problems.append(Problem("error", "missing_file", run_id, rel, "archived failure body is missing"))
            continue
        report.files_checked += 1
        if sha256_hex(path.read_bytes()) != r["raw_sha256"]:
            report.problems.append(Problem("error", "file_hash_mismatch", run_id, rel,
                                           "archived failure body does not match recorded raw_sha256"))

    for m in conn.execute("SELECT archive_path, sha256 FROM run_manifests WHERE run_id = ?", (run_id,)):
        rel = m["archive_path"]
        referenced.add(rel)
        path = fs.root / rel
        if not path.is_file():
            report.problems.append(Problem("error", "missing_manifest", run_id, rel, "manifest file is missing"))
        elif sha256_hex(path.read_bytes()) != m["sha256"]:
            report.problems.append(Problem("error", "manifest_hash_mismatch", run_id, rel,
                                           "manifest does not match recorded hash"))

    _verify_visibility(conn, run_id, report)
    verify_documents(conn, fs, report, run_id=run_id)
    verify_authorizations(conn, fs, report, run_id=run_id)
    verify_pharmacy(conn, fs, report, run_id=run_id)

    for rel in fs.list_run_files(run_id):
        if rel in referenced:
            continue
        if is_quarantined(rel):
            report.problems.append(Problem("warning", "quarantined_file", run_id, rel,
                                           "file preserved in quarantine (orphan or interrupted write)"))
        elif is_temp_file(rel):
            report.problems.append(Problem("error", "interrupted_write", run_id, rel,
                                           "temporary file left by an interrupted write"))
        else:
            report.problems.append(Problem("error", "orphan_file", run_id, rel,
                                           "file has no corresponding database record"))
    return report


def _verify_visibility(conn: sqlite3.Connection, run_id: str, report: VerifyReport) -> None:
    """Index snapshot and recheck records must point at this run's own evidence and agree with it."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'index_snapshots'").fetchone() is None:
        return
    run = conn.execute("SELECT scope, index_response_id FROM capture_runs WHERE run_id = ?", (run_id,)).fetchone()
    for s in conn.execute("SELECT * FROM index_snapshots WHERE run_id = ?", (run_id,)):
        if s["response_id"] != run["index_response_id"] or s["scope"] != run["scope"]:
            report.problems.append(Problem("error", "index_snapshot_mismatch", run_id, None,
                                           "index snapshot does not refer to the run's primary index or scope"))
            continue
        n = conn.execute("SELECT COUNT(*), COUNT(DISTINCT claim_number) FROM index_entries WHERE response_id = ?"
                         " AND claim_number IS NOT NULL", (s["response_id"],)).fetchone()
        if n[1] != s["distinct_claim_count"]:
            report.problems.append(Problem("error", "index_snapshot_mismatch", run_id, None,
                                           "index snapshot claim count disagrees with the index entries"))
        from .visibility import _retrospective

        again = _retrospective(conn, conn.execute("SELECT * FROM capture_runs WHERE run_id = ?", (run_id,)).fetchone())
        if again is None or again["completeness"] != s["completeness"] or \
                again["comparability_key"] != s["comparability_key"]:
            report.problems.append(Problem("warning", "index_snapshot_reevaluation_differs", run_id, None,
                                           "re-evaluating the preserved index body gives a different completeness or"
                                           " comparability (evaluator changed, or the record was altered)"))
    for d in conn.execute("SELECT * FROM direct_retrievals WHERE run_id = ?", (run_id,)):
        for col, table in (("response_id", "raw_responses"), ("failed_response_id", "failed_responses")):
            if d[col] is not None and conn.execute(
                    f"SELECT 1 FROM {table} WHERE response_id = ? AND run_id = ? AND claim_number = ?",
                    (d[col], run_id, d["claim_number"])).fetchone() is None:
                report.problems.append(Problem("error", "direct_retrieval_mismatch", run_id, None,
                                               f"recheck {d['retrieval_id']} refers to a {table} row of another run"
                                               " or claim"))
        if (d["outcome"] == "retrieved") != (d["response_id"] is not None and conn.execute(
                "SELECT 1 FROM claim_observations WHERE response_id = ?", (d["response_id"],)).fetchone() is not None):
            report.problems.append(Problem("error", "direct_retrieval_mismatch", run_id, None,
                                           f"recheck {d['retrieval_id']} outcome disagrees with the observations"))
    has9 = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'operator_lookups'").fetchone() is not None
    for d in (conn.execute("SELECT * FROM operator_lookups WHERE run_id = ?", (run_id,)) if has9 else ()):
        for col, table, claim in (("response_id", "raw_responses", d["claim_number"]),
                                  ("failed_response_id", "failed_responses", d["claim_number"]),
                                  ("control_response_id", "raw_responses", None),
                                  ("detail_control_response_id", "raw_responses", d["detail_control_claim_number"])):
            if d[col] is not None and conn.execute(
                    f"SELECT 1 FROM {table} WHERE response_id = ? AND run_id = ? AND claim_number IS ?",
                    (d[col], run_id, claim)).fetchone() is None:
                report.problems.append(Problem("error", "operator_lookup_mismatch", run_id, None,
                                               f"lookup {d['lookup_id']} refers to a {table} row of another run"
                                               " or claim"))
        if (d["outcome"] == "retrieved") != (d["response_id"] is not None and conn.execute(
                "SELECT 1 FROM claim_observations WHERE response_id = ?", (d["response_id"],)).fetchone() is not None):
            report.problems.append(Problem("error", "operator_lookup_mismatch", run_id, None,
                                           f"lookup {d['lookup_id']} outcome disagrees with the observations"))
        if d["outcome"] == "forbidden" and (d["control_response_id"] is None
                                            or d["detail_control_response_id"] is None):
            report.problems.append(Problem("error", "operator_lookup_mismatch", run_id, None,
                                           f"lookup {d['lookup_id']}: a confirmed 403 needs both control responses"))


def _check_content(conn, fs: ArchiveFS, sha: str, report: VerifyReport, run_id: str | None,
                   checked: set[str]) -> bytes | None:
    if sha in checked:
        return None
    checked.add(sha)
    row = conn.execute("SELECT * FROM document_contents WHERE content_sha256 = ?", (sha,)).fetchone()
    if row is None:
        report.problems.append(Problem("error", "document_content_missing", run_id, None,
                                       f"no document_contents row for {sha}"))
        return None
    path = fs.root / row["archive_path"]
    if not path.is_file():
        report.problems.append(Problem("error", "missing_file", run_id, row["archive_path"],
                                       "document file is missing"))
        return None
    report.files_checked += 1
    data = path.read_bytes()
    if len(data) != row["size_bytes"]:
        report.problems.append(Problem("error", "document_size_mismatch", run_id, row["archive_path"],
                                       f"file has {len(data)} bytes, recorded {row['size_bytes']} (truncated or"
                                       " altered)"))
    if sha256_hex(data) != sha:
        report.problems.append(Problem("error", "file_hash_mismatch", run_id, row["archive_path"],
                                       "document file does not match its recorded SHA-256"))
        return None
    return data


def verify_documents(conn: sqlite3.Connection, fs: ArchiveFS, report: VerifyReport,
                     run_id: str | None = None) -> None:
    """Document bytes, listings and retrievals (schema 8). ``run_id`` None checks everything plus orphans.

    Hash consistency only: a matching SHA-256 shows the bytes are those recorded at acquisition, not that BCBSMA
    produced them.
    """
    import json

    from . import documents as docs

    if not docs.has_documents(conn):
        return
    checked: set[str] = set()
    where, params = ("WHERE run_id = ?", (run_id,)) if run_id else ("", ())
    for lst in conn.execute(f"SELECT * FROM document_listings {where}", params):
        report.responses_checked += 1
        if lst["content_sha256"]:
            _check_content(conn, fs, lst["content_sha256"], report, lst["run_id"], checked)
        n = conn.execute("SELECT COUNT(*) FROM document_listing_entries WHERE listing_id = ?",
                         (lst["listing_id"],)).fetchone()[0]
        if lst["entry_count"] is not None and n != lst["entry_count"]:
            report.problems.append(Problem("error", "document_listing_mismatch", lst["run_id"], None,
                                           f"listing {lst['listing_id']} records {lst['entry_count']} entries,"
                                           f" {n} stored"))
    for r in conn.execute(f"SELECT * FROM document_retrievals {where}", params):
        report.responses_checked += 1
        rid = r["run_id"]
        for col in ("request_metadata", "response_metadata"):
            try:
                json.loads(r[col])
            except (TypeError, ValueError):
                report.problems.append(Problem("error", "document_metadata_invalid", rid, None,
                                               f"retrieval {r['retrieval_id']}: {col} is not valid JSON"))
        if r["outcome"] != "network_error" and r["response_sha256"] is None:
            report.problems.append(Problem("error", "document_metadata_invalid", rid, None,
                                           f"retrieval {r['retrieval_id']} has a response but no stored bytes"))
        if r["listing_id"] is not None:
            lst = conn.execute("SELECT scope FROM document_listings WHERE listing_id = ?", (r["listing_id"],)).fetchone()
            listed = conn.execute("SELECT 1 FROM document_listing_entries WHERE listing_id = ? AND claim_number = ?",
                                  (r["listing_id"], r["claim_number"])).fetchone()
            if lst is None or lst["scope"] != r["scope"] or listed is None:
                report.problems.append(Problem("error", "document_association_mismatch", rid, None,
                                               f"retrieval {r['retrieval_id']} is not supported by its listing (wrong"
                                               " scope or claim not listed)"))
        body = _check_content(conn, fs, r["response_sha256"], report, rid, checked) if r["response_sha256"] else None
        if r["document_sha256"]:
            _check_content(conn, fs, r["document_sha256"], report, rid, checked)
            if body is None and r["response_sha256"]:
                p = conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                                 (r["response_sha256"],)).fetchone()
                body = (fs.root / p[0]).read_bytes() if p and (fs.root / p[0]).is_file() else None
            if body is not None:
                d = docs.decode_document_response(body)
                if d.pdf is None or sha256_hex(d.pdf) != r["document_sha256"]:
                    report.problems.append(Problem("error", "document_derivation_mismatch", rid, None,
                                                   f"retrieval {r['retrieval_id']}: the PDF derived from the stored"
                                                   " response does not match the recorded document"))
    if run_id is None:
        known = docs.referenced_paths(conn)
        for row in conn.execute("SELECT content_sha256 FROM document_contents"):
            _check_content(conn, fs, row[0], report, None, checked)
        for rel in docs.list_document_files(fs):
            if rel in known:
                continue
            kind = "interrupted_write" if is_temp_file(rel) else "orphan_file"
            report.problems.append(Problem("error", kind, None, rel, "document file has no database record"))


def verify_authorizations(conn: sqlite3.Connection, fs: ArchiveFS, report: VerifyReport,
                          run_id: str | None = None) -> None:
    """Authorizations listings, their entries and decision-letter retrievals (schema 11). Bytes live in
    document_contents, whose orphan check verify_documents already makes. Hash consistency only."""
    import json

    from . import authorizations as auth
    from .documents import decode_document_response

    if not auth.has_authorizations(conn):
        return
    checked: set[str] = set()
    where, params = ("WHERE run_id = ?", (run_id,)) if run_id else ("", ())
    for lst in conn.execute(f"SELECT * FROM auth_listings {where}", params):
        report.responses_checked += 1
        lid = lst["listing_id"]
        body = _check_content(conn, fs, lst["content_sha256"], report, lst["run_id"], checked) \
            if lst["content_sha256"] else None
        if body is None and lst["content_sha256"]:
            p = conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                             (lst["content_sha256"],)).fetchone()
            body = (fs.root / p[0]).read_bytes() if p and (fs.root / p[0]).is_file() else None
        stored = conn.execute("SELECT * FROM auth_listing_entries WHERE listing_id = ? ORDER BY section, position",
                              (lid,)).fetchall()
        if lst["entry_count"] is not None and len(stored) != lst["entry_count"]:
            report.problems.append(Problem("error", "auth_listing_mismatch", lst["run_id"], None,
                                           f"listing {lid} records {lst['entry_count']} entries, {len(stored)} stored"))
        if body is not None and lst["http_status"] == 200 and lst["parse_error"] is None:
            # The entries must be exactly what the stored body yields.
            try:
                parsed = auth.parse_listing(parse_json(body))
            except ValueError:
                parsed = None
            expect = sorted((e.section, e.position, canonical_sha256(e.raw)) for e in parsed.entries) if parsed else None
            got = sorted((e["section"], e["position"], e["entry_canonical_sha256"]) for e in stored)
            if expect != got:
                report.problems.append(Problem("error", "auth_listing_derivation_mismatch", lst["run_id"], None,
                                               f"listing {lid}: stored entries do not match the stored response"))
    for r in conn.execute(f"SELECT * FROM auth_letter_retrievals {where}", params):
        report.responses_checked += 1
        rid, label = r["run_id"], f"letter retrieval {r['retrieval_id']}"
        for col in ("request_metadata", "response_metadata"):
            try:
                json.loads(r[col])
            except (TypeError, ValueError):
                report.problems.append(Problem("error", "auth_letter_metadata_invalid", rid, None,
                                               f"{label}: {col} is not valid JSON"))
        if r["outcome"] != "network_error" and r["response_sha256"] is None:
            report.problems.append(Problem("error", "auth_letter_metadata_invalid", rid, None,
                                           f"{label} has a response but no stored bytes"))
        if r["listing_id"] is not None:
            lst = conn.execute("SELECT scope FROM auth_listings WHERE listing_id = ?", (r["listing_id"],)).fetchone()
            listed = conn.execute("SELECT 1 FROM auth_listing_entries WHERE listing_id = ? AND medhok_id = ?",
                                  (r["listing_id"], r["medhok_id"])).fetchone()
            if lst is None or lst["scope"] != r["scope"] or listed is None:
                report.problems.append(Problem("error", "auth_letter_association_mismatch", rid, None,
                                               f"{label} is not supported by its listing (wrong scope or medhokId"
                                               " not listed)"))
        body = _check_content(conn, fs, r["response_sha256"], report, rid, checked) if r["response_sha256"] else None
        if r["document_sha256"]:
            _check_content(conn, fs, r["document_sha256"], report, rid, checked)
            if body is None and r["response_sha256"]:
                p = conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                                 (r["response_sha256"],)).fetchone()
                body = (fs.root / p[0]).read_bytes() if p and (fs.root / p[0]).is_file() else None
            if body is not None:
                d = decode_document_response(body, auth.LETTER_FIELD)
                if d.pdf is None or sha256_hex(d.pdf) != r["document_sha256"]:
                    report.problems.append(Problem("error", "auth_letter_derivation_mismatch", rid, None,
                                                   f"{label}: the PDF derived from the stored response does not"
                                                   " match the recorded letter"))


def verify_pharmacy(conn: sqlite3.Connection, fs: ArchiveFS, report: VerifyReport, run_id: str | None = None) -> None:
    """Pharmacy letter lists and documents (schema 12): bytes, outcomes, and that no stored URL carries a query (a
    signed URL's query is a credential and must never be kept). Hash consistency only."""
    from .pharmacy import has_pharmacy

    if not has_pharmacy(conn):
        return
    checked: set[str] = set()
    where, params = ("WHERE run_id = ?", (run_id,)) if run_id else ("", ())
    for lst in conn.execute(f"SELECT * FROM auth_rx_document_lists {where}", params):
        report.responses_checked += 1
        if lst["content_sha256"]:
            _check_content(conn, fs, lst["content_sha256"], report, lst["run_id"], checked)
        if "?" in (lst["url"] or ""):
            report.problems.append(Problem("error", "pharmacy_url_has_query", lst["run_id"], None,
                                           f"documents list {lst['list_id']}: stored URL carries a query"))
    for r in conn.execute(f"SELECT * FROM auth_rx_document_retrievals {where}", params):
        report.responses_checked += 1
        rid, label = r["run_id"], f"pharmacy letter {r['retrieval_id']}"
        if "?" in (r["url"] or ""):
            report.problems.append(Problem("error", "pharmacy_url_has_query", rid, None,
                                           f"{label}: stored URL carries a query (a signed URL must not be kept)"))
        if r["response_sha256"]:
            data = _check_content(conn, fs, r["response_sha256"], report, rid, checked)
            if data is not None and r["listed_size"] is not None and r["size_matches_listed"] is not None \
                    and int(len(data) == r["listed_size"]) != r["size_matches_listed"]:
                report.problems.append(Problem("error", "pharmacy_size_mismatch", rid, None,
                                               f"{label}: recorded size check disagrees with the stored bytes"))
        if r["outcome"] == "stored" and r["document_sha256"] != r["response_sha256"]:
            report.problems.append(Problem("error", "pharmacy_document_mismatch", rid, None,
                                           f"{label}: a stored letter must be the bytes received"))
        if conn.execute("SELECT 1 FROM auth_rx_document_lists WHERE list_id = ? AND scope = ? AND"
                        " authorization_number = ?", (r["list_id"], r["scope"], r["authorization_number"])
                        ).fetchone() is None:
            report.problems.append(Problem("error", "pharmacy_association_mismatch", rid, None,
                                           f"{label}: not supported by its documents list (scope or authorization)"))


def verify_all(conn: sqlite3.Connection, fs: ArchiveFS) -> VerifyReport:
    report = VerifyReport()
    db_runs = [r[0] for r in conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at")]
    for run_id in db_runs:
        verify_run(conn, fs, run_id, report)
    verify_documents(conn, fs, report)
    verify_authorizations(conn, fs, report)
    verify_pharmacy(conn, fs, report)
    for run_id in sorted(set(fs.list_run_ids()) - set(db_runs)):
        report.problems.append(Problem("error", "orphan_capture_dir", run_id, fs.run_dir_rel(run_id),
                                       "capture directory has no capture_runs record"))
    return report


def unreferenced_files(conn: sqlite3.Connection, fs: ArchiveFS, run_id: str) -> list[str]:
    """Orphans and temp files outside quarantine, for resume-time recovery."""
    refs = {r[0] for r in conn.execute("SELECT archive_path FROM raw_responses WHERE run_id = ?", (run_id,))}
    refs |= {r[0] for r in conn.execute("SELECT archive_path FROM run_manifests WHERE run_id = ?", (run_id,))}
    refs |= {r[0] for r in conn.execute("SELECT archive_path FROM failed_responses WHERE run_id = ?", (run_id,))}
    return [rel for rel in fs.list_run_files(run_id) if rel not in refs and not is_quarantined(rel)]
