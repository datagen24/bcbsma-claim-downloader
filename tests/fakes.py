"""Scripted PortalSession for tests. No network, no browser."""

import copy
from collections import defaultdict, deque
from dataclasses import dataclass, field

from bcbsma_archive.credentials import SessionSecrets
from bcbsma_archive.portal import (ENDPOINT_DETAILS, ENDPOINT_INDEX, HttpResult, SessionUnavailable, TransportError,
                                   endpoint_url)
from bcbsma_archive.timeutil import utc_now

API = "https://digitalapi.bluecrossma.com/digital/user-claims/v1"
SECRET_TOKEN = "Bearer eyJhbGciOiJIUzI1NiJ9.c3ludGhldGljLXRva2VuLWRvLW5vdC1wZXJzaXN0.ZmFrZXNpZ25hdHVyZQ"
SECRET_SESSION_ID = "11111111-2222-3333-4444-555555555555"
# Values of a saved browser session (cookie and localStorage). They must never reach the archive or any output.
SECRET_COOKIE = "synthetic-portal-cookie-value-do-not-persist-9f8e7d"
SECRET_STORAGE = "synthetic-localstorage-token-do-not-persist-1a2b3c"


SECRET_SESSION_TOKEN = "Bearer synthetic-sessionstorage-token-do-not-persist-9z8y"


def with_session_tokens(state: dict) -> dict:
    """A saved state that also carries the portal tab's sessionStorage (the session tokens)."""
    from bcbsma_archive.sessionstore import SESSION_STORAGE_KEY

    return {**state, SESSION_STORAGE_KEY: {"origin": "https://member.bluecrossma.com",
                                           "items": [["tok", SECRET_SESSION_TOKEN]]}}


def saved_state(cookie: str = SECRET_COOKIE) -> dict:
    return {"cookies": [{"name": "PORTALSESSION", "value": cookie, "domain": "member.bluecrossma.com", "path": "/",
                         "expires": 1893456000, "httpOnly": True, "secure": True, "sameSite": "Lax"},
                        {"name": "TRANSIENT", "value": SECRET_SESSION_ID, "domain": ".bluecrossma.com", "path": "/",
                         "expires": -1, "httpOnly": True, "secure": True, "sameSite": "Lax"}],
            "origins": [{"origin": "https://member.bluecrossma.com",
                         "localStorage": [{"name": "auth", "value": SECRET_STORAGE}]}]}


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    headers: dict = field(default_factory=lambda: {"content-type": "application/json"})
    error: str | None = None  # raise TransportError with this message


class FakePortal:
    def __init__(self, index_body: bytes | None, details: dict[str, bytes] | None = None, *,
                 observed_index_status: int = 200) -> None:
        self.index_body = index_body
        self.observed_index_status = observed_index_status
        self.details = dict(details or {})
        self.scripted: dict = defaultdict(deque)
        self.eob_listing: bytes | None = None
        self.documents: dict[str, bytes] = {}
        self.rx_lists: dict[str, bytes] = {}  # priorAuthNumber -> my-prior-auth-rx-docs body
        self.rx_list_queries: list[dict] = []
        self.auth_listing: bytes | None = None  # None: the listing endpoint answers 404
        self.letters: dict[str, bytes] = {}
        self.requests: list[tuple[str, str | None]] = []
        self.sleeps: list[float] = []
        self.closed = False
        self.state: dict | None = saved_state()  # what storage_state() returns, like the browser context
        self.secrets = SessionSecrets({"Authorization": SECRET_TOKEN, "X-ClientSessionId": SECRET_SESSION_ID,
                                       "X-ClientName": "MyBlueWeb", "X-ClientVersion": "9.9.9",
                                       "X-ClientLocale": "EN"})

    def script(self, claim: str | None, *replies: Reply) -> None:
        self.scripted[claim or "__index__"].extend(replies)

    # PortalSession
    def observed_index(self) -> HttpResult | None:
        if self.index_body is None:
            return None
        return HttpResult("GET", endpoint_url(API, ENDPOINT_INDEX), self.observed_index_status,
                          {"content-type": "application/json", "set-cookie": "SESSION=" + SECRET_SESSION_ID},
                          self.index_body, utc_now(), "observed",
                          tuple(sorted(self.secrets.headers())), {"x-clientname": "MyBlueWeb"})

    def get_url(self, url: str, extra_headers: dict | None = None) -> HttpResult:
        """Absolute URLs: the v3 eob-document endpoint (scripted per claim via ``documents``/``script_doc``), the
        Authorizations & Referrals listing (``auth_listing``/``script_auth``) and the authorization letter (scripted
        per medhokId via ``letters``/``script_letter``)."""
        from urllib.parse import parse_qs, urlsplit

        name = urlsplit(url).path.rsplit("/", 1)[-1]
        if name == "my-authorizations-and-referrals":
            self.requests.append((name, None))
            reply = self.scripted["__auth__"].popleft() if self.scripted["__auth__"] else (
                Reply(body=self.auth_listing) if self.auth_listing is not None else Reply(status=404, body=b"{}"))
            return self._reply(url, reply, extra_headers)
        if name == "my-authorization-document":
            medhok = (parse_qs(urlsplit(url).query).get("medhokID-rxCaseNum") or [None])[0]
            self.requests.append((name, medhok))
            key = ("letter", medhok)
            if self.scripted[key]:
                reply = self.scripted[key].popleft()
            elif medhok in self.letters:
                reply = Reply(body=self.letters[medhok])
            else:
                reply = Reply(status=404, body=b'{"error":"not found"}')
            return self._reply(url, reply, extra_headers)
        if name == "my-prior-auth-rx-docs":
            q = parse_qs(urlsplit(url).query)
            number = (q.get("priorAuthNumber") or [None])[0]
            self.requests.append((name, number))
            self.rx_list_queries.append({k: v[0] for k, v in q.items()})
            key = ("rxlist", number)
            if self.scripted[key]:
                reply = self.scripted[key].popleft()
            elif number in self.rx_lists:
                reply = Reply(body=self.rx_lists[number])
            else:
                reply = Reply(status=404, body=b'{"error":"not found"}')
            return self._reply(url, reply, extra_headers)
        claim = (extra_headers or {}).get("X-ClaimNumber")
        self.requests.append((name, claim))
        key = ("doc", claim)
        if self.scripted[key]:
            reply = self.scripted[key].popleft()
        elif claim in self.documents:
            reply = Reply(body=self.documents[claim])
        else:
            reply = Reply(status=404, body=b'{"error":"not found"}')
        return self._reply(url, reply, extra_headers)

    def script_doc(self, claim: str, *replies: Reply) -> None:
        self.scripted[("doc", claim)].extend(replies)

    def script_auth(self, *replies: Reply) -> None:
        self.scripted["__auth__"].extend(replies)

    def script_letter(self, medhok_id: str, *replies: Reply) -> None:
        self.scripted[("letter", medhok_id)].extend(replies)

    def get(self, endpoint: str, extra_headers: dict | None = None) -> HttpResult:
        claim = (extra_headers or {}).get("X-ClaimNumber")
        self.requests.append((endpoint, claim))
        if endpoint == "my-eobs":
            reply = self.scripted["__eobs__"].popleft() if self.scripted["__eobs__"] else (
                Reply(body=self.eob_listing) if self.eob_listing is not None else Reply(status=404, body=b"{}"))
            return self._reply(endpoint_url(API, endpoint), reply, extra_headers)
        key = claim if endpoint == ENDPOINT_DETAILS else "__index__"
        if self.scripted[key]:
            reply = self.scripted[key].popleft()
        elif endpoint == ENDPOINT_INDEX:
            reply = Reply(body=self.index_body) if self.index_body is not None else Reply(status=404)
        elif claim in self.details:
            reply = Reply(body=self.details[claim])
        else:
            reply = Reply(status=404, body=b'{"error":"not found"}')
        return self._reply(endpoint_url(API, endpoint), reply, extra_headers)

    def _reply(self, url: str, reply: Reply, extra_headers: dict | None) -> HttpResult:
        if reply.error:
            raise TransportError(reply.error)  # unscrubbed, like a Playwright call log
        headers = self.secrets.headers()
        headers.update(extra_headers or {})
        return HttpResult("GET", url, reply.status, dict(reply.headers), reply.body,
                          utc_now(), "requested", tuple(sorted(h.lower() for h in headers)),
                          {k.lower(): v for k, v in headers.items() if k.lower() in ("x-clientname", "x-claimnumber")})

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def scrub(self, text: str) -> str:
        return self.secrets.scrub(text)

    def storage_state(self) -> dict | None:
        from bcbsma_archive.sessionstore import state_secret_values

        if self.closed or self.state is None:
            return None
        self.secrets.add_values(state_secret_values(self.state))
        return copy.deepcopy(self.state)

    def close(self) -> None:
        self.closed = True


class MemoryStore:
    """In-memory :class:`bcbsma_archive.sessionstore.SessionStore`."""

    def __init__(self, *, fail_save: bool = False) -> None:
        self.items: dict[tuple[str, str], tuple[dict, object]] = {}
        self.fail_save = fail_save
        self.saves = 0
        self.clears = 0
        self.loads = 0

    def describe(self) -> str:
        return "memory (tests)"

    def load(self, scope, host):
        self.loads += 1
        item = self.items.get((scope, host))
        return (copy.deepcopy(item[0]), item[1]) if item else None

    def save(self, scope, host, state):
        from bcbsma_archive.sessionstore import SessionStoreError, describe_state

        if self.fail_save:
            raise SessionStoreError("Keychain write failed (security exit 1)")
        info = describe_state(scope, host, state, len(str(state)))
        self.items[(scope, host)] = (copy.deepcopy(state), info)
        self.saves += 1
        return info

    def put(self, scope, host, state, saved_at: str | None = None):
        from dataclasses import replace

        from bcbsma_archive.sessionstore import describe_state

        info = describe_state(scope, host, state, 0)
        self.items[(scope, host)] = (copy.deepcopy(state), replace(info, saved_at=saved_at or info.saved_at))

    def info(self, scope, host):
        item = self.items.get((scope, host))
        return item[1] if item else None

    def clear(self, scope, host):
        self.clears += 1
        return self.items.pop((scope, host), None) is not None


AUTH_LISTING = "my-authorizations-and-referrals"


def claim_requests(portal: FakePortal) -> list[tuple[str, str | None]]:
    """The requests a test of the claims flow is about: everything but the Authorizations & Referrals listing, which
    every capture also requests once (schema 11; tested in test_authorizations.py)."""
    return [r for r in portal.requests if r[0] != AUTH_LISTING]


def factory(portal: FakePortal):
    return lambda: portal


def unavailable(msg: str = "login timed out"):
    def _open():
        raise SessionUnavailable(msg)
    return _open
