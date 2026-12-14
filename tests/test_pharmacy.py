"""Pharmacy prior-authorization letters (schema 12). Synthetic data only; no network.

Shapes follow the 2026-12-14 observation: my-prior-auth-rx-docs returns PriorAuthDocumentsList entries with signed
storage URLs, fetched with no portal credentials.
"""

import json
import random

import pytest
from test_authorizations import RX, listing, med, pdf, portal, rx, settings_
from fakes import SECRET_TOKEN, factory

from bcbsma_archive import authorizations as auth
from bcbsma_archive import pharmacy
from bcbsma_archive.collector import Collector
from bcbsma_archive.hashing import sha256_hex
from bcbsma_archive.manifest import build_manifest
from bcbsma_archive.verify import verify_all

SIG = "X-Goog-Signature=deadbeefcafe0123456789"
RX2 = "5550002"


def signed(n: int) -> str:
    return (f"https://storage.example.test/digital-prod-docs-rx-priorauth/pa-docs/nlx/obj{n}/doc{n}.pdf?"
            f"X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Credential=svc%40example&X-Goog-Date=20261214T000000Z"
            f"&X-Goog-Expires=900&{SIG}{n}&X-Goog-SignedHeaders=host")


def doc_list(*docs) -> bytes:
    return json.dumps({"PriorAuthDocumentsList": [
        {"name": f"N{n}.pdf_{n}", "title": title, "size": str(len(data)), "url": signed(n),
         "urlExpiryTs": "2026-12-14 15:00:00"} for n, title, data in docs]}).encode()


class Store:
    """Scripted bare fetch: url -> (status, headers, body). Records every call and the headers it would send."""

    def __init__(self, files: dict[str, bytes], status: dict[str, int] | None = None):
        self.files, self.status, self.calls = files, status or {}, []

    def __call__(self, url):
        self.calls.append(url)
        key = url.split("/")[-1].split("?")[0]
        if key not in self.files:
            return 404, {"content-type": "application/xml"}, b"<Error><Code>NoSuchKey</Code></Error>"
        return self.status.get(key, 200), {"content-type": "application/pdf"}, self.files[key]


def run(conn, fs, s, p, store, **kw):
    c = Collector(conn, fs, s, factory(p), rng=random.Random(1), **kw)
    c.signed_fetch = store
    return c.capture()


def setup(letters=None):
    p = portal(listing([], [], [rx(RX, doc=True), rx(RX2, doc=False)]))
    p.rx_lists = {RX: doc_list(*(letters or [(1, "MABCBS_Approval_Mem_1", pdf("mem")),
                                            (2, "MABCBS_Approval_Req_2", pdf("req"))]))}
    return p


def test_pharmacy_letters_are_listed_and_fetched_without_portal_credentials(conn, fs, settings):
    p = setup()
    store = Store({"doc1.pdf": pdf("mem"), "doc2.pdf": pdf("req")})
    res = run(conn, fs, settings, p, store)
    # Only docAvailable authorizations; the list request carries the observed query keys.
    assert [r for r in p.requests if r[0] == "my-prior-auth-rx-docs"] == [("my-prior-auth-rx-docs", RX)]
    assert p.rx_list_queries == [{"priorAuthNumber": RX, "member-suffix": "01"}]
    assert len(store.calls) == 2  # fetched through the bare fetcher, never through the portal session
    assert not [r for r in p.requests if "storage" in r[0] or r[0].endswith(".pdf")]
    rows = conn.execute("SELECT * FROM auth_rx_document_retrievals ORDER BY position").fetchall()
    assert [(r["doc_title"], r["outcome"], r["content_relation"], r["size_matches_listed"]) for r in rows] == [
        ("MABCBS_Approval_Mem_1", "stored", "first", 1), ("MABCBS_Approval_Req_2", "stored", "first", 1)]
    assert rows[0]["document_sha256"] == sha256_hex(pdf("mem"))
    assert json.loads(rows[0]["response_metadata"])["credentials_sent"] is False
    assert verify_all(conn, fs).ok
    m = build_manifest(conn, res.run_id)["authorizations"]
    assert len(m["pharmacy_letters"]) == 2 and len(m["pharmacy_document_lists"]) == 1
    cur = {r["authorization_number"]: r for r in auth.current(conn)}
    assert cur[RX]["letters_stored"] == 2 and cur[RX]["last_letter_outcome"] == "stored"


def test_signed_url_is_never_stored_or_logged(conn, fs, settings):
    run(conn, fs, settings, setup(), Store({"doc1.pdf": pdf("mem"), "doc2.pdf": pdf("req")}))
    for table in ("auth_rx_document_retrievals", "auth_rx_document_lists", "audit_events"):
        dump = json.dumps([tuple(r) for r in conn.execute(f"SELECT * FROM {table}")], default=str)
        assert SIG not in dump and "X-Goog-Credential=" not in dump
    urls = [r[0] for r in conn.execute("SELECT url FROM auth_rx_document_retrievals")]
    assert urls and all("?" not in u for u in urls)
    meta = json.loads(conn.execute("SELECT response_metadata FROM auth_rx_document_retrievals").fetchone()[0])
    assert "X-Goog-Signature" in meta["query_keys"]  # keys only


def test_every_run_identical_not_stored_again_changed_kept_and_hashes_logged(conn, fs, settings):
    for mem in ("mem", "mem", "mem-v2"):
        run(conn, fs, settings, setup([(1, "MABCBS_Approval_Mem_1", pdf(mem))]), Store({"doc1.pdf": pdf(mem)}))
    rel = [r[0] for r in conn.execute("SELECT content_relation FROM auth_rx_document_retrievals"
                                      " ORDER BY requested_at, rowid")]
    assert rel == ["first", "identical_to_previous", "differs_from_previous"]
    ev = [json.loads(r[0]) for r in conn.execute(
        "SELECT detail FROM audit_events WHERE event_type = 'pharmacy_letter_retrieved' ORDER BY event_id")]
    h1, h2 = sha256_hex(pdf("mem")), sha256_hex(pdf("mem-v2"))
    assert [(e["document_sha256"], e["previous_document_sha256"]) for e in ev] == [(h1, None), (h1, h1), (h2, h1)]
    assert RX not in json.dumps(ev)
    n = conn.execute("SELECT COUNT(*) FROM document_contents WHERE media_type = 'application/pdf'").fetchone()[0]
    assert n == 2


@pytest.mark.parametrize("files,status,outcome", [
    ({"doc1.pdf": pdf("mem")[:-20]}, {}, "pdf_incomplete"),
    ({"doc1.pdf": b"<html>expired</html>"}, {}, "not_pdf"),
    ({"doc1.pdf": b"<Error>AccessDenied</Error>"}, {"doc1.pdf": 403}, "http_error"),
    ({}, {}, "http_error"),
])
def test_bad_fetches_are_kept_and_classified(conn, fs, settings, files, status, outcome):
    run(conn, fs, settings, setup([(1, "T", pdf("mem"))]), Store(files, status))
    r = conn.execute("SELECT * FROM auth_rx_document_retrievals").fetchone()
    assert r["outcome"] == outcome and r["document_sha256"] is None and r["response_sha256"]
    assert verify_all(conn, fs).ok


def test_size_differing_from_the_list_is_not_stored_as_the_letter(conn, fs, settings):
    p = setup([(1, "T", pdf("mem") + b"pad")])  # list says a larger size
    run(conn, fs, settings, p, Store({"doc1.pdf": pdf("mem")}))
    r = conn.execute("SELECT * FROM auth_rx_document_retrievals").fetchone()
    assert r["outcome"] == "size_mismatch" and r["size_matches_listed"] == 0 and r["document_sha256"] is None


def test_network_error_message_never_contains_the_url(conn, fs, settings):
    def broken(url):
        raise pharmacy.SignedFetchError("URLError: timeout")

    run(conn, fs, settings, setup([(1, "T", pdf("mem"))]), broken)
    r = conn.execute("SELECT * FROM auth_rx_document_retrievals").fetchone()
    assert r["outcome"] == "network_error" and SIG not in (r["error"] or "")


def test_fetch_signed_sends_no_portal_credentials(monkeypatch):
    seen = {}

    class Resp:
        status, headers = 200, {"Content-Type": "application/pdf"}

        def read(self):
            return pdf("x")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Opener:
        def open(self, req, timeout=None):
            seen["headers"] = {k.lower(): v for k, v in req.header_items()}
            seen["url"] = req.full_url
            return Resp()

    import urllib.request

    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: Opener())
    status, _, body = pharmacy.fetch_signed(signed(1))
    assert status == 200 and body == pdf("x")
    assert set(seen["headers"]) == {"user-agent"} and SECRET_TOKEN not in json.dumps(seen)


def test_list_401_stops_and_no_documents_when_not_available(conn, fs, settings):
    p = setup()
    p.scripted[("rxlist", RX)].append(__import__("fakes").Reply(status=401, body=b"{}"))
    res = run(conn, fs, settings, p, Store({}))
    ev = json.loads(conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type ="
                                 " 'pharmacy_letters_finished'", (res.run_id,)).fetchone()[0])
    assert ev["reason"].startswith("HTTP 401")
    p2 = portal(listing([med("70001AAA00", 11)], [], [rx(RX2, doc=False)]))
    store = Store({})
    run(conn, fs, settings, p2, store)
    assert not [r for r in p2.requests if r[0] == "my-prior-auth-rx-docs"] and not store.calls


def test_verify_flags_a_stored_url_with_a_query(conn, fs, settings):
    run(conn, fs, settings, setup([(1, "T", pdf("mem"))]), Store({"doc1.pdf": pdf("mem")}))
    conn.execute("DROP TRIGGER auth_rx_document_retrievals_no_update")
    conn.execute("UPDATE auth_rx_document_retrievals SET url = url || '?X-Goog-Signature=leaked'")
    assert "pharmacy_url_has_query" in {p.kind for p in verify_all(conn, fs).problems}
