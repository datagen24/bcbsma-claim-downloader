"""Saved portal sessions, held in the macOS Keychain.

A saved session is the browser's Playwright ``storage_state`` (cookies and
``localStorage``) after a successful login, plus the portal tab's
``sessionStorage`` under :data:`SESSION_STORAGE_KEY` (Playwright does not
capture it; the browser adapter does). It lets a later capture skip the
interactive login and MFA until the portal rejects it.

Storage design:

* The state never touches disk. ``context.storage_state()`` is called without a
  path, and the dict is passed straight to ``new_context(storage_state=...)``.
* It is held only in the user's Keychain, as generic-password items written by
  ``/usr/bin/security``. Secret data is sent on ``security -i``'s **stdin**,
  never on a command line (``ps`` shows argv). ``security -i`` accepts lines of
  about 4 KB, so the zlib-compressed, base64-encoded state is split into chunks
  of :data:`CHUNK_CHARS` characters, one Keychain item each.
* A write puts the chunks under a new random generation, then writes the
  manifest (saved-at, scope, portal host, chunk count, SHA-256 and counts; no
  secret values), then deletes the previous generation. A read checks the
  digest; a missing chunk or a mismatch means "no usable session".
* ``security``'s stdout and stderr are never shown, logged or put into an
  exception: on a failed ``-i`` command it echoes the input line, which would
  be the secret. Errors carry the exit status only.

Keychain items are encrypted at rest and stay out of the archive, snapshots,
Dropbox and logs. They are readable by any process running as this macOS user
(an item created by ``security`` grants ``security`` access), so this is not
isolation from other code you run.
"""

import base64
import hashlib
import json
import re
import secrets
import shutil
import subprocess
import sys
import zlib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Callable, Protocol

from .timeutil import iso, utc_now

SERVICE = "bcbsma-claims-archive.portal-session"
CHUNK_CHARS = 2000
# security -i rejects longer lines (measured: 3,500 characters accepted, 4,000 not).
_MAX_LINE = 3400
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
FORMAT = 1
# Extra storage_state key holding {"origin": ..., "items": [[name, value], ...]} for the portal tab.
SESSION_STORAGE_KEY = "bcbsmaSessionStorage"


class SessionStoreError(RuntimeError):
    """Keychain access failed. Messages never contain stored data or security's output."""


@dataclass(frozen=True)
class SavedSessionInfo:
    """What may be shown about a saved session: never cookie or token values."""

    scope: str
    portal_host: str
    saved_at: str
    cookies: int
    origins: int
    earliest_cookie_expiry: str | None
    stored_bytes: int

    def as_dict(self) -> dict:
        return asdict(self)


class SessionStore(Protocol):
    def load(self, scope: str, portal_host: str) -> tuple[dict, SavedSessionInfo] | None:
        """The saved storage_state and its info, or None. Unreadable data is cleared and reported as None."""

    def save(self, scope: str, portal_host: str, state: dict) -> SavedSessionInfo:
        ...

    def info(self, scope: str, portal_host: str) -> SavedSessionInfo | None:
        ...

    def clear(self, scope: str, portal_host: str) -> bool:
        """Remove the saved session. True if one existed."""

    def describe(self) -> str:
        """Where sessions are kept (for operator output)."""


def describe_state(scope: str, portal_host: str, state: dict, stored_bytes: int) -> SavedSessionInfo:
    cookies = state.get("cookies") or []
    expiries = [c.get("expires") for c in cookies if isinstance(c.get("expires"), (int, float)) and c["expires"] > 0]
    earliest = iso(datetime.fromtimestamp(min(expiries), timezone.utc)) if expiries else None
    return SavedSessionInfo(scope=scope, portal_host=portal_host, saved_at=iso(utc_now()), cookies=len(cookies),
                            origins=len(state.get("origins") or []), earliest_cookie_expiry=earliest,
                            stored_bytes=stored_bytes)


_SECRETISH_KEY = re.compile(r"(?i)(token|auth|session|sess|jwt|secret|key|id$|_id|credential|okta|oidc)")


def state_secret_values(state: dict | None) -> list[str]:
    """Cookie and localStorage values of a storage_state that are scrubbed from errors and stored failure bodies.

    Every cookie and sessionStorage value of 8+ characters (session material). localStorage values only when the key
    looks secret, or the value is a long unbroken string that is not a URL, so ordinary settings (a locale, a flag, a
    page URL) are not redacted out of preserved evidence text.
    """
    values: list[str] = []
    for c in (state or {}).get("cookies") or []:
        v = c.get("value")
        if isinstance(v, str) and len(v) >= 8:
            values.append(v)
    ss = (state or {}).get(SESSION_STORAGE_KEY)
    for item in (ss.get("items") or []) if isinstance(ss, dict) else []:
        if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[1], str) and len(item[1]) >= 8:
            values.append(item[1])  # sessionStorage is where single-page apps keep tokens: scrub every value
    for o in (state or {}).get("origins") or []:
        for item in o.get("localStorage") or []:
            v, name = item.get("value"), str(item.get("name") or "")
            if not isinstance(v, str) or len(v) < 8:
                continue
            long_opaque = len(v) >= 24 and not any(ch.isspace() for ch in v) and not v.startswith(("http:", "https:"))
            if _SECRETISH_KEY.search(name) or long_opaque:
                values.append(v)
    return values


def _key(scope: str, portal_host: str) -> str:
    return hashlib.sha256(f"{scope}\0{portal_host.lower()}".encode()).hexdigest()[:24]


def encode_state(state: dict) -> str:
    return base64.b64encode(zlib.compress(json.dumps(state, separators=(",", ":")).encode(), 9)).decode("ascii")


def decode_state(blob: str) -> dict:
    return json.loads(zlib.decompress(base64.b64decode(blob, validate=True)))


Runner = Callable[..., subprocess.CompletedProcess]


class KeychainStore:
    """:class:`SessionStore` backed by ``/usr/bin/security`` (macOS only)."""

    def __init__(self, keychain: str | None = None, *, runner: Runner = subprocess.run,
                 security: str = "/usr/bin/security") -> None:
        if keychain is not None and '"' in keychain:
            raise ValueError("keychain path must not contain double quotes")
        self.keychain = keychain
        self._run = runner
        self._security = security

    def describe(self) -> str:
        return f"macOS Keychain ({self.keychain or 'default keychain'}), service {SERVICE}"

    # -- low level ----------------------------------------------------------

    def _call(self, argv: list[str], **kw) -> subprocess.CompletedProcess:
        """Run security; a missing binary or a hang (e.g. an unanswered unlock prompt) is a SessionStoreError."""
        try:
            return self._run(argv, capture_output=True, text=True, **kw)
        except subprocess.TimeoutExpired:
            raise SessionStoreError("Keychain access timed out (is the keychain locked?)") from None
        except OSError as exc:
            raise SessionStoreError(f"Keychain tool unavailable ({type(exc).__name__})") from None

    def _kc_args(self) -> list[str]:
        return [self.keychain] if self.keychain else []

    def _read(self, account: str) -> str | None:
        r = self._call([self._security, "find-generic-password", "-s", SERVICE, "-a", account, "-w",
                        *self._kc_args()], timeout=30)
        if r.returncode == 44:  # errSecItemNotFound
            return None
        if r.returncode != 0:
            raise SessionStoreError(f"Keychain read failed (security exit {r.returncode})")
        return r.stdout.strip()

    def _delete(self, account: str) -> bool:
        r = self._call([self._security, "delete-generic-password", "-s", SERVICE, "-a", account, *self._kc_args()],
                       timeout=30)
        return r.returncode == 0

    def _write_many(self, items: list[tuple[str, str]]) -> None:
        kc = f' "{self.keychain}"' if self.keychain else ""
        lines = []
        for account, data in items:
            if not (_SAFE_NAME.match(account) and re.fullmatch(r"[A-Za-z0-9+/=]+", data)):
                raise SessionStoreError("refusing to write an unsafe Keychain item name or value")
            line = f"add-generic-password -U -s {SERVICE} -a {account} -w {data}{kc}"
            if len(line) > _MAX_LINE:
                raise SessionStoreError("Keychain command line too long")
            lines.append(line)
        r = self._call([self._security, "-i"], input="\n".join(lines) + "\n", timeout=60)
        if r.returncode != 0:
            raise SessionStoreError(f"Keychain write failed (security exit {r.returncode})")

    def _manifest(self, key: str) -> dict | None:
        raw = self._read(f"{key}.m")
        if raw is None:
            return None
        try:
            m = json.loads(base64.b64decode(raw, validate=True))
            if m.get("format") != FORMAT:
                return None
            return m
        except (ValueError, TypeError):
            return None

    # -- SessionStore ---------------------------------------------------------

    def info(self, scope: str, portal_host: str) -> SavedSessionInfo | None:
        m = self._manifest(_key(scope, portal_host))
        return SavedSessionInfo(**m["info"]) if m else None

    def load(self, scope: str, portal_host: str) -> tuple[dict, SavedSessionInfo] | None:
        key = _key(scope, portal_host)
        m = self._manifest(key)
        if m is None:
            return None
        parts = []
        for i in range(int(m["chunks"])):
            part = self._read(f"{key}.{m['gen']}.{i}")
            if part is None:
                self.clear(scope, portal_host)
                return None
            parts.append(part)
        blob = "".join(parts)
        if hashlib.sha256(blob.encode()).hexdigest() != m["sha256"]:
            self.clear(scope, portal_host)
            return None
        try:
            state = decode_state(blob)
        except (ValueError, zlib.error):
            self.clear(scope, portal_host)
            return None
        return state, SavedSessionInfo(**m["info"])

    def save(self, scope: str, portal_host: str, state: dict) -> SavedSessionInfo:
        key = _key(scope, portal_host)
        old = self._manifest(key)
        blob = encode_state(state)
        gen = secrets.token_hex(4)
        chunks = [blob[i:i + CHUNK_CHARS] for i in range(0, len(blob), CHUNK_CHARS)] or [""]
        info = describe_state(scope, portal_host, state, len(blob))
        manifest = {"format": FORMAT, "gen": gen, "chunks": len(chunks),
                    "sha256": hashlib.sha256(blob.encode()).hexdigest(), "info": info.as_dict()}
        m_blob = base64.b64encode(json.dumps(manifest, sort_keys=True).encode()).decode("ascii")
        if not chunks[0]:
            raise SessionStoreError("refusing to save an empty session")
        try:
            # Several commands per security -i call, all well inside the line limit.
            for i in range(0, len(chunks), 8):
                self._write_many([(f"{key}.{gen}.{j}", chunks[j]) for j in range(i, min(i + 8, len(chunks)))])
            self._write_many([(f"{key}.m", m_blob)])
            # Read back before dropping the previous generation.
            loaded = self.load(scope, portal_host)
            if loaded is None or loaded[0] != state:
                raise SessionStoreError("Keychain read-back did not match what was saved")
        except BaseException:
            # A half-written session must not be reused, and the previous one must not linger unreferenced:
            # drop the new chunks, the manifest and the old generation. The next run needs a login.
            for g, n in ((gen, len(chunks)), *(((old["gen"], int(old.get("chunks", 0))),) if old else ())):
                for i in range(n):
                    try:
                        self._delete(f"{key}.{g}.{i}")
                    except SessionStoreError:
                        pass
            try:
                self._delete(f"{key}.m")
            except SessionStoreError:
                pass
            raise
        if old and old.get("gen") != gen:
            for i in range(int(old.get("chunks", 0))):
                self._delete(f"{key}.{old['gen']}.{i}")
        return info

    def clear(self, scope: str, portal_host: str) -> bool:
        key = _key(scope, portal_host)
        m = self._manifest(key)
        existed = self._delete(f"{key}.m")
        if m:
            for i in range(int(m.get("chunks", 0))):
                self._delete(f"{key}.{m['gen']}.{i}")
        return existed or m is not None


def default_store() -> SessionStore | None:
    """The store for this platform, or None where session reuse is unsupported."""
    if sys.platform != "darwin" or not shutil.which("security"):
        return None
    return KeychainStore()
