"""CSV and JSON exports of normalized data. Exports are derived, not evidence."""

import base64
import csv
import io
import json
import sqlite3
from pathlib import Path

from . import reports
from .archive import ArchiveFS
from .timeutil import compact, now_iso, utc_now

TABLES = ("claims", "services", "changes", "observations", "runs")


def _query(conn: sqlite3.Connection, table: str) -> list[dict]:
    if table == "claims":
        return reports.current_claims(conn)
    if table == "services":
        return reports.with_member(conn, [dict(r) for r in conn.execute(
            "SELECT v.scope, v.claim_number, v.version_seq, s.* FROM claim_services s JOIN claim_versions v USING (version_id)"
            " ORDER BY v.scope, v.claim_number, v.version_seq, s.position")])
    if table == "changes":
        same = [dict(r, change_source="same claim number", link_type=None, from_claim_number=r["claim_number"])
                for r in conn.execute("SELECT * FROM claim_changes ORDER BY change_id")]
        linked = [dict(r, change_source="reprocessing link (inferred)") for r in conn.execute(
            "SELECT c.*, l.link_type, l.from_claim_number FROM claim_link_changes c JOIN claim_links l"
            " USING (link_id) ORDER BY c.change_id")]
        membership = [dict(r, change_source="index membership", link_type=None, from_claim_number=None,
                           json_path=None, change_type=r["change"], category="index_membership", is_material=1,
                           previous_value=None, current_value=None, detected_run_id=r["run_id"],
                           from_version_id=None, from_observation_id=None,
                           to_version_id=(r["observed"] or {}).get("version_id"),
                           to_observation_id=(r["observed"] or {}).get("observation_id"))
                      for r in reports.membership_changes(conn) if r["change"] == "appeared_in_index"]
        cols = ["change_source", "link_type", "scope", "member_name", "member_role", "from_claim_number", "claim_number", "json_path", "change_type",
                "category", "is_material", "previous_value", "current_value", "note", "detected_at",
                "detected_run_id", "from_version_id", "to_version_id", "from_observation_id", "to_observation_id"]
        return [{c: r.get(c) for c in cols} for r in reports.with_member(conn, same + linked) + membership]
    if table == "observations":
        return reports.with_member(conn, [dict(r) for r in conn.execute(
            "SELECT o.*, r.raw_sha256, r.canonical_sha256, r.archive_path FROM claim_observations o"
            " JOIN raw_responses r USING (response_id) ORDER BY o.observed_at")])
    if table == "runs":
        return reports.runs(conn)
    raise ValueError(f"unknown table {table}")


def csv_bytes(conn: sqlite3.Connection, table: str) -> bytes:
    rows = _query(conn, table)
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return buf.getvalue().encode("utf-8")


def json_bytes(conn: sqlite3.Connection, include_raw: bool = False) -> bytes:
    doc: dict = {"exported_at": now_iso(), "note": "Derived export. Original evidence is in raw_responses and"
                                                    " captures/; this file is not a substitute for it."}
    for t in TABLES:
        doc[t] = _query(conn, t)
    if include_raw:
        doc["raw_responses"] = [
            dict({k: r[k] for k in r.keys() if k != "body"}, body_base64=base64.b64encode(bytes(r["body"])).decode())
            for r in conn.execute("SELECT * FROM raw_responses ORDER BY retrieved_at")
        ]
    return (json.dumps(doc, indent=2, default=str) + "\n").encode("utf-8")


def write_export(conn: sqlite3.Connection, fs: ArchiveFS, fmt: str, table: str = "claims",
                 output: Path | None = None, include_raw: bool = False) -> Path:
    data = csv_bytes(conn, table) if fmt == "csv" else json_bytes(conn, include_raw)
    if output is None:
        fs.ensure_layout()
        name = f"export-{table if fmt == 'csv' else 'all'}-{compact(utc_now())}.{fmt}"
        output = fs.root / "reports" / name
    output = output.expanduser()
    if output.exists():
        raise FileExistsError(f"{output} exists; exports never overwrite files")
    output.parent.mkdir(parents=True, exist_ok=True)
    with open(output, "xb") as fh:
        fh.write(data)
    output.chmod(0o600)
    return output
