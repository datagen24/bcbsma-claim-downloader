"""Document discovery: observe what the portal itself requests while the operator opens EOB/SHP documents.

Nothing here requests a document or guesses an endpoint. After the usual interactive login, the visible browser
stays open; the operator navigates the portal by hand (a claim's EOB from the claims page, the SHP page, ...) and
presses Enter in the terminal when done. Meanwhile every response from a BCBSMA host is logged with sanitized
metadata, and the bodies of document-like responses (PDF, attachments, downloads) and of non-claims API JSON
responses are preserved byte for byte.

Output, under ``<archive>/discovery/<UTC stamp>/`` (outside ``captures/``; not part of any capture run)::

    network-log.json         sanitized metadata of every observed response, in order
    bodies/<n>-<sha12>.<ext> preserved bodies, read-only
    DISCOVERY_MANIFEST.json  SHA-256 and size of every file above

Sanitization of the log: header *names* only, except an allowlist of response header values (content-type,
content-length, cache headers); query *keys* only; path segments that look like identifiers are replaced by
``{id:<sha256-8>}`` (so equal identifiers stay recognisable without being disclosed); a content-disposition
filename is reduced to its extension. The preserved bodies are PHI and stay in the archive.
"""

import json
import os
import re
import select
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .archive import DIR_MODE, FILE_MODE
from .hashing import sha256_hex
from .timeutil import compact, now_iso, utc_now

LOG_FORMAT = 2
IDENTIFIER_HEADERS = frozenset({"x-claimnumber", "x-documentid", "x-eobid", "x-memberid"})
_ID_SEGMENT = re.compile(r"^(?=.*\d)[A-Za-z0-9_.~-]{6,}$")
_RESPONSE_VALUE_ALLOWLIST = ("content-type", "content-length", "cache-control", "expires", "last-modified", "etag",
                             "content-encoding", "x-frame-options")
_SKIP_TYPES = {"image", "font", "stylesheet", "media", "manifest", "texttrack", "websocket", "eventsource", "ping"}
_DOC_TYPES = ("application/pdf", "application/octet-stream", "application/x-pdf", "application/force-download")


def sanitize_path(path: str) -> str:
    out = []
    for seg in path.split("/"):
        if _ID_SEGMENT.match(seg) and not seg.lower().endswith((".js", ".css", ".html", ".json")):
            out.append("{id:" + sha256_hex(seg.encode("utf-8"))[:8] + "}")
        else:
            out.append(seg)
    return "/".join(out)


def _query_keys(url: str) -> list[str]:
    return sorted({kv.split("=", 1)[0] for kv in urlsplit(url).query.split("&") if kv})


def _disposition(value: str | None) -> dict | None:
    if not value:
        return None
    kind = value.split(";", 1)[0].strip().lower()
    m = re.search(r"filename\*?=([^;]+)", value, re.I)
    ext = None
    if m:
        name = m.group(1).strip().strip('"').rsplit("'", 1)[-1]
        ext = Path(name).suffix.lower() or None
    return {"type": kind, "filename_present": bool(m), "filename_extension": ext}


def is_document_like(content_type: str | None, disposition: str | None) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    return ct in _DOC_TYPES or ct.endswith("/pdf") or bool(disposition and "attachment" in disposition.lower())


@dataclass
class DiscoverySession:
    root: Path
    hosts_suffixes: tuple[str, ...]
    claims_paths: tuple[str, ...] = ("/my-claims", "/claim-details")
    # JSON bodies kept besides documents: the claims API family only (not analytics or page configuration).
    preserve_json_prefixes: tuple[str, ...] = ("/digital/user-claims/",)
    entries: list[dict] = field(default_factory=list)
    _pending: list = field(default_factory=list)
    _n: int = 0

    def __post_init__(self) -> None:
        self.dir = self.root / "discovery" / compact(utc_now())
        n = 1
        while self.dir.exists():
            n += 1
            self.dir = self.root / "discovery" / f"{compact(utc_now())}-{n}"
        (self.dir / "bodies").mkdir(parents=True, mode=DIR_MODE)
        os.chmod(self.dir, DIR_MODE)

    # -- event handlers (must not call Playwright: only queue) --------------------

    def on_response(self, response) -> None:
        self._pending.append(("response", response))

    def on_download(self, download) -> None:
        self._pending.append(("download", download))

    def on_page(self, page) -> None:
        page.on("download", self.on_download)
        self.entries.append({"seq": self._next(), "kind": "page_opened", "at": now_iso()})

    # -- draining (called from the main loop, where Playwright calls are allowed) --

    def _next(self) -> int:
        self._n += 1
        return self._n

    def _ours(self, url: str) -> bool:
        host = urlsplit(url).hostname or ""
        return any(host == s or host.endswith("." + s) for s in self.hosts_suffixes)

    def drain(self) -> None:
        while self._pending:
            kind, obj = self._pending.pop(0)
            try:
                if kind == "response":
                    self._record_response(obj)
                else:
                    self._record_download(obj)
            except Exception as exc:  # never lose the session over one event
                self.entries.append({"seq": self._next(), "kind": f"{kind}_error", "at": now_iso(),
                                     "error": type(exc).__name__})

    def _record_response(self, r) -> None:
        url = r.url
        req = r.request
        rtype = req.resource_type
        headers = {k.lower(): v for k, v in r.headers.items()}
        document_like = is_document_like(headers.get("content-type"), headers.get("content-disposition"))
        # Documents may be served from a host other than BCBSMA's (a print or document vendor): keep those too.
        if not document_like and (not self._ours(url) or rtype in _SKIP_TYPES):
            return
        p = urlsplit(url)
        entry = {
            "seq": self._next(), "kind": "response", "at": now_iso(), "method": req.method, "resource_type": rtype,
            "host": p.hostname, "bcbsma_host": self._ours(url), "path": sanitize_path(p.path), "query_keys": _query_keys(url),
            "status": r.status, "request_header_names": sorted({h.lower() for h in req.headers}),
            "request_identifier_hashes": self._identifier_hashes(req),
            "response_headers": {k: headers[k] for k in _RESPONSE_VALUE_ALLOWLIST if k in headers},
            "response_header_names": sorted(headers),
            "content_disposition": _disposition(headers.get("content-disposition")),
            "redirected_from": (sanitize_path(urlsplit(req.redirected_from.url).path)
                                if req.redirected_from is not None else None),
            "frame_path": None, "body": None,
        }
        try:
            entry["frame_path"] = sanitize_path(urlsplit(r.frame.url).path)
        except Exception:
            pass
        if 300 <= r.status < 400:
            loc = headers.get("location")
            entry["redirect_location"] = ({"host": urlsplit(loc).hostname, "path": sanitize_path(urlsplit(loc).path),
                                           "query_keys": _query_keys(loc)} if loc else None)
        else:
            ct = headers.get("content-type", "")
            api_json = (rtype in ("xhr", "fetch") and "json" in ct.lower()
                        and p.path.startswith(self.preserve_json_prefixes)
                        and not p.path.rstrip("/").endswith(self.claims_paths))
            if document_like or api_json:
                try:
                    body = r.body()
                except Exception as exc:
                    entry["body"] = {"preserved": False, "error": type(exc).__name__}
                else:
                    entry["body"] = self._save(body, entry["seq"], ct)
        self.entries.append(entry)

    @staticmethod
    def _identifier_hashes(req) -> dict:
        """SHA-256 prefixes of identifying request header values (e.g. X-ClaimNumber), never the values: enough to
        tell which candidate identifier the portal sent, by hashing the candidates the same way."""
        try:
            headers = req.all_headers()
        except Exception:
            headers = req.headers
        return {k.lower(): sha256_hex(v.encode("utf-8"))[:16] for k, v in headers.items()
                if k.lower() in IDENTIFIER_HEADERS}

    def _record_download(self, d) -> None:
        seq = self._next()
        entry = {"seq": seq, "kind": "download", "at": now_iso(),
                 "url_host": urlsplit(d.url).hostname, "url_path": sanitize_path(urlsplit(d.url).path),
                 "url_query_keys": _query_keys(d.url),
                 "suggested_extension": Path(d.suggested_filename).suffix.lower() or None}
        failure = d.failure()
        if failure:
            entry["body"] = {"preserved": False, "error": f"download failed: {failure}"[:200]}
        else:
            data = Path(d.path()).read_bytes()
            entry["body"] = self._save(data, seq, "application/pdf" if data[:5] == b"%PDF-" else "")
        self.entries.append(entry)

    def _save(self, body: bytes, seq: int, content_type: str) -> dict:
        digest = sha256_hex(body)
        ext = ".pdf" if body[:5] == b"%PDF-" else ".json" if "json" in content_type.lower() else ".bin"
        rel = f"bodies/{seq:04d}-{digest[:12]}{ext}"
        path = self.dir / rel
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(path, FILE_MODE)
        return {"preserved": True, "file": rel, "sha256": digest, "size_bytes": len(body),
                "pdf_magic": body[:5] == b"%PDF-", "pdf_eof_marker": b"%%EOF" in body[-2048:]}

    def finish(self, reason: str) -> Path:
        self.drain()
        log = {"log_format": LOG_FORMAT, "finished_at": now_iso(), "end_reason": reason,
               "note": ("Sanitized metadata of responses the portal itself requested while the operator browsed."
                        " Path identifiers are SHA-256 prefixes; header and query values are omitted."),
               "entries": self.entries}
        (self.dir / "network-log.json").write_bytes((json.dumps(log, indent=2) + "\n").encode("utf-8"))
        files = sorted(p for p in self.dir.rglob("*") if p.is_file())
        manifest = {"generated_at": now_iso(), "files": [
            {"path": p.relative_to(self.dir).as_posix(), "sha256": sha256_hex(p.read_bytes()),
             "size_bytes": p.stat().st_size} for p in files]}
        (self.dir / "DISCOVERY_MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n", "utf-8")
        for p in self.dir.rglob("*"):
            if p.is_file():
                os.chmod(p, FILE_MODE)
        return self.dir


def run_discovery(portal, archive_root: Path, minutes: float, progress=print, *, stdin=None,
                  wait_ms: int = 500) -> Path:
    """Attach observers to an opened :class:`PlaywrightPortal` (or a saved-session ``ManagedPortal`` wrapping one)
    and record until Enter, timeout or window close."""
    portal = getattr(portal, "_portal", portal)
    ctx = portal._context
    hosts = tuple(sorted({urlsplit(portal.settings.portal_start_url).hostname or "",
                          urlsplit(portal.settings.api_base).hostname or ""} | {"bluecrossma.com"}))
    session = DiscoverySession(archive_root, tuple(h for h in hosts if h))
    ctx.on("response", session.on_response)
    ctx.on("page", session.on_page)
    for page in ctx.pages:
        page.on("download", session.on_download)
    stdin = sys.stdin if stdin is None else stdin
    progress("Recording. In the browser, open the documents you want examined (claims, SHP, authorizations pages).")
    progress("Finish by pressing Enter here or by closing the browser window.")
    deadline = time.monotonic() + minutes * 60
    reason = "timeout"
    try:
        while True:
            open_pages = [p for p in ctx.pages if not p.is_closed()]
            if not open_pages:
                reason = "browser window closed"
                break
            try:
                open_pages[0].wait_for_timeout(wait_ms)  # lets Playwright deliver events
            except Exception as exc:  # the page, context or browser closed while waiting
                if "closed" in str(exc).lower():
                    reason = "browser window closed"
                    break
                raise
            session.drain()
            if time.monotonic() >= deadline:
                break
            try:
                ready = select.select([stdin], [], [], 0)[0] if stdin is not None else []
            except (OSError, ValueError, TypeError):
                ready = []
            if ready:
                stdin.readline()
                reason = "operator pressed Enter"
                break
    except KeyboardInterrupt:
        reason = "operator interrupt"
    except Exception as exc:  # noqa: BLE001 - the log of what was seen must still be written
        reason = f"recording stopped by an error: {type(exc).__name__}"
    # Always write the log and manifest: bodies already preserved are useless without their metadata.
    try:
        session.drain()
    except Exception:  # noqa: BLE001
        pass
    return session.finish(reason)
