"""Document discovery against a local mock portal (headless Chromium). Synthetic data only.

The mock page logs in (its own my-claims call, as the real Angular app does), then, as an operator would by
clicking, fetches a document listing, opens a PDF inline in a new tab and follows an attachment link (a download).
"""

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_browser import API_PATH, INDEX, TOKEN, needs_chromium

from bcbsma_archive.browser import PlaywrightPortal
from bcbsma_archive.config import load_settings
from bcbsma_archive.discovery import is_document_like, run_discovery, sanitize_path
from bcbsma_archive.hashing import sha256_hex

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
SHP = b"%PDF-1.7\nsynthetic shp\n%%EOF\n"
LISTING = b'{"documents":[{"documentId":"DOC-0001","type":"EOB"}]}'
PAGE = f"""<!doctype html><html><body>claims<script>
const h = {{"Authorization": "{TOKEN}", "X-ClientName": "MyBlueWeb"}};
fetch("{API_PATH}/my-claims", {{headers: h}}).then(() => setTimeout(async () => {{
  await fetch("/digital/user-claims/v1/my-eobs?claimNumber=900260101000100", {{headers: h}});
  await fetch("/telemetry/v1/collect", {{headers: h}});
  await fetch("/digital/user-claims/v3/eob-document", {{headers: Object.assign({{"X-ClaimNumber": "900260101000100"}}, h)}});
  window.open("/docs/eob/900260101000100.pdf?token=abc");
  const a = document.createElement("a"); a.href = "/docs/shp/2026-Q3"; a.download = "";
  document.body.appendChild(a); a.click();
}}, 1500));
</script></body></html>""".encode()


@pytest.fixture
def doc_portal():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, body, ctype, extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", "SESSION=secret-cookie")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/myclaims":
                return self._send(200, PAGE, "text/html")
            if path == f"{API_PATH}/my-claims":
                return self._send(200, INDEX, "application/json")
            if path in ("/digital/user-claims/v1/my-eobs", "/telemetry/v1/collect"):
                return self._send(200, LISTING, "application/json")
            if path == "/digital/user-claims/v3/eob-document":
                return self._send(200, b'{"eobDocument":"JVBERi0="}', "application/json")
            if path.startswith("/docs/eob/"):
                return self._send(200, PDF, "application/pdf")
            if path.startswith("/docs/shp/"):
                return self._send(200, SHP, "application/pdf",
                                  {"Content-Disposition": 'attachment; filename="SHP Jane Doe 2026.pdf"'})
            return self._send(404, b"{}", "application/json")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_sanitize_path_hides_identifiers_but_keeps_them_comparable():
    a = sanitize_path("/docs/eob/900260101000100.pdf")
    assert "900260101000100" not in a and a.startswith("/docs/eob/{id:")
    assert a == sanitize_path("/docs/eob/900260101000100.pdf")
    assert sanitize_path("/digital/user-claims/v1/my-claims") == "/digital/user-claims/v1/my-claims"


def test_document_like():
    assert is_document_like("application/pdf", None)
    assert is_document_like("text/plain", "attachment; filename=x.pdf")
    assert not is_document_like("application/json", None)


@needs_chromium
def test_discovery_records_listing_inline_pdf_and_download(tmp_path, doc_portal):
    base = doc_portal
    s = load_settings(tmp_path, {"portal_start_url": f"{base}/myclaims", "api_base": f"{base}{API_PATH}",
                                 "login_timeout_seconds": 20})
    portal = PlaywrightPortal(s, progress=lambda m: None, headless=True).open()
    r, w = os.pipe()
    stdin = os.fdopen(r)

    def press_enter():
        time.sleep(4)
        os.write(w, b"\n")

    threading.Thread(target=press_enter, daemon=True).start()
    try:
        folder = run_discovery(portal, tmp_path, minutes=1, progress=lambda m: None, stdin=stdin)
    finally:
        portal.close()
    log = json.loads((folder / "network-log.json").read_text())
    assert log["end_reason"] == "operator pressed Enter"
    text = (folder / "network-log.json").read_text()
    for secret in ("900260101000100", "Jane Doe", "token=abc", TOKEN.split()[1], "secret-cookie"):
        assert secret not in text
    responses = [e for e in log["entries"] if e["kind"] == "response"]
    listing = next(e for e in responses if e["path"] == "/digital/user-claims/v1/my-eobs")
    assert listing["query_keys"] == ["claimNumber"] and listing["body"]["preserved"]
    telemetry = next(e for e in responses if e["path"] == "/telemetry/v1/collect")
    assert telemetry["body"] is None  # analytics bodies are not kept
    doc = next(e for e in responses if e["path"] == "/digital/user-claims/v3/eob-document")
    assert doc["body"]["preserved"]
    assert doc["request_identifier_hashes"] == {"x-claimnumber": sha256_hex(b"900260101000100")[:16]}
    eob = next(e for e in responses if e["path"].startswith("/docs/eob/"))
    assert eob["query_keys"] == ["token"] and eob["response_headers"]["content-type"] == "application/pdf"
    # Headless Chromium turns a PDF navigation into a download: the response body is then unavailable and the
    # bytes come from the download event (same sanitized path). Either way, the exact bytes are preserved.
    def preserved(prefix):
        return [e["body"] for e in log["entries"] if (e.get("path") or e.get("url_path") or "").startswith(prefix)
                and (e.get("body") or {}).get("preserved")]
    eob_bodies = preserved("/docs/eob/")
    assert eob_bodies and all((folder / b["file"]).read_bytes() == PDF and b["sha256"] == sha256_hex(PDF)
                              and b["pdf_magic"] and b["pdf_eof_marker"] for b in eob_bodies)
    shp_bodies = preserved("/docs/shp/")
    assert shp_bodies and all((folder / b["file"]).read_bytes() == SHP for b in shp_bodies)
    assert any(e["kind"] == "download" and e["suggested_extension"] == ".pdf" for e in log["entries"])
    attach = [e for e in responses if e["path"].startswith("/docs/shp/")]
    assert all(e["content_disposition"] == {"type": "attachment", "filename_present": True,
                                            "filename_extension": ".pdf"} for e in attach)
    # Claims endpoints are logged as metadata only; their bodies belong to capture runs.
    assert all(e["body"] is None for e in responses if e["path"].endswith(("/my-claims", "/claim-details")))
    manifest = json.loads((folder / "DISCOVERY_MANIFEST.json").read_text())
    for f in manifest["files"]:
        assert sha256_hex((folder / f["path"]).read_bytes()) == f["sha256"]
        assert oct((folder / f["path"]).stat().st_mode & 0o777) == "0o400"


class _FakePage:
    def __init__(self, fail_on: int, exc: Exception):
        self.calls, self.fail_on, self.exc = 0, fail_on, exc

    def on(self, *_a):
        pass

    def is_closed(self):
        return False

    def wait_for_timeout(self, _ms):
        self.calls += 1
        if self.calls >= self.fail_on:
            raise self.exc


class _FakeContext:
    def __init__(self, page):
        self.pages = [page]

    def on(self, *_a):
        pass


class _FakePortal:
    def __init__(self, page, tmp_path):
        self._context = _FakeContext(page)
        self.settings = load_settings(tmp_path, {})


@pytest.mark.parametrize("exc,reason", [
    (RuntimeError("Page.wait_for_timeout: Target page, context or browser has been closed"), "browser window closed"),
    (ValueError("something else"), "recording stopped by an error: ValueError"),
    (KeyboardInterrupt(), "operator interrupt"),
])
def test_log_is_written_however_recording_ends(tmp_path, exc, reason):
    """Closing the window mid-wait once killed the recorder before it wrote its log (2026-12-14)."""
    folder = run_discovery(_FakePortal(_FakePage(2, exc), tmp_path), tmp_path, minutes=5, progress=lambda m: None,
                           stdin=None, wait_ms=1)
    log = json.loads((folder / "network-log.json").read_text())
    assert log["end_reason"] == reason
    assert (folder / "DISCOVERY_MANIFEST.json").is_file()
