"""Archive upgrades: what would change, and doing it safely.

``plan`` lists pending schema migrations and whether derived links were built by an older linker.
``preview`` rehearses the full upgrade (migrate + rebuild links) on a private scratch copy and reports exactly what
would change in the derived tables, and confirms evidence rows are untouched. ``run`` performs it: verified backup,
migrations, link rebuild when the linker changed, then verification.
"""

import hashlib
import shutil
import sqlite3
import tempfile
from pathlib import Path

from .archive import ArchiveFS
from .config import Settings
from .db import connect
from .migrations import DERIVED_TABLES, LATEST_VERSION, current_version, migrate, pending
from .models import PARSER_VERSION

# Tables whose rows a relink is allowed to add to (audit) or that are bookkeeping, excluded from the evidence check.
_NOT_EVIDENCE = set(DERIVED_TABLES) | {"audit_events", "schema_migrations", "sqlite_sequence"}


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]


def _stale_derived(conn: sqlite3.Connection) -> list[str]:
    from .linker import LINKER_VERSION

    if "claim_links" not in _tables(conn):
        return []
    out = []
    linkers = {r[0] for r in conn.execute("SELECT DISTINCT linker_version FROM claim_links")}
    if linkers - {LINKER_VERSION}:
        out.append(f"links built by {', '.join(sorted(linkers - {LINKER_VERSION}))}; current linker is"
                   f" {LINKER_VERSION}")
    parsers = {r[0] for r in conn.execute("SELECT DISTINCT parser_version FROM claim_keys")}
    if parsers - {PARSER_VERSION}:
        out.append(f"claim keys built by {', '.join(sorted(parsers - {PARSER_VERSION}))}; current parser is"
                   f" {PARSER_VERSION}")
    return out


def plan(settings: Settings) -> dict:
    if not settings.db_path.exists():
        return {"exists": False}
    conn = connect(settings.db_path, apply_migrations=False)
    try:
        return {
            "exists": True,
            "schema_version": current_version(conn),
            "latest_version": LATEST_VERSION,
            "pending": [{"version": m.version, "name": m.name, "release": m.release, "description": m.description}
                        for m in pending(conn)],
            "derived_stale": _stale_derived(conn),
        }
    finally:
        conn.close()


def _evidence_digest(conn: sqlite3.Connection) -> dict[str, str]:
    out = {}
    for t in _tables(conn):
        if t in _NOT_EVIDENCE:
            continue
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({t})")]
        h = hashlib.sha256()
        for row in sorted((repr(tuple(r)) for r in conn.execute(f"SELECT {', '.join(cols)} FROM {t}"))):
            h.update(row.encode())
        out[t] = h.hexdigest()
    return out


def _derived_state(conn: sqlite3.Connection) -> dict:
    if "claim_links" not in _tables(conn):
        return {"links": {}, "keys": set()}
    cols = [r[1] for r in conn.execute("PRAGMA table_info(claim_links)")]
    links = {}
    for r in conn.execute("SELECT * FROM claim_links"):
        d = dict(zip(cols, r))
        n_changes = conn.execute("SELECT COUNT(*) FROM claim_link_changes WHERE link_id = ?",
                                 (d["link_id"],)).fetchone()[0]
        key = (d["scope"], d["from_claim_number"], d["to_claim_number"], d["link_type"])
        links[key] = {k: d.get(k) for k in ("status", "reference_run_id", "from_version_id", "to_version_id",
                                            "retrospective_comparison", "linker_version")} | {"diff_rows": n_changes}
    keys = {tuple(r) for r in conn.execute("SELECT scope, claim_number, claim_base, adjustment_seq FROM claim_keys")}
    return {"links": links, "keys": keys}


def preview(settings: Settings) -> dict:
    """Rehearse the upgrade on a scratch copy; the archive itself is not modified."""
    from .linker import relink

    result = plan(settings)
    if not result.get("exists"):
        return result
    scratch = Path(tempfile.mkdtemp(prefix=".upgrade-preview-", dir=settings.archive_root))
    try:
        src = connect(settings.db_path, apply_migrations=False)
        copy = sqlite3.connect(scratch / "archive.sqlite3", isolation_level=None)
        try:
            src.backup(copy)
        finally:
            src.close()
        copy.row_factory = sqlite3.Row
        copy.execute("PRAGMA foreign_keys = ON")
        before_evidence, before = _evidence_digest(copy), _derived_state(copy)
        migrate(copy)
        will_rebuild = bool(result["pending"] or result["derived_stale"])
        if will_rebuild:
            relink(copy, rebuild=True)
        after_evidence, after = _evidence_digest(copy), _derived_state(copy)
        copy.close()
    finally:
        # The scratch copy holds PHI; it is ours alone and must not linger.
        shutil.rmtree(scratch, ignore_errors=True)

    changed_tables = sorted(t for t in before_evidence if after_evidence.get(t) != before_evidence[t])
    bl, al = before["links"], after["links"]
    result.update({
        "links_rebuilt": will_rebuild,
        "evidence_unchanged": not changed_tables,
        "evidence_tables_changed": changed_tables,
        "links_added": sorted(set(al) - set(bl), key=repr),
        "links_removed": sorted(set(bl) - set(al), key=repr),
        "links_changed": sorted(
            ((k, {f: (bl[k][f], al[k][f]) for f in al[k] if f != "linker_version" and bl[k].get(f) != al[k][f]})
             for k in set(bl) & set(al)), key=repr),
        "keys_added": len(after["keys"] - before["keys"]),
        "keys_removed": len(before["keys"] - after["keys"]),
    })
    result["links_changed"] = [(k, d) for k, d in result["links_changed"] if d]
    return result


def run(settings: Settings, notify=print) -> dict:
    """Backup, migrate, rebuild links if the linker changed, verify. Caller holds the archive lock."""
    from .linker import relink
    from .verify import verify_all

    before = plan(settings)
    if not before.get("exists"):
        return {"exists": False}
    conn = connect(settings.db_path, notify=notify)  # makes the verified pre-upgrade backup when needed
    try:
        rebuilt = None
        if not before["pending"] and before["derived_stale"]:
            from .backup import backup_database

            b = backup_database(conn, settings.archive_root / "backups", "pre-relink")
            notify(f"Backup before rebuilding links: {b.path} (sha256 {b.sha256[:16]}...)")
        if before["pending"] or before["derived_stale"]:
            rebuilt = relink(conn, rebuild=True)
        report = verify_all(conn, ArchiveFS(settings.archive_root))
        return {"exists": True, "from": before["schema_version"], "to": current_version(conn),
                "migrations": [m["version"] for m in before["pending"]], "rebuilt": rebuilt,
                "verify_errors": len(report.errors), "verify_warnings": len(report.problems) - len(report.errors)}
    finally:
        conn.close()
