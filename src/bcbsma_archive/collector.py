"""Capture pipeline: index -> enumerate -> sequential details -> archive -> finalize.

Each successful response is written to disk and committed to SQLite before the
next request is made, so an interruption loses at most the in-flight request.
"""

import json
import random
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

from . import collector_version
from . import linker
from . import repository as repo
from . import documents as docs
from . import visibility
from .archive import ArchiveFS, safe_component
from .config import Settings
from .db import transaction
from .exitcodes import ExitCode
from .hashing import sha256_hex
from .manifest import write_manifest
from .migrations import PROBE_DEFINITIVE
from .models import IndexValidationError, parse_claim_number, parse_detail, parse_index
from .portal import ENDPOINT_DETAILS, ENDPOINT_INDEX, HttpResult, PortalSession, SessionUnavailable, TransportError
from .timeutil import iso, now_iso, utc_now
from .verify import unreferenced_files, verify_run

Progress = Callable[[str], None]


class StopRun(Exception):
    def __init__(self, reason: str, exit_code: ExitCode = ExitCode.CAPTURE_INTERRUPTED) -> None:
        super().__init__(reason)
        self.reason = reason
        self.exit_code = exit_code


@dataclass(frozen=True)
class CaptureResult:
    run_id: str
    status: str
    exit_code: ExitCode
    expected: int | None
    successful: int
    failed: int
    message: str


def parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    return max(0.0, (when - utc_now()).total_seconds())


# operator_lookups.source of a --recheck-lookups request (the number came from the archive, not the operator).
RECHECK_LOOKUP_SOURCE = "recheck of a claim earlier recovered by lookup"


class Collector:
    def __init__(self, conn: sqlite3.Connection, fs: ArchiveFS, settings: Settings,
                 open_session: Callable[[], PortalSession], *, progress: Progress | None = None,
                 rng: random.Random | None = None, run_linker: bool = True,
                 probe_predecessors: bool = False, recheck_absent: bool = False,
                 acquire_documents: bool = False, lookups: list[tuple[str, str]] | None = None,
                 lookups_only: bool = False, recheck_lookups: bool = False,
                 acquire_authorizations: bool | None = None) -> None:
        self.conn = conn
        self.fs = fs
        self.settings = settings
        self.open_session = open_session
        self.progress = progress or (lambda _msg: None)
        self.rng = rng or random.Random()
        self.run_linker = run_linker
        self.probe_predecessors = probe_predecessors
        self.recheck_absent = recheck_absent
        self.acquire_documents = acquire_documents
        # Bare fetch for signed storage URLs (pharmacy letters): never the portal session. Replaceable in tests.
        from .pharmacy import fetch_signed

        self.signed_fetch = fetch_signed
        # Authorizations & Referrals listing (schema 11): default from settings.capture_authorizations.
        self.acquire_authorizations = (settings.capture_authorizations if acquire_authorizations is None
                                       else acquire_authorizations)
        self.lookups = list(lookups or [])
        # Index plus lookups only: no claim-detail loop. The run can never be complete.
        self.lookups_only = lookups_only
        self._lookup_reason: str | None = None  # lookup_finished's reason, once the lookups ran
        # Re-request claims earlier recovered by lookup (numbers from the archive, not the operator).
        self.recheck_lookups = recheck_lookups
        self._lookup_requested = 0  # numbers the lookup step set out to request (supplied + rechecks)
        self._session: PortalSession | None = None
        self._requests_made = 0
        self._consecutive_forbidden = 0
        self._consecutive_failures = 0
        self._segment_id: str | None = None

    # --- public entry points -------------------------------------------------

    def capture(self, limit: int | None = None) -> CaptureResult:
        self.fs.ensure_layout()
        with transaction(self.conn):
            run_id = repo.create_run(self.conn, scope=self.settings.scope, collector_version=collector_version(),
                                     browser=self.settings.browser, transport=self.settings.transport,
                                     claim_limit=limit)
        self.fs.ensure_run_dir(run_id)
        return self._execute(run_id, limit)

    def resume(self, run_id: str, limit: int | None = None) -> CaptureResult:
        run = repo.get_run(self.conn, run_id)
        if run is None:
            raise ValueError("no such capture run")
        run_id = run["run_id"]
        if run["status"] not in repo.RESUMABLE:
            raise ValueError(f"run is {run['status']} and cannot be resumed")
        if run["scope"] != self.settings.scope:
            raise ValueError(f"run scope is {run['scope']!r}; resume with --scope {run['scope']}")
        self.fs.ensure_layout()
        self.fs.ensure_run_dir(run_id)
        with transaction(self.conn):
            repo.update_run(self.conn, run_id, status="running", completed_at=None, is_complete=0,
                            resume_count=run["resume_count"] + 1, last_resumed_at=now_iso())
            for rel in unreferenced_files(self.conn, self.fs, run_id):
                dest = self.fs.quarantine(rel, "orphan")
                repo.audit(self.conn, "file_quarantined", run_id, source=rel, destination=dest)
            repo.audit(self.conn, "run_resumed", run_id)
        return self._execute(run_id, limit)

    # --- pipeline ------------------------------------------------------------

    def _execute(self, run_id: str, limit: int | None) -> CaptureResult:
        stop: StopRun | None = None
        with transaction(self.conn):
            self._segment_id = repo.start_segment(self.conn, run_id)
        try:
            try:
                self.progress("Opening browser for interactive login ...")
                self._session = self.open_session()
            except SessionUnavailable as exc:
                with transaction(self.conn):
                    self._audit_auth_events(run_id, getattr(exc, "auth_events", ()))
                raise StopRun(f"authentication not completed: {exc}", ExitCode.AUTH_REQUIRED) from None
            with transaction(self.conn):
                repo.mark_segment_session(self.conn, self._segment_id)
                repo.audit(self.conn, "session_established", run_id, segment_id=self._segment_id)
                self._audit_auth_events(run_id, getattr(self._session, "auth_events", ()))
            claims = self._capture_index(run_id)
            if self.acquire_authorizations and not self.lookups_only:
                # Before the claim loop: one request, and the page drops older authorizations over time.
                self._authorizations(run_id)
            todo = [c for c in claims if c not in repo.observed_claims_in_run(self.conn, run_id)]
            if self.lookups_only:
                todo = []
                self.progress(f"Lookups only: the {len(claims)} listed claim(s) are not requested in this run.")
            elif limit is not None:
                todo = todo[:limit]
            total = len(todo)
            for n, claim in enumerate(todo, 1):
                outcome = self._capture_claim(run_id, claim)
                self.progress(f"[{n:>4}/{total}] {outcome}")
            if self.recheck_absent:
                self._recheck(run_id)
            if self.acquire_documents:
                self._documents(run_id)
            if self.acquire_authorizations and not self.lookups_only:
                self._authorization_letters(run_id)
                self._pharmacy_letters(run_id)
            if self.probe_predecessors:
                self._probe(run_id)
            if self.lookups or self.recheck_lookups:
                self._lookup(run_id)
        except StopRun as exc:
            stop = exc
        except KeyboardInterrupt:
            stop = StopRun("operator interrupt")
        except Exception as exc:  # unexpected: preserve the run as interrupted, never as complete
            stop = StopRun(f"unexpected error: {type(exc).__name__}: {self._scrub(str(exc))}", ExitCode.ERROR)
        finally:
            if self._session is not None:
                try:
                    self._session.close()
                except Exception:
                    pass
        result = self._finalize(run_id, stop, limit)
        if self.run_linker:
            # Derived analysis only: it runs after the status is written and can never change the result.
            linker.run_after_capture(self.conn, run_id, self._scrub)
        return result

    def _audit_auth_events(self, run_id: str, events) -> None:
        """session_reused / session_expired from the session manager (fixed codes and timestamps only)."""
        for event_type, detail in events or ():
            repo.audit(self.conn, event_type, run_id, segment_id=self._segment_id, **detail)

    # --- predecessor probe (issue 0002) --------------------------------------------

    def _probe_targets(self, run_id: str) -> list[tuple[str, str]]:
        """(target, trigger) pairs from this run's index entries; no derived table is consulted."""
        scope = repo.get_run(self.conn, run_id)["scope"]
        listed = repo.index_entries_for_run(self.conn, run_id)
        observed = repo.observed_claims_in_run(self.conn, run_id)
        ever_listed = {r[0] for r in self.conn.execute(
            "SELECT e.claim_number FROM index_entries e JOIN capture_runs r ON r.index_response_id = e.response_id"
            " WHERE r.scope = ? AND e.claim_number IS NOT NULL", (scope,))}
        ever_observed = {r[0] for r in self.conn.execute(
            "SELECT claim_number FROM claim_observations WHERE scope = ?", (scope,))}
        q = ",".join("?" for _ in PROBE_DEFINITIVE)
        answered = {r[0] for r in self.conn.execute(
            f"SELECT claim_number FROM probe_requests WHERE scope = ? AND outcome IN ({q})", (scope, *PROBE_DEFINITIVE))}
        skip = ever_listed | ever_observed | answered
        targets: list[tuple[str, str]] = []
        for claim, row in sorted(listed.items(), key=lambda kv: kv[1]["position"]):
            if claim not in observed:
                continue
            key = parse_claim_number(claim, row["claim_type"])
            if key is None or key.adjustment_seq == 0:
                continue
            for seq in range(key.adjustment_seq):
                target = f"{key.base}{seq:02d}"
                if target not in skip and target not in {t for t, _ in targets}:
                    targets.append((target, claim))
        return targets

    def _probe(self, run_id: str) -> None:
        """Request unlisted earlier adjustments. Never raises and never changes the run's status or counts."""
        expected = set(repo.index_claims_for_run(self.conn, run_id))
        if not expected <= repo.observed_claims_in_run(self.conn, run_id):
            with transaction(self.conn):
                repo.audit(self.conn, "probe_skipped", run_id, reason="not every listed claim was observed")
            return
        reason = "completed"
        counts: dict[str, int] = {}
        pending: dict | None = None
        try:
            targets = self._probe_targets(run_id)
            with transaction(self.conn):
                repo.audit(self.conn, "probe_started", run_id, targets=len(targets))
            if len(targets) > self.settings.probe_max_requests:
                reason = f"target list ({len(targets)}) exceeds probe_max_requests ({self.settings.probe_max_requests})"
                return
            scope = repo.get_run(self.conn, run_id)["scope"]
            self.progress(f"Probing {len(targets)} earlier claim number(s) not listed in the index ...")

            def record(target, trigger, requested_at, outcome, response_id=None, failed_id=None):
                counts[outcome] = counts.get(outcome, 0) + 1
                self.progress(f"[probe {sum(counts.values()):>2}/{len(targets)}] {outcome}")
                with transaction(self.conn):
                    repo.insert_probe_request(self.conn, run_id=run_id, segment_id=self._segment_id, scope=scope,
                                              claim_number=target, trigger_claim_number=trigger,
                                              requested_at=requested_at, outcome=outcome, response_id=response_id,
                                              failed_response_id=failed_id)

            def settle(confirmed: bool) -> None:
                nonlocal pending
                if pending is not None:
                    record(**pending, outcome="forbidden" if confirmed else "forbidden_unconfirmed")
                    pending = None

            for target, trigger in targets:
                self._pace()
                requested_at = now_iso()
                try:
                    r = self._session.get(ENDPOINT_DETAILS, {"X-ClaimNumber": target})
                except TransportError as exc:
                    self._attempt(run_id, ENDPOINT_DETAILS, target, 1, None, "probe_network_error",
                                  error=self._scrub(str(exc)))
                    settle(False)
                    record(target, trigger, requested_at, "network_error")
                    continue
                if r.status == 200:
                    archived = self._archive(run_id, ENDPOINT_DETAILS, target, r, supplementary=False)
                    outcome = ("matched" if archived.outcome.startswith("ok")
                               else "mismatch" if archived.outcome.startswith("claim-number-mismatch") else "invalid")
                    settle(True)
                    record(target, trigger, requested_at, outcome, response_id=archived.stored.response_id)
                    continue
                fid = self._preserve_failure(run_id, ENDPOINT_DETAILS, target, r)
                outcome = {401: "auth_error", 403: "forbidden", 404: "not_found", 429: "rate_limited"}.get(
                    r.status, "http_error")
                self._attempt(run_id, ENDPOINT_DETAILS, target, 1, r.status, f"probe_{outcome}", fid=fid)
                if outcome == "forbidden":
                    if pending is not None:  # second 403 in a row: both unconfirmed, probe ends
                        settle(False)
                        record(target, trigger, requested_at, "forbidden_unconfirmed", failed_id=fid)
                        reason = "two consecutive 403 responses"
                        return
                    pending = {"target": target, "trigger": trigger, "requested_at": requested_at, "failed_id": fid}
                    continue
                settle(outcome == "not_found")
                record(target, trigger, requested_at, outcome, failed_id=fid)
                if outcome in ("auth_error", "rate_limited"):
                    reason = f"HTTP {r.status}"
                    return
        except KeyboardInterrupt:
            reason = "operator interrupt"
        except Exception as exc:
            reason = f"unexpected error: {type(exc).__name__}: {self._scrub(str(exc))}"[:300]
        finally:
            try:
                settle_last = pending
                if settle_last is not None:
                    record(**settle_last, outcome="forbidden_unconfirmed")
            except Exception:
                pass
            with transaction(self.conn):
                repo.audit(self.conn, "probe_finished", run_id, reason=reason, **counts)

    # --- recheck of claims absent from a complete index --------------------------------

    def _recheck(self, run_id: str) -> None:
        """Request by number each claim missing from this run's complete, comparable index.

        One request per claim, no retries; claims whose last recheck got a definitive 404/403 are backed off. Never
        raises and never changes the run's status or counts. A success is an ordinary claim observation; nothing
        about the claim's earlier observations, versions or amounts is altered.
        """
        scope = repo.get_run(self.conn, run_id)["scope"]
        reason = "completed"
        counts: dict[str, int] = {}
        pending: dict | None = None
        targets: list[tuple[str, str]] = []
        try:
            targets, backed_off = visibility.recheck_targets(
                self.conn, run_id, scope, self.settings.visibility_mass_absence_fraction,
                self.settings.recheck_backoff_hours, now_iso())
            with transaction(self.conn):
                repo.audit(self.conn, "recheck_started", run_id, targets=len(targets), backed_off=backed_off)
            if len(targets) > self.settings.recheck_max_requests:
                reason = (f"{len(targets) - self.settings.recheck_max_requests} target(s) beyond"
                          f" recheck_max_requests ({self.settings.recheck_max_requests}) left for a later run")
                targets = targets[: self.settings.recheck_max_requests]
            if targets:
                self.progress(f"Requesting {len(targets)} claim(s) by number that the index no longer lists ...")

            def record(claim, snap_id, requested_at, outcome, status=None, response_id=None, failed_id=None,
                       error=None):
                counts[outcome] = counts.get(outcome, 0) + 1
                self.progress(f"[recheck {sum(counts.values()):>2}/{len(targets)}] {outcome}")
                with transaction(self.conn):
                    repo.insert_direct_retrieval(self.conn, run_id=run_id, segment_id=self._segment_id, scope=scope,
                                                 claim_number=claim, absent_snapshot_id=snap_id,
                                                 requested_at=requested_at, outcome=outcome, http_status=status,
                                                 response_id=response_id, failed_response_id=failed_id, error=error)

            def settle(confirmed: bool) -> None:
                nonlocal pending
                if pending is not None:
                    record(**pending, outcome="forbidden" if confirmed else "forbidden_unconfirmed")
                    pending = None

            for claim, snap_id in targets:
                self._pace()
                requested_at = now_iso()
                try:
                    r = self._session.get(ENDPOINT_DETAILS, {"X-ClaimNumber": claim})
                except TransportError as exc:
                    err = self._scrub(str(exc))
                    self._attempt(run_id, ENDPOINT_DETAILS, claim, 1, None, "recheck_network_error", error=err)
                    settle(False)
                    record(claim, snap_id, requested_at, "network_error", error=err)
                    continue
                if r.status == 200:
                    archived = self._archive(run_id, ENDPOINT_DETAILS, claim, r, supplementary=False)
                    outcome = ("retrieved" if archived.outcome.startswith("ok")
                               else "mismatch" if archived.outcome.startswith("claim-number-mismatch") else "invalid")
                    settle(True)
                    record(claim, snap_id, requested_at, outcome, 200, response_id=archived.stored.response_id)
                    continue
                fid = self._preserve_failure(run_id, ENDPOINT_DETAILS, claim, r)
                outcome = {401: "auth_error", 403: "forbidden", 404: "not_found", 429: "rate_limited"}.get(
                    r.status, "http_error")
                self._attempt(run_id, ENDPOINT_DETAILS, claim, 1, r.status, f"recheck_{outcome}", fid=fid)
                if outcome == "forbidden":
                    if pending is not None:  # two 403s in a row: the session may be the problem, not the claims
                        settle(False)
                        record(claim, snap_id, requested_at, "forbidden_unconfirmed", 403, failed_id=fid)
                        reason = "two consecutive 403 responses"
                        return
                    pending = {"claim": claim, "snap_id": snap_id, "requested_at": requested_at, "status": 403,
                               "failed_id": fid}
                    continue
                settle(outcome == "not_found")
                record(claim, snap_id, requested_at, outcome, r.status, failed_id=fid)
                if outcome in ("auth_error", "rate_limited"):
                    reason = f"HTTP {r.status}"
                    return
        except KeyboardInterrupt:
            reason = "operator interrupt"
        except Exception as exc:
            reason = f"unexpected error: {type(exc).__name__}: {self._scrub(str(exc))}"[:300]
        finally:
            try:
                if pending is not None:
                    last, pending = pending, None
                    record(**last, outcome="forbidden_unconfirmed")
            except Exception:
                pass
            with transaction(self.conn):
                repo.audit(self.conn, "recheck_finished", run_id, reason=reason, **counts)

    # --- operator-supplied claim numbers (schema 9) -----------------------------------------

    def _lookup(self, run_id: str) -> None:
        """Request by number each claim number the operator supplied (paper EOBs, provider records).

        Runs only after every listed claim was observed, or in a lookups-only run (no claim loop). One request per
        number, no retries. A 403 is followed by two control requests, one each, no retries: the claims index, then
        the detail of a listed claim already captured (in this run, or in a lookups-only run an earlier one). Only if both succeed is the 403 recorded as ``forbidden`` (the portal refused one claim while
        serving another over the same login); otherwise ``forbidden_unconfirmed`` and the lookups stop. Stops on
        401/429. Never raises and never changes the run's status or counts.
        """
        expected = set(repo.index_claims_for_run(self.conn, run_id))
        if not self.lookups_only and not expected <= repo.observed_claims_in_run(self.conn, run_id):
            with transaction(self.conn):
                repo.audit(self.conn, "lookup_skipped", run_id, reason="not every listed claim was observed",
                           supplied=len(self.lookups))
            return
        scope = repo.get_run(self.conn, run_id)["scope"]
        reason = "completed"
        counts: dict[str, int] = {}
        rechecks, backed_off, beyond_cap = self._lookup_rechecks(run_id, scope, expected)
        targets = list(self.lookups) + rechecks
        total = self._lookup_requested = len(targets)
        try:
            with transaction(self.conn):
                repo.audit(self.conn, "lookup_started", run_id, supplied=len(self.lookups), rechecks=len(rechecks),
                           recheck_backed_off=backed_off, recheck_beyond_cap=beyond_cap)
            if beyond_cap:  # recorded on lookup_started; the run still completes what it set out to do
                self.progress(f"{beyond_cap} earlier recovered claim(s) beyond lookup_recheck_max_requests"
                              f" ({self.settings.lookup_recheck_max_requests}) are left for a later run.")
            what = [f"{len(self.lookups)} operator-supplied"] if self.lookups else []
            what += [f"{len(rechecks)} earlier recovered"] if self.recheck_lookups else []
            self.progress(f"Requesting {' and '.join(what)} claim number(s) by number ...")

            def record(claim, source, requested_at, outcome, status=None, response_id=None, failed_id=None,
                       control_id=None, detail_claim=None, detail_id=None, error=None):
                counts[outcome] = counts.get(outcome, 0) + 1
                self.progress(f"[lookup {sum(counts.values()):>2}/{total}] {outcome}")
                with transaction(self.conn):
                    repo.insert_operator_lookup(self.conn, run_id=run_id, segment_id=self._segment_id, scope=scope,
                                                claim_number=claim, source=source, requested_at=requested_at,
                                                outcome=outcome, http_status=status, response_id=response_id,
                                                failed_response_id=failed_id, control_response_id=control_id,
                                                detail_control_claim_number=detail_claim,
                                                detail_control_response_id=detail_id, error=error)

            for claim, source in targets:
                requested_at = now_iso()
                if claim in repo.observed_claims_in_run(self.conn, run_id):
                    record(claim, source, requested_at, "already_observed")
                    continue
                self._pace()
                requested_at = now_iso()
                try:
                    r = self._session.get(ENDPOINT_DETAILS, {"X-ClaimNumber": claim})
                except TransportError as exc:
                    err = self._scrub(str(exc))
                    self._attempt(run_id, ENDPOINT_DETAILS, claim, 1, None, "lookup_network_error", error=err)
                    record(claim, source, requested_at, "network_error", error=err)
                    continue
                if r.status == 200:
                    archived = self._archive(run_id, ENDPOINT_DETAILS, claim, r, supplementary=False)
                    outcome = ("retrieved" if archived.outcome.startswith("ok")
                               else "mismatch" if archived.outcome.startswith("claim-number-mismatch") else "invalid")
                    record(claim, source, requested_at, outcome, 200, response_id=archived.stored.response_id)
                    continue
                fid = self._preserve_failure(run_id, ENDPOINT_DETAILS, claim, r)
                outcome = {401: "auth_error", 403: "forbidden", 404: "not_found", 429: "rate_limited"}.get(
                    r.status, "http_error")
                self._attempt(run_id, ENDPOINT_DETAILS, claim, 1, r.status, f"lookup_{outcome}", fid=fid)
                if outcome == "forbidden":
                    control_id = self._lookup_control(run_id)
                    detail_claim, detail_id, why = (None, None, "the claims index control request failed")
                    if control_id is not None:
                        detail_claim, detail_id, why = self._lookup_detail_control(run_id)
                    if control_id is None or detail_id is None:
                        record(claim, source, requested_at, "forbidden_unconfirmed", 403, failed_id=fid,
                               control_id=control_id, detail_claim=detail_claim, detail_id=detail_id, error=why)
                        reason = f"403 not confirmed: {why}"
                        return
                    record(claim, source, requested_at, "forbidden", 403, failed_id=fid, control_id=control_id,
                           detail_claim=detail_claim, detail_id=detail_id)
                    continue
                record(claim, source, requested_at, outcome, r.status, failed_id=fid)
                if outcome in ("auth_error", "rate_limited"):
                    reason = f"HTTP {r.status}"
                    return
        except KeyboardInterrupt:
            reason = "operator interrupt"
        except Exception as exc:
            reason = f"unexpected error: {type(exc).__name__}: {self._scrub(str(exc))}"[:300]
        finally:
            self._lookup_reason = reason
            with transaction(self.conn):
                repo.audit(self.conn, "lookup_finished", run_id, reason=reason, **counts)

    def _lookup_rechecks(self, run_id: str, scope: str,
                         listed: set[str]) -> tuple[list[tuple[str, str]], int, int]:
        """Claims of this scope earlier retrieved by lookup, to request again: least recently observed first.

        Skips numbers supplied in this run, numbers this run's index lists (the claim loop covers those), and
        numbers whose latest lookup got a definitive 404/403 within recheck_backoff_hours. Returns (targets,
        backed off, left beyond the cap).
        """
        if not self.recheck_lookups:
            return [], 0, 0
        from datetime import datetime, timedelta

        cutoff = (datetime.fromisoformat(now_iso())
                  - timedelta(hours=self.settings.recheck_backoff_hours)).isoformat()
        rows = self.conn.execute(
            "SELECT ol.claim_number,"
            " (SELECT MAX(o.observed_at) FROM claim_observations o WHERE o.scope = ol.scope"
            "   AND o.claim_number = ol.claim_number) AS last_observed,"
            " (SELECT l.outcome FROM operator_lookups l WHERE l.scope = ol.scope AND l.claim_number = ol.claim_number"
            "   ORDER BY l.requested_at DESC, l.rowid DESC LIMIT 1) AS last_outcome,"
            " (SELECT MAX(l.requested_at) FROM operator_lookups l WHERE l.scope = ol.scope"
            "   AND l.claim_number = ol.claim_number) AS last_requested"
            " FROM operator_lookups ol WHERE ol.scope = ? AND ol.outcome = 'retrieved'"
            " GROUP BY ol.claim_number ORDER BY last_observed, ol.claim_number", (scope,)).fetchall()
        supplied = {c for c, _ in self.lookups}
        candidates, backed_off = [], 0
        for claim, _last, last_outcome, last_requested in rows:
            if claim in supplied or claim in listed:
                continue
            if last_outcome in ("not_found", "forbidden") and (last_requested or "") > cutoff:
                backed_off += 1
                continue
            candidates.append((claim, RECHECK_LOOKUP_SOURCE))
        cap = self.settings.lookup_recheck_max_requests
        return candidates[:cap], backed_off, max(0, len(candidates) - cap)

    def _lookup_control(self, run_id: str) -> str | None:
        """Request the claims index once; its preserved response id if the portal answered 200, else None."""
        self._pace()
        try:
            r = self._session.get(ENDPOINT_INDEX, None)
        except TransportError as exc:
            self._attempt(run_id, ENDPOINT_INDEX, None, 1, None, "lookup_control_network_error",
                          error=self._scrub(str(exc)))
            return None
        if r.status != 200:
            fid = self._preserve_failure(run_id, ENDPOINT_INDEX, None, r)
            self._attempt(run_id, ENDPOINT_INDEX, None, 1, r.status, "lookup_control_failed", fid=fid)
            return None
        return self._archive(run_id, ENDPOINT_INDEX, None, r, supplementary=True).stored.response_id

    def _lookup_detail_control(self, run_id: str) -> tuple[str | None, str | None, str | None]:
        """Request once the detail of a listed claim already captured (the first listed one).

        Normally a claim captured in this run. In a lookups-only run, which captures no claims, the first listed claim
        archived by an earlier run of this scope. Returns (control claim, response id, None) when the portal returned
        that claim, otherwise (control claim or None, None, why). The response is preserved as a raw response but is
        not an observation: it only shows the login could still read a known claim.
        """
        listed = repo.index_claims_for_run(self.conn, run_id)
        observed = repo.observed_claims_in_run(self.conn, run_id)
        control = next((c for c in listed if c in observed), None)
        if control is None and self.lookups_only:
            scope = repo.get_run(self.conn, run_id)["scope"]
            control = next((c for c in listed if repo.latest_observation(self.conn, scope, c) is not None), None)
        if control is None:
            return None, None, "no listed claim already captured to use as a detail control"
        self._pace()
        try:
            r = self._session.get(ENDPOINT_DETAILS, {"X-ClaimNumber": control})
        except TransportError as exc:
            self._attempt(run_id, ENDPOINT_DETAILS, control, 1, None, "lookup_detail_control_network_error",
                          error=self._scrub(str(exc)))
            return control, None, "the claim-detail control request failed (network error)"
        if r.status != 200:
            fid = self._preserve_failure(run_id, ENDPOINT_DETAILS, control, r)
            self._attempt(run_id, ENDPOINT_DETAILS, control, 1, r.status, "lookup_detail_control_failed", fid=fid)
            return control, None, f"the claim-detail control request failed (HTTP {r.status})"
        rel = self.fs.allocate(run_id, "claims", f"{safe_component(control)}.control")
        self.fs.write_new(rel, r.body)
        with transaction(self.conn):
            stored = repo.insert_raw_response(self.conn, run_id=run_id, segment_id=self._segment_id,
                                              endpoint=ENDPOINT_DETAILS, claim_number=control, result=r,
                                              archive_path=rel, raw_sha256=sha256_hex(r.body))
            repo.record_attempt(self.conn, run_id=run_id, endpoint=ENDPOINT_DETAILS, claim_number=control,
                                attempt_no=0, http_status=200, outcome="lookup_detail_control",
                                segment_id=self._segment_id)
            repo.audit(self.conn, "lookup_detail_control_preserved", run_id, response_id=stored.response_id)
        returned = stored.parsed.get("claimNumber") if isinstance(stored.parsed, dict) else None
        if str(returned) != control:
            return control, None, "the claim-detail control request did not return the requested claim"
        return control, stored.response_id, None

    # --- EOB/SHP documents (schema 8) ---------------------------------------------------

    def _documents(self, run_id: str) -> None:
        """Fetch the SHP listing, then each listed claim's document, oldest service first.

        Only claim numbers the listing names are requested, with the request shape the portal itself uses. One
        attempt per claim. Never raises and never changes the run's status or counts.
        """
        from .portal import ENDPOINT_EOB_LIST

        scope = repo.get_run(self.conn, run_id)["scope"]
        reason, counts = "completed", {}
        failures_in_row = 0
        try:
            self._pace()
            requested_at = now_iso()
            try:
                r = self._session.get(ENDPOINT_EOB_LIST)
            except TransportError as exc:
                reason = f"listing request failed: {self._scrub(str(exc))}"[:300]
                return
            with transaction(self.conn):
                listing_id, entries = docs.record_listing(
                    self.conn, self.fs, scope=scope, run_id=run_id, segment_id=self._segment_id,
                    discovery_session=None, retrieved_at=iso(r.retrieved_at), acquisition=r.acquisition,
                    method=r.method, status=r.status, url=repo._url_without_query_values(r.url),
                    request_metadata=r.request_metadata(), response_metadata=r.response_metadata(),
                    body=self._redacted(r.body) if r.status != 200 else r.body)
            if r.status != 200:
                reason = f"listing HTTP {r.status}"
                return
            targets, recent = docs.document_targets(self.conn, scope, entries, self.settings.document_refetch_days,
                                                    now_iso())
            if len(targets) > self.settings.document_max_requests:
                reason = (f"{len(targets) - self.settings.document_max_requests} document(s) beyond"
                          f" document_max_requests left for a later run")
                targets = targets[: self.settings.document_max_requests]
            self.progress(f"SHP listing: {len(entries)} statement(s); requesting {len(targets)} document(s)"
                          + (f" ({recent} stored recently, skipped)" if recent else ""))
            for n, e in enumerate(targets, 1):
                self._pace()
                requested_at = now_iso()
                kw = dict(scope=scope, run_id=run_id, segment_id=self._segment_id, discovery_session=None,
                          claim_number=e.claim_number, claim_number_basis="requested_by_claim_number_from_listing",
                          listing_id=listing_id, portal_document_id=e.portal_document_id, requested_at=requested_at,
                          acquisition="requested", method="GET",
                          url=repo._url_without_query_values(self.settings.eob_document_url))
                try:
                    d = self._session.get_url(self.settings.eob_document_url, {"X-ClaimNumber": e.claim_number})
                except TransportError as exc:
                    with transaction(self.conn):
                        _, outcome, rel = docs.record_retrieval(
                            self.conn, self.fs, retrieved_at=None, status=None, request_metadata={},
                            response_metadata={}, body=None, error=self._scrub(str(exc)), **kw)
                else:
                    body = self._redacted(d.body) if d.status != 200 else d.body
                    note = (f"stored body redacted (echoed a session secret); original sha256 {sha256_hex(d.body)}"
                            if body is not d.body and body != d.body else None)
                    with transaction(self.conn):
                        _, outcome, rel = docs.record_retrieval(
                            self.conn, self.fs, retrieved_at=iso(d.retrieved_at), status=d.status,
                            request_metadata=d.request_metadata(), response_metadata=d.response_metadata(),
                            body=body, error=note, **kw)
                    if d.status in (401, 429):
                        counts[outcome] = counts.get(outcome, 0) + 1
                        reason = f"HTTP {d.status}"
                        return
                counts[outcome] = counts.get(outcome, 0) + 1
                self.progress(f"[document {n:>2}/{len(targets)}] {outcome}" + (f", {rel}" if rel else ""))
                failures_in_row = 0 if outcome == "stored" else failures_in_row + 1
                if failures_in_row >= 3:
                    reason = "3 consecutive document failures"
                    return
        except KeyboardInterrupt:
            reason = "operator interrupt"
        except Exception as exc:
            reason = f"unexpected error: {type(exc).__name__}: {self._scrub(str(exc))}"[:300]
        finally:
            with transaction(self.conn):
                repo.audit(self.conn, "documents_finished", run_id, reason=reason, **counts)

    # --- Authorizations & Referrals (schema 11) -------------------------------------------

    def _authorizations(self, run_id: str) -> None:
        """Request the Authorizations & Referrals listing once, as the page itself does.

        Never raises and never changes the run's status, counts or failure streaks. A resumed run that already holds
        a successful listing does not request it again.
        """
        from . import authorizations as auth

        reason, detail = "completed", {}
        try:
            if self.conn.execute("SELECT 1 FROM auth_listings WHERE run_id = ? AND http_status = 200",
                                 (run_id,)).fetchone():
                reason = "already captured in this run"
                return
            scope = repo.get_run(self.conn, run_id)["scope"]
            self._pace()
            try:
                r = self._session.get_url(self.settings.authorizations_url)
            except TransportError as exc:
                reason = f"listing request failed: {self._scrub(str(exc))}"[:300]
                return
            with transaction(self.conn):
                _, parsed = auth.record_listing(
                    self.conn, self.fs, scope=scope, run_id=run_id, segment_id=self._segment_id,
                    discovery_session=None, retrieved_at=iso(r.retrieved_at), acquisition=r.acquisition,
                    method=r.method, status=r.status, url=repo._url_without_query_values(r.url),
                    request_metadata=r.request_metadata(), response_metadata=r.response_metadata(),
                    body=self._redacted(r.body) if r.status != 200 else r.body)
            if parsed is None:
                reason = f"listing HTTP {r.status}" if r.status != 200 else "listing body is not valid JSON"
                self.progress(f"Authorizations listing: {reason} (preserved)")
                return
            for section in auth.SECTIONS.values():
                detail[section] = (sum(1 for e in parsed.entries if e.section == section)
                                   if section in parsed.available else "unavailable")
            detail["completeness"] = parsed.completeness
            self.progress("Authorizations listing: " + ", ".join(f"{k.replace('_', ' ')}s {v}" for k, v in
                                                                 detail.items() if k != "completeness")
                          + f" ({parsed.completeness})")
        except KeyboardInterrupt:
            reason = "operator interrupt"
        except Exception as exc:
            reason = f"unexpected error: {type(exc).__name__}: {self._scrub(str(exc))}"[:300]
        finally:
            with transaction(self.conn):
                repo.audit(self.conn, "authorizations_finished", run_id, reason=reason, **detail)

    def _authorization_letters(self, run_id: str) -> None:
        """Request the decision letter of each medical authorization the page offers one for, every run.

        Only medhokIds this run's listing names, with the request shape the page's code uses. One attempt each.
        Never raises and never changes the run's status or counts.
        """
        from . import authorizations as auth
        from .hashing import parse_json

        reason, counts = "completed", {}
        failures_in_row = 0
        try:
            lst = self.conn.execute(
                "SELECT listing_id, scope, content_sha256 FROM auth_listings WHERE run_id = ? AND http_status = 200"
                " AND parse_error IS NULL ORDER BY retrieved_at DESC, rowid DESC LIMIT 1", (run_id,)).fetchone()
            if lst is None:
                reason = "no authorizations listing in this run"
                return
            path = self.conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                                     (lst["content_sha256"],)).fetchone()[0]
            parsed = auth.parse_listing(parse_json((self.fs.root / path).read_bytes()))
            targets = auth.letter_targets(parsed)
            if len(targets) > self.settings.document_max_requests:
                reason = (f"{len(targets) - self.settings.document_max_requests} letter(s) beyond"
                          f" document_max_requests left for a later run")
                targets = targets[: self.settings.document_max_requests]
            self.progress(f"Authorization letters: requesting all {len(targets)} offered (identical bytes are recorded,"
                          " not stored again)")
            base_url = repo._url_without_query_values(self.settings.authorization_letter_url)
            for n, e in enumerate(targets, 1):
                self._pace()
                kw = dict(scope=lst["scope"], run_id=run_id, segment_id=self._segment_id, discovery_session=None,
                          section=e.section, authorization_number=e.authorization_number, medhok_id=e.medhok_id,
                          listing_id=lst["listing_id"], requested_at=now_iso(), acquisition="requested",
                          method="GET", url=base_url)
                try:
                    d = self._session.get_url(auth.letter_url(self.settings.authorization_letter_url, e.medhok_id))
                except TransportError as exc:
                    with transaction(self.conn):
                        _, outcome, rel = auth.record_letter(
                            self.conn, self.fs, retrieved_at=None, status=None, request_metadata={},
                            response_metadata={}, body=None, error=self._scrub(str(exc)), **kw)
                else:
                    body = self._redacted(d.body) if d.status != 200 else d.body
                    note = (f"stored body redacted (echoed a session secret); original sha256 {sha256_hex(d.body)}"
                            if body != d.body else None)
                    with transaction(self.conn):
                        rid, outcome, rel = auth.record_letter(
                            self.conn, self.fs, retrieved_at=iso(d.retrieved_at), status=d.status,
                            request_metadata=d.request_metadata(), response_metadata=d.response_metadata(),
                            body=body, error=note, **kw)
                    if d.status in (401, 429):
                        counts[outcome] = counts.get(outcome, 0) + 1
                        reason = f"HTTP {d.status}"
                        return
                counts[outcome] = counts.get(outcome, 0) + 1
                if rel:
                    counts[rel] = counts.get(rel, 0) + 1
                self.progress(f"[letter {n:>2}/{len(targets)}] {outcome}" + (f", {rel}" if rel else "")
                              + (f" ({auth.hash_summary(self.conn, rid)})" if outcome != "network_error" else ""))
                failures_in_row = 0 if outcome == "stored" else failures_in_row + 1
                if failures_in_row >= 3:
                    reason = "3 consecutive letter failures"
                    return
        except KeyboardInterrupt:
            reason = "operator interrupt"
        except Exception as exc:
            reason = f"unexpected error: {type(exc).__name__}: {self._scrub(str(exc))}"[:300]
        finally:
            with transaction(self.conn):
                repo.audit(self.conn, "authorization_letters_finished", run_id, reason=reason, **counts)

    def _pharmacy_letters(self, run_id: str) -> None:
        """Pharmacy prior-authorization letters, every run (schema 12): the documents list of each pharmacy
        authorization the listing marks docAvailable, then each listed PDF fetched with no portal credentials.
        Never raises and never changes the run's status or counts."""
        from . import authorizations as auth
        from . import pharmacy as rx
        from .hashing import parse_json

        if not rx.has_pharmacy(self.conn):
            return
        reason, counts = "completed", {}
        failures_in_row = requests = 0
        try:
            lst = self.conn.execute(
                "SELECT listing_id, scope, content_sha256 FROM auth_listings WHERE run_id = ? AND http_status = 200"
                " AND parse_error IS NULL ORDER BY retrieved_at DESC, rowid DESC LIMIT 1", (run_id,)).fetchone()
            if lst is None:
                reason = "no authorizations listing in this run"
                return
            path = self.conn.execute("SELECT archive_path FROM document_contents WHERE content_sha256 = ?",
                                     (lst["content_sha256"],)).fetchone()[0]
            parsed = auth.parse_listing(parse_json((self.fs.root / path).read_bytes()))
            auths = rx.targets(parsed)
            self.progress(f"Pharmacy letters: {len(auths)} pharmacy authorization(s) with documents")
            for e in auths:
                if requests >= self.settings.document_max_requests:
                    reason = "document_max_requests reached; the rest are left for a later run"
                    return
                self._pace()
                requests += 1
                url = rx.list_url(self.settings.pharmacy_documents_url, e.authorization_number, e.member_suffix)
                kw = dict(scope=lst["scope"], run_id=run_id, segment_id=self._segment_id, discovery_session=None,
                          listing_id=lst["listing_id"], authorization_number=e.authorization_number,
                          member_suffix=e.member_suffix, requested_at=now_iso(), acquisition="requested", url=url)
                try:
                    r = self._session.get_url(url)
                except TransportError as exc:
                    with transaction(self.conn):
                        rx.record_list(self.conn, self.fs, retrieved_at=None, status=None, request_metadata={},
                                       response_metadata={}, body=None, error=self._scrub(str(exc)), **kw)
                    counts["list_network_error"] = counts.get("list_network_error", 0) + 1
                    continue
                body = self._redacted(r.body) if r.status != 200 else r.body
                with transaction(self.conn):
                    list_id, docs = rx.record_list(self.conn, self.fs, retrieved_at=iso(r.retrieved_at),
                                                   status=r.status, request_metadata=r.request_metadata(),
                                                   response_metadata=r.response_metadata(), body=body, **kw)
                if r.status in (401, 429):
                    reason = f"HTTP {r.status} on the documents list"
                    return
                if r.status != 200:
                    counts["list_http_error"] = counts.get("list_http_error", 0) + 1
                    continue
                for d in docs:
                    if requests >= self.settings.document_max_requests:
                        reason = "document_max_requests reached; the rest are left for a later run"
                        return
                    self._pace()
                    requests += 1
                    started = now_iso()
                    status = headers = data = err = None
                    if d.url is not None:
                        try:
                            status, headers, data = self.signed_fetch(d.url)
                        except Exception as exc:  # noqa: BLE001 - recorded, never raised; message has no URL
                            err = f"{type(exc).__name__}: {exc}"[:300] if isinstance(exc, rx.SignedFetchError) \
                                else type(exc).__name__
                    with transaction(self.conn):
                        rid, outcome, rel = rx.record_document(
                            self.conn, self.fs, list_id=list_id, scope=lst["scope"], run_id=run_id,
                            discovery_session=None, authorization_number=e.authorization_number, doc=d,
                            requested_at=started, retrieved_at=now_iso() if status is not None else None,
                            acquisition="requested", status=status, headers=headers, body=data, error=err)
                    counts[outcome] = counts.get(outcome, 0) + 1
                    if rel:
                        counts[rel] = counts.get(rel, 0) + 1
                    self.progress(f"[pharmacy letter] {outcome}" + (f", {rel}" if rel else "")
                                  + (f" ({rx.hash_summary(self.conn, rid)})" if outcome not in
                                     ("network_error", "no_url") else ""))
                    failures_in_row = 0 if outcome == "stored" else failures_in_row + 1
                    if failures_in_row >= 3:
                        reason = "3 consecutive pharmacy letter failures"
                        return
        except KeyboardInterrupt:
            reason = "operator interrupt"
        except Exception as exc:
            reason = f"unexpected error: {type(exc).__name__}: {self._scrub(str(exc))}"[:300]
        finally:
            with transaction(self.conn):
                repo.audit(self.conn, "pharmacy_letters_finished", run_id, reason=reason, **counts)

    def _redacted(self, body: bytes) -> bytes:
        """An error body that echoes a session secret is stored redacted (as failed_responses does)."""
        text = body.decode("utf-8", "surrogateescape")
        scrubbed = self._scrub(text)
        return body if scrubbed == text else scrubbed.encode("utf-8", "surrogateescape")

    def _scrub(self, text: str) -> str:
        if self._session is not None:
            text = self._session.scrub(text)
        from .credentials import scrub

        return scrub(text)

    def _capture_index(self, run_id: str) -> list[str]:
        run = repo.get_run(self.conn, run_id)
        observed = self._session.observed_index()
        if observed is not None and observed.status != 200:
            self._preserve_failure(run_id, ENDPOINT_INDEX, None, observed)
        if run["index_response_id"] is not None:
            # Resume: the original index defines the expected set. Preserve any new index body seen.
            if observed is not None and observed.status == 200:
                self._archive(run_id, ENDPOINT_INDEX, None, observed, supplementary=True)
            return repo.index_claims_for_run(self.conn, run_id)
        result = observed if observed is not None and observed.status == 200 else None
        if result is None:
            result = self._fetch(run_id, ENDPOINT_INDEX, None)
        if result is None:
            raise StopRun("claims index could not be retrieved", ExitCode.CAPTURE_FAILED)
        stored = self._archive(run_id, ENDPOINT_INDEX, None, result, supplementary=False).stored
        if stored.parse_error:
            raise StopRun("claims index is not valid JSON", ExitCode.CAPTURE_FAILED)
        try:
            index = parse_index(stored.parsed)
        except IndexValidationError as exc:
            raise StopRun(f"claims index failed validation: {exc}", ExitCode.CAPTURE_FAILED) from None
        snap = visibility.snapshot_fields(run["scope"], stored.parsed, index, result.request_metadata())
        with transaction(self.conn):
            repo.insert_index_entries(self.conn, run_id, stored.response_id, index)
            repo.update_run(self.conn, run_id, index_response_id=stored.response_id,
                            expected_claim_count=len(index.unique_claim_numbers))
            if visibility.has_snapshot_table(self.conn):
                repo.insert_index_snapshot(self.conn, run_id=run_id, scope=run["scope"], response_id=stored.response_id,
                                           retrieved_at=iso(result.retrieved_at),
                                           acquisition=result.acquisition, fields=snap)
            repo.audit(self.conn, "index_captured", run_id, entries=len(index.entries),
                       unique=len(index.unique_claim_numbers), duplicates=len(index.duplicate_claim_numbers),
                       invalid_entries=len(index.invalid_positions))
        self.progress(f"Claims index: {len(index.entries)} entries, {len(index.unique_claim_numbers)} unique claims"
                      + (f", {len(index.duplicate_claim_numbers)} duplicated" if index.duplicate_claim_numbers else "")
                      + (f", {len(index.invalid_positions)} without a claim number" if index.invalid_positions else ""))
        return index.unique_claim_numbers

    def _capture_claim(self, run_id: str, claim: str) -> str:
        result = self._fetch(run_id, ENDPOINT_DETAILS, claim)
        if result is None:
            outcome = "failed"
        else:
            outcome = self._archive(run_id, ENDPOINT_DETAILS, claim, result, supplementary=False).outcome
        if outcome.startswith("ok"):
            self._consecutive_failures = 0
        else:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.settings.retry.consecutive_failure_limit:
                raise StopRun(f"{self._consecutive_failures} consecutive claims failed; the session may have expired")
        return outcome

    def _pace(self) -> None:
        if self._requests_made:
            self._session.sleep(self.settings.request_interval_seconds
                                + self.rng.uniform(0, self.settings.request_jitter_seconds))
        self._requests_made += 1

    def _backoff(self, attempt: int) -> float:
        p = self.settings.retry
        base = min(p.backoff_max_seconds, p.backoff_base_seconds * (2 ** (attempt - 1)))
        return base + self.rng.uniform(0, base * 0.25)

    def _fetch(self, run_id: str, endpoint: str, claim: str | None) -> HttpResult | None:
        """Bounded retries. Returns a 200 result, None for a per-claim failure, or raises StopRun."""
        policy = self.settings.retry
        headers = {"X-ClaimNumber": claim} if claim is not None else None
        for attempt in range(1, policy.max_attempts + 1):
            self._pace()
            try:
                r = self._session.get(endpoint, headers)
            except TransportError as exc:
                self._attempt(run_id, endpoint, claim, attempt, None, "network_error", error=self._scrub(str(exc)))
                if attempt < policy.max_attempts:
                    self._session.sleep(self._backoff(attempt))
                    continue
                return None
            status = r.status
            if status == 200:
                self._consecutive_forbidden = 0
                return r
            fid = self._preserve_failure(run_id, endpoint, claim, r)
            if status == 401:
                self._attempt(run_id, endpoint, claim, attempt, status, "auth_error", fid=fid)
                raise StopRun("HTTP 401: session expired or not authorized; interactive re-authentication required")
            if status == 403:
                self._attempt(run_id, endpoint, claim, attempt, status, "forbidden", fid=fid)
                self._consecutive_forbidden += 1
                if endpoint == ENDPOINT_INDEX or self._consecutive_forbidden >= policy.consecutive_forbidden_limit:
                    raise StopRun("HTTP 403 on consecutive requests: access denied or session no longer valid")
                return None
            if status == 429:
                wait = parse_retry_after(r.header("retry-after"))
                self._attempt(run_id, endpoint, claim, attempt, status, "rate_limited", retry_after=wait, fid=fid)
                if wait is not None and wait > policy.max_retry_after_seconds:
                    raise StopRun(f"HTTP 429 with Retry-After {wait:.0f}s exceeds the configured maximum")
                if attempt >= policy.max_attempts:
                    raise StopRun("HTTP 429 persisted after the configured number of attempts")
                self._session.sleep(wait if wait is not None else self._backoff(attempt))
                continue
            if status in (408, 500, 502, 503, 504):
                self._attempt(run_id, endpoint, claim, attempt, status, "transient_http_error", fid=fid)
                if attempt < policy.max_attempts:
                    self._session.sleep(self._backoff(attempt))
                    continue
                return None
            self._attempt(run_id, endpoint, claim, attempt, status, "http_error", fid=fid)
            return None
        return None

    def _attempt(self, run_id: str, endpoint: str, claim: str | None, attempt: int, status: int | None,
                 outcome: str, retry_after: float | None = None, error: str | None = None,
                 fid: str | None = None) -> None:
        with transaction(self.conn):
            repo.record_attempt(self.conn, run_id=run_id, endpoint=endpoint, claim_number=claim, attempt_no=attempt,
                                http_status=status, outcome=outcome, retry_after=retry_after, error=error,
                                segment_id=self._segment_id, failed_response_id=fid)

    def _preserve_failure(self, run_id: str, endpoint: str, claim: str | None, result: HttpResult) -> str:
        """Archive a non-200 body as failure evidence. It never becomes a claim observation."""
        body = result.body
        original_sha = None
        text = body.decode("utf-8", "surrogateescape")
        scrubbed = self._scrub(text)
        if scrubbed != text:  # an error page echoed a secret: store the redacted form, keep the original's hash
            original_sha = sha256_hex(body)
            body = scrubbed.encode("utf-8", "surrogateescape")
        stem = "my-claims" if endpoint == ENDPOINT_INDEX else safe_component(claim)
        rel = self.fs.allocate(run_id, "failures", f"{stem}.http{result.status}", ext=".body")
        self.fs.write_new(rel, body)
        with transaction(self.conn):
            return repo.insert_failed_response(self.conn, run_id=run_id, segment_id=self._segment_id,
                                               endpoint=endpoint, claim_number=claim, result=result, body=body,
                                               archive_path=rel, original_sha256=original_sha)

    def _archive(self, run_id: str, endpoint: str, claim: str | None, result: HttpResult, *, supplementary: bool):
        """Write the body to disk, then commit raw + derived records in one transaction."""
        kind, stem = ("index", "my-claims") if endpoint == ENDPOINT_INDEX else ("claims", safe_component(claim))
        rel = self.fs.allocate(run_id, kind, stem)
        raw_sha = sha256_hex(result.body)
        self.fs.write_new(rel, result.body)
        with transaction(self.conn):
            stored = repo.insert_raw_response(self.conn, run_id=run_id, segment_id=self._segment_id,
                                              endpoint=endpoint, claim_number=claim, result=result, archive_path=rel,
                                              raw_sha256=raw_sha)
            repo.record_attempt(self.conn, run_id=run_id, endpoint=endpoint, claim_number=claim, attempt_no=0,
                                http_status=result.status, outcome="archived", segment_id=self._segment_id)
            outcome = "archived"
            if supplementary:
                repo.audit(self.conn, "supplementary_index_preserved", run_id, response_id=stored.response_id)
            elif endpoint == ENDPOINT_DETAILS:
                outcome = self._record_detail(run_id, claim, stored, iso(result.retrieved_at))
        return _Archived(stored, outcome)

    def _record_detail(self, run_id: str, claim: str, stored: repo.StoredResponse, observed_at: str) -> str:
        if stored.parse_error:
            repo.record_validation_issue(self.conn, run_id, claim, stored.response_id, "error", "invalid_json",
                                         stored.parse_error)
            return "invalid-json (preserved)"
        try:
            detail = parse_detail(stored.parsed)
        except ValueError as exc:
            repo.record_validation_issue(self.conn, run_id, claim, stored.response_id, "error", "not_an_object",
                                         str(exc))
            return "invalid-shape (preserved)"
        if detail.claim_number != claim:
            repo.record_validation_issue(self.conn, run_id, claim, stored.response_id, "error",
                                         "claim_number_mismatch",
                                         json.dumps({"requested": claim, "returned": detail.claim_number}))
            return "claim-number-mismatch (preserved)"
        if not detail.claim_number_was_string:
            repo.record_validation_issue(self.conn, run_id, claim, stored.response_id, "warning",
                                         "claim_number_not_json_string", None)
        obs = repo.record_observation(self.conn, run_id=run_id, segment_id=self._segment_id, claim_number=claim,
                                      stored=stored, detail=detail, observed_at=observed_at)
        if obs.new_version and obs.changes:
            from .interpret import interpret_claim

            scope = repo.get_run(self.conn, run_id)["scope"]
            interp = interpret_claim(self.conn, scope, claim)
            prev = self.conn.execute("SELECT previous_version_id FROM claim_versions WHERE version_id = ?",
                                     (obs.version_id,)).fetchone()[0]
            flags = [interp.classify({"from_version_id": prev, "to_version_id": obs.version_id, "json_path": c.path,
                                      "is_material": c.is_material}) for c in obs.changes]
            material = sum(1 for m, _ in flags if m)
            order = sum(1 for (m, note), c in zip(flags, obs.changes) if c.is_material and not m)
            back = interp.returns_to.get(obs.version_id)
            return (f"ok, changed ({material} material change(s)"
                    + (f", {order} following service-line order" if order else "") + ")"
                    + (f", identical to version {back}" if back else ""))
        if obs.new_version:
            return "ok, first observation"
        return "ok, unchanged" if not obs.raw_changed else "ok, unchanged (serialization differs)"

    # --- finalize ------------------------------------------------------------

    def _finalize(self, run_id: str, stop: StopRun | None, limit: int | None) -> CaptureResult:
        if self._segment_id is not None:
            with transaction(self.conn):
                repo.end_segment(self.conn, self._segment_id, "finalizing")
        run = repo.get_run(self.conn, run_id)
        expected = repo.index_claims_for_run(self.conn, run_id)
        observed = repo.observed_claims_in_run(self.conn, run_id)
        expected_set = set(expected)
        successful = len(observed & expected_set)
        attempted = {r[0] for r in self.conn.execute(
            "SELECT DISTINCT claim_number FROM fetch_attempts WHERE run_id = ? AND endpoint = ?",
            (run_id, ENDPOINT_DETAILS))}
        failed = len((attempted & expected_set) - observed)
        index_ok = run["index_response_id"] is not None

        manifest_rel = None
        if index_ok or self.conn.execute("SELECT 1 FROM raw_responses WHERE run_id = ?", (run_id,)).fetchone():
            manifest_rel = write_manifest(self.conn, self.fs, run_id)
        report = verify_run(self.conn, self.fs, run_id)
        verified = report.ok

        appeared: list[str] = []
        absent: list[str] = []
        if index_ok:
            with transaction(self.conn):
                appeared, absent, _prev = repo.record_membership_changes(self.conn, run_id)

        complete = stop is None and index_ok and successful == len(expected) and verified
        # A --lookups-only run that did all it was asked: index archived, every supplied number answered, verified.
        lookups_done = (self.lookups_only and stop is None and index_ok and verified
                        and self._lookup_reason == "completed")
        if complete:
            status, code, msg = "complete", ExitCode.OK, "capture complete"
        elif lookups_done:
            status, code = "lookups_only", ExitCode.OK
            msg = (f"lookups only, as requested: index archived, {self._lookup_requested} number(s) requested;"
                   f" the {len(expected)} listed claim(s) were not requested by design")
        elif stop is not None and stop.exit_code == ExitCode.CAPTURE_FAILED:
            status, code, msg = "failed", stop.exit_code, stop.reason
        elif stop is not None:
            status, code, msg = "interrupted", stop.exit_code, stop.reason
        elif not verified:
            status, code = "incomplete", ExitCode.INTEGRITY_FAILURE
            msg = f"archive verification found {len(report.errors)} problem(s)"
        else:
            status, code = "incomplete", ExitCode.CAPTURE_INCOMPLETE
            parts = []
            if failed:
                parts.append(f"{failed} claim(s) failed")
            if self.lookups_only:
                parts.append(f"lookups only, stopped early ({self._lookup_reason or 'lookups did not run'})")
            elif limit is not None and successful + failed < len(expected):
                parts.append(f"operator limit {limit} left {len(expected) - successful - failed} claim(s) unrequested")
            msg = "; ".join(parts) or "not all expected claims were captured"
        with transaction(self.conn):
            if self._segment_id is not None:
                repo.end_segment(self.conn, self._segment_id, status if stop is None else f"{status}: {msg}"[:300])
            repo.update_run(self.conn, run_id, status=status, completed_at=now_iso(), is_complete=int(complete),
                            successful_claim_count=successful, failed_claim_count=failed,
                            error_summary=None if complete or lookups_done else self._scrub(msg)[:1000])
            repo.audit(self.conn, "run_finalized", run_id, status=status, expected=len(expected),
                       successful=successful, failed=failed, verified=verified, manifest=manifest_rel,
                       appeared_in_index=len(appeared), absent_from_index=len(absent))
        return CaptureResult(run_id, status, code, len(expected) if index_ok else None, successful, failed,
                             self._scrub(msg))


@dataclass(frozen=True)
class _Archived:
    stored: repo.StoredResponse
    outcome: str
