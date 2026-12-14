"""Playwright adapter: interactive login and authenticated API access.

Flow:

1. Launch a visible browser. The context is non-persistent (no profile
   directory, no tracing, no HAR). It starts empty for an interactive login, or
   from a saved ``storage_state`` held in memory (see
   :mod:`bcbsma_archive.session` and :mod:`bcbsma_archive.sessionstore`).
2. Open the claims page; the operator logs in and completes MFA by hand. With a
   saved state the portal may load without a login; if it shows a login page,
   or answers the index with 401/403, the attempt is rejected within
   ``session_reuse_timeout_seconds`` instead of waiting for the operator.
3. Login is detected when the portal itself issues a successful ``my-claims``
   request. That response body is captured as the index evidence.
4. The authorization and ``X-Client*`` headers the portal attached to that
   request are copied, in memory only, into :class:`SessionSecrets`.
   (Angular injects these at runtime; ``APIRequestContext`` does not inherit
   them, so they are supplied explicitly.)
5. Claim details are requested with ``context.request`` (shares the context's
   cookies) or, with ``transport="page"``, with ``fetch`` inside the portal
   page so the browser applies its own origin and cookie handling.

Both transports return the decoded entity body (gzip/br removed by the
browser stack), not wire bytes.

Nothing in this module is exercised by the automated tests against the live
portal; see docs/authentication.md for what remains to verify.
"""

import base64
import json
import os
import re
import subprocess
import sys
import time
from urllib.parse import urlsplit

from .config import Settings
from .credentials import SessionSecrets, is_secret_header, scrub
from .portal import (ENDPOINT_INDEX, HttpResult, SessionRejected, SessionUnavailable, TransportError, endpoint_url,
                     is_endpoint)
from .sessionstore import SESSION_STORAGE_KEY, state_secret_values
from .timeutil import utc_now

# Request headers copied from the portal's own API call.
_COPY_EXACT = {"authorization", "accept", "origin", "referer"}
_NEVER_COPY = {"cookie", "x-claimnumber", "content-length", "host"}

# A saved session that lands on a page like this (path, query or fragment) has been sent to log in again.
_LOGIN_URL = re.compile(r"(?i)(log-?in|sign-?in|log-?on|\bmfa\b|\botp\b)")
# Silent single-sign-on hops may pass through such URLs; only one that persists this long counts as a login page.
_LOGIN_SETTLE_SECONDS = 10.0
# Diagnostics kept on a rejected reuse: at most this many host+path hops (query and fragment never kept).
_TRAIL_MAX = 12
_OPAQUE_SEGMENT = re.compile(r"^[A-Za-z0-9_\-.~%]{20,}$")

# sessionStorage is not part of Playwright's storage_state. Restored into a new page before the portal's own
# scripts run, once per tab (the marker stops a later navigation re-inserting stale values the app cleared).
_RESTORE_MARKER = "__bcbsma_restored"
_RESTORE_SESSION_STORAGE = """
(() => {
  const data = %s;
  try {
    if (location.origin !== data.origin || sessionStorage.getItem(%s) !== null) return;
    for (const [k, v] of data.items) sessionStorage.setItem(k, v);
    sessionStorage.setItem(%s, "1");
  } catch (e) {}
})();
"""
_READ_SESSION_STORAGE = """
(marker) => Object.entries(sessionStorage).filter(([k]) => k !== marker)
"""

_PAGE_FETCH = """
async ([url, headers]) => {
  const r = await fetch(url, {method: 'GET', headers, credentials: 'include'});
  const buf = new Uint8Array(await r.arrayBuffer());
  let bin = '';
  for (let i = 0; i < buf.length; i += 0x8000) {
    bin += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
  }
  const h = {};
  r.headers.forEach((v, k) => { h[k] = v; });
  return {status: r.status, headers: h, body: btoa(bin), url: r.url};
}
"""


def gui_session_available() -> bool:
    if os.environ.get("BCBSMA_ASSUME_GUI") == "1":
        return True
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["launchctl", "managername"], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return False
        return out.stdout.strip() == "Aqua"
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def notify_operator(message: str) -> None:
    """Best-effort macOS notification. Message must contain no PHI."""
    if sys.platform != "darwin":
        return
    safe = message.replace('"', "'")
    try:
        subprocess.run(["osascript", "-e", f'display notification "{safe}" with title "BCBSMA claims archive"'],
                       capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _safe_hop(url: str) -> str | None:
    """host + path of a URL for diagnostics: no scheme, query or fragment; long opaque path segments masked."""
    parts = urlsplit(url or "")
    if not parts.scheme.startswith("http"):
        return None
    segs = ["<id>" if _OPAQUE_SEGMENT.match(seg) else seg for seg in parts.path.split("/")]
    return (parts.netloc.lower() + "/".join(segs))[:120]


def _login_match_part(url: str) -> str | None:
    """Which part of the URL looked like a login page: 'path', 'query' or 'fragment' (a label, never the text)."""
    parts = urlsplit(url or "")
    if not parts.scheme.startswith("http"):
        return None
    for label, text in (("path", parts.path), ("query", parts.query), ("fragment", parts.fragment)):
        if _LOGIN_URL.search(text):
            return label
    return None


def select_headers(all_headers: dict[str, str]) -> dict[str, str]:
    out = {}
    for name, value in all_headers.items():
        n = name.lower()
        if n in _NEVER_COPY or n.startswith(":") or n.startswith("sec-"):
            continue
        if n in _COPY_EXACT or n.startswith("x-"):
            out[n] = value
    return out


class PlaywrightPortal:
    """Implements :class:`bcbsma_archive.portal.PortalSession`."""

    def __init__(self, settings: Settings, progress=print, *, headless: bool = False,
                 storage_state: dict | None = None, interactive: bool = False) -> None:
        # headless exists only for automated tests against a local mock portal.
        # interactive with a storage_state: seed the context (remembered-device cookies) but wait for a login.
        self.settings = settings
        self._storage_state = storage_state
        self._interactive = interactive or storage_state is None
        self.progress = progress
        self._headless = headless
        self.secrets = SessionSecrets()
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._index: HttpResult | None = None

    # -- lifecycle --------------------------------------------------------

    def open(self) -> "PlaywrightPortal":
        try:
            from playwright.sync_api import Error as PlaywrightError
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise SessionUnavailable(f"Playwright is not installed: {exc}") from None
        self._error_type = PlaywrightError
        try:
            self._pw = sync_playwright().start()
            browser_type = getattr(self._pw, self.settings.browser)
            self._browser = browser_type.launch(headless=self._headless)
            if self._storage_state is not None:
                # Held in memory only: Playwright accepts the dict itself, so no state file is written.
                self.secrets.add_values(state_secret_values(self._storage_state))
                pw_state = {k: v for k, v in self._storage_state.items() if k != SESSION_STORAGE_KEY}
                self._context = self._browser.new_context(storage_state=pw_state)
                saved_ss = self._storage_state.get(SESSION_STORAGE_KEY)
                if isinstance(saved_ss, dict) and saved_ss.get("origin") and saved_ss.get("items"):
                    marker = json.dumps(_RESTORE_MARKER)
                    self._context.add_init_script(
                        _RESTORE_SESSION_STORAGE % (json.dumps({"origin": saved_ss["origin"],
                                                                "items": saved_ss["items"]}), marker, marker))
            else:
                self._context = self._browser.new_context()
            self._page = self._context.new_page()
            if not self._interactive:
                response = self._await_reused_index()
            else:
                self.progress("Log in to MyBlue in the browser window (complete MFA if prompted).")
                self.progress(f"Waiting up to {int(self.settings.login_timeout_seconds // 60)} minutes for the"
                              " claims page to load ...")
                with self._context.expect_event("response", predicate=self._is_good_index,
                                                timeout=self.settings.login_timeout_seconds * 1000) as info:
                    self._page.goto(self.settings.portal_start_url, wait_until="commit")
                response = info.value
            body = response.body()
            retrieved_at = utc_now()
            req_headers = response.request.all_headers()
            self.secrets.update(select_headers(req_headers))
            if not self.secrets.has_authorization():
                self.progress("Note: the portal's claims request carried no Authorization header;"
                              " relying on browser cookies.")
            self._index = HttpResult(
                method=response.request.method, url=response.url, status=response.status,
                headers=dict(response.all_headers()), body=body, retrieved_at=retrieved_at, acquisition="observed",
                request_header_names=tuple(sorted(req_headers)),
                request_header_values={k: v for k, v in req_headers.items() if not is_secret_header(k)},
            )
            self.progress("Claims index received." if not self._interactive
                          else "Login detected; claims index received.")
            return self
        except self._error_type as exc:
            msg = self._scrub(str(exc).splitlines()[0] if str(exc) else type(exc).__name__)
            self.close()
            raise SessionUnavailable(msg) from None
        except BaseException:
            self.close()
            raise

    def _await_reused_index(self):
        """With a saved state: the portal's own my-claims response, or :class:`SessionRejected` quickly."""
        seen: list = []

        def on_response(response) -> None:
            if not seen and self._is_index(response):
                seen.append(response)

        timeout = min(self.settings.session_reuse_timeout_seconds, self.settings.login_timeout_seconds)
        self.progress(f"Opening the portal with the saved session (up to {int(timeout)} seconds) ...")
        self._context.on("response", on_response)
        started = time.monotonic()
        trail: list[str] = []

        def note_hop() -> None:
            hop = _safe_hop(self._page.url)
            if hop and (not trail or trail[-1] != hop) and len(trail) < _TRAIL_MAX:
                trail.append(hop)

        def rejected(reason: str, definitive: bool, **extra) -> SessionRejected:
            # Diagnostics for the audit event: host+path hops, a match label and timings. Never query strings.
            detail = {"trail": list(trail), "elapsed_seconds": round(time.monotonic() - started, 1),
                      "index_seen": bool(seen), **extra}
            return SessionRejected(reason, definitive=definitive, detail=detail)

        try:
            deadline = started + timeout
            self._page.goto(self.settings.portal_start_url, wait_until="commit", timeout=timeout * 1000)
            login_since: float | None = None
            while not seen:
                now = time.monotonic()
                note_hop()
                if self._looks_like_login(self._page.url):
                    login_since = login_since or now
                    if now - login_since >= _LOGIN_SETTLE_SECONDS:
                        # Not definitive: this URL test is unverified against the live portal, and a false match
                        # must not destroy a good session. The state is kept until a new login replaces it.
                        raise rejected("login_page", False, matched=_login_match_part(self._page.url))
                else:
                    login_since = None
                if now >= deadline:
                    raise rejected("timeout", False)
                self._page.wait_for_timeout(250)
            note_hop()
        finally:
            self._context.remove_listener("response", on_response)
        response = seen[0]
        if response.status in (401, 403):
            raise rejected(f"index_http_{response.status}", True)
        if response.status != 200:
            raise rejected(f"index_http_{response.status}", False)
        return response

    def _looks_like_login(self, url: str) -> bool:
        parts = urlsplit(url or "")
        if not parts.scheme.startswith("http"):
            return False
        return bool(_LOGIN_URL.search(f"{parts.path}?{parts.query}#{parts.fragment}"))

    def storage_state(self) -> dict | None:
        """Cookies, localStorage and the portal tab's sessionStorage, in memory (never written to a file)."""
        if self._context is None:
            return None
        state = self._context.storage_state()
        portal = urlsplit(self.settings.portal_start_url)
        origin = f"{portal.scheme}://{portal.netloc}"
        try:
            page_url = urlsplit(self._page.url) if self._page is not None else None
            if page_url is not None and f"{page_url.scheme}://{page_url.netloc}" == origin:
                items = self._page.evaluate(_READ_SESSION_STORAGE, _RESTORE_MARKER)
                if items:
                    state[SESSION_STORAGE_KEY] = {"origin": origin, "items": [[str(k), str(v)] for k, v in items]}
        except Exception:
            pass  # a closed or navigating page: save what storage_state gave
        self.secrets.add_values(state_secret_values(state))
        return state

    def close(self) -> None:
        self.secrets.clear()
        for obj, method in ((self._context, "close"), (self._browser, "close"), (self._pw, "stop")):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
        self._context = self._browser = self._pw = self._page = None

    # -- PortalSession ------------------------------------------------------

    def _is_index(self, response) -> bool:
        try:
            return (response.request.method == "GET"
                    and is_endpoint(response.url, self.settings.api_base, ENDPOINT_INDEX))
        except Exception:
            return False

    def _is_good_index(self, response) -> bool:
        return self._is_index(response) and response.status == 200

    def observed_index(self) -> HttpResult | None:
        return self._index

    def sleep(self, seconds: float) -> None:
        if self._page is not None:
            self._page.wait_for_timeout(seconds * 1000)

    def scrub(self, text: str) -> str:
        return self._scrub(text)

    def _scrub(self, text: str) -> str:
        return scrub(self.secrets.scrub(text))

    def get(self, endpoint: str, extra_headers: dict[str, str] | None = None) -> HttpResult:
        return self.get_url(endpoint_url(self.settings.api_base, endpoint), extra_headers)

    def get_url(self, url: str, extra_headers: dict[str, str] | None = None) -> HttpResult:
        headers = self.secrets.headers()
        if extra_headers:
            headers.update(extra_headers)
        if self.settings.transport == "page":
            # The browser sets Origin/Referer itself; sending them from script is forbidden.
            headers = {k: v for k, v in headers.items() if k not in ("origin", "referer")}
        names = tuple(sorted(h.lower() for h in headers))
        safe_values = {k: v for k, v in headers.items() if not is_secret_header(k)}
        try:
            if self.settings.transport == "page":
                data = self._page.evaluate(_PAGE_FETCH, [url, headers])
                status, resp_headers, body = data["status"], data["headers"], base64.b64decode(data["body"])
            else:
                resp = self._context.request.get(url, headers=headers, fail_on_status_code=False,
                                                 timeout=60_000, max_redirects=0)
                status, resp_headers, body = resp.status, dict(resp.headers), resp.body()
                resp.dispose()
        except self._error_type as exc:
            # Playwright call logs can echo request headers; never let them escape unscrubbed.
            first = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            raise TransportError(self._scrub(f"{type(exc).__name__}: {first}")) from None
        finally:
            headers = None  # drop the local copy of the secrets promptly
        return HttpResult(method="GET", url=url, status=status, headers=resp_headers, body=body,
                          retrieved_at=utc_now(), acquisition="requested", request_header_names=names,
                          request_header_values=safe_values)


def open_portal(settings: Settings, progress=print, storage_state: dict | None = None, *,
                interactive: bool = False) -> PlaywrightPortal:
    return PlaywrightPortal(settings, progress, storage_state=storage_state, interactive=interactive).open()
