"""Filesystem evidence archive.

Layout (relative to the archive root)::

    archive.sqlite3
    captures/<run-id>/index/my-claims.json
    captures/<run-id>/claims/<claim-number>.json
    captures/<run-id>/manifest.json
    captures/<run-id>/quarantine/      (orphans and interrupted temp files, moved, never deleted)
    reports/
    backups/

Files are written to a temporary name, fsynced, then published with a
no-clobber hard link (or an existence-checked rename where links are not
supported), made read-only, and the directory is fsynced. Existing evidence is
never overwritten: a second response for the same claim in one run gets
``<claim>.2.json``. Filenames carry only claim numbers, never names,
diagnoses or provider details.
"""

import errno
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from .timeutil import compact, utc_now

DIR_MODE = 0o700
FILE_MODE = 0o400
TEMP_MARKER = ".tmp-"
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class ArchiveError(RuntimeError):
    pass


def safe_component(claim_number: str) -> str:
    if _SAFE_COMPONENT.match(claim_number):
        return claim_number
    import hashlib

    return "claim-" + hashlib.sha256(claim_number.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class ArchiveFS:
    root: Path

    def ensure_layout(self) -> None:
        for d in (self.root, self.root / "captures", self.root / "reports", self.root / "backups"):
            d.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
            os.chmod(d, DIR_MODE)

    def abs(self, rel: str) -> Path:
        path = (self.root / rel).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise ArchiveError("archive path escapes archive root")
        return path

    def run_dir_rel(self, run_id: str) -> str:
        return f"captures/{run_id}"

    def run_dir(self, run_id: str) -> Path:
        return self.root / self.run_dir_rel(run_id)

    def ensure_run_dir(self, run_id: str) -> None:
        for sub in ("", "index", "claims"):
            d = self.run_dir(run_id) / sub
            d.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
            os.chmod(d, DIR_MODE)

    def allocate(self, run_id: str, kind: str, stem: str, ext: str = ".json") -> str:
        """Return an unused relative path ``captures/<run>/<kind>/<stem>[.<n>]<ext>``."""
        base = f"{self.run_dir_rel(run_id)}/{kind}" if kind else self.run_dir_rel(run_id)
        n = 1
        while True:
            name = f"{stem}{ext}" if n == 1 else f"{stem}.{n}{ext}"
            rel = f"{base}/{name}"
            if not (self.root / rel).exists() and not self._quarantined(run_id, name):
                return rel
            n += 1

    def _quarantined(self, run_id: str, name: str) -> bool:
        q = self.run_dir(run_id) / "quarantine"
        return q.is_dir() and any(p.name.startswith(name + ".") for p in q.iterdir())

    def write_new(self, rel: str, data: bytes) -> Path:
        """Atomically publish ``data`` at ``rel``. Refuses to replace an existing file."""
        final = self.abs(rel)
        final.parent.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
        tmp = final.with_name(f".{final.name}{TEMP_MARKER}{uuid.uuid4().hex}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, final)
        except FileExistsError:
            raise ArchiveError(f"refusing to overwrite existing evidence file {rel}") from None
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV):
                raise
            if final.exists():
                raise ArchiveError(f"refusing to overwrite existing evidence file {rel}") from None
            os.rename(tmp, final)
        else:
            # The published hard link now holds the data; the temp name is ours alone.
            os.unlink(tmp)
        os.chmod(final, FILE_MODE)
        _fsync_dir(final.parent)
        return final

    def read(self, rel: str) -> bytes:
        return self.abs(rel).read_bytes()

    def list_run_files(self, run_id: str) -> list[str]:
        d = self.run_dir(run_id)
        if not d.is_dir():
            return []
        out = []
        for p in sorted(d.rglob("*")):
            if p.is_file():
                out.append(p.relative_to(self.root).as_posix())
        return out

    def list_run_ids(self) -> list[str]:
        caps = self.root / "captures"
        if not caps.is_dir():
            return []
        return sorted(p.name for p in caps.iterdir() if p.is_dir())

    def quarantine(self, rel: str, reason: str) -> str:
        """Move a file into the run's quarantine folder. Never deletes."""
        src = self.abs(rel)
        parts = Path(rel).parts
        if len(parts) < 3 or parts[0] != "captures":
            raise ArchiveError("only capture files can be quarantined")
        qdir = self.root / parts[0] / parts[1] / "quarantine"
        qdir.mkdir(exist_ok=True, mode=DIR_MODE)
        name = src.name.lstrip(".")
        dest = qdir / f"{name}.{reason}.{compact(utc_now())}.{uuid.uuid4().hex[:8]}"
        os.rename(src, dest)
        _fsync_dir(qdir)
        _fsync_dir(src.parent)
        return dest.relative_to(self.root).as_posix()


def is_temp_file(rel: str) -> bool:
    return TEMP_MARKER in Path(rel).name


def is_quarantined(rel: str) -> bool:
    return "/quarantine/" in rel


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
