"""Session manager: reuse a saved portal session, otherwise log in interactively.

:class:`SessionManager.open` is the collector's ``open_session``:

1. If ``session_reuse`` is on and the store holds a session for this scope and
   portal host, open the browser with it. It counts only if the portal itself
   then issues a successful (200) ``my-claims`` request, the same bar an
   interactive login must clear. Anything else is a rejection:
   401/403 on the index is *definitive*: the saved session tokens
   (``sessionStorage``) are discarded, but the cookies and ``localStorage`` are
   kept, since they carry the portal's remembered-device state. A
   login-looking page, a timeout or a browser error proves nothing, so the
   whole state is kept. The next successful login replaces it either way.
2. Otherwise (or after a rejection) notify the operator if this is a scheduled
   run and open a browser for interactive login. After a rejection it is seeded
   with the saved cookies and ``localStorage`` (never the tokens), so the
   remembered device may spare the operator MFA.
3. After either succeeds, the browser's state is saved, and saved again when
   the session closes (the portal may rotate cookies). A 401 or redirect seen
   mid-run discards the tokens the same way (cookies and ``localStorage`` kept)
   and nothing else is saved at close.

The outcome is reported as audit events carried on the returned session (or,
when no session could be opened, on the raised :class:`SessionUnavailable`) as
``auth_events``: ``session_reused`` or ``session_expired``. Their details hold
timestamps, counts and fixed reason codes only, never secret values.
"""

from typing import Callable
from urllib.parse import urlsplit

from .config import Settings
from .portal import HttpResult, PortalSession, SessionRejected, SessionUnavailable
from .sessionstore import SESSION_STORAGE_KEY, SavedSessionInfo, SessionStore, SessionStoreError
from .timeutil import utc_now

AuthEvent = tuple[str, dict]
PortalOpener = Callable[..., PortalSession]  # (state | None, *, interactive=False)

EVENT_REUSED = "session_reused"
EVENT_EXPIRED = "session_expired"


def portal_host(settings: Settings) -> str:
    return urlsplit(settings.portal_start_url).netloc.lower()


def device_state(state: dict) -> dict:
    """A saved state without its session tokens: cookies and localStorage (the portal's remembered device)."""
    return {k: v for k, v in state.items() if k != SESSION_STORAGE_KEY}


def _keep_device_state(store: SessionStore, scope: str, host: str, state: dict | None) -> None:
    """Replace a refused saved state with its device part; clear it if even that cannot be saved."""
    try:
        if state and (state.get("cookies") or state.get("origins")):
            if SESSION_STORAGE_KEY in state:
                store.save(scope, host, device_state(state))
            return
        store.clear(scope, host)
    except SessionStoreError:
        try:
            store.clear(scope, host)
        except SessionStoreError:
            pass


def _age_hours(info: SavedSessionInfo) -> float | None:
    from datetime import datetime

    try:
        return round((utc_now() - datetime.fromisoformat(info.saved_at)).total_seconds() / 3600, 1)
    except (TypeError, ValueError):
        return None


def _reason_code(exc: SessionUnavailable) -> str:
    if isinstance(exc, SessionRejected):
        return exc.reason
    return "browser_error"


class ManagedPortal:
    """A :class:`PortalSession` that keeps the saved session in step with what the portal accepts."""

    def __init__(self, portal: PortalSession, *, store: SessionStore | None, scope: str, host: str,
                 progress: Callable[[str], None], auth_events: list[AuthEvent], auth_mode: str) -> None:
        self._portal = portal
        self._store = store
        self._scope = scope
        self._host = host
        self._progress = progress
        self.auth_events = auth_events
        self.auth_mode = auth_mode  # "reused" or "interactive"
        self.rejected = False

    # -- saved state ----------------------------------------------------------

    def save(self) -> None:
        if self._store is None or self.rejected:
            return
        get_state = getattr(self._portal, "storage_state", None)
        try:
            state = get_state() if get_state else None
            if state:
                self._store.save(self._scope, self._host, state)
        except SessionStoreError as exc:
            self._progress(f"Note: the session could not be saved for reuse ({exc}).")
        except Exception as exc:  # never let saving break or leak into a capture
            self._progress(f"Note: the session could not be saved for reuse ({type(exc).__name__}).")

    def _rejects_session(self, result: HttpResult) -> bool:
        """401, or a redirect off the API host (to a login). A 304, or a redirect within the API, is not one."""
        if result.status == 401:
            return True
        if result.status in (301, 302, 303, 307, 308):
            location = result.header("location") or ""
            target = urlsplit(location).netloc.lower()
            return bool(target) and target != urlsplit(result.url).netloc.lower() or "login" in location.lower()
        return False

    def _check(self, result: HttpResult) -> HttpResult:
        if not self.rejected and self._rejects_session(result):
            self.rejected = True
            if self._store is not None:
                get_state = getattr(self._portal, "storage_state", None)
                try:
                    current = get_state() if get_state else None
                except Exception:
                    current = None
                _keep_device_state(self._store, self._scope, self._host, current)
                self._progress("The portal rejected the session; its saved tokens were discarded"
                               " (the next run needs a login; the remembered device is kept).")
        return result

    # -- PortalSession ----------------------------------------------------------

    def observed_index(self) -> HttpResult | None:
        return self._portal.observed_index()

    def get(self, endpoint: str, extra_headers: dict[str, str] | None = None) -> HttpResult:
        return self._check(self._portal.get(endpoint, extra_headers))

    def get_url(self, url: str, extra_headers: dict[str, str] | None = None) -> HttpResult:
        return self._check(self._portal.get_url(url, extra_headers))

    def sleep(self, seconds: float) -> None:
        self._portal.sleep(seconds)

    def scrub(self, text: str) -> str:
        return self._portal.scrub(text)

    def close(self) -> None:
        try:
            self.save()
        finally:
            self._portal.close()


class SessionManager:
    def __init__(self, settings: Settings, store: SessionStore | None, open_portal: PortalOpener, *,
                 progress: Callable[[str], None] = lambda _m: None,
                 notify: Callable[[str], None] | None = None) -> None:
        self.settings = settings
        self.store = store if settings.session_reuse else None
        self._open_portal = open_portal
        self.progress = progress
        self.notify = notify
        self.last_auth: str | None = None  # operator summary line for the latest open()

    def open(self) -> PortalSession:
        scope, host = self.settings.scope, portal_host(self.settings)
        events: list[AuthEvent] = []
        self.last_auth = None
        seed: dict | None = None
        if self.store is not None:
            reused, seed = self._try_reuse(scope, host, events)
            if reused is not None:
                self.last_auth = f"saved session reused (saved {events[-1][1]['saved_at']})"
                return reused
        expired = [d for e, d in events if e == EVENT_EXPIRED]
        self.last_auth = ("interactive (saved session rejected: " + expired[0]["reason"] + ")" if expired
                          else "interactive")
        if self.notify is not None:
            self.notify("Scheduled claims capture is waiting for you to log in.")
        try:
            portal = self._open_portal(None) if seed is None else self._open_portal(seed, interactive=True)
        except SessionUnavailable as exc:
            exc.auth_events = events
            raise
        managed = ManagedPortal(portal, store=self.store, scope=scope, host=host, progress=self.progress,
                                auth_events=events, auth_mode="interactive")
        managed.save()
        return managed

    def _try_reuse(self, scope: str, host: str,
                   events: list[AuthEvent]) -> tuple[ManagedPortal | None, dict | None]:
        """(reused portal, None), or (None, state to seed the interactive login with, if any)."""
        try:
            loaded = self.store.load(scope, host)
        except SessionStoreError as exc:
            self.progress(f"Saved session could not be read ({exc}); interactive login required.")
            return None, None
        if loaded is None:
            return None, None
        state, info = loaded
        self.progress(f"Trying the saved session from {info.saved_at} ...")
        portal = None
        try:
            portal = self._open_portal(state)
            index = portal.observed_index()
            if index is None or index.status != 200:
                status = index.status if index is not None else None
                raise SessionRejected(f"index_http_{status}" if status else "index_missing",
                                      definitive=status in (401, 403))
        except SessionUnavailable as exc:
            if portal is not None:
                try:
                    portal.close()
                except Exception:
                    pass
            definitive = isinstance(exc, SessionRejected) and exc.definitive
            if definitive:
                _keep_device_state(self.store, scope, host, state)
            diagnostics = exc.detail if isinstance(exc, SessionRejected) else {}
            events.append((EVENT_EXPIRED, {**diagnostics, "reason": _reason_code(exc), "saved_at": info.saved_at,
                                           "age_hours": _age_hours(info), "discarded": definitive,
                                           "interactive_login_required": True,
                                           "login_seeded_with_saved_state": True}))
            self.progress(f"The saved session was not accepted ({_reason_code(exc)})"
                          + ("; its tokens were discarded" if definitive else "")
                          + ". Log in again in the browser window; the remembered device is kept, so the portal"
                            " may not ask for MFA.")
            return None, device_state(state)
        events.append((EVENT_REUSED, {"saved_at": info.saved_at, "age_hours": _age_hours(info),
                                      "cookies": info.cookies}))
        self.progress("Saved session accepted; claims index received without a new login.")
        managed = ManagedPortal(portal, store=self.store, scope=scope, host=host, progress=self.progress,
                                auth_events=events, auth_mode="reused")
        managed.save()
        return managed, None
