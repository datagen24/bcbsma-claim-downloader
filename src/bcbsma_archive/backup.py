"""Consistent, verified database backups.

A backup is a SQLite online backup (consistent even while the archive is open), converted to the rollback journal
so it is a single self-contained file, integrity-checked, made read-only, and accompanied by a ``.sha256`` file.
Backups are never overwritten or deleted by the tool.

Every upgrade of an existing archive makes one first (``pre-upgrade``); ``bcbsma backup`` makes one on demand.
The archive's evidence files under ``captures/`` are not copied: they never change after they are written, and
``bcbsma verify`` checks them against the hashes in the database. For an off-machine copy of everything, use
snapshots or an encrypted disk.
"""

import hashlib
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .timeutil import compact, utc_now


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    sha256: str
    schema_version: int
    size_bytes: int


def backup_database(conn: sqlite3.Connection, dest_dir: Path, reason: str) -> BackupInfo:
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    schema = conn.execute("PRAGMA user_version").fetchone()[0]
    base = f"archive-{compact(utc_now())}-{reason}"
    name, n = f"{base}.sqlite3", 1
    while (dest_dir / name).exists():
        n += 1
        name = f"{base}-{n}.sqlite3"
    dest = dest_dir / name
    tmp = dest_dir / f".{name}.partial"
    out = sqlite3.connect(tmp)
    try:
        conn.backup(out)
        out.execute("PRAGMA journal_mode = DELETE")
        check = out.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise BackupError(f"backup failed integrity_check: {check}")
        if out.execute("PRAGMA user_version").fetchone()[0] != schema:
            raise BackupError("backup schema version differs from the source")
    finally:
        out.close()
    os.rename(tmp, dest)
    os.chmod(dest, 0o400)
    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    side = dest.with_name(dest.name + ".sha256")
    side.write_text(f"{digest}  {dest.name}\n", "utf-8")
    os.chmod(side, 0o400)
    return BackupInfo(dest, digest, schema, dest.stat().st_size)


def verify_backup(path: Path) -> list[str]:
    """Check a backup against its .sha256 file and SQLite's integrity check."""
    problems = []
    side = path.with_name(path.name + ".sha256")
    if not side.is_file():
        problems.append("no .sha256 file")
    elif side.read_text("utf-8").split()[0] != hashlib.sha256(path.read_bytes()).hexdigest():
        problems.append("hash does not match .sha256 file")
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        try:
            check = c.execute("PRAGMA integrity_check").fetchone()[0]
            if check != "ok":
                problems.append(f"integrity_check: {check}")
        finally:
            c.close()
    except sqlite3.Error as exc:
        problems.append(f"cannot open: {type(exc).__name__}")
    return problems
