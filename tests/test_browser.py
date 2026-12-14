"""PlaywrightPortal against a mock portal on 127.0.0.1 in headless Chromium.

Nothing leaves the machine: the portal page and the API are served by a local
HTTP server (``context.route`` is not used because Playwright's
APIRequestContext bypasses routing). The page's own script calls my-claims with
an Authorization header, as the Angular app does. This exercises login
detection, header capture, both transports, byte fidelity and scrubbing. It
cannot prove the live portal behaves the same way.
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import synthetic as syn

from bcbsma_archive.browser import PlaywrightPortal, select_headers
from bcbsma_archive.config import load_settings
from bcbsma_archive.portal import ENDPOINT_DETAILS, TransportError

TOKEN = "Bearer eyJhbGciOiJub25lIn0.dGVzdC1vbmx5LXRva2Vu.c2ln"
INDEX = syn.dumps(syn.index_doc([syn.index_entry("A1")]), indent=1)
DETAIL = syn.dumps(syn.detail("A1"), indent=3) + b"\n"
API_PATH = "/digital/user-claims/v1"
PAGE = f"""<!doctype html><html><body>claims<script>
fetch("{API_PATH}/my-claims", {{headers: {{
  "Authorization": "{TOKEN}", "X-ClientName": "MyBlueWeb", "X-ClientSessionId": "sess-1234",
  "X-ClientVersion": "1.2.3", "X-ClientLocale": "EN"}}}});
</script></body></html>""".encode()


def chromium_available():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return os.path.exists(pw.chromium.executable_path)
    except Exception:
        return False


needs_chromium = pytest.mark.skipif(not chromium_available(), reason="Playwright Chromium not installed")


@pytest.fixture
def mock_portal():
    seen: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, body, ctype="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", "SESSION=secret-cookie")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/myclaims":
                return self._send(200, PAGE, "text/html")
            headers = {k.lower(): v for k, v in self.headers.items()}
            seen.append(headers)
            if headers.get("authorization") != TOKEN:
                return self._send(401, b"{}")
            if self.path == f"{API_PATH}/my-claims":
                return self._send(200, INDEX)
            if self.path == f"{API_PATH}/claim-details" and headers.get("x-claimnumber") == "A1":
                return self._send(200, DETAIL)
            return self._send(404, b"{}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield base, seen
    server.shutdown()
    server.server_close()


def _settings(tmp_path, base, **kw):
    return load_settings(tmp_path, {"portal_start_url": f"{base}/myclaims", "api_base": f"{base}{API_PATH}",
                                    "login_timeout_seconds": 20, **kw})


@needs_chromium
@pytest.mark.parametrize("transport", ["request", "page"])
def test_login_detection_header_capture_and_detail_fetch(tmp_path, mock_portal, transport):
    base, seen = mock_portal
    portal = PlaywrightPortal(_settings(tmp_path, base, transport=transport), progress=lambda m: None, headless=True)
    portal.open()
    try:
        idx = portal.observed_index()
        assert idx is not None and idx.status == 200 and idx.acquisition == "observed"
        assert idx.body == INDEX  # exact bytes as delivered
        assert portal.secrets.has_authorization() and TOKEN not in repr(portal.secrets)
        assert "set-cookie" not in json.dumps(idx.response_metadata())
        r = portal.get(ENDPOINT_DETAILS, {"X-ClaimNumber": "A1"})
        assert r.status == 200 and r.body == DETAIL
        meta = json.dumps(r.request_metadata())
        assert "x-clientversion" in meta and TOKEN not in meta and "sess-1234" not in meta
        assert seen[-1]["x-claimnumber"] == "A1" and seen[-1]["x-clientname"] == "MyBlueWeb"
        assert seen[-1]["authorization"] == TOKEN
        assert portal.get(ENDPOINT_DETAILS, {"X-ClaimNumber": "NOPE"}).status == 404
    finally:
        portal.close()
    assert not portal.secrets.has_authorization()


@needs_chromium
def test_login_timeout_raises_session_unavailable(tmp_path, mock_portal):
    from bcbsma_archive.portal import SessionUnavailable

    base, _ = mock_portal
    s = _settings(tmp_path, base, login_timeout_seconds=2, api_base=f"{base}/elsewhere")
    with pytest.raises(SessionUnavailable):
        PlaywrightPortal(s, progress=lambda m: None, headless=True).open()


@needs_chromium
def test_transport_errors_are_scrubbed(tmp_path, mock_portal):
    base, _ = mock_portal
    portal = PlaywrightPortal(_settings(tmp_path, base), progress=lambda m: None, headless=True)
    portal.open()
    try:
        portal.settings = _settings(tmp_path, base, api_base="http://127.0.0.1:9/never")
        with pytest.raises(TransportError) as exc:
            portal.get(ENDPOINT_DETAILS, {"X-ClaimNumber": "A1"})
        assert TOKEN.split()[1] not in str(exc.value) and "sess-1234" not in str(exc.value)
    finally:
        portal.close()


def test_select_headers_never_copies_cookies():
    h = select_headers({"Authorization": "x", "Cookie": "a=b", "X-ClientName": "MyBlueWeb", "sec-ch-ua": "x",
                        "user-agent": "ua", "X-ClaimNumber": "1", "Origin": "o"})
    assert h == {"authorization": "x", "x-clientname": "MyBlueWeb", "origin": "o"}


@needs_chromium
@pytest.mark.parametrize("transport", ["request", "page"])
def test_end_to_end_capture_through_browser(tmp_path, mock_portal, transport):
    import random

    from bcbsma_archive.archive import ArchiveFS
    from bcbsma_archive.collector import Collector
    from bcbsma_archive.db import connect

    base, _ = mock_portal
    s = _settings(tmp_path / "archive", base, transport=transport, request_interval_seconds=0.5,
                  request_jitter_seconds=0.0)
    conn = connect(s.db_path)
    fs = ArchiveFS(s.archive_root)
    res = Collector(conn, fs, s, lambda: PlaywrightPortal(s, progress=lambda m: None, headless=True).open(),
                    rng=random.Random(1)).capture()
    assert res.status == "complete" and res.successful == 1
    stored = conn.execute("SELECT body FROM raw_responses WHERE claim_number = 'A1'").fetchone()[0]
    assert bytes(stored) == DETAIL
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    conn.close()
    for p in s.archive_root.rglob("*"):
        if p.is_file():
            data = p.read_bytes()
            assert TOKEN.split()[1].encode() not in data and b"sess-1234" not in data and b"secret-cookie" not in data


# --- saved-session reuse against a cookie-gated mock portal ---------------------------------------------------


@pytest.fixture
def cookie_portal():
    """The API accepts only the current session cookie. Visiting /login stands in for the operator logging in
    (it issues a new cookie); with ``state['login_blocks']`` it shows a login form that never completes."""
    state = {"valid": None, "logins": 0, "login_blocks": False, "n": 0}
    page = f"""<!doctype html><html><body>claims<script>
fetch("{API_PATH}/my-claims", {{credentials: "include", headers: {{"Authorization": "{TOKEN}",
  "X-ClientName": "MyBlueWeb"}}}}).then(r => {{ if (r.status === 401) location.href = "/login"; }});
</script></body></html>""".encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _cookie(self):
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "PORTALSESSION":
                    return v
            return None

        def _send(self, status, body=b"", ctype="application/json", extra=()):
            self.send_response(status)
            for k, v in extra:
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            ok = state["valid"] is not None and self._cookie() == state["valid"]
            if self.path == "/myclaims":
                # A stale cookie still gets the app, whose own my-claims call is then refused (401). No cookie at
                # all (a fresh context) is sent to /login, as is everyone while login_blocks is set.
                if ok or (self._cookie() and not state["login_blocks"]):
                    return self._send(200, page, "text/html")
                return self._send(302, extra=[("Location", "/login")])
            if self.path == "/login":
                if state["login_blocks"]:
                    return self._send(200, b"<html><body>Sign in</body></html>", "text/html")
                state["logins"] += 1
                state["n"] += 1
                state["valid"] = f"cookie-value-{state['n']:04d}-must-not-persist"
                return self._send(302, extra=[("Location", "/myclaims"),
                                             ("Set-Cookie", f"PORTALSESSION={state['valid']}; Path=/; HttpOnly;"
                                                            " Max-Age=86400")])
            if not ok:
                return self._send(401, b"{}")
            if self.path == f"{API_PATH}/my-claims":
                return self._send(200, INDEX)
            if self.path == f"{API_PATH}/claim-details":
                return self._send(200, DETAIL)
            return self._send(404, b"{}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", state
    server.shutdown()
    server.server_close()


def _manager(s, store, msgs):
    from bcbsma_archive.session import SessionManager

    return SessionManager(s, store, lambda st, interactive=False: PlaywrightPortal(
        s, progress=msgs.append, headless=True, storage_state=st, interactive=interactive).open(),
        progress=msgs.append)


@needs_chromium
def test_saved_session_reuse_expiry_and_fallback_in_chromium(tmp_path, cookie_portal):
    from fakes import MemoryStore

    from bcbsma_archive.session import portal_host

    base, state = cookie_portal
    s = _settings(tmp_path, base, session_reuse_timeout_seconds=10)
    store, msgs = MemoryStore(), []
    host = portal_host(s)

    # 1. no saved session: interactive login (the mock's /login), state saved from memory
    p = _manager(s, store, msgs).open()
    assert p.auth_mode == "interactive" and p.auth_events == [] and state["logins"] == 1
    assert p.get(ENDPOINT_DETAILS, {"X-ClaimNumber": "A1"}).status == 200
    p.close()
    saved = store.load(s.scope, host)[0]
    assert [c["value"] for c in saved["cookies"]] == [state["valid"]]
    assert not list(tmp_path.rglob("*.json")), "storage_state must never be written to a file"

    # 2. saved session reused: no login, index observed from the portal's own request
    p = _manager(s, store, msgs).open()
    try:
        assert p.auth_mode == "reused" and state["logins"] == 1
        assert [e for e, _ in p.auth_events] == ["session_reused"]
        assert p.observed_index().status == 200 and p.observed_index().body == INDEX
        assert state["valid"] not in p.scrub(f"echo {state['valid']}")  # cookie values are scrubbed
    finally:
        p.close()

    # 3. the portal invalidates the session server-side: rejected, discarded, fresh login
    state["valid"] = "rotated-elsewhere"
    p = _manager(s, store, msgs).open()
    try:
        # the mock app goes to /login after its 401; the reuse browser may get there before it closes
        assert p.auth_mode == "interactive" and state["logins"] in (2, 3)
        (ev, detail), = p.auth_events
        assert ev == "session_expired" and detail["discarded"] is True
        assert detail["reason"] == "index_http_401"
    finally:
        p.close()
    assert store.load(s.scope, host)[0]["cookies"][0]["value"] == state["valid"]


@needs_chromium
def test_saved_session_sent_to_login_page_is_rejected_quickly_but_kept(tmp_path, cookie_portal):
    import time

    from fakes import MemoryStore, saved_state

    from bcbsma_archive.portal import SessionUnavailable
    from bcbsma_archive.session import portal_host

    base, state = cookie_portal
    state["login_blocks"] = True
    s = _settings(tmp_path, base, session_reuse_timeout_seconds=30, login_timeout_seconds=14)
    store, msgs = MemoryStore(), []
    store.put(s.scope, portal_host(s), saved_state("dead-cookie-value-000000"))
    started = time.monotonic()
    with pytest.raises(SessionUnavailable) as exc:
        _manager(s, store, msgs).open()
    # the persistent login page decides it after the 10 s settle, not at the 14 s reuse timeout; then the 14 s
    # seeded login wait runs out
    assert time.monotonic() - started < 40
    (ev, detail), = exc.value.auth_events
    assert ev == "session_expired" and detail["reason"] == "login_page"
    # the URL test is unverified live: a login-looking page keeps the state and seeds the login with it
    assert detail["discarded"] is False and detail["login_seeded_with_saved_state"] is True
    assert detail["matched"] == "path" and detail["index_seen"] is False and detail["elapsed_seconds"] >= 10
    assert detail["trail"] and all("?" not in hop and "#" not in hop for hop in detail["trail"])
    assert detail["trail"][-1].endswith("/login")
    assert store.info(s.scope, portal_host(s)) is not None
    assert not any("dead-cookie" in m for m in msgs)
    assert "dead-cookie" not in json.dumps(detail)


@pytest.fixture
def session_storage_portal():
    """A single-page app that keeps its bearer token only in sessionStorage (no auth cookie). /login stands in for
    the operator logging in: it stores a new token in sessionStorage and returns to /myclaims."""
    state = {"token": None, "logins": 0}
    app = f"""<!doctype html><html><body>claims<script>
const t = sessionStorage.getItem("tok");
if (!t) {{ location.href = "/login"; }}
else {{ fetch("{API_PATH}/my-claims", {{headers: {{"Authorization": t, "X-ClientName": "MyBlueWeb"}}}}); }}
</script></body></html>""".encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, body=b"", ctype="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/myclaims":
                return self._send(200, app, "text/html")
            if self.path == "/login":
                state["logins"] += 1
                state["token"] = f"Bearer ss-token-{state['logins']:04d}-must-not-persist"
                page = (f'<html><body><script>sessionStorage.setItem("tok", "{state["token"]}");'
                        'location.href = "/myclaims";</script></body></html>').encode()
                return self._send(200, page, "text/html")
            if self.headers.get("Authorization") != state["token"] or state["token"] is None:
                return self._send(401, b"{}")
            if self.path == f"{API_PATH}/my-claims":
                return self._send(200, INDEX)
            if self.path == f"{API_PATH}/claim-details":
                return self._send(200, DETAIL)
            return self._send(404, b"{}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", state
    server.shutdown()
    server.server_close()


@needs_chromium
def test_session_storage_token_is_saved_restored_and_scrubbed(tmp_path, session_storage_portal):
    from fakes import MemoryStore

    from bcbsma_archive.session import portal_host
    from bcbsma_archive.sessionstore import SESSION_STORAGE_KEY

    base, state = session_storage_portal
    s = _settings(tmp_path, base, session_reuse_timeout_seconds=10)
    store, msgs = MemoryStore(), []
    host = portal_host(s)

    p = _manager(s, store, msgs).open()
    assert p.auth_mode == "interactive" and state["logins"] == 1
    p.close()
    saved = store.load(s.scope, host)[0]
    assert saved[SESSION_STORAGE_KEY]["items"] == [["tok", state["token"]]]
    assert not list(tmp_path.rglob("*.json")), "storage_state must never be written to a file"

    # a token held only in sessionStorage survives: reused without a login
    p = _manager(s, store, msgs).open()
    try:
        assert p.auth_mode == "reused" and state["logins"] == 1
        assert p.get(ENDPOINT_DETAILS, {"X-ClaimNumber": "A1"}).status == 200
        assert state["token"].split()[1] not in p.scrub(f"echo {state['token']}")
    finally:
        p.close()
    # the restore marker is not saved back as if it were the app's own
    assert [k for k, _ in store.load(s.scope, host)[0][SESSION_STORAGE_KEY]["items"]] == ["tok"]
