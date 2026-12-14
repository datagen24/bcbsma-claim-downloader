"""EOB/SHP document acquisition, storage, identity and verification (schema 8). Synthetic data only.

Shapes follow the observed portal traffic (2026-11-12): a my-eobs JSON array and a v3 eob-document JSON wrapper
around a base64 PDF, addressed by X-ClaimNumber.
"""

import base64
import json
import os
import random

import synthetic as syn
from fakes import FakePortal, Reply, factory

from bcbsma_archive import reports
from bcbsma_archive.collector import Collector
from bcbsma_archive.config import load_settings
from bcbsma_archive.documents import decode_document_response, ingest_discovery
from bcbsma_archive.hashing import sha256_hex
from bcbsma_archive.verify import verify_all, verify_run

A, B, C = "100260101000100", "100260102000200", "100260103000300"


def pdf(tag: str) -> bytes:
    return b"%PDF-1.7\n% synthetic " + tag.encode() + b"\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def wrap(data: bytes) -> bytes:
    return json.dumps({"eobDocument": base64.b64encode(data).decode()}).encode()


def listing(*rows) -> bytes:
    return json.dumps([{"servicingPlanCode": "000", "healthcareCardID": "0000000000000", "eobDataIdentifier": doc,
                        "eobStatementDate": "2026-02-01", "eobTotalCharge": 10.0, "activationPlanCode": "000",
                        "claimID": claim, "patientName": "JORDAN SAMPLE", "providerName": "EXAMPLE CLINIC",
                        "totalChargeAmount": 10.0, "serviceFromDate": dos, "serviceToDate": dos,
                        "operationOutcome": None} for claim, doc, dos in rows]).encode()


def portal(claims, rows, docs):
    p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in claims])),
                   {c: syn.dumps(syn.detail(c)) for c in (A, B, C)})
    p.eob_listing = listing(*rows)
    p.documents = dict(docs)
    return p


def settings_(archive_root, **kw):
    return load_settings(archive_root, {"request_interval_seconds": 1.0, "request_jitter_seconds": 0.0, **kw})


def run(conn, fs, s, p):
    return Collector(conn, fs, s, factory(p), rng=random.Random(1), acquire_documents=True).capture()


def retrievals(conn):
    return conn.execute("SELECT * FROM document_retrievals ORDER BY requested_at, rowid").fetchall()


def test_shp_listing_and_documents_acquired_and_verified(conn, fs, settings):
    p = portal([A, B], [(A, "900000001", "2026-01-02"), (B, "900000002", "2025-12-01")], {A: wrap(pdf("a")),
                                                                                          B: wrap(pdf("b"))})
    res = run(conn, fs, settings, p)
    assert res.status == "complete"
    # Only listed claims, oldest service date first, with the observed request shape.
    assert [r for r in p.requests if r[0] == "eob-document"] == [("eob-document", B), ("eob-document", A)]
    rows = retrievals(conn)
    assert [r["outcome"] for r in rows] == ["stored", "stored"]
    assert {r["category"] for r in rows} == {"SHP"} and "EOB" in rows[0]["portal_naming"]
    r = rows[1]
    assert r["claim_number"] == A and r["portal_document_id"] == "900000001" and r["content_relation"] == "first"
    c = conn.execute("SELECT * FROM document_contents WHERE content_sha256 = ?", (r["document_sha256"],)).fetchone()
    assert c["media_type"] == "application/pdf" and c["pdf_header"] and c["pdf_eof_marker"]
    assert (fs.root / c["archive_path"]).read_bytes() == pdf("a") and r["document_sha256"] == sha256_hex(pdf("a"))
    # The original response (JSON wrapper) is preserved too, and the PDF re-derives from it.
    w = conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                     (r["response_sha256"],)).fetchone()[0]
    assert (fs.root / w).read_bytes() == wrap(pdf("a"))
    meta = json.loads(r["request_metadata"])
    assert meta["headers"]["x-claimnumber"] == A and "authorization" not in meta["headers"]
    assert verify_run(conn, fs, res.run_id).ok and verify_all(conn, fs).ok
    lst = conn.execute("SELECT * FROM document_listings").fetchone()
    assert lst["completeness"] == "complete" and lst["entry_count"] == 2


def test_repeat_retrieval_of_identical_bytes_is_not_copied_again(conn, fs, archive_root):
    s = settings_(archive_root, document_refetch_days=0)
    for _ in range(2):
        run(conn, fs, s, portal([A], [(A, "900000001", "2026-01-02")], {A: wrap(pdf("a"))}))
    rows = retrievals(conn)
    assert [r["content_relation"] for r in rows] == ["first", "identical_to_previous"]
    assert rows[0]["run_id"] != rows[1]["run_id"]  # each retrieval attributable to its own run
    assert conn.execute("SELECT COUNT(*) FROM document_contents WHERE media_type = 'application/pdf'").fetchone()[0] == 1


def test_changed_pdf_with_same_document_id_keeps_both(conn, fs, archive_root):
    s = settings_(archive_root, document_refetch_days=0)
    run(conn, fs, s, portal([A], [(A, "900000001", "2026-01-02")], {A: wrap(pdf("v1"))}))
    run(conn, fs, s, portal([A], [(A, "900000001", "2026-01-02")], {A: wrap(pdf("v2"))}))
    rows = retrievals(conn)
    assert [r["content_relation"] for r in rows] == ["first", "differs_from_previous"]
    assert rows[0]["portal_document_id"] == rows[1]["portal_document_id"]
    for r, tag in zip(rows, ("v1", "v2")):
        path = conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                            (r["document_sha256"],)).fetchone()[0]
        assert (fs.root / path).read_bytes() == pdf(tag)


def test_refetch_window_skips_recent_documents(conn, fs, settings):
    run(conn, fs, settings, portal([A], [(A, "900000001", "2026-01-02")], {A: wrap(pdf("a"))}))
    p = portal([A], [(A, "900000001", "2026-01-02")], {A: wrap(pdf("a"))})
    run(conn, fs, settings, p)
    assert ("eob-document", A) not in p.requests
    assert conn.execute("SELECT COUNT(*) FROM document_listings").fetchone()[0] == 2  # listing still recorded


def test_identical_bytes_for_two_claims_keep_separate_associations(conn, fs, settings):
    shared = wrap(pdf("shared"))
    run(conn, fs, settings, portal([A, B], [(A, "900000009", "2026-01-02"), (B, "900000009", "2026-01-02")],
                                   {A: shared, B: shared}))
    rows = retrievals(conn)
    assert {r["claim_number"] for r in rows} == {A, B} and len({r["document_sha256"] for r in rows}) == 1
    assoc = conn.execute("SELECT claim_number, basis FROM document_claim_associations ORDER BY 1, 2").fetchall()
    assert [tuple(a) for a in assoc] == [(A, "listing_entry"), (A, "retrieved_by_claim_number"),
                                         (B, "listing_entry"), (B, "retrieved_by_claim_number")]
    assert conn.execute("SELECT COUNT(*) FROM document_contents WHERE media_type = 'application/pdf'").fetchone()[0] == 1


def test_missing_document_http_errors_and_redirect_are_preserved_not_followed(conn, fs, settings):
    p = portal([A, B, C], [(A, "1", "2026-01-01"), (B, "2", "2026-01-02"), (C, "3", "2026-01-03")], {})
    p.script_doc(B, Reply(status=500, body=b"<html>error</html>", headers={"content-type": "text/html"}))
    p.script_doc(C, Reply(status=302, body=b"", headers={"location": "https://elsewhere.example/x"}))
    run(conn, fs, settings, p)
    rows = {r["claim_number"]: r for r in retrievals(conn)}
    assert rows[A]["outcome"] == "http_error" and rows[A]["http_status"] == 404 and rows[A]["response_sha256"]
    assert rows[B]["http_status"] == 500 and rows[C]["http_status"] == 302 and rows[C]["outcome"] == "http_error"
    assert all(r["document_sha256"] is None for r in rows.values())
    assert sum(1 for r in p.requests if r[0] == "eob-document") == 3  # 3 failures in a row then stop; no retries


def test_malformed_and_interrupted_responses_are_classified_and_kept(conn, fs, settings):
    truncated = wrap(pdf("t"))[:-30]
    bad_pdf = wrap(b"%PDF-1.7\nno trailer")
    p = portal([A, B, C], [(A, "1", "2026-01-01"), (B, "2", "2026-01-02"), (C, "3", "2026-01-03")],
               {A: truncated, B: json.dumps({"eobDocument": "@@not base64@@"}).encode(), C: bad_pdf})
    run(conn, fs, settings, p)
    rows = {r["claim_number"]: r for r in retrievals(conn)}
    assert rows[A]["outcome"] == "invalid_json" and rows[B]["outcome"] == "invalid_base64"
    assert rows[C]["outcome"] == "pdf_incomplete"
    for r in rows.values():  # the original bytes are always kept
        path = conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                            (r["response_sha256"],)).fetchone()[0]
        assert (fs.root / path).is_file()
    assert decode_document_response(b'{"other": 1}').outcome == "no_document"
    assert decode_document_response(wrap(b"GIF89a")).outcome == "not_pdf"


def test_network_error_during_document_request(conn, fs, settings):
    p = portal([A], [(A, "1", "2026-01-01")], {})
    p.script_doc(A, Reply(error="net::ERR_CONNECTION_RESET Authorization: " + "Bearer secret.token.value"))
    run(conn, fs, settings, p)
    r = retrievals(conn)[0]
    assert r["outcome"] == "network_error" and r["response_sha256"] is None and "secret.token" not in r["error"]


def test_listing_drives_requests_including_claims_gone_from_the_index(conn, fs, settings):
    run(conn, fs, settings, portal([A, B], [(B, "2", "2026-01-02")], {B: wrap(pdf("b"))}))
    # A leaves the index but the SHP listing still names it: its document is acquired; history untouched.
    p = portal([B], [(A, "1", "2025-01-01"), (B, "2", "2026-01-02")], {A: wrap(pdf("a")), B: wrap(pdf("b"))})
    run(conn, fs, settings, p)
    assert ("eob-document", A) in p.requests and ("claim-details", A) not in p.requests
    from bcbsma_archive.visibility import scope_visibility

    v = {x.claim_number: x for x in scope_visibility(conn, "default")}[A]
    assert v.index_state == "not_observed_in_index"
    assert any(r["claim_number"] == A and r["outcome"] == "stored" for r in retrievals(conn))
    assert conn.execute("SELECT COUNT(*) FROM claim_observations WHERE claim_number = ?", (A,)).fetchone()[0] == 1


def test_unlisted_claims_are_never_requested(conn, fs, settings):
    p = portal([A, B], [(A, "1", "2026-01-01")], {A: wrap(pdf("a")), B: wrap(pdf("b"))})
    run(conn, fs, settings, p)
    assert ("eob-document", B) not in p.requests


def test_listing_401_stops_without_document_requests(conn, fs, settings):
    p = portal([A], [(A, "1", "2026-01-01")], {A: wrap(pdf("a"))})
    p.scripted["__eobs__"].append(Reply(status=401, body=b"{}"))
    res = run(conn, fs, settings, p)
    assert res.status == "complete"  # documents never change the claims result
    assert not [r for r in p.requests if r[0] == "eob-document"]
    assert conn.execute("SELECT completeness FROM document_listings").fetchone()[0] == "incomplete"


def test_verify_detects_modified_truncated_missing_and_orphan_documents(conn, fs, settings):
    run(conn, fs, settings, portal([A, B], [(A, "1", "2026-01-01"), (B, "2", "2026-01-02")],
                                   {A: wrap(pdf("a")), B: wrap(pdf("b"))}))
    ra, rb = sorted(retrievals(conn), key=lambda r: r["claim_number"])
    pa = fs.root / conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                                (ra["document_sha256"],)).fetchone()[0]
    pb = fs.root / conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                                (rb["document_sha256"],)).fetchone()[0]
    os.chmod(pa, 0o600)
    pa.write_bytes(pa.read_bytes()[:-10])  # truncated
    os.chmod(pb, 0o600)
    pb.unlink()  # missing
    orphan = fs.root / "documents" / "zz" / "stray.pdf"
    orphan.parent.mkdir(parents=True)
    orphan.write_bytes(b"x")
    kinds = {(p.kind, p.path) for p in verify_all(conn, fs).problems}
    assert any(k == "document_size_mismatch" for k, _ in kinds) and any(k == "file_hash_mismatch" for k, _ in kinds)
    assert any(k == "missing_file" for k, _ in kinds)
    assert ("orphan_file", "documents/zz/stray.pdf") in kinds


def test_verify_detects_bad_metadata_and_wrong_scope_association(conn, fs, settings):
    res = run(conn, fs, settings, portal([A], [(A, "1", "2026-01-01")], {A: wrap(pdf("a"))}))
    conn.execute("DROP TRIGGER document_retrievals_no_update")
    conn.execute("UPDATE document_retrievals SET request_metadata = 'not json', scope = 'other'")
    kinds = {p.kind for p in verify_run(conn, fs, res.run_id).problems}
    assert {"document_metadata_invalid", "document_association_mismatch"} <= kinds


def test_verify_detects_pdf_not_derivable_from_response(conn, fs, settings):
    res = run(conn, fs, settings, portal([A, B], [(A, "1", "2026-01-01"), (B, "2", "2026-01-02")],
                                         {A: wrap(pdf("a")), B: wrap(pdf("b"))}))
    conn.execute("DROP TRIGGER document_retrievals_no_update")
    conn.execute("UPDATE document_retrievals SET document_sha256 = (SELECT document_sha256 FROM document_retrievals"
                 " WHERE claim_number = ?) WHERE claim_number = ?", (B, A))
    assert "document_derivation_mismatch" in {p.kind for p in verify_run(conn, fs, res.run_id).problems}


def test_manifest_snapshot_backup_carry_documents(conn, fs, settings, tmp_path):
    from bcbsma_archive.backup import backup_database, verify_backup
    from bcbsma_archive.snapshot import verify_snapshot, write_snapshot

    res = run(conn, fs, settings, portal([A], [(A, "1", "2026-01-01")], {A: wrap(pdf("a"))}))
    m = json.loads(fs.read(conn.execute("SELECT archive_path FROM run_manifests WHERE run_id = ?",
                                        (res.run_id,)).fetchone()[0]))
    assert [r["outcome"] for r in m["documents"]["retrievals"]] == ["stored"]
    folder = write_snapshot(conn, fs, tmp_path / "snaps", res.run_id)
    assert verify_snapshot(folder) == []
    sm = json.loads((folder / "SNAPSHOT_MANIFEST.json").read_text())
    doc_paths = [f["path"] for f in sm["files"] if f["path"].startswith("documents/")]
    assert len(doc_paths) == 4  # SHP listing, response wrapper, PDF, authorizations listing response
    assert any((folder / p).read_bytes() == pdf("a") for p in doc_paths)
    b = backup_database(conn, tmp_path / "backups", "test")
    assert verify_backup(b.path) == []
    import sqlite3

    c2 = sqlite3.connect(b.path)
    assert c2.execute("SELECT COUNT(*) FROM document_retrievals").fetchone()[0] == 1
    assert c2.execute("SELECT COUNT(*) FROM index_snapshots").fetchone()[0] == 1
    c2.close()


def test_report_documents(conn, fs, settings):
    run(conn, fs, settings, portal([A], [(A, "1", "2026-01-01")], {A: wrap(pdf("a"))}))
    rows = reports.documents(conn)
    assert rows[0]["claim_number"] == A and rows[0]["last_outcome"] == "stored"
    assert rows[0]["listed_in_latest_listing"] is True


# --- ingesting discovery sessions ---------------------------------------------------------


def _discovery_folder(tmp_path, claim=A, with_download=True):
    folder = tmp_path / "discovery" / "20260101T000000Z"
    (folder / "bodies").mkdir(parents=True)
    lst, doc = listing((claim, "900000001", "2026-01-01")), wrap(pdf("observed"))
    (folder / "bodies/0001-a.json").write_bytes(lst)
    (folder / "bodies/0002-b.json").write_bytes(doc)
    (folder / "bodies/0003-c.pdf").write_bytes(pdf("observed"))

    def resp(seq, path, body_file, data, hashes):
        return {"seq": seq, "kind": "response", "at": "2026-01-01T00:00:0%d+00:00" % seq, "method": "GET",
                "resource_type": "xhr", "host": "digitalapi.example", "path": path, "query_keys": [], "status": 200,
                "request_header_names": ["authorization", "x-claimnumber"], "request_identifier_hashes": hashes,
                "response_headers": {"content-type": "application/json"},
                "body": {"preserved": True, "file": body_file, "sha256": sha256_hex(data), "size_bytes": len(data)}}

    entries = [resp(1, "/digital/user-claims/v1/my-eobs", "bodies/0001-a.json", lst, {}),
               resp(2, "/digital/user-claims/v3/eob-document", "bodies/0002-b.json", doc,
                    {"x-claimnumber": sha256_hex(A.encode())[:16]})]
    if with_download:
        entries.append({"seq": 3, "kind": "download", "body": {"preserved": True, "file": "bodies/0003-c.pdf",
                                                               "sha256": sha256_hex(pdf("observed"))}})
    (folder / "network-log.json").write_text(json.dumps({"entries": entries}))
    files = sorted(p for p in folder.rglob("*") if p.is_file())
    (folder / "DISCOVERY_MANIFEST.json").write_text(json.dumps({"files": [
        {"path": p.relative_to(folder).as_posix(), "sha256": sha256_hex(p.read_bytes()),
         "size_bytes": p.stat().st_size} for p in files]}))
    return folder


def test_ingest_discovery_attributes_by_hash_and_matches_download(conn, fs, tmp_path):
    folder = _discovery_folder(tmp_path)
    out = ingest_discovery(conn, fs, folder, "default")
    assert out["listings"] == 1 and out["attributed"] == 1 and out["downloads_matched"] == 1
    r = retrievals(conn)[0]
    assert r["acquisition"] == "observed" and r["run_id"] is None and r["discovery_session"] == folder.name
    assert r["claim_number"] == A and r["claim_number_basis"].startswith("observed_request_header_hash")
    assert r["document_sha256"] == sha256_hex(pdf("observed"))
    assert verify_all(conn, fs).ok
    import pytest

    from bcbsma_archive.documents import IngestError

    with pytest.raises(IngestError, match="already ingested"):
        ingest_discovery(conn, fs, folder, "default")


def test_ingest_discovery_refuses_altered_files_and_leaves_unmatched_unattributed(conn, fs, tmp_path):
    import pytest

    from bcbsma_archive.documents import IngestError

    folder = _discovery_folder(tmp_path, claim=B)  # the request hash (A) matches no listed claim
    out = ingest_discovery(conn, fs, folder, "default")
    assert out["unattributed"] == 1 and retrievals(conn)[0]["claim_number"] is None
    other = _discovery_folder(tmp_path / "x")
    (other / "bodies/0002-b.json").write_bytes(b"{}")
    with pytest.raises(IngestError, match="does not match"):
        ingest_discovery(conn, fs, other, "default")


def test_cli_refetch_override_reaches_settings(archive_root):
    from bcbsma_archive.cli import _settings, build_parser

    args = build_parser().parse_args(["--archive", str(archive_root), "capture", "--documents",
                                      "--document-refetch-days", "0"])
    assert _settings(args).document_refetch_days == 0


def test_snapshots_copy_each_document_once_and_reference_it_by_hash(conn, fs, archive_root, tmp_path):
    import shutil

    from bcbsma_archive.snapshot import verify_snapshot, write_snapshot

    s = settings_(archive_root, document_refetch_days=0)
    snaps = tmp_path / "snaps"
    r1 = run(conn, fs, s, portal([A], [(A, "1", "2026-01-01")], {A: wrap(pdf("a"))}))
    first = write_snapshot(conn, fs, snaps, r1.run_id)
    r2 = run(conn, fs, s, portal([A], [(A, "1", "2026-01-01")], {A: wrap(pdf("a"))}))
    second = write_snapshot(conn, fs, snaps, r2.run_id)
    m1 = json.loads((first / "SNAPSHOT_MANIFEST.json").read_text())
    m2 = json.loads((second / "SNAPSHOT_MANIFEST.json").read_text())
    assert len([f for f in m1["files"] if f["path"].startswith("documents/")]) == 4 and m1["document_references"] == []
    # Unchanged bytes are not copied again; the second snapshot names the folder that holds them.
    assert not (second / "documents").exists()
    assert len(m2["document_references"]) == 4 and {r["snapshot"] for r in m2["document_references"]} == {first.name}
    assert "referenced by SHA-256" in (second / "SNAPSHOT_STATUS.txt").read_text()
    assert verify_snapshot(second) == []
    # Changed content has a new hash: it is copied into the next snapshot; the old bytes stay referenced.
    r3 = run(conn, fs, s, portal([A], [(A, "1", "2026-01-01")], {A: wrap(pdf("a-v2"))}))
    third = write_snapshot(conn, fs, snaps, r3.run_id)
    m3 = json.loads((third / "SNAPSHOT_MANIFEST.json").read_text())
    copied = {f["sha256"] for f in m3["files"] if f["path"].startswith("documents/")}
    assert sha256_hex(pdf("a-v2")) in copied and sha256_hex(pdf("a")) in {r["sha256"] for r in m3["document_references"]}
    assert verify_snapshot(third) == []
    # The reference breaks visibly if the holding file changes or disappears, or the folder is moved alone.
    ref = m2["document_references"][0]
    held = first / ref["path"]
    os.chmod(held, 0o600)
    os.chmod(held.parent, 0o700)
    held.write_bytes(b"tampered")
    assert any("referenced document changed" in p for p in verify_snapshot(second))
    held.unlink()
    assert any("referenced document missing" in p for p in verify_snapshot(second))
    alone = tmp_path / "elsewhere" / second.name
    shutil.copytree(second, alone)
    assert any("referenced document missing" in p for p in verify_snapshot(alone))


def test_snapshot_missing_a_document_entirely_fails(conn, fs, settings, tmp_path):
    from bcbsma_archive.snapshot import verify_snapshot, write_snapshot

    res = run(conn, fs, settings, portal([A], [(A, "1", "2026-01-01")], {A: wrap(pdf("a"))}))
    folder = write_snapshot(conn, fs, tmp_path / "snaps", res.run_id)
    mpath = folder / "SNAPSHOT_MANIFEST.json"
    m = json.loads(mpath.read_text())
    dropped = next(f for f in m["files"] if f["path"].endswith(".pdf"))
    m["files"].remove(dropped)
    for p in (mpath, folder / dropped["path"]):
        os.chmod(p, 0o600)
    os.chmod((folder / dropped["path"]).parent, 0o700)
    (folder / dropped["path"]).unlink()
    mpath.write_text(json.dumps(m))
    assert any("neither included nor referenced" in p for p in verify_snapshot(folder))


def test_each_document_retrieval_logs_received_and_prior_hashes(conn, fs, archive_root):
    s = settings_(archive_root, document_refetch_days=0)
    for v in ("a", "a2"):
        run(conn, fs, s, portal([A], [(A, "1", "2026-01-01")], {A: wrap(pdf(v))}))
    ev = [json.loads(r[0]) for r in conn.execute(
        "SELECT detail FROM audit_events WHERE event_type = 'document_retrieved' ORDER BY event_id")]
    assert [(e["document_sha256"], e["previous_document_sha256"], e["content_relation"]) for e in ev] == [
        (sha256_hex(pdf("a")), None, "first"), (sha256_hex(pdf("a2")), sha256_hex(pdf("a")), "differs_from_previous")]
    assert A not in json.dumps(ev)
