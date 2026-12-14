"""Point-in-time snapshots for a synced folder (e.g. the Dropbox case folder).

The live database never lives in Dropbox. Instead, after each capture a
closed, self-contained snapshot is published into ``snapshot_dir``::

    <snapshot_dir>/<UTC stamp>_<run-id-8>[_<scope>]_<COMPLETE-VERIFIED | LOOKUPS-ONLY | PARTIAL-<status> | UNVERIFIED-<status>>/
        SNAPSHOT_STATUS.txt       plain-language status: member(s), complete or partial, observation window
        archive.sqlite3           consistent SQLite backup (rollback journal, not WAL)
        captures/<run-id>/...     byte-identical copies of the run's archived files
        claims.csv                human-readable current state of every claim
        changes.csv               every recorded field-level change, plus claims newly listed in the index
        SNAPSHOT_MANIFEST.json    SHA-256 of every file above, plus run summary

Partial runs are snapshotted too (their evidence is genuine), but the label in
the folder name and SNAPSHOT_STATUS.txt makes the difference unmistakable.
The scope label is in the folder name unless it is ``default``; the members
BCBSMA named in the run's index are in SNAPSHOT_STATUS.txt and the manifest,
not the folder name, which shows up in sync logs and activity feeds.
``verify_snapshot`` checks a snapshot folder on its own, without the live
archive, and is also the gate that must pass before a snapshot is published.

The snapshot is assembled under a hidden staging name (marked
``com.dropbox.ignored`` on macOS so Dropbox skips it), verified, made
read-only, then renamed into place, so the final folder appears atomically.
If the ignore marker cannot be set, a transient ``.partial`` folder may sync
briefly. Existing snapshots are never modified.

A snapshot in Dropbox is a convenient, shareable copy. It is not independently
timestamped or immutable evidence: Dropbox version history and the hashes in
the manifest help, but anyone with write access can change files.
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

from . import collector_version
from . import repository as repo
from .archive import ArchiveFS
from .db import transaction
from .export import csv_bytes
from .hashing import sha256_hex
from .reports import member_label, members, run_change_lines
from .timeutil import compact, now_iso, utc_now
from .verify import verify_run


class SnapshotError(RuntimeError):
    pass


def _set_sync_ignored(path: Path, ignored: bool) -> None:
    """Best-effort Dropbox ignore marker (macOS extended attribute)."""
    try:
        if ignored:
            os.setxattr(path, "com.dropbox.ignored", b"1")  # type: ignore[attr-defined]
        else:
            os.removexattr(path, "com.dropbox.ignored")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        if sys.platform == "darwin":
            flag = ["-w", "com.dropbox.ignored", "1"] if ignored else ["-d", "com.dropbox.ignored"]
            subprocess.run(["xattr", *flag, str(path)], capture_output=True)


def _backup_database(conn: sqlite3.Connection, dest: Path) -> None:
    out = sqlite3.connect(dest)
    try:
        conn.backup(out)
        out.execute("PRAGMA journal_mode = DELETE")
        result = out.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise SnapshotError(f"snapshot database failed integrity_check: {result}")
    finally:
        out.close()


def classify(run: sqlite3.Row, live_verified: bool) -> str:
    """Label carried in the snapshot folder name and status file."""
    if run["is_complete"] and live_verified:
        return "COMPLETE-VERIFIED"
    if run["status"] == "lookups_only" and live_verified:
        return "LOOKUPS-ONLY"
    if not live_verified:
        return f"UNVERIFIED-{run['status']}"
    return f"PARTIAL-{run['status']}"


def _linker_line(conn: sqlite3.Connection, run_id: str) -> str:
    row = conn.execute("SELECT event_type FROM audit_events WHERE run_id = ? AND event_type IN"
                       " ('linker_completed','linker_failed') ORDER BY event_id DESC LIMIT 1", (run_id,)).fetchone()
    if row is None or row[0] != "linker_completed":
        return "Reprocessing links: linker did not complete for this run"
    from .reports import retrieval_status

    rows = conn.execute("SELECT scope, from_claim_number, to_claim_number FROM claim_links WHERE detected_run_id = ?",
                        (run_id,)).fetchall()
    by_probe = sum(1 for r in rows if retrieval_status(conn, r[0], r[1]) == "predecessor_retrieved_by_probe")
    from .reports import reprocessed

    rep = reprocessed(conn)
    reversed_open = sum(1 for r in rep["adjudications"] if r["state"] == "reversed, no re-adjudication")
    return (f"Reprocessing links detected in this run: {len(rows)} (relationship inferred from claim-number pattern"
            f" in every case; predecessor retrieved by probe for {by_probe})\n"
            f"Reversed with no re-adjudication (archive-wide): {reversed_open}\n"
            f"Adjusted claims whose earlier adjudication was never captured (archive-wide):"
            f" {len(rep['predecessor_unobserved'])}")


def _member_lines(run_members: list[dict], archive_members: list[dict], run_scope: str) -> list[str]:
    lines = [f"Member(s):          {member_label(m)}, member suffix {m['member_suffix'] or '-'},"
             f" {m['claims']} claim(s) listed" for m in run_members] or ["Member(s):          (no index captured)"]
    lines[1:] = ["                    " + ln.split(":", 1)[1].strip() for ln in lines[1:]]
    lines.append("                    (as named by BCBSMA in this run's claims index)")
    others = [m for m in archive_members if m["scope"] != run_scope]
    if others:
        lines += ["", "claims.csv, changes.csv and archive.sqlite3 cover the whole archive, not only this run. They also"
                      " hold:"]
        lines += [f"  scope {m['scope']}: {member_label(m)}, {m['claims']} claim(s) listed" for m in others]
        lines.append("Filter on the scope or member_name column to see one person.")
    return lines


def _folder_part(scope: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "-", scope).strip("-.") or "scope"


def _status_text(label: str, run: sqlite3.Row, window: tuple, segments: list[dict], verify_errors: int,
                 linker_line: str, pw: dict, member_lines: list[str], change_lines: list[str],
                 lookups: dict | None = None) -> str:
    lines = [
        f"SNAPSHOT STATUS: {label}",
        "",
        "COMPLETE-VERIFIED means every claim in the captured index was retrieved and validated, and the source",
        "archive passed integrity verification when this snapshot was made. PARTIAL-* means the capture did not",
        "finish (see status and note below); the evidence it holds is genuine but not a full set. LOOKUPS-ONLY means",
        "the run was asked only to archive the claims index and to request claim numbers the operator supplied, and",
        "did so; by design it requested none of the listed claims, which other runs capture. UNVERIFIED-* means",
        "the source archive reported integrity errors for this run.",
        "",
        f"Run:                {run['run_id']}",
        f"Scope:              {run['scope']}",
        *member_lines,
        f"Run status:         {run['status']}",
        f"Claims expected:    {run['expected_claim_count'] if run['expected_claim_count'] is not None else 'unknown'}",
        f"Claims captured:    {run['successful_claim_count']}",
        f"Claims failed:      {run['failed_claim_count']}",
        f"Source verify:      {'passed' if verify_errors == 0 else f'{verify_errors} error(s)'}",
        f"Note:               {run['error_summary'] or '-'}",
        f"Observed (UTC):     {window[0] or '-'}  ..  {window[1] or '-'}",
        f"Login sessions:     {len(segments)}",
        "",
        *change_lines,
    ]
    if len(segments) > 1:
        lines += ["", "This run was resumed after a new login. Its claims were observed at different times within",
                  "the window above; it is not a simultaneous picture of every claim."]
        for seg in segments:
            lines.append(f"  session {seg['segment_no']} ({seg['kind']}): {seg['observations']} claim(s) observed"
                         f" {seg['first_observed_at'] or '-'} .. {seg['last_observed_at'] or '-'}")
    if pw["requests"]:
        lines += ["", f"Predecessor probe:  {pw['requests']} request(s), {pw['matched']} matched claim(s),"
                      f" {pw['first_requested_at']} .. {pw['last_requested_at']}",
                  "                    (claim numbers requested by number, not listed in the index;"
                  " not part of the observation window)"]
    if lookups:
        lines += ["", f"Operator lookups:   {sum(lookups.values())} supplied claim number(s): "
                      + ", ".join(f"{n} {o}" for o, n in lookups.items()),
                  "                    (numbers from paper EOBs or provider records, requested by number; see"
                  " 'bcbsma report lookups')"]
    lines += ["", linker_line, "", "Check this folder on its own with:  bcbsma verify-snapshot <this folder>", ""]
    return "\n".join(lines)


def write_snapshot(conn: sqlite3.Connection, fs: ArchiveFS, snapshot_dir: Path, run_id: str) -> Path:
    """Publish a snapshot of one run. Partial runs are published too, labelled as such."""
    run = repo.get_run(conn, run_id)
    if run is None:
        raise SnapshotError("unknown run")
    live = verify_run(conn, fs, run_id)
    label = classify(run, live.ok)
    window = repo.observation_window(conn, run_id)
    segments = repo.run_segments(conn, run_id)

    snapshot_dir = snapshot_dir.expanduser()
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    scope_part = "" if run["scope"] == "default" else f"_{_folder_part(run['scope'])}"
    base = f"{compact(utc_now())}_{run_id[:8]}{scope_part}_{label}"
    run_members = members(conn, run_id=run_id)
    archive_members = members(conn)
    name, n = base, 1
    while (snapshot_dir / name).exists():
        n += 1
        name = f"{base}_{n}"
    final = snapshot_dir / name
    staging = snapshot_dir / f".{name}.partial-{uuid.uuid4().hex[:8]}"
    staging.mkdir(mode=0o700)
    _set_sync_ignored(staging, True)

    files: dict[str, bytes | Path] = {}
    for rel in fs.list_run_files(run_id):
        files[rel] = fs.root / rel
    from .documents import has_documents

    doc_refs: list[dict] = []
    if has_documents(conn):
        # Each document byte sequence is copied into the first snapshot that needs it. Later snapshots list it by
        # SHA-256 and name the snapshot folder that holds the file; verify_snapshot fails if that file is missing or
        # no longer matches. Changed content has a new hash, so it is copied again.
        held = published_documents(snapshot_dir)
        for sha, rel, size in conn.execute(
                "SELECT content_sha256, archive_path, size_bytes FROM document_contents ORDER BY archive_path"):
            if sha in held:
                doc_refs.append({"path": rel, "sha256": sha, "size_bytes": size, "snapshot": held[sha]})
            else:
                files[rel] = fs.root / rel
    files["claims.csv"] = csv_bytes(conn, "claims")
    files["changes.csv"] = csv_bytes(conn, "changes")
    files["SNAPSHOT_STATUS.txt"] = _status_text(
        label, run, window, segments, len(live.errors), _linker_line(conn, run_id), repo.probe_window(conn, run_id),
        _member_lines(run_members, archive_members, run["scope"]), run_change_lines(conn, run_id),
        repo.lookup_outcomes(conn, run_id)).encode("utf-8")

    if doc_refs or any(k.startswith("documents/") for k in files):
        included = sum(1 for k in files if k.startswith("documents/"))
        files["SNAPSHOT_STATUS.txt"] += (
            f"Documents:          {included} file(s) included here, {len(doc_refs)} referenced by SHA-256 in earlier"
            " snapshots\n                    (SNAPSHOT_MANIFEST.json, document_references; verify-snapshot checks"
            " them in place)\n").encode("utf-8")
    entries = []
    for rel, src in files.items():
        dest = staging / rel
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if isinstance(src, Path):
            shutil.copyfile(src, dest)
            expected = sha256_hex(src.read_bytes())
        else:
            dest.write_bytes(src)
            expected = sha256_hex(src)
        if sha256_hex(dest.read_bytes()) != expected:
            raise SnapshotError(f"copy verification failed for {rel}")
        entries.append({"path": rel, "sha256": expected, "size_bytes": dest.stat().st_size})
    db_dest = staging / "archive.sqlite3"
    _backup_database(conn, db_dest)
    entries.append({"path": "archive.sqlite3", "sha256": sha256_hex(db_dest.read_bytes()),
                    "size_bytes": db_dest.stat().st_size})

    manifest = {
        "snapshot_format": 4,
        "schema_version": conn.execute("PRAGMA user_version").fetchone()[0],
        "label": label,
        "generated_at": now_iso(),
        "generator": collector_version(),
        "run": {k: run[k] for k in ("run_id", "scope", "status", "is_complete", "started_at", "completed_at",
                                    "expected_claim_count", "successful_claim_count", "failed_claim_count",
                                    "error_summary")},
        # As named by BCBSMA in the captured claims indexes (derived from index entries, not separately evidenced).
        "members": [{k: m[k] for k in ("member_name", "member_role", "member_suffix", "claims")} for m in run_members],
        "archive_members": [{k: m[k] for k in ("scope", "member_name", "member_role", "member_suffix", "claims")}
                            for m in archive_members],
        "source_verification": {"ok": live.ok, "errors": len(live.errors),
                                "warnings": len(live.problems) - len(live.errors)},
        "observation_window": {"first_observed_at": window[0], "last_observed_at": window[1],
                               "login_sessions": len(segments)},
        "probe": repo.probe_window(conn, run_id),
        "notes": [
            "captures/ files are byte-identical copies of the bodies archived by the collector (decoded entity"
            " bodies as delivered by Playwright, not wire bytes).",
            "archive.sqlite3 is a consistent backup of the full archive database at snapshot time.",
            "CSV files are derived summaries, not evidence.",
            "document_references lists document files (by SHA-256) held by earlier snapshot folders beside this one;"
            " they were not copied again. Moving this folder without those folders breaks the reference, and"
            " verify-snapshot reports it.",
            "This manifest is not signed. A synced copy is not independently timestamped or immutable; keep the"
            " manifest digest somewhere independent and compare hashes with other copies.",
        ],
        "files": sorted(entries, key=lambda e: e["path"]),
        # Document bytes already published in a sibling snapshot folder (same snapshot_dir): not copied again.
        "document_references": doc_refs,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (staging / "SNAPSHOT_MANIFEST.json").write_bytes(manifest_bytes)

    # Gate: the staged folder must verify on its own before it is published.
    problems = verify_snapshot(staging)
    if problems:
        raise SnapshotError(f"staged snapshot failed verification and was left at {staging}: {problems[0]}")
    for p in staging.rglob("*"):
        if p.is_file():
            os.chmod(p, 0o400)
    os.rename(staging, final)
    _set_sync_ignored(final, False)
    with transaction(conn):
        repo.audit(conn, "snapshot_written", run_id, snapshot=name, label=label, files=len(entries),
                   manifest_sha256=sha256_hex(manifest_bytes))
    return final


def snapshot_info(folder: Path) -> dict:
    """Format, generator, schema and label of a snapshot, from whatever its version recorded."""
    folder = Path(folder).expanduser()
    info = {"folder": folder.name, "partial": ".partial-" in folder.name}
    try:
        m = json.loads((folder / "SNAPSHOT_MANIFEST.json").read_text("utf-8"))
    except (OSError, ValueError):
        return info
    info.update({"snapshot_format": m.get("snapshot_format"), "generator": m.get("generator"),
                 "label": m.get("label") or (m.get("run") or {}).get("status"),
                 "run_id": (m.get("run") or {}).get("run_id"), "scope": (m.get("run") or {}).get("scope"),
                 "generated_at": m.get("generated_at")})
    found = m.get("members")
    if found is None and info["run_id"] and (folder / "archive.sqlite3").is_file():
        found = _bundled_members(folder / "archive.sqlite3", info["run_id"])  # snapshots before format 3
    info["members"] = "; ".join(member_label(x) for x in found) if found else None
    schema = m.get("schema_version")
    if schema is None and (folder / "archive.sqlite3").is_file():
        try:
            c = sqlite3.connect(f"file:{folder / 'archive.sqlite3'}?mode=ro&immutable=1", uri=True)
            schema = c.execute("PRAGMA user_version").fetchone()[0]
            c.close()
        except sqlite3.Error:
            pass
    info["schema_version"] = schema
    info["note"] = _version_note(info.get("generator"), schema)
    return info


def _bundled_members(db: Path, run_id: str) -> list[dict] | None:
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
        c.row_factory = sqlite3.Row
        try:
            return members(c, run_id=run_id)
        finally:
            c.close()
    except sqlite3.Error:
        return None


def _version_note(generator: str | None, schema: int | None) -> str | None:
    """Flag a generator string that cannot have produced this schema (pre-release builds reused the old version)."""
    from .migrations import MIGRATIONS

    if not generator or schema is None or "/" not in generator:
        return None
    version = generator.rsplit("/", 1)[1]
    release = ".".join(version.split(".")[:2])
    max_schema = max((m.version for m in MIGRATIONS if m.release == release), default=None)
    if max_schema is not None and schema > max_schema:
        return (f"schema {schema} is newer than {release} wrote (max {max_schema}): made by pre-release code that"
                f" still reported {version}")
    return None


def list_snapshots(snapshot_dir: Path) -> list[Path]:
    d = Path(snapshot_dir).expanduser()
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir() if p.is_dir() and (not p.name.startswith(".") or ".partial-" in p.name))


def published_documents(snapshot_dir: Path) -> dict[str, str]:
    """SHA-256 -> name of the earliest published snapshot folder that physically holds that document file, intact.

    Only files a snapshot actually contains count (never another snapshot's references), so a reference always
    points at real bytes.
    """
    held: dict[str, str] = {}
    for folder in list_snapshots(snapshot_dir):
        if ".partial-" in folder.name or folder.name.startswith("."):
            continue
        try:
            m = json.loads((folder / "SNAPSHOT_MANIFEST.json").read_text("utf-8"))
        except (OSError, ValueError):
            continue
        for e in m.get("files", []):
            if not str(e.get("path", "")).startswith("documents/") or e.get("sha256") in held:
                continue
            f = folder / e["path"]
            if f.is_file() and sha256_hex(f.read_bytes()) == e["sha256"]:
                held[e["sha256"]] = folder.name
    return held


def verify_snapshot(folder: Path) -> list[str]:
    """Verify a snapshot folder using only its own contents (no live archive needed).

    Checks every manifest entry's hash, flags unlisted files, runs SQLite integrity_check on the bundled
    database, and confirms that each preserved response of the run has a BLOB and a file copy that both match
    the recorded raw SHA-256.
    """
    folder = Path(folder).expanduser()
    problems: list[str] = []
    mpath = folder / "SNAPSHOT_MANIFEST.json"
    if not mpath.is_file():
        return ["SNAPSHOT_MANIFEST.json is missing"]
    try:
        manifest = json.loads(mpath.read_text("utf-8"))
    except (ValueError, OSError) as exc:
        return [f"SNAPSHOT_MANIFEST.json unreadable: {type(exc).__name__}"]
    listed = {}
    for e in manifest.get("files", []):
        listed[e["path"]] = e
        f = folder / e["path"]
        if not f.is_file():
            problems.append(f"missing file {e['path']}")
        elif sha256_hex(f.read_bytes()) != e["sha256"]:
            problems.append(f"hash mismatch {e['path']}")
    for f in sorted(folder.rglob("*")):
        rel = f.relative_to(folder).as_posix()
        if f.is_file() and rel != "SNAPSHOT_MANIFEST.json" and rel not in listed:
            problems.append(f"unlisted file {rel}")
    referenced = {}
    for ref in manifest.get("document_references", []):
        referenced[ref["sha256"]] = ref
        holder = folder.parent / ref["snapshot"] / ref["path"]
        if not holder.is_file():
            problems.append(f"referenced document missing: {ref['path']} (expected in snapshot {ref['snapshot']})")
        elif sha256_hex(holder.read_bytes()) != ref["sha256"]:
            problems.append(f"referenced document changed: {ref['path']} in snapshot {ref['snapshot']} no longer"
                            " matches its SHA-256")

    db = folder / "archive.sqlite3"
    run_id = manifest.get("run", {}).get("run_id")
    if not db.is_file():
        problems.append("archive.sqlite3 is missing")
        return problems
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        return problems + [f"archive.sqlite3 cannot be opened: {type(exc).__name__}"]
    try:
        integ = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if integ != "ok":
            problems.append(f"archive.sqlite3 integrity_check: {integ}")
        run = conn.execute("SELECT * FROM capture_runs WHERE run_id = ?", (run_id,)).fetchone()
        if run is None:
            problems.append("run in manifest is not in archive.sqlite3")
            return problems
        if run["status"] != (manifest.get("run") or {}).get("status"):
            problems.append("run status in archive.sqlite3 differs from the manifest")
        # Snapshots from older versions may predate some tables; check what each one has.
        present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in ("raw_responses", "failed_responses"):
            if table not in present:
                continue
            for r in conn.execute(f"SELECT archive_path, body, raw_sha256 FROM {table} WHERE run_id = ?", (run_id,)):
                if sha256_hex(bytes(r["body"])) != r["raw_sha256"]:
                    problems.append(f"database body hash mismatch {r['archive_path']}")
                copy = folder / r["archive_path"]
                if not copy.is_file():
                    problems.append(f"no file copy of {r['archive_path']}")
                elif sha256_hex(copy.read_bytes()) != r["raw_sha256"]:
                    problems.append(f"file copy differs from recorded hash {r['archive_path']}")
        if "document_contents" in present:  # every document the bundled database records is here or referenced
            for d in conn.execute("SELECT content_sha256, archive_path FROM document_contents"):
                inside = listed.get(d["archive_path"])
                if (inside is None or inside["sha256"] != d["content_sha256"]) and d["content_sha256"] not in referenced:
                    problems.append(f"document {d['archive_path']} is neither included nor referenced")
        manifests = (conn.execute("SELECT archive_path, sha256 FROM run_manifests WHERE run_id = ?", (run_id,))
                     if "run_manifests" in present else [])
        for m in manifests:
            copy = folder / m["archive_path"]
            if not copy.is_file() or sha256_hex(copy.read_bytes()) != m["sha256"]:
                problems.append(f"run manifest copy missing or altered {m['archive_path']}")
    except sqlite3.Error as exc:
        problems.append(f"archive.sqlite3 query failed: {type(exc).__name__}")
    finally:
        conn.close()
    return problems
