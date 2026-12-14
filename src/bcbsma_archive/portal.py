"""The seam between session acquisition and API retrieval.

The collector depends only on :class:`PortalSession`. The Playwright adapter
(:mod:`bcbsma_archive.browser`) implements it against the live portal; tests
implement it with scripted responses.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from urllib.parse import urlsplit

from .credentials import PERSISTABLE_REQUEST_HEADERS

ENDPOINT_INDEX = "my-claims"
ENDPOINT_DETAILS = "claim-details"
# Observed 2026-11-12: the SHP page's listing, on the same v1 base as the claims endpoints.
ENDPOINT_EOB_LIST = "my-eobs"

# Response headers persisted as metadata. Anything else (notably set-cookie) is dropped.
RESPONSE_HEADER_ALLOWLIST = frozenset({
    "content-type",
    "content-length",
    "content-encoding",
    "content-language",
    "date",
    "etag",
    "last-modified",
    "cache-control",
    "expires",
    "vary",
    "retry-after",
    "x-request-id",
    "x-correlation-id",
})


def endpoint_url(api_base: str, endpoint: str) -> str:
    return f"{api_base.rstrip('/')}/{endpoint}"


def is_endpoint(url: str, api_base: str, endpoint: str) -> bool:
    target = urlsplit(endpoint_url(api_base, endpoint))
    got = urlsplit(url)
    return got.netloc.lower() == target.netloc.lower() and got.path.rstrip("/") == target.path


class TransportError(RuntimeError):
    """Network-level failure. Messages are scrubbed of secrets before construction."""


class SessionUnavailable(RuntimeError):
    """Interactive authentication could not be completed."""


class SessionRejected(SessionUnavailable):
    """A saved session did not yield the portal's own successful claims index.

    ``definitive`` is True when the portal's own API refused it (401/403 on the index), so the saved state is known
    to be stale; False for a login-looking page, a timeout or another error. ``detail`` holds diagnostics for the
    audit event (host+path hops, timings, fixed labels; never query strings, cookies or tokens).
    """

    def __init__(self, reason: str, *, definitive: bool, detail: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.definitive = definitive
        self.detail = dict(detail or {})


@dataclass(frozen=True)
class HttpResult:
    method: str
    url: str
    status: int
    headers: dict[str, str]
    body: bytes
    retrieved_at: datetime
    acquisition: str  # "observed" (portal's own request) or "requested" (collector)
    request_header_names: tuple[str, ...] = ()
    request_header_values: dict[str, str] = field(default_factory=dict)

    def __repr__(self) -> str:  # never dump bodies or headers into logs
        return f"<HttpResult {self.method} {urlsplit(self.url).path} status={self.status} bytes={len(self.body)}>"

    def request_metadata(self) -> dict:
        parts = urlsplit(self.url)
        return {
            "method": self.method,
            "host": parts.netloc,
            "path": parts.path,
            "query_keys": sorted({kv.split("=", 1)[0] for kv in parts.query.split("&") if kv}),
            "header_names": sorted({h.lower() for h in self.request_header_names}),
            "headers": {
                k.lower(): v for k, v in self.request_header_values.items() if k.lower() in PERSISTABLE_REQUEST_HEADERS
            },
            "acquisition": self.acquisition,
        }

    def response_metadata(self) -> dict:
        return {
            "headers": {k.lower(): v for k, v in self.headers.items() if k.lower() in RESPONSE_HEADER_ALLOWLIST},
            "body_bytes": len(self.body),
            "body_representation": "decoded-entity-body",
        }

    def header(self, name: str) -> str | None:
        name = name.lower()
        for k, v in self.headers.items():
            if k.lower() == name:
                return v
        return None


class PortalSession(Protocol):
    def observed_index(self) -> HttpResult | None:
        """The portal's own my-claims response observed during login, if any."""

    def get(self, endpoint: str, extra_headers: dict[str, str] | None = None) -> HttpResult:
        """Issue a GET to an API endpoint using the authenticated session."""

    def get_url(self, url: str, extra_headers: dict[str, str] | None = None) -> HttpResult:
        """Issue a GET to an absolute API URL (an endpoint outside the v1 base, e.g. v3 eob-document)."""

    def sleep(self, seconds: float) -> None:
        ...

    def scrub(self, text: str) -> str:
        """Remove secret values known to this session from ``text``."""

    def close(self) -> None:
        ...
