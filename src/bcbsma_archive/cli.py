"""Command-line interface. See ``bcbsma --help`` and docs/ for details."""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import __version__
from . import reports
from .archive import ArchiveFS
from .config import Settings, load_settings
from .db import connect, transaction
from .exitcodes import ExitCode
from .lock import ArchiveLock, ArchiveLocked
from .migrations import SchemaTooNewError


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _table(rows: list[dict], columns: list[str], headers: list[str] | None = None) -> str:
    headers = headers or columns
    data = [["" if r.get(c) is None else str(r.get(c)) for c in columns] for r in rows]
    widths = [max([len(h)] + [len(d[i]) for d in data]) for i, h in enumerate(headers)]
    line = lambda cells: "  ".join(c.ljust(w) for c, w in zip(cells, widths)).rstrip()  # noqa: E731
    out = [line(headers), line(["-" * w for w in widths])]
    out += [line(d) for d in data]
    return "\n".join(out)


_OPEN: list = []


def _connect(settings: Settings):
    conn = connect(settings.db_path, notify=_err)
    _OPEN.append(conn)
    return conn


def _short(run_id: str | None) -> str:
    return (run_id or "")[:8]


def _settings(args: argparse.Namespace) -> Settings:
    overrides: dict[str, Any] = {
        "scope": getattr(args, "scope", None),
        "browser": getattr(args, "browser", None),
        "transport": getattr(args, "transport", None),
        "request_interval_seconds": getattr(args, "interval", None),
        "login_timeout_seconds": getattr(args, "login_timeout", None),
        "snapshot_dir": getattr(args, "snapshot_dir", None),
        "document_refetch_days": getattr(args, "document_refetch_days", None),
        "capture_authorizations": False if getattr(args, "no_authorizations", False) else None,
    }
    return load_settings(Path(args.archive).expanduser() if args.archive else None, overrides)


# --- commands -------------------------------------------------------------


def cmd_capture(args, settings: Settings) -> int:
    from .browser import gui_session_available, notify_operator
    from .collector import Collector
    from .lookups import LookupInputError, parse_lookups
    from .portal import SessionUnavailable

    manager = _session_manager(settings,
                               notify=notify_operator if os.environ.get("BCBSMA_SCHEDULED") == "1" else None)

    try:
        lookups = parse_lookups(args.lookup, Path(args.lookup_file) if args.lookup_file else None, args.lookup_source)
    except LookupInputError as exc:
        _err(f"error: {exc}")
        return int(ExitCode.USAGE)
    if args.lookups_only:
        problem = ("--lookups-only needs --lookup, --lookup-file or --recheck-lookups"
                   if not lookups and not args.recheck_lookups
                   else "--lookups-only cannot be combined with --resume" if args.resume
                   else "--lookups-only cannot be combined with --limit" if args.limit is not None
                   else None)
        if problem:
            _err(f"error: {problem}")
            return int(ExitCode.USAGE)

    def open_session():
        if not gui_session_available():
            raise SessionUnavailable("no GUI session is available for interactive login")
        return manager.open()

    fs = ArchiveFS(settings.archive_root)
    fs.ensure_layout()
    with ArchiveLock(settings.archive_root):
        conn = _connect(settings)
        try:
            collector = Collector(conn, fs, settings, open_session, progress=_err,
                                  probe_predecessors=args.probe_predecessors,
                                  recheck_absent=args.recheck_absent,
                                  lookups=lookups, lookups_only=args.lookups_only,
                                  recheck_lookups=args.recheck_lookups,
                                  acquire_documents=args.documents)
            if args.resume:
                result = collector.resume(args.resume, limit=args.limit)
            else:
                result = collector.capture(limit=args.limit)
            _err("")
            _err(f"Run {result.run_id}")
            _err(f"  status:     {result.status}")
            _err(f"  expected:   {result.expected if result.expected is not None else 'unknown'}")
            _err(f"  successful: {result.successful}")
            _err(f"  failed:     {result.failed}")
            _err(f"  result:     {result.message}")
            if manager.last_auth:
                _err(f"  login:      {manager.last_auth}")
            for line in reports.run_change_lines(conn, result.run_id):
                _err("  " + line)
            if args.probe_predecessors:
                from .repository import probe_window

                pw = probe_window(conn, result.run_id)
                detail = ", ".join(f"{n} {o}" for o, n in sorted(pw["outcomes"].items())) or "no requests"
                ev = conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type IN"
                                  " ('probe_finished','probe_skipped') ORDER BY event_id DESC LIMIT 1",
                                  (result.run_id,)).fetchone()
                reason = json.loads(ev[0]).get("reason") if ev else "not run (capture did not finish)"
                _err(f"  probe:      {pw['requests']} request(s): {detail} ({reason})")
            if settings.capture_authorizations and not args.lookups_only:
                ev = conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type ="
                                  " 'authorizations_finished' ORDER BY event_id DESC LIMIT 1",
                                  (result.run_id,)).fetchone()
                ac = json.loads(ev[0]) if ev else {}
                detail = ", ".join(f"{k.replace('_', ' ')}s {v}" for k, v in ac.items()
                                   if k not in ("reason", "completeness"))
                _err(f"  authorizations: {detail + '; ' if detail else ''}{ac.get('completeness', '')}"
                     f"{' ' if ac.get('completeness') else ''}({ac.get('reason', 'not run')})")
            if args.documents:
                ev = conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type ="
                                  " 'documents_finished' ORDER BY event_id DESC LIMIT 1", (result.run_id,)).fetchone()
                dc = json.loads(ev[0]) if ev else {}
                detail = ", ".join(f"{n} {o}" for o, n in sorted(dc.items()) if o != "reason") or "no requests"
                _err(f"  documents:  {detail} ({dc.get('reason', 'not run')})")
            ev = conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type ="
                              " 'authorization_letters_finished' ORDER BY event_id DESC LIMIT 1",
                              (result.run_id,)).fetchone()
            if ev:
                lc = json.loads(ev[0])
                rel = {k: lc.pop(k, 0) for k in ("first", "identical_to_previous", "differs_from_previous")}
                detail = ", ".join(f"{n} {o}" for o, n in sorted(lc.items()) if o != "reason") or "no requests"
                extra = ", ".join(f"{n} {t}" for t, n in (("new", rel["first"]),
                                                         ("unchanged (not stored again)", rel["identical_to_previous"]),
                                                         ("changed (kept beside the earlier one)",
                                                          rel["differs_from_previous"])) if n)
                _err(f"  letters:    {detail}" + (f"; {extra}" if extra else "") + f" ({lc.get('reason', 'not run')})")
            ev = conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type ="
                              " 'pharmacy_letters_finished' ORDER BY event_id DESC LIMIT 1", (result.run_id,)).fetchone()
            if ev:
                pc = json.loads(ev[0])
                rel = {k: pc.pop(k, 0) for k in ("first", "identical_to_previous", "differs_from_previous")}
                detail = ", ".join(f"{n} {o}" for o, n in sorted(pc.items()) if o != "reason") or "no requests"
                extra = ", ".join(f"{n} {t}" for t, n in (("new", rel["first"]),
                                                         ("unchanged (not stored again)", rel["identical_to_previous"]),
                                                         ("changed (kept beside the earlier one)",
                                                          rel["differs_from_previous"])) if n)
                _err(f"  pharmacy:   {detail}" + (f"; {extra}" if extra else "") + f" ({pc.get('reason', 'not run')})")
            if args.recheck_absent:
                ev = conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type = 'recheck_finished'"
                                  " ORDER BY event_id DESC LIMIT 1", (result.run_id,)).fetchone()
                rc = {k: v for k, v in json.loads(ev[0]).items() if k != "reason"} if ev else {}
                detail = ", ".join(f"{n} {o}" for o, n in sorted(rc.items())) or "no requests"
                _err(f"  recheck:    {detail} ({json.loads(ev[0]).get('reason') if ev else 'not run'})")
            if lookups or args.recheck_lookups:
                from .repository import lookup_outcomes

                ev = conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type IN"
                                  " ('lookup_finished','lookup_skipped') ORDER BY event_id DESC LIMIT 1",
                                  (result.run_id,)).fetchone()
                detail = ", ".join(f"{n} {o}" for o, n in lookup_outcomes(conn, result.run_id).items()) or "no requests"
                reason = json.loads(ev[0]).get("reason") if ev else "not run (capture did not finish)"
                started = conn.execute("SELECT detail FROM audit_events WHERE run_id = ? AND event_type ="
                                       " 'lookup_started' ORDER BY event_id DESC LIMIT 1", (result.run_id,)).fetchone()
                rechecked = json.loads(started[0]).get("rechecks", 0) if started else 0
                asked = f"{len(lookups)} supplied" + (f", {rechecked} rechecked" if args.recheck_lookups else "")
                _err(f"  lookups:    {asked}: {detail} ({reason}); see 'bcbsma report lookups'")
            from .repository import RESUMABLE

            if result.status in RESUMABLE:
                _err(f"  resume with: bcbsma capture --resume {result.run_id}"
                     + (f" --scope {settings.scope}" if settings.scope != "default" else ""))
            code = int(result.exit_code)
            if settings.snapshot_dir is not None and not args.no_snapshot:
                from .snapshot import write_snapshot

                try:
                    path = write_snapshot(conn, fs, settings.snapshot_dir, result.run_id)
                    _err(f"  snapshot:   {path}")
                except Exception as exc:
                    _err(f"  snapshot FAILED: {type(exc).__name__}: {exc}")
                    if code == ExitCode.OK:
                        code = int(ExitCode.ERROR)
            return code
        finally:
            conn.close()


def cmd_session(args, settings: Settings) -> int:
    from . import sessionstore
    from .session import portal_host

    store = sessionstore.default_store()
    host = portal_host(settings)
    if store is None:
        _err("Session reuse needs the macOS Keychain (/usr/bin/security); it is not available here.")
        return int(ExitCode.ERROR)
    try:
        if args.action == "clear":
            removed = store.clear(settings.scope, host)
            print(f"Saved session for scope {settings.scope!r} ({host}) "
                  + ("removed." if removed else "not found; nothing to remove."))
            return int(ExitCode.OK)
        info = store.info(settings.scope, host)
    except sessionstore.SessionStoreError as exc:
        _err(f"error: {exc}")
        return int(ExitCode.ERROR)
    if args.json:
        print(json.dumps({"scope": settings.scope, "portal_host": host, "store": store.describe(),
                          "session_reuse": settings.session_reuse, "saved": info.as_dict() if info else None},
                         indent=2, sort_keys=True))
        return int(ExitCode.OK)
    print(f"scope:         {settings.scope}")
    print(f"portal host:   {host}")
    print(f"store:         {store.describe()}")
    print(f"reuse enabled: {'yes' if settings.session_reuse else 'no (session_reuse = false)'}")
    if info is None:
        print("saved session: none (the next capture needs an interactive login)")
        return int(ExitCode.OK)
    print(f"saved session: yes, saved {info.saved_at}")
    print(f"  cookies:     {info.cookies}, localStorage origins: {info.origins}")
    print(f"  earliest cookie expiry: {info.earliest_cookie_expiry or 'none (session cookies only)'}")
    print("  The portal decides whether it is still accepted; the next capture checks before using it.")
    return int(ExitCode.OK)


def _session_manager(settings: Settings, notify=None):
    """The saved-session login every command that opens the portal shares (capture, discover-documents)."""
    from . import sessionstore
    from .browser import open_portal
    from .session import SessionManager

    return SessionManager(settings, sessionstore.default_store(),
                          lambda state, interactive=False: (
                              open_portal(settings, progress=_err) if state is None
                              else open_portal(settings, progress=_err, storage_state=state,
                                               interactive=interactive)),
                          progress=_err, notify=notify)


def cmd_discover_documents(args, settings: Settings) -> int:
    from .browser import gui_session_available
    from .discovery import run_discovery
    from .portal import SessionUnavailable

    if not gui_session_available():
        _err("No GUI session is available for interactive login.")
        return int(ExitCode.AUTH_REQUIRED)
    manager = _session_manager(settings)
    try:
        portal = manager.open()  # reuses the saved session (no login, no MFA) when the portal accepts it
        if manager.last_auth:
            _err(f"Login: {manager.last_auth}")
    except SessionUnavailable as exc:
        _err(f"authentication not completed: {exc}")
        return int(ExitCode.AUTH_REQUIRED)
    try:
        folder = run_discovery(portal, settings.archive_root, args.minutes, progress=_err)
    finally:
        portal.close()
    log = json.loads((folder / "network-log.json").read_text("utf-8"))
    bodies = [e for e in log["entries"] if (e.get("body") or {}).get("preserved")]
    _err(f"\nDiscovery log: {folder}")
    _err(f"  responses logged: {sum(1 for e in log['entries'] if e['kind'] == 'response')},"
         f" downloads: {sum(1 for e in log['entries'] if e['kind'] == 'download')},"
         f" bodies preserved: {len(bodies)} ({sum(1 for e in bodies if e['body']['pdf_magic'])} PDF)")
    _err(f"  ended: {log['end_reason']}")
    return 0


def cmd_ingest_discovery(args, settings: Settings) -> int:
    from .db import transaction
    from .documents import IngestError, ingest_discovery
    from .repository import audit

    fs = ArchiveFS(settings.archive_root)
    fs.ensure_layout()
    with ArchiveLock(settings.archive_root):
        conn = _connect(settings)
        try:
            with transaction(conn):
                out = ingest_discovery(conn, fs, Path(args.folder), args.scope or "default")
                audit(conn, "discovery_ingested", None, session=Path(args.folder).expanduser().name,
                      scope=args.scope or "default", **{k: v for k, v in out.items() if k != "outcomes"},
                      outcomes=out["outcomes"])
        except IngestError as exc:
            _err(f"error: {exc}")
            return int(ExitCode.ERROR)
    print(json.dumps(out, indent=2))
    return 0


def cmd_history(args, settings: Settings) -> int:
    conn = _connect(settings)
    from .repository import observation_window, run_segments

    rows = reports.runs(conn)
    for r in rows:
        r["run"] = _short(r["run_id"])
        first, last = observation_window(conn, r["run_id"])
        r["window"] = f"{(first or '')[:16]} .. {(last or '')[:16]}" if first else ""
        r["segments"] = len(run_segments(conn, r["run_id"]))
        r["complete"] = "yes" if r["is_complete"] else "no"
        r["counts"] = f"{r['successful_claim_count']}/{r['expected_claim_count'] if r['expected_claim_count'] is not None else '?'}"
    print(_table(rows, ["run", "started_at", "scope", "members", "status", "complete", "counts", "failed_claim_count",
                        "segments", "window", "error_summary"],
                 ["RUN", "STARTED (UTC)", "SCOPE", "MEMBER", "STATUS", "COMPLETE", "OK/EXPECTED", "FAILED", "SESSIONS",
                  "OBSERVED (UTC)", "NOTE"]))
    from .repository import probe_window

    for r in rows:
        pw = probe_window(conn, r["run_id"])
        if pw["requests"]:
            print(f"\nRun {r['run']}: predecessor probe {pw['first_requested_at']} .. {pw['last_requested_at']},"
                  f" {pw['requests']} request(s), {pw['matched']} matched ({reports.PROBE_LABEL})")
    if any(r["segments"] > 1 for r in rows):
        print("\nRuns with more than one session were resumed in a new browser session; their claims were observed at"
              " different times within the window shown, not simultaneously.")
    return 0


def cmd_claims(args, settings: Settings) -> int:
    conn = _connect(settings)
    rows = reports.current_claims(conn, member=args.member, scope=args.scope,
                                  listing=None if args.all else "index")
    if args.json:
        print(json.dumps(rows, indent=2, default=str))
        return 0
    print(_table(rows, ["scope", "member_name", "member_role", "claim_number", "listing", "member_suffix", "claim_type",
                        "display_claim_status", "claim_status_description", "date_of_service", "amount_charged",
                        "amount_owed", "version_count", "observation_count", "last_observed_at"],
                 ["SCOPE", "MEMBER", "ROLE", "CLAIM", "LISTING", "MBR", "TYPE", "STATUS", "BCBSMA STATUS", "DOS", "CHARGED", "OWED",
                  "VERS", "OBS", "LAST OBSERVED (UTC)"]))
    print(f"\n{len(rows)} claim(s). Values are as last observed; they are not a statement of current insurer state.")
    counts: dict = {}
    for r in rows:
        key = (r["scope"], reports.member_label(r))
        counts[key] = counts.get(key, 0) + 1
    if len(counts) > 1:
        for (scope, label), n in counts.items():
            print(f"  {label}, scope {scope}: {n}")
    print(f"MEMBER and ROLE are the {reports.MEMBER_SOURCE}.")
    return 0


def cmd_claim(args, settings: Settings) -> int:
    conn = _connect(settings)
    h = reports.claim_history(conn, args.claim_number, scope=args.scope)
    if not h["observations"] and not h["index_presence"]:
        _err("No observations of that claim.")
        return int(ExitCode.ERROR)
    if args.json:
        print(json.dumps(h, indent=2, default=str))
        return 0
    print(f"Claim {args.claim_number}")
    for scope, label in dict.fromkeys((o["scope"], reports.member_label(o)) for o in h["versions"]):
        print(f"  member (scope {scope}): {label}")
    print("\nDirect observations")
    print(_table(h["observations"], ["scope", "observed_at", "run_id", "segment_no", "version_seq",
                                      "display_claim_status", "amount_owed", "raw_changed", "raw_sha256"],
                 ["SCOPE", "OBSERVED (UTC)", "RUN", "SESSION", "VERSION", "STATUS", "OWED", "BYTES CHANGED",
                  "RAW SHA-256"]))
    print("\nVersions (insurer-reported dates are values, not evidence of when changes happened)")
    print(_table(h["versions"], ["scope", "version_seq", "first_observed_at", "claim_status", "received_date",
                                 "completed_date", "amount_allowed", "amount_owed", "service_count"],
                 ["SCOPE", "VER", "FIRST OBSERVED (UTC)", "STATUS", "RECEIVED", "COMPLETED", "ALLOWED", "OWED", "LINES"]))
    for v in h["versions"]:
        if v.get("same_as_version"):
            print(f"  scope {v['scope']}: version {v['version_seq']} is identical in content to version"
                  f" {v['same_as_version']} (a return to that version)")
    if h["changes"]:
        print("\nChanges between successive versions (inferred to have occurred between the two observation times)")
        rows = [dict(c, material="yes" if c["effective_material"] else "no") for c in h["changes"]]
        print(_table(rows, ["scope", "from_seq", "to_seq", "from_observed_at", "detected_at", "category", "change_type",
                            "json_path", "previous_value", "current_value", "material"],
                     ["SCOPE", "FROM", "TO", "PREV OBSERVED", "NEXT OBSERVED", "CATEGORY", "TYPE", "PATH", "PREVIOUS",
                      "CURRENT", "MATERIAL"]))
        for c in h["changes"]:
            if c["interpretation"]:
                print(f"  {c['json_path']} ({c['from_seq']} -> {c['to_seq']}): {c['interpretation']}")
    for fam in h["family"]:
        if len(fam["members"]) < 2 and not fam["links"]:
            continue
        print(f"\nClaim family, scope {fam['scope']} ({fam['label']})")
        for mbr in fam["members"]:
            print(f"  {'*' if mbr['claim_number'] == args.claim_number else ' '} {mbr['claim_number']}"
                  f"  adjustment {mbr['adjustment_seq']:02d}"
                  + ({"probe": f"  ({reports.PROBE_LABEL})", "lookup": f"  ({reports.LOOKUP_LABEL})"}
                     .get(mbr["listing"], "")))
        for link in fam["links"]:
            if link["status"] != "active":
                continue
            src = link["from_claim_number"] or "(earlier adjudication never captured)"
            extra = ""
            if link["from_claim_number"]:
                extra = f", {reports.link_basis(conn, fam['scope'], link['from_claim_number'], link['to_claim_number'])}"
                if reports.is_reversal(conn, link["from_version_id"], link["to_version_id"]):
                    extra += ", reversal (all amounts negated)"
            print(f"  {src} -> {link['to_claim_number']}: {reports.LINK_TYPE_TEXT[link['link_type']]}{extra}")
            for ch in link["changes"]:
                flag = "*" if ch["is_material"] else " "
                print(f"     {flag} [{ch['category']}] {ch['json_path']}: {ch['previous_value']} -> {ch['current_value']}")
    absent = [p for p in h["index_presence"] if not p["present"]]
    if absent:
        print("\nAbsent from these captured index responses (not evidence of deletion by the insurer):")
        for p in absent:
            print(f"  {p['started_at']}  run {_short(p['run_id'])}  scope {p['scope']}")
    from . import visibility

    for scope in sorted({o["scope"] for o in h["observations"]} | {p["scope"] for p in h["index_presence"]}):
        v = next((x for x in visibility.scope_visibility(conn, scope, settings.visibility_mass_absence_fraction)
                  if x.claim_number == args.claim_number), None)
        if v is None:
            continue
        print(f"\nVisibility, scope {scope}: {v.summary} (index: {v.index_state}; retrieval by number:"
              f" {v.retrieval_state})")
        print(f"  {v.index_state_basis}")
        for label, value in (("last listed in index", v.last_index_observed_at),
                             ("first absent from a complete index", v.first_complete_absence_at),
                             ("last retrieved by number", v.last_direct_success_at),
                             ("retrieval failing since", v.first_direct_failure_after_success_at),
                             ("last failure", v.last_direct_failure_reason)):
            if value:
                print(f"  {label:36} {value}")
    if h["validation_issues"]:
        print("\nValidation issues")
        print(_table(h["validation_issues"], ["run_id", "severity", "reason", "detail"]))
    return 0


def cmd_diff(args, settings: Settings) -> int:
    conn = _connect(settings)
    if bool(args.from_run) != bool(args.to_run):
        _err("--from and --to must be given together")
        return int(ExitCode.USAGE)
    pair = (args.from_run, args.to_run) if args.from_run else reports.default_diff_runs(conn, args.scope)
    if pair is None:
        _err("Need at least two captures of the same scope with an index to compare.")
        return int(ExitCode.ERROR)
    d = reports.diff_runs(conn, *pair)
    if args.json:
        print(json.dumps(d, indent=2, default=str))
        return 0
    a, b = d["from_run"], d["to_run"]
    names = reports.run_members(conn)
    for label, r, w, n in (("From", a, d["from_window"], d["from_segments"]), ("To  ", b, d["to_window"],
                                                                                 d["to_segments"])):
        print(f"{label} run {_short(r['run_id'])} (scope {r['scope']}, member {names.get(r['run_id'], '-')},"
              f" {r['status']}); claims observed"
              f" {w[0] or '-'} .. {w[1] or '-'}" + (f" across {n} login sessions" if n > 1 else ""))
    print()
    if not d["same_scope"]:
        print("Runs have different scopes; claims and index membership are not compared across scopes.\n")
    m = d["index_membership"]
    if m is not None:
        print(f"Index membership: {len(m['appeared_in_to_index'])} appeared, {len(m['absent_from_to_index'])} absent")
        for c in m["appeared_in_to_index"]:
            print(f"  + {c}  appeared in the later index")
        for c in m["absent_from_to_index"]:
            print(f"  - {c}  absent from the later index response (not necessarily deleted)")
    if d["index_entry_changes"]:
        print(f"\nIndex entry changes: {len(d['index_entry_changes'])}")
        print(_table(d["index_entry_changes"], ["claim_number", "category", "change_type", "path", "previous", "current"]))
    for rp in d.get("reprocessed", []):
        print(f"\n  Reprocessed: {rp['from_claim_number']} -> {rp['to_claim_number']} ({rp['label']}; {rp['comparison']})")
        if rp.get("note"):
            print(f"    {rp['note']}")
        for x in rp["changes"]:
            flag = "*" if x["is_material"] else " "
            print(f"   {flag} [{x['category']}] {x['change_type']} {x['path']}: "
                  f"{json.dumps(x['previous'], default=str)} -> {json.dumps(x['current'], default=str)}")
    print(f"\nClaims observed in both runs: {d['claims_compared']}")
    changed = [c for c in d["claims"] if c["canonical_changed"]]
    bytes_only = [c for c in d["claims"] if c["raw_bytes_changed"] and not c["canonical_changed"]]
    print(f"  content changed: {len(changed)}; serialization-only differences: {len(bytes_only)}")
    for c in changed:
        material = [x for x in c["changes"] if x.get("effective_material", x["is_material"])]
        print(f"\n  Claim {c['claim_number']}: observed {c['from_observed_at']} -> {c['to_observed_at']}"
              f" ({len(material)} material, {len(c['changes']) - len(material)} other)"
              + (f"; identical to version {c['returns_to_version']} (a return to that version)"
                 if c.get("returns_to_version") else ""))
        for x in c["changes"]:
            flag = "*" if x.get("effective_material", x["is_material"]) else " "
            print(f"   {flag} [{x['category']}] {x['change_type']} {x['path']}: "
                  f"{json.dumps(x['previous'], default=str)} -> {json.dumps(x['current'], default=str)}"
                  + (f"  ({x['note']})" if x["note"] else "")
                  + (f"\n       {x['interpretation']}" if x.get("interpretation") else ""))
    if d["observed_only_in_from"] or d["observed_only_in_to"]:
        print(f"\nObserved only in the earlier run: {len(d['observed_only_in_from'])};"
              f" only in the later run: {len(d['observed_only_in_to'])}")
    if d.get("observed_by_recheck"):
        print(f"Retrieved by number although no longer in that run's claims index (--recheck-absent):"
              f" {len(d['observed_by_recheck'])}. Not new claims; see 'bcbsma report visibility'.")
    print("\nObservations are direct; any transition is inferred to have occurred between the two observation times.")
    return 0


def cmd_verify(args, settings: Settings) -> int:
    from .repository import audit
    from .verify import verify_all, verify_run

    conn = _connect(settings)
    fs = ArchiveFS(settings.archive_root)
    if args.all:
        report = verify_all(conn, fs)
    else:
        run_id = args.run
        if run_id is None:
            row = conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at DESC LIMIT 1").fetchone()
            if row is None:
                _err("No capture runs.")
                return 0
            run_id = row[0]
        from .repository import get_run

        run = get_run(conn, run_id)
        if run is None:
            _err("Unknown run.")
            return int(ExitCode.ERROR)
        report = verify_run(conn, fs, run["run_id"])
    with transaction(conn):
        audit(conn, "verify_performed", None, scope="all" if args.all else "run", runs=len(report.runs_checked),
              responses=report.responses_checked, errors=len(report.errors),
              warnings=len(report.problems) - len(report.errors))
    for p in report.problems:
        print(f"{p.severity.upper():7} {p.kind:24} run {_short(p.run_id)}  {p.path or ''}  {p.detail}")
    print(f"\nChecked {len(report.runs_checked)} run(s), {report.responses_checked} response(s),"
          f" {report.files_checked} file(s): {len(report.errors)} error(s),"
          f" {len(report.problems) - len(report.errors)} warning(s).")
    return 0 if report.ok else int(ExitCode.INTEGRITY_FAILURE)


def cmd_export(args, settings: Settings) -> int:
    from .export import write_export

    conn = _connect(settings)
    path = write_export(conn, ArchiveFS(settings.archive_root), args.format, args.table,
                        Path(args.output) if args.output else None, include_raw=args.include_raw)
    print(path)
    return 0


def cmd_report(args, settings: Settings) -> int:
    conn = _connect(settings)
    kind = args.kind
    if kind == "denials":
        rows = reports.denial_history(conn)
        cols = ["scope", "member_name", "claim_number", "observed_at", "version_seq", "claim_status", "display_claim_status",
                "claim_status_description", "amount_owed", "denial_marker", "family_note", "listing_note"]
    elif kind == "amounts":
        rows = reports.changes_by_category(conn, ("financial",))
        cols = ["scope", "member_name", "claim_number", "from_claim_number", "previous_observed_at", "current_observed_at", "json_path",
                "previous_value", "current_value", "source", "listing_note"]
    elif kind == "procedures":
        rows = reports.changes_by_category(conn, ("procedure", "diagnosis", "quantity", "service_line"))
        cols = ["scope", "member_name", "claim_number", "from_claim_number", "previous_observed_at", "current_observed_at", "category",
                "change_type", "json_path", "previous_value", "current_value", "note", "source"]
    elif kind == "absent":
        return _report_absent(conn, args, settings)
    elif kind == "reprocessed":
        rep = reports.reprocessed(conn)
        if args.json:
            print(json.dumps(rep, indent=2, default=str))
            return 0
        print("Reprocessed claims, linked by claim-number pattern.")
        print("Every relationship below is inferred from the claim-number pattern; BCBSMA has not stated it.")
        print("BASIS says how the earlier record was retrieved. RETRO = the earlier record was captured in a later run"
              " than the later one (retrospective reconstruction).\n")
        if args.steps:
            print("Every step (adjacent numbers). REVERSAL = all amounts exactly negate the previous step.\n")
            print(_table(rep["steps"], ["scope", "member_name", "from_claim_number", "from_listing", "to_claim_number", "link_label",
                                        "reversal", "basis", "retrospective_comparison", "from_status", "to_status", "from_owed", "to_owed",
                                        "owed_delta", "allowed_delta", "material_changes", "diff"],
                         ["SCOPE", "MEMBER", "FROM", "FROM LISTING", "TO", "TYPE", "REVERSAL", "BASIS", "RETRO", "FROM STATUS",
                          "TO STATUS", "FROM OWED", "TO OWED", "OWED CHANGE", "ALLOWED CHANGE", "MATERIAL", "DIFF"]))
        else:
            print("Adjudication to adjudication; reversal entries are stepped over (use --steps to see them).\n")
            print(_table(rep["adjudications"], ["scope", "member_name", "from_claim_number", "from_listing",
                                                "to_claim_number",
                                                "state", "via_reversal", "basis", "retrospective_comparison",
                                                "from_status", "to_status",
                                                "from_owed", "to_owed", "owed_delta", "allowed_delta",
                                                "material_changes", "diff"],
                         ["SCOPE", "MEMBER", "FROM", "FROM LISTING", "TO", "STATE", "VIA REVERSAL", "BASIS", "RETRO",
                          "FROM STATUS",
                          "TO STATUS", "FROM OWED", "TO OWED", "OWED CHANGE", "ALLOWED CHANGE", "MATERIAL", "DIFF"]))
            pending = [r for r in rep["adjudications"] if r["state"] == "reversed, no re-adjudication"]
            if pending:
                print(f"\nReversed with no re-adjudication yet: {len(pending)}. The last adjudication was backed out"
                      " and nothing has replaced it.")
                for r in pending:
                    print(f"  {r['scope']}  {r['member_name'] or '-'}  {r['from_claim_number']} reversed by {r['to_claim_number']};"
                          f" net owed after reversal {r['net_owed_after_reversal']}")
        print(f"\nAdjusted numbers whose earlier adjudication was never captured: {len(rep['predecessor_unobserved'])}")
        for r in rep["predecessor_unobserved"]:
            print(f"  {r['scope']}  {r['member_name'] or '-'}  {r['to_claim_number']}")
        return 0
    elif kind == "visibility":
        return _report_visibility(conn, args, settings)
    elif kind == "retention":
        return _report_retention(conn, args, settings)
    elif kind == "documents":
        rows = reports.documents(conn, scope=args.scope)
        cols = ["scope", "claim_number", "portal_document_id", "category", "listed_in_latest_listing", "retrievals",
                "last_outcome", "last_retrieved_at", "acquisition", "distinct_documents", "document_sha256"]
        if not args.json:
            print("EOB/SHP documents by claim. SHA-256 shows the stored bytes are unchanged since acquisition; it is"
                  " not proof that BCBSMA produced them.\n")
    elif kind == "authorizations":
        return _report_authorizations(conn, args)
    elif kind == "lookups":
        rows = reports.lookups(conn)
        cols = ["requested_at", "scope", "member_name", "claim_number", "source", "outcome", "http_status",
                "date_of_service", "days_since_service", "control", "run_id"]
        if not args.json:
            print("Claim numbers requested by number because the operator supplied them. 'forbidden' means the"
                  " portal refused the claim, then answered the claims index and served the detail of another claim"
                  " (named in CONTROL) over the same login; 'forbidden_unconfirmed' means one of those control"
                  " requests failed, so the refusal may not be specific to the claim.\n")
    elif kind == "members":
        rows = reports.members(conn)
        cols = ["scope", "member_name", "member_role", "member_suffix", "claims", "runs", "first_run_at",
                "last_run_at"]
        if not args.json:
            print(_table(rows, cols, ["SCOPE", "MEMBER", "ROLE", "SUFFIX", "CLAIMS LISTED", "RUNS",
                                      "FIRST RUN (UTC)", "LAST RUN (UTC)"]))
            print(f"\n{len(rows)} member(s), as named by BCBSMA in the captured claims indexes. CLAIMS LISTED counts"
                  " distinct claim numbers across every captured index of that scope.")
            return 0
    else:  # completeness
        rows = reports.runs(conn)
        cols = ["run_id", "started_at", "scope", "members", "status", "is_complete", "expected_claim_count",
                "successful_claim_count", "failed_claim_count", "error_summary"]
    if args.json:
        print(json.dumps(rows, indent=2, default=str))
    else:
        print(_table(rows, cols))
        print(f"\n{len(rows)} row(s).")
    return 0


AUTHORIZATIONS_NOTE = (
    "Authorizations & Referrals as the portal's page listed them. Each value is BCBSMA's statement at the time of"
    " the listing, stored as given. 'No longer listed' means a later listing (with that section available) did not"
    " show it: a change in what the page showed, not evidence that BCBSMA withdrew or deleted it. A listing whose"
    " section was unavailable (null) says nothing either way.")


def _report_authorizations(conn, args) -> int:
    from . import authorizations as auth

    if args.changes:
        rows = auth.changes(conn, scope=args.scope)
        if args.json:
            print(json.dumps({"note": AUTHORIZATIONS_NOTE, "changes": rows}, indent=2, default=str))
            return 0
        print(AUTHORIZATIONS_NOTE + "\n")
        rows = [dict(r, run_id=_short(r["run_id"])) for r in rows]
        print(_table(rows, ["scope", "section", "authorization_number", "change", "field", "previous_value", "value",
                            "previous_listed_at", "listed_at", "run_id"],
                     ["SCOPE", "SECTION", "AUTHORIZATION", "CHANGE", "FIELD", "BEFORE", "AFTER", "PREVIOUS LISTING",
                      "LISTING", "RUN"]))
        print(f"\n{len(rows)} change(s).")
        return 0
    rows = auth.current(conn, scope=args.scope)
    if args.json:
        print(json.dumps({"note": AUTHORIZATIONS_NOTE, "authorizations": rows}, indent=2, default=str))
        return 0
    print(AUTHORIZATIONS_NOTE + "\n")
    print(_table(rows, ["scope", "section", "authorization_number", "member_suffix", "service", "status",
                        "approved_from", "approved_to", "decision_date", "listed_in_latest", "first_listed_at",
                        "last_listed_at", "versions", "last_letter_outcome", "letters_stored", "letter_sha256"],
                 ["SCOPE", "SECTION", "AUTHORIZATION", "SUFFIX", "SERVICE", "STATUS", "FROM", "TO", "DECIDED",
                  "IN LATEST", "FIRST LISTED", "LAST LISTED", "VERSIONS", "LETTER", "LETTERS", "LETTER SHA-256"]))
    gone = [r for r in rows if not r["listed_in_latest"]]
    print(f"\n{len(rows)} authorization(s); {len(gone)} no longer listed. Field-level history: report"
          " authorizations --changes.")
    return 0


VISIBILITY_NOTE = (
    "Absence from the claims index is a change in what the portal's search showed, bounded by two observations."
    " It is not evidence that BCBSMA deleted, closed or reversed a claim, and earlier evidence is unchanged.")


def _report_visibility(conn, args, settings: Settings) -> int:
    from . import visibility

    scopes = [args.scope] if args.scope else [r[0] for r in conn.execute(
        "SELECT DISTINCT scope FROM capture_runs WHERE index_response_id IS NOT NULL ORDER BY scope")]
    frac = settings.visibility_mass_absence_fraction
    out = {}
    for scope in scopes:
        claims = [v.as_dict() for v in visibility.scope_visibility(conn, scope, frac)]
        out[scope] = {"indexes": visibility.index_transitions(conn, scope, frac),
                      "claims": claims if args.all_claims else [c for c in claims if c["summary"] != "listed"]}
    if args.json:
        print(json.dumps({"note": VISIBILITY_NOTE, "scopes": out}, indent=2, default=str))
        return 0
    print(VISIBILITY_NOTE)
    for scope, data in out.items():
        print(f"\nScope {scope}: captured claims indexes (absences are counted only between complete, comparable"
              " indexes)")
        rows = [dict(r, run_id=_short(r["run_id"]), compared_with=_short(r["compared_with"])) for r in data["indexes"]]
        print(_table(rows, ["retrieved_at", "run_id", "completeness", "basis", "distinct_claims", "compared_with",
                            "comparison", "newly_absent", "reappeared", "newly_listed"],
                     ["INDEX RETRIEVED (UTC)", "RUN", "COMPLETENESS", "RECORD", "CLAIMS", "VS RUN", "COMPARISON",
                      "NEWLY ABSENT", "REAPPEARED", "NEW"]))
        if data["claims"]:
            print(f"\nClaims not in the latest index of scope {scope}:" if not args.all_claims else "\nClaims:")
            rows = [dict(c, dos=(c["insurer_dates"] or {}).get("first_date_of_service")) for c in data["claims"]]
            print(_table(rows, ["claim_number", "summary", "dos", "last_index_observed_at", "first_complete_absence_at",
                                "last_direct_success_at", "first_direct_failure_after_success_at",
                                "last_direct_failure_reason"],
                         ["CLAIM", "VISIBILITY", "SERVICE DATE", "LAST LISTED (UTC)", "FIRST ABSENT (UTC)",
                          "LAST RETRIEVED (UTC)", "RETRIEVAL FAILING SINCE", "LAST FAILURE"]))
        else:
            print(f"\nEvery claim known in scope {scope} is in its latest index.")
    return 0


def _report_absent(conn, args, settings: Settings) -> int:
    from . import retention

    kw = dict(tz=settings.portal_timezone, months=settings.retention_window_months, basis=settings.retention_basis)
    rows = reports.absences(conn, **kw)
    scopes = sorted({r["scope"] for r in rows} | {r[0] for r in conn.execute(
        "SELECT DISTINCT scope FROM capture_runs WHERE index_response_id IS NOT NULL")})
    if args.scope:
        rows = [r for r in rows if r["scope"] == args.scope]
        scopes = [args.scope]
    upcoming = [retention.due_to_age_out(conn, sc, horizon_days=args.horizon_days, **kw) for sc in scopes]
    if args.json:
        print(json.dumps({"changes": rows, "due_to_age_out": upcoming}, indent=2, default=str))
        return 0
    print(_table(rows, ["run_started_at", "scope", "member_name", "claim_number", "change", "explanation", "run_id",
                        "previous_run_id"]))
    dated = sum(1 for r in rows if r.get("date_based"))
    print(f"\n{len(rows)} row(s); {dated} absence(s) are date-based: the oldest claim in the list, at the"
          f" ~{settings.retention_window_months}-month mark. Absence from search is not evidence of deletion.")
    for u in upcoming:
        if u.get("next_run_estimate") is None:
            continue
        print(f"\nScope {u['scope']}: claims due to reach the candidate boundary by the next expected capture"
              f" ({u['basis_note']}):")
        if u["claims"]:
            print(_table(u["claims"], ["claim_number", "date_of_service", "candidate_boundary", "note"],
                         ["CLAIM", "SERVICE DATE", "CANDIDATE BOUNDARY", "NOTE"]))
        else:
            print("  none")
    print("\nThe boundary is a candidate (configuration), not a documented BCBSMA rule; see 'bcbsma report retention'.")
    return 0


def _report_retention(conn, args, settings: Settings) -> int:
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    from . import retention

    today = date.fromisoformat(args.today) if args.today else datetime.now(ZoneInfo(settings.portal_timezone)).date()
    scopes = [args.scope] if args.scope else [r[0] for r in conn.execute(
        "SELECT DISTINCT scope FROM capture_runs WHERE index_response_id IS NOT NULL ORDER BY scope")]
    frac = settings.visibility_mass_absence_fraction
    data = {}
    for scope in scopes:
        rows = retention.assess(conn, scope, today=today, basis=settings.retention_basis,
                                months=settings.retention_window_months,
                                warning_days=settings.retention_warning_days, tz=settings.portal_timezone,
                                mass_fraction=frac)
        data[scope] = {"bracket": retention.observed_bracket(conn, scope, settings.portal_timezone, frac),
                       "claims": rows}
    head = (f"Candidate boundary: {settings.retention_window_months} months after the date of service"
            f" (basis: {settings.retention_basis}; earlier of calendar-month and"
            f" {round(settings.retention_window_months * 365 / 12)}-day readings), {settings.portal_timezone},"
            f" as of {today}. This is configuration, not a BCBSMA rule; a claim past it may still be listed, and"
            " leaving search does not mean deletion.")
    if args.json:
        print(json.dumps({"note": head, "today": today.isoformat(), "scopes": data}, indent=2, default=str))
        return 0
    print(head)
    for scope, d in data.items():
        print(f"\nScope {scope}. {d['bracket']['statement']}")
        shown = [r for r in d["claims"] if args.all_claims or r["tier"] != "beyond_warning_window"]
        print(_table(shown, ["claim_number", "date_of_service", "candidate_boundary", "days_to_candidate_boundary",
                             "tier", "visibility", "document_status", "document_last_outcome", "document_gap"],
                     ["CLAIM", "SERVICE DATE", "CANDIDATE BOUNDARY", "DAYS", "TIER", "VISIBILITY", "DOCUMENT",
                      "LAST DOC OUTCOME", "GAP"]))
        gaps = sum(1 for r in d["claims"] if r["document_gap"])
        unlisted = sum(1 for r in d["claims"] if r["document_status"] == "indicated_not_listed"
                       and r["tier"] != "beyond_warning_window")
        print(f"\n{len(shown)} claim(s) shown. GAP: {gaps} listed on the SHP page but not stored, inside the warning"
              " window or past the candidate boundary; acquire them while the portal serves them"
              " (bcbsma capture --documents).")
        if unlisted:
            print(f"{unlisted} at-risk claim(s) carry the SHP indicator but are not on the SHP page; the collector"
                  " requests only listed documents, so these cannot be acquired by it. Not evidence that no document"
                  " exists.")
        print("indicated = claim-details carries eobContractId (inferred signal, not confirmed by BCBSMA).")
    return 0


def cmd_snapshot(args, settings: Settings) -> int:
    from .snapshot import write_snapshot

    if settings.snapshot_dir is None:
        _err("No snapshot_dir configured (config.toml or --snapshot-dir).")
        return int(ExitCode.USAGE)
    conn = _connect(settings)
    run_id = args.run or (conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at DESC LIMIT 1")
                          .fetchone() or [None])[0]
    if run_id is None:
        _err("No capture runs.")
        return int(ExitCode.ERROR)
    from .repository import get_run

    run = get_run(conn, run_id)
    if run is None:
        _err("Unknown run.")
        return int(ExitCode.ERROR)
    with ArchiveLock(settings.archive_root):
        print(write_snapshot(conn, ArchiveFS(settings.archive_root), settings.snapshot_dir, run["run_id"]))
    return 0


def cmd_verify_snapshot(args, settings: Settings) -> int:
    from .snapshot import list_snapshots, snapshot_info, verify_snapshot

    if args.all:
        if settings.snapshot_dir is None:
            _err("No snapshot_dir configured; pass a folder instead.")
            return int(ExitCode.USAGE)
        folders = list_snapshots(settings.snapshot_dir)
    elif args.folder:
        folders = [Path(args.folder).expanduser()]
    else:
        _err("Give a snapshot folder, or --all.")
        return int(ExitCode.USAGE)
    rows, failed = [], 0
    for folder in folders:
        info = snapshot_info(folder)
        problems = (["failed snapshot: staging folder that was never published"] if info["partial"]
                    else verify_snapshot(folder))
        failed += bool(problems)
        rows.append(dict(info, result="ok" if not problems else f"{len(problems)} problem(s)",
                         problems=problems))
    print(_table(rows, ["folder", "scope", "members", "label", "generator", "snapshot_format", "schema_version",
                        "result", "note"],
                 ["SNAPSHOT", "SCOPE", "MEMBER", "LABEL", "MADE BY", "FORMAT", "SCHEMA", "RESULT", "NOTE"]))
    for r in rows:
        for p in r["problems"]:
            print(f"ERROR   {r['folder']}: {p}")
    print(f"\n{len(rows) - failed} of {len(rows)} snapshot(s) verified.")
    return 0 if not failed else int(ExitCode.INTEGRITY_FAILURE)


def cmd_backup(args, settings: Settings) -> int:
    from .backup import backup_database

    if not settings.db_path.exists():
        _err("No archive database yet.")
        return int(ExitCode.ERROR)
    dest = Path(args.output_dir).expanduser() if args.output_dir else settings.archive_root / "backups"
    with ArchiveLock(settings.archive_root):
        conn = connect(settings.db_path, apply_migrations=False)
        _OPEN.append(conn)
        info = backup_database(conn, dest, "manual")
    print(f"Backup: {info.path}")
    print(f"  schema {info.schema_version}, {info.size_bytes} bytes, sha256 {info.sha256}")
    print("  Evidence files under captures/ are not copied; snapshots or an encrypted disk copy cover those.")
    return 0


def cmd_upgrade(args, settings: Settings) -> int:
    from . import upgrade

    p = upgrade.plan(settings)
    if not p.get("exists"):
        print("No archive database yet; nothing to upgrade.")
        return 0
    print(f"Archive schema {p['schema_version']}; this version of bcbsma uses schema {p['latest_version']}.")
    for m in p["pending"]:
        print(f"  migration {m['version']} ({m['release']}): {m['description']}")
    for s in p["derived_stale"]:
        print(f"  derived links: {s}")
    if not p["pending"] and not p["derived_stale"]:
        print("Already current.")
        return 0
    if args.dry_run:
        r = upgrade.preview(settings)
        print("\nRehearsed on a scratch copy (the archive was not changed):")
        print(f"  evidence rows unchanged: {'yes' if r['evidence_unchanged'] else 'NO: ' + ', '.join(r['evidence_tables_changed'])}")
        print(f"  derived links rebuilt: {'yes' if r['links_rebuilt'] else 'no'}")
        print(f"  links added {len(r['links_added'])}, removed {len(r['links_removed'])},"
              f" changed {len(r['links_changed'])}; claim keys added {r['keys_added']}, removed {r['keys_removed']}")
        for k in r["links_added"]:
            print(f"    + {k[1] or '(none)'} -> {k[2]} {k[3]} [{k[0]}]")
        for k in r["links_removed"]:
            print(f"    - {k[1] or '(none)'} -> {k[2]} {k[3]} [{k[0]}]")
        for k, d in r["links_changed"]:
            fields = ", ".join(f"{f}: {a} -> {b}" for f, (a, b) in d.items())
            print(f"    ~ {k[1] or '(none)'} -> {k[2]} {k[3]}: {fields}")
        print("\nRun 'bcbsma upgrade' to apply. A verified backup is made first.")
        return 0 if r["evidence_unchanged"] else int(ExitCode.INTEGRITY_FAILURE)
    with ArchiveLock(settings.archive_root):
        r = upgrade.run(settings, notify=print)
    if r["from"] != r["to"]:
        print(f"Upgraded schema {r['from']} -> {r['to']}.")
    else:
        print(f"Schema already {r['to']}; nothing migrated.")
    if r["rebuilt"]:
        print(f"  derived links rebuilt: {r['rebuilt']['after']}")
    print(f"  verify: {r['verify_errors']} error(s), {r['verify_warnings']} warning(s)")
    return 0 if r["verify_errors"] == 0 else int(ExitCode.INTEGRITY_FAILURE)


def cmd_relink(args, settings: Settings) -> int:
    from .linker import INFERRED_LABEL, relink

    with ArchiveLock(settings.archive_root):
        conn = _connect(settings)
        r = relink(conn, rebuild=args.rebuild)
    print(f"{'Rebuilt' if args.rebuild else 'Relinked'} over {r['runs']} run(s) ({INFERRED_LABEL}).")
    print(f"  new links: superseded {r.get('superseded', 0)}, coexisting {r.get('coexisting', 0)},"
          f" predecessor_unobserved {r.get('predecessor_unobserved', 0)}; replaced {r.get('replaced', 0)};"
          f" diffs completed {r.get('diffs_completed', 0)}")
    print(f"  rows before: {r['before']}")
    print(f"  rows after:  {r['after']}")
    return 0


def cmd_doctor(args, settings: Settings) -> int:
    from .doctor import run_checks

    checks = run_checks(settings, check_browser=not args.skip_browser)
    for c in checks:
        print(f"{c.status.upper():5} {c.name:34} {c.detail}")
    return int(ExitCode.DOCTOR_FAILURE) if any(c.status == "fail" for c in checks) else 0


# --- parser ---------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bcbsma", description="Local evidence archive for BCBSMA MyBlue claims.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--archive", help="archive root (default: $BCBSMA_ARCHIVE or the platform data directory)")
    sub = p.add_subparsers(dest="command", required=True)

    c = sub.add_parser("capture", help="log in interactively and archive the claims index and every claim")
    c.add_argument("--resume", metavar="RUN_ID", help="resume an interrupted or incomplete run")
    c.add_argument("--limit", type=int, help="request at most N claim details (validation runs)")
    c.add_argument("--scope", help="operator-selected archive scope label (default: 'default')")
    c.add_argument("--browser", choices=["chromium", "webkit", "firefox"])
    c.add_argument("--transport", choices=["request", "page"], help="how claim details are requested")
    c.add_argument("--interval", type=float, help="seconds between requests (minimum 0.5)")
    c.add_argument("--login-timeout", type=float, help="seconds to wait for login")
    c.add_argument("--snapshot-dir", help="publish a point-in-time snapshot here after the run")
    c.add_argument("--no-snapshot", action="store_true", help="skip the configured snapshot")
    c.add_argument("--probe-predecessors", action="store_true",
                   help="after a complete claim loop, request earlier adjustments of reprocessed claims that the"
                        " index no longer lists (opt-in; capped by probe_max_requests)")
    c.add_argument("--documents", action="store_true",
                   help="after the claims, fetch the SHP listing (my-eobs) and each listed claim's document"
                        " (opt-in; only listed claims; capped by document_max_requests; recent ones skipped)")
    c.add_argument("--document-refetch-days", type=float, metavar="DAYS",
                   help="with --documents: request again documents stored more than DAYS ago (0 = all listed)")
    c.add_argument("--no-authorizations", action="store_true",
                   help="do not request the Authorizations & Referrals listing (requested once per capture by"
                        " default; with --documents, medical decision letters are requested too)")
    c.add_argument("--recheck-absent", action="store_true",
                   help="request by number each previously listed claim missing from this run's complete index"
                        " (opt-in; one request per claim, capped by recheck_max_requests, 404/403 backed off)")
    c.add_argument("--lookup", action="append", metavar="CLAIM",
                   help="after the capture, also request this claim number by number (repeatable; for numbers from"
                        " paper EOBs or provider records that the index does not list)")
    c.add_argument("--recheck-lookups", action="store_true",
                   help="also request again, by number, every claim earlier recovered by --lookup in this scope"
                        " (numbers from the archive; least recently observed first; capped by"
                        " lookup_recheck_max_requests; a 404/403 backs a claim off like --recheck-absent)")
    c.add_argument("--lookups-only", action="store_true",
                   help="with --lookup/--lookup-file: archive the index and the looked-up numbers only, skipping the"
                        " listed claims' details (run status lookups_only; not resumable)")
    c.add_argument("--lookup-file", metavar="FILE",
                   help="file with one claim number per line to request the same way; text after the number on a"
                        " line is kept as its source note; '#' starts a comment")
    c.add_argument("--lookup-source", metavar="TEXT",
                   help="where the supplied numbers came from, recorded with each lookup (e.g. 'hospital paper EOB')")
    c.set_defaults(func=cmd_capture)

    c = sub.add_parser("session", help="show or clear the saved portal session used to skip interactive login")
    c.add_argument("action", choices=["status", "clear"])
    c.add_argument("--scope", help="scope label of the login (default: 'default')")
    c.add_argument("--json", action="store_true", help="status: machine-readable output")
    c.set_defaults(func=cmd_session)

    c = sub.add_parser("discover-documents",
                       help="log in, then record what the portal requests while you open EOB/SHP documents by hand")
    c.add_argument("--minutes", type=float, default=30.0, help="stop recording after this long (default 30)")
    c.add_argument("--scope", help="scope label of the login to use; its saved session is reused (default: 'default')")
    c.add_argument("--browser", choices=["chromium", "webkit", "firefox"])
    c.add_argument("--login-timeout", type=float, help="seconds to wait for login")
    c.set_defaults(func=cmd_discover_documents)

    c = sub.add_parser("ingest-discovery",
                       help="bring the SHP listing and document responses a discovery session preserved into the"
                            " evidence store (acquisition 'observed')")
    c.add_argument("folder", help="<archive>/discovery/<stamp>")
    c.add_argument("--scope", help="scope label of the login used for that session (default: 'default')")
    c.set_defaults(func=cmd_ingest_discovery)

    sub.add_parser("history", help="list capture runs").set_defaults(func=cmd_history)

    c = sub.add_parser("claims", help="current observed state of every claim")
    c.add_argument("--member", help="filter by member suffix, or part of the member's name")
    c.add_argument("--all", action="store_true",
                   help="include earlier adjudications recovered by the predecessor probe (listing = probe)")
    c.add_argument("--scope", help="filter by scope")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_claims)

    c = sub.add_parser("claim", help="observations, versions and changes of one claim")
    c.add_argument("claim_number")
    c.add_argument("--scope", help="only this scope (default: every scope, shown separately)")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_claim)

    c = sub.add_parser("diff", help="compare two capture runs (default: latest two of one scope)")
    c.add_argument("--from", dest="from_run")
    c.add_argument("--to", dest="to_run")
    c.add_argument("--scope")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_diff)

    c = sub.add_parser("verify", help="verify hashes and filesystem/database consistency")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true", help="verify every run and look for orphan capture directories")
    g.add_argument("--run", help="verify one run (default: the latest)")
    c.set_defaults(func=cmd_verify)

    c = sub.add_parser("export", help="export normalized data")
    c.add_argument("--format", choices=["csv", "json"], required=True)
    c.add_argument("--table", choices=["claims", "services", "changes", "observations", "runs"], default="claims",
                   help="table for CSV export (JSON exports everything)")
    c.add_argument("--output")
    c.add_argument("--include-raw", action="store_true", help="JSON only: include raw bodies (base64)")
    c.set_defaults(func=cmd_export)

    c = sub.add_parser("report", help="historical reports")
    c.add_argument("kind", choices=["members", "denials", "amounts", "procedures", "absent", "reprocessed",
                                    "completeness", "visibility", "documents", "retention", "lookups",
                                    "authorizations"])
    c.add_argument("--today", help="retention: evaluate as of this date (YYYY-MM-DD; default: today in"
                                   " portal_timezone)")
    c.add_argument("--scope", help="visibility, retention, absent, documents, authorizations: only this scope")
    c.add_argument("--horizon-days", type=int, help="absent: look this many days ahead for claims due to age out"
                                                   " (default: the usual gap between captures)")
    c.add_argument("--all-claims", action="store_true", help="visibility: also list claims still in the index")
    c.add_argument("--steps", action="store_true", help="reprocessed: list every step, including reversal entries")
    c.add_argument("--changes", action="store_true", help="authorizations: every change between listings (first"
                                                          " listed, field changed, no longer listed, listed again)")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_report)

    c = sub.add_parser("snapshot", help="publish a point-in-time snapshot of a run to snapshot_dir")
    c.add_argument("--run")
    c.add_argument("--snapshot-dir")
    c.set_defaults(func=cmd_snapshot)

    c = sub.add_parser("verify-snapshot", help="verify a snapshot folder on its own (no live archive needed)")
    c.add_argument("folder", nargs="?")
    c.add_argument("--all", action="store_true", help="verify every snapshot in snapshot_dir, of any version")
    c.set_defaults(func=cmd_verify_snapshot)

    c = sub.add_parser("backup", help="make a verified backup of the archive database")
    c.add_argument("--output-dir", help="where to write it (default: <archive>/backups)")
    c.set_defaults(func=cmd_backup)

    c = sub.add_parser("upgrade", help="show and apply schema and derived-data changes for this version")
    c.add_argument("--dry-run", action="store_true",
                   help="rehearse on a scratch copy and show exactly what would change")
    c.set_defaults(func=cmd_upgrade)

    c = sub.add_parser("relink", help="link reprocessed claims across claim numbers (derived, rebuildable)")
    c.add_argument("--rebuild", action="store_true", help="clear the derived link tables and replay every run")
    c.set_defaults(func=cmd_relink)

    c = sub.add_parser("doctor", help="check the environment and archive health")
    c.add_argument("--skip-browser", action="store_true")
    c.set_defaults(func=cmd_doctor)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = _settings(args)
    except (ValueError, OSError) as exc:
        _err(f"configuration error: {exc}")
        return int(ExitCode.USAGE)
    try:
        return int(args.func(args, settings))
    except ArchiveLocked as exc:
        _err(str(exc))
        return int(ExitCode.LOCKED)
    except SchemaTooNewError as exc:
        _err(str(exc))
        return int(ExitCode.ERROR)
    except (ValueError, FileExistsError) as exc:
        _err(f"error: {exc}")
        return int(ExitCode.ERROR)
    except KeyboardInterrupt:
        return int(ExitCode.CAPTURE_INTERRUPTED)
    finally:
        while _OPEN:
            _OPEN.pop().close()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
