"""In-memory handling of session secrets.

Authentication headers observed in the portal's own requests are held only in
a :class:`SessionSecrets` object. It never renders its values in ``repr`` or
``str``, and :meth:`scrub` removes every known secret value from arbitrary
text (exception messages, Playwright call logs) before anything is printed or
stored.
"""

import re

# Header names whose values must never be persisted or displayed.
SECRET_HEADER_NAMES = frozenset({
    "authorization",
    "cookie",
    "set-cookie",
    "x-clientsessionid",
    "proxy-authorization",
    "x-xsrf-token",
    "x-csrf-token",
})

# Header values that are safe to persist in sanitized request metadata.
PERSISTABLE_REQUEST_HEADERS = frozenset({
    "accept",
    "x-clientname",
    "x-clientversion",
    "x-clientlocale",
    "x-claimnumber",
})

_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
_HEADER_LINE = re.compile(
    r"(?im)^(\s*-?\s*(?:authorization|cookie|set-cookie|x-clientsessionid|proxy-authorization)\s*:\s*).*$"
)
REDACTED = "[REDACTED]"


def is_secret_header(name: str) -> bool:
    n = name.lower()
    return n in SECRET_HEADER_NAMES or "token" in n or "session" in n or "auth" in n


class SessionSecrets:
    """Request headers copied from the portal's authenticated traffic. Memory only."""

    __slots__ = ("_headers", "_extra")

    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self._headers: dict[str, str] = {}
        self._extra: set[str] = set()
        if headers:
            self.update(headers)

    def update(self, headers: dict[str, str]) -> None:
        self._headers = {k.lower(): v for k, v in headers.items()}

    def headers(self) -> dict[str, str]:
        return dict(self._headers)

    def has_authorization(self) -> bool:
        return bool(self._headers.get("authorization"))

    def add_values(self, values) -> None:
        """Further secret values to scrub (cookie and localStorage values of a saved session)."""
        self._extra.update(v for v in values if isinstance(v, str) and v)

    def clear(self) -> None:
        self._headers = {}
        self._extra = set()

    def secret_values(self) -> list[str]:
        values = []
        for name, value in self._headers.items():
            if is_secret_header(name) and value:
                values.append(value)
                if value.lower().startswith("bearer "):
                    values.append(value[7:])
        values.extend(self._extra)
        return sorted(set(values), key=len, reverse=True)

    def scrub(self, text: str) -> str:
        return scrub(text, self.secret_values())

    def __repr__(self) -> str:
        return f"<SessionSecrets headers={len(self._headers)} values=redacted>"

    __str__ = __repr__

    def __reduce__(self):  # refuse pickling, which would serialize the values
        raise TypeError("SessionSecrets cannot be serialized")


def scrub(text: str, known_values: list[str] | tuple[str, ...] = ()) -> str:
    for value in known_values:
        if value and len(value) >= 4:
            text = text.replace(value, REDACTED)
    text = _HEADER_LINE.sub(lambda m: m.group(1) + REDACTED, text)
    text = _BEARER.sub("Bearer " + REDACTED, text)
    text = _JWT.sub(REDACTED, text)
    return text
