"""SQLite connection management.

WAL journaling with ``synchronous=FULL`` gives crash-safe commits; foreign keys
are enabled per connection (SQLite does not persist that setting). Evidence
tables carry append-only triggers, which guard against application mistakes but
do not make the database tamper-proof: anyone with file access can rewrite it.
"""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .migrations import LATEST_VERSION, current_version, migrate


def connect(db_path: Path, *, apply_migrations: bool = True, notify=None) -> sqlite3.Connection:
    """Open the archive. Upgrading an existing archive always makes a verified backup first."""
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    new = not db_path.exists()
    conn = sqlite3.connect(db_path, isolation_level=None, timeout=30.0)
    if new:
        os.chmod(db_path, 0o600)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA busy_timeout = 30000")
    if apply_migrations:
        try:
            _upgrade(conn, db_path, notify)
        except BaseException:
            conn.close()
            raise
    for suffix in ("-wal", "-shm"):
        side = db_path.with_name(db_path.name + suffix)
        if side.exists():
            os.chmod(side, 0o600)
    return conn


def _upgrade(conn: sqlite3.Connection, db_path: Path, notify) -> None:
    import json

    from .backup import backup_database
    from .timeutil import now_iso

    before = current_version(conn)
    backup = None
    if 0 < before < LATEST_VERSION:
        # Never migrate an existing archive without a verified copy of it as it was.
        backup = backup_database(conn, db_path.parent / "backups", f"pre-upgrade-schema{before}-to-{LATEST_VERSION}")
    applied = migrate(conn)
    if backup is not None and applied:
        conn.execute("INSERT INTO audit_events(occurred_at, event_type, run_id, detail) VALUES (?,?,?,?)",
                     (now_iso(), "schema_upgraded", None, json.dumps(
                         {"from": before, "to": LATEST_VERSION, "migrations": applied,
                          "backup": backup.path.name, "backup_sha256": backup.sha256}, sort_keys=True)))
        if notify:
            notify(f"Upgraded archive schema {before} -> {LATEST_VERSION}. Backup of the previous archive:"
                   f" {backup.path} (sha256 {backup.sha256[:16]}...)")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` ... ``COMMIT``; any exception rolls the whole unit back."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
