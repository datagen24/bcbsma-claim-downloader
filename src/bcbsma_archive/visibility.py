"""Claim visibility in the portal's claims index (the rolling claim-history window).

Two kinds of record feed this module, both append-only evidence:

* ``index_snapshots``: what one acquired claims index established. It records completeness *for the declared query*
  (one unpaged response, validated, no pagination or continuation fields, every entry numbered), the
  query shape, and a comparability key. Runs from before schema 7 have no row; their snapshot is evaluated from
  the preserved index body with the same function and labelled ``retrospective``.
* ``direct_retrievals``: requests by claim number for claims absent from a complete index (``--recheck-absent``).
  Ordinary claim-detail requests are also retrievals by number (``X-ClaimNumber``) and count as such.

Per-claim visibility is derived on read and kept as two separate dimensions, never merged into a lifecycle state:

* index dimension: ``observed_in_index`` | ``not_observed_in_index`` | ``index_incomplete`` |
  ``index_not_comparable`` | ``never_listed``
* retrieval dimension: ``direct_retrieval_succeeded`` | ``direct_retrieval_failed`` | ``not_attempted``

A claim is ``not_observed_in_index`` only when the latest index of its scope is complete and comparable with the
last index that listed it. Absence from the index is never treated as deletion, closure, reversal or expiry: it is a
change in what the portal's search showed, bounded in time by two observations.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from .hashing import parse_json, sha256_hex
from .models import ClaimsIndex, IndexValidationError, parse_index

EVALUATOR_VERSION = "index-snapshot-v1"
KNOWN_TOP_LEVEL = frozenset({"claimsSummary", "claims"})
# Field names that would suggest the response is one page of several. None has ever been observed.
PAGINATION_HINTS = frozenset({
    "page", "pagenumber", "pagesize", "pageindex", "totalpages", "totalcount", "totalrecords", "total", "count",
    "next", "nextpage", "nexttoken", "nextpagetoken", "continuationtoken", "cursor", "hasmore", "more", "offset",
    "limit", "links", "_links", "pagination", "paging",
})
# Claim-specific retrieval failures (fetch_attempts.outcome). Network errors, 401 and 429 are about the session or
# the service, not the claim, and are not counted as a failure to retrieve the claim.
CLAIM_FAILURE_OUTCOMES = frozenset({
    "forbidden", "http_error", "probe_forbidden", "probe_not_found", "probe_http_error",
    "recheck_forbidden", "recheck_not_found", "recheck_http_error",
    "lookup_forbidden", "lookup_not_found", "lookup_http_error",
})
RECHECK_DEFINITIVE_FAILURES = ("not_found", "forbidden")


@dataclass(frozen=True)
class Evaluation:
    pagination: str
    completeness: str
    completeness_basis: str
    top_level_keys: tuple[str, ...]


def evaluate_index(parsed: Any, index: ClaimsIndex) -> Evaluation:
    """Whether one index response is complete for its declared query. Pure; no database access."""
    if not isinstance(parsed, dict):
        return Evaluation("none_observed", "incomplete", "index body is not a JSON object", ())
    keys = tuple(sorted(parsed))
    summary = parsed.get("claimsSummary")
    hint_sources = list(parsed) + (list(summary) if isinstance(summary, dict) else [])
    hints = sorted({k for k in hint_sources if isinstance(k, str) and k.lower() in PAGINATION_HINTS})
    if hints:
        return Evaluation("indicated", "undetermined",
                          f"response carries pagination-like field(s) {', '.join(hints)}; no continuation was"
                          " requested", keys)
    unknown = sorted(set(parsed) - KNOWN_TOP_LEVEL)
    if unknown:
        return Evaluation("none_observed", "undetermined",
                          f"unrecognised top-level field(s) {', '.join(unknown)}", keys)
    if index.invalid_positions:
        return Evaluation("none_observed", "undetermined",
                          f"{len(index.invalid_positions)} entr(y/ies) without a claim number", keys)
    return Evaluation("none_observed", "complete",
                      "single unpaged response, parsed and validated; no pagination or continuation fields;"
                      " every entry carries a claim number", keys)


def comparability_key(scope: str, method: str, host: str, path: str, query_keys: list[str],
                      top_level_keys: tuple[str, ...]) -> str:
    """Two indexes are comparable only when scope, request shape and response shape agree.

    The scope is an operator label: the request carries nothing that distinguishes one member view from another,
    so comparability across runs rests on the operator using the same label for the same view.
    """
    shape = [scope, method.upper(), host.lower(), path.rstrip("/"), sorted(query_keys), sorted(top_level_keys)]
    return sha256_hex(json.dumps(shape, separators=(",", ":")).encode("utf-8"))[:16]


@dataclass(frozen=True)
class Snapshot:
    run_id: str
    scope: str
    response_id: str
    retrieved_at: str
    completeness: str
    completeness_basis: str
    pagination: str
    comparability_key: str
    distinct_claim_count: int
    claims: frozenset[str]
    snapshot_id: str | None  # None: evaluated retrospectively (run predates schema 7)
    run_status: str

    @property
    def basis(self) -> str:
        return "recorded" if self.snapshot_id else "retrospective"


def snapshot_fields(scope: str, parsed: Any, index: ClaimsIndex, request_metadata: dict) -> dict:
    ev = evaluate_index(parsed, index)
    host = request_metadata.get("host", "")
    path = request_metadata.get("path", "")
    query_keys = list(request_metadata.get("query_keys", []))
    method = request_metadata.get("method", "GET")
    return {
        "http_method": method, "endpoint_host": host, "endpoint_path": path,
        "query_keys": json.dumps(sorted(query_keys)), "top_level_keys": json.dumps(list(ev.top_level_keys)),
        "pagination": ev.pagination, "entry_count": len(index.entries),
        "distinct_claim_count": len(index.unique_claim_numbers),
        "duplicate_entry_count": len(index.entries) - len(index.unique_claim_numbers) - len(index.invalid_positions),
        "invalid_entry_count": len(index.invalid_positions), "completeness": ev.completeness,
        "completeness_basis": ev.completeness_basis,
        "comparability_key": comparability_key(scope, method, host, path, query_keys, ev.top_level_keys),
        "evaluator_version": EVALUATOR_VERSION,
    }


def _run_claims(conn: sqlite3.Connection, response_id: str) -> frozenset[str]:
    return frozenset(r[0] for r in conn.execute(
        "SELECT claim_number FROM index_entries WHERE response_id = ? AND claim_number IS NOT NULL", (response_id,)))


def _retrospective(conn: sqlite3.Connection, run: sqlite3.Row) -> dict | None:
    row = conn.execute("SELECT body, request_metadata, retrieved_at FROM raw_responses WHERE response_id = ?",
                       (run["index_response_id"],)).fetchone()
    if row is None:
        return None
    try:
        parsed = parse_json(bytes(row["body"]))
        index = parse_index(parsed)
    except (ValueError, IndexValidationError):
        return None
    return dict(snapshot_fields(run["scope"], parsed, index, json.loads(row["request_metadata"])),
                retrieved_at=row["retrieved_at"])


def snapshots(conn: sqlite3.Connection, scope: str) -> list[Snapshot]:
    """Every acquired index of a scope, oldest first, recorded or evaluated retrospectively."""
    out: list[Snapshot] = []
    has_table = _has_table(conn, "index_snapshots")
    for run in conn.execute("SELECT * FROM capture_runs WHERE scope = ? AND index_response_id IS NOT NULL",
                            (scope,)).fetchall():
        rec = None
        if has_table:
            rec = conn.execute("SELECT * FROM index_snapshots WHERE run_id = ?", (run["run_id"],)).fetchone()
        data = dict(rec) if rec is not None else _retrospective(conn, run)
        if data is None:
            continue
        out.append(Snapshot(
            run_id=run["run_id"], scope=scope, response_id=run["index_response_id"],
            retrieved_at=data["retrieved_at"], completeness=data["completeness"],
            completeness_basis=data["completeness_basis"], pagination=data["pagination"],
            comparability_key=data["comparability_key"], distinct_claim_count=data["distinct_claim_count"],
            claims=_run_claims(conn, run["index_response_id"]), snapshot_id=data.get("snapshot_id"),
            run_status=run["status"]))
    out.sort(key=lambda s: (s.retrieved_at, s.run_id))
    return out


def mass_suspects(snaps: list[Snapshot], mass_fraction: float) -> dict[int, str]:
    """Indexes whose own content is suspect: missing more than ``mass_fraction`` of the claims listed by the nearest
    earlier complete, same-shape, non-suspect index. The test is step by step, so a rolling window that drops a
    few claims per capture never accumulates into "not comparable" however old the last listing of a claim is."""
    out: dict[int, str] = {}
    base: dict[str, int] = {}  # comparability key -> index of the last trusted complete snapshot
    for i, s in enumerate(snaps):
        j = base.get(s.comparability_key)
        if j is not None and snaps[j].claims:
            missing = len(snaps[j].claims - s.claims)
            if missing / len(snaps[j].claims) > mass_fraction:
                out[i] = (f"{missing} of {len(snaps[j].claims)} claims listed by the previous comparable index are"
                          f" missing (more than {mass_fraction:.0%}): likely a different view or a partial response")
                continue
        if s.completeness == "complete":
            base[s.comparability_key] = i
    return out


def chain_comparable(snaps: list[Snapshot], j: int, i: int, suspects: dict[int, str]) -> tuple[bool, str]:
    """Whether absence from ``snaps[i]`` may be read against presence in ``snaps[j]`` (j < i)."""
    if snaps[j].scope != snaps[i].scope:
        return False, "different scopes"
    if snaps[j].comparability_key != snaps[i].comparability_key:
        return False, "different request or response shape"
    if i in suspects:
        return False, suspects[i]
    return True, "same scope, request and response shape"


@dataclass
class ClaimVisibility:
    scope: str
    claim_number: str
    index_state: str
    index_state_basis: str
    retrieval_state: str
    summary: str
    first_index_observed_at: str | None = None
    last_index_observed_at: str | None = None
    last_index_observed_run: str | None = None
    first_complete_absence_at: str | None = None
    first_complete_absence_run: str | None = None
    latest_index_at: str | None = None
    latest_index_run: str | None = None
    last_direct_success_at: str | None = None
    first_direct_failure_after_success_at: str | None = None
    last_direct_failure_reason: str | None = None
    reappearances: int = 0
    events: list[dict] = field(default_factory=list)
    insurer_dates: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _retrieval_history(conn: sqlite3.Connection, scope: str) -> tuple[dict, dict]:
    successes: dict[str, list[str]] = {}
    for r in conn.execute("SELECT claim_number, observed_at FROM claim_observations WHERE scope = ?", (scope,)):
        successes.setdefault(r[0], []).append(r[1])
    failures: dict[str, list[tuple[str, str]]] = {}
    q = ",".join("?" for _ in CLAIM_FAILURE_OUTCOMES)
    for r in conn.execute(
            f"SELECT a.claim_number, a.attempted_at, a.outcome, a.http_status FROM fetch_attempts a JOIN capture_runs c"
            f" ON c.run_id = a.run_id WHERE c.scope = ? AND a.endpoint = 'claim-details' AND a.outcome IN ({q})"
            " AND a.claim_number IS NOT NULL AND NOT EXISTS (SELECT 1 FROM claim_observations o"
            " WHERE o.run_id = a.run_id AND o.claim_number = a.claim_number)",
            (scope, *CLAIM_FAILURE_OUTCOMES)):
        failures.setdefault(r[0], []).append((r[1], f"{r[2]} (HTTP {r[3]})" if r[3] else r[2]))
    # A 200 that was not the requested claim, or not usable, is a failed retrieval too.
    for r in conn.execute(
            "SELECT i.claim_number, x.retrieved_at, i.reason FROM claim_validation_issues i JOIN raw_responses x"
            " ON x.response_id = i.response_id JOIN capture_runs c ON c.run_id = i.run_id WHERE c.scope = ?"
            " AND i.severity = 'error' AND NOT EXISTS (SELECT 1 FROM claim_observations o"
            " WHERE o.run_id = i.run_id AND o.claim_number = i.claim_number)", (scope,)):
        failures.setdefault(r[0], []).append((r[1], r[2]))
    return successes, failures


def _insurer_dates(conn: sqlite3.Connection, scope: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in conn.execute(
            "SELECT claim_number, first_date_of_service, date_of_service, last_date_of_service, received_date,"
            " completed_date, claim_process_date FROM claim_versions WHERE scope = ? ORDER BY version_seq", (scope,)):
        out[r["claim_number"]] = {k: r[k] for k in r.keys() if k != "claim_number"}
    return out


def scope_visibility(conn: sqlite3.Connection, scope: str, mass_fraction: float = 0.5,
                     upto_run: str | None = None) -> list[ClaimVisibility]:
    """Derived visibility of every claim known in ``scope``. ``upto_run`` evaluates as of that run's index."""
    snaps = snapshots(conn, scope)
    if upto_run is not None:
        idx = next((i for i, s in enumerate(snaps) if s.run_id == upto_run), None)
        if idx is not None:
            snaps = snaps[: idx + 1]
    successes, failures = _retrieval_history(conn, scope)
    dates = _insurer_dates(conn, scope)
    known = set().union(*(s.claims for s in snaps)) if snaps else set()
    known |= set(successes)
    latest = snaps[-1] if snaps else None
    suspects = mass_suspects(snaps, mass_fraction)
    out = []
    for claim in sorted(known):
        present = [i for i, s in enumerate(snaps) if claim in s.claims]
        v = ClaimVisibility(scope, claim, "never_listed", "no captured index listed this number",
                            "not_attempted", "never_listed", insurer_dates=dates.get(claim, {}))
        if latest is not None:
            v.latest_index_at, v.latest_index_run = latest.retrieved_at, latest.run_id
        if present:
            first, last = snaps[present[0]], snaps[present[-1]]
            v.first_index_observed_at = first.retrieved_at
            v.last_index_observed_at, v.last_index_observed_run = last.retrieved_at, last.run_id
            # Event history across consecutive indexes of the scope.
            state = None
            for i in range(present[0], len(snaps)):
                s = snaps[i]
                if claim in s.claims:
                    if state == "absent":
                        v.reappearances += 1
                        v.events.append({"event": "reappeared", "at": s.retrieved_at, "run_id": s.run_id})
                    state = "present"
                    continue
                aj = max(j for j in present if j < i)
                anchor = snaps[aj]
                ok, why = chain_comparable(snaps, aj, i, suspects)
                if s.completeness == "complete" and ok:
                    if state == "present":
                        v.events.append({"event": "absent_from_complete_index", "at": s.retrieved_at,
                                         "run_id": s.run_id, "last_listed_at": anchor.retrieved_at})
                    state = "absent"
                else:
                    v.events.append({"event": "absent_from_unusable_index", "at": s.retrieved_at,
                                     "run_id": s.run_id,
                                     "why": s.completeness_basis if s.completeness != "complete" else why})
            if present[-1] == len(snaps) - 1:
                v.index_state, v.index_state_basis = "observed_in_index", "listed in the latest index of the scope"
            else:
                ok, why = chain_comparable(snaps, present[-1], len(snaps) - 1, suspects)
                if latest.completeness != "complete":
                    v.index_state = "index_incomplete"
                    v.index_state_basis = f"latest index is {latest.completeness}: {latest.completeness_basis}"
                elif not ok:
                    v.index_state, v.index_state_basis = "index_not_comparable", why
                else:
                    v.index_state = "not_observed_in_index"
                    v.index_state_basis = "absent from the latest index, which is complete and comparable"
                for k in range(present[-1] + 1, len(snaps)):
                    s = snaps[k]
                    if s.completeness == "complete" and chain_comparable(snaps, present[-1], k, suspects)[0]:
                        v.first_complete_absence_at, v.first_complete_absence_run = s.retrieved_at, s.run_id
                        break
        horizon = latest.retrieved_at if (latest is not None and upto_run is not None) else None
        succ = [t for t in successes.get(claim, []) if horizon is None or t <= horizon]
        fail = [f for f in failures.get(claim, []) if horizon is None or f[0] <= horizon]
        if succ:
            v.last_direct_success_at = max(succ)
        after = sorted(f for f in fail if v.last_direct_success_at is None or f[0] > v.last_direct_success_at)
        if after:
            v.first_direct_failure_after_success_at = after[0][0]
            v.last_direct_failure_reason = after[-1][1]
            v.retrieval_state = "direct_retrieval_failed"
        elif succ:
            v.retrieval_state = "direct_retrieval_succeeded"
        v.summary = _summary(v)
        out.append(v)
    return out


def _summary(v: ClaimVisibility) -> str:
    if v.index_state == "observed_in_index":
        return "listed"
    if v.index_state == "never_listed":
        return "never_listed"
    if v.index_state != "not_observed_in_index":
        return "visibility_unresolved"
    absent_at = v.first_complete_absence_at or ""
    if v.retrieval_state == "direct_retrieval_failed" and (v.first_direct_failure_after_success_at or "") > absent_at:
        return "absent_from_index_retrieval_failing"
    if v.retrieval_state == "direct_retrieval_succeeded" and (v.last_direct_success_at or "") > absent_at:
        return "absent_from_index_still_retrievable"
    return "absent_from_index_retrieval_untested"


def index_transitions(conn: sqlite3.Connection, scope: str, mass_fraction: float = 0.5) -> list[dict]:
    """Each index of a scope compared with the nearest earlier trusted one (complete, same shape, not a mass
    absence): completeness, comparability, newly absent, reappeared. Counts come only from such pairs; any other
    index is reported with its reason and no absence is counted from it.
    """
    snaps = snapshots(conn, scope)
    suspects = mass_suspects(snaps, mass_fraction)
    rows = []
    ever_absent: set[str] = set()
    trusted: dict[str, int] = {}
    for i, s in enumerate(snaps):
        row = {"scope": scope, "run_id": s.run_id, "retrieved_at": s.retrieved_at, "run_status": s.run_status,
               "completeness": s.completeness, "basis": s.basis, "distinct_claims": s.distinct_claim_count,
               "pagination": s.pagination, "compared_with": None, "comparison": None, "newly_absent": None,
               "reappeared": None, "continuously_listed": None, "newly_listed": None}
        j = trusted.get(s.comparability_key)
        if i and j is None:
            row["comparison"] = "not compared: no earlier complete index of the same shape"
        if j is not None:
            p = snaps[j]
            row["compared_with"] = p.run_id
            ok, why = chain_comparable(snaps, j, i, suspects)
            if s.completeness != "complete":
                row["comparison"] = f"not compared: index is {s.completeness}"
            elif not ok:
                row["comparison"] = f"not compared: {why}"
            else:
                row["comparison"] = "complete and comparable"
                missing = p.claims - s.claims
                new = s.claims - p.claims
                row["newly_absent"] = len(missing)
                row["reappeared"] = len(new & ever_absent)
                row["newly_listed"] = len(new - ever_absent)
                row["continuously_listed"] = len(p.claims & s.claims)
                ever_absent |= missing
                ever_absent -= s.claims
        if s.completeness == "complete" and i not in suspects:
            trusted[s.comparability_key] = i
        rows.append(row)
    return rows


def recheck_targets(conn: sqlite3.Connection, run_id: str, scope: str, mass_fraction: float,
                    backoff_hours: float, now_iso_value: str) -> tuple[list[tuple[str, str]], int]:
    """(claim, absent_snapshot_id) pairs to request by number in ``run_id``, oldest listing first; and the number
    skipped for backoff. Only claims absent from this run's own recorded, complete, comparable index qualify."""
    from datetime import datetime, timedelta

    snap = conn.execute("SELECT snapshot_id, completeness FROM index_snapshots WHERE run_id = ?", (run_id,)).fetchone()
    if snap is None or snap["completeness"] != "complete":
        return [], 0
    cutoff = (datetime.fromisoformat(now_iso_value) - timedelta(hours=backoff_hours)).isoformat()
    observed = {r[0] for r in conn.execute("SELECT claim_number FROM claim_observations WHERE run_id = ?", (run_id,))}
    q = ",".join("?" for _ in RECHECK_DEFINITIVE_FAILURES)
    backed_off = {r[0] for r in conn.execute(
        f"SELECT claim_number FROM direct_retrievals WHERE scope = ? AND outcome IN ({q}) AND requested_at > ?",
        (scope, *RECHECK_DEFINITIVE_FAILURES, cutoff))}
    rows = [v for v in scope_visibility(conn, scope, mass_fraction, upto_run=run_id)
            if v.index_state == "not_observed_in_index" and v.claim_number not in observed]
    rows.sort(key=lambda v: (v.last_index_observed_at or "", v.claim_number))
    targets = [(v.claim_number, snap["snapshot_id"]) for v in rows if v.claim_number not in backed_off]
    return targets, len(rows) - len(targets)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None



def has_snapshot_table(conn: sqlite3.Connection) -> bool:
    """False only for an archive deliberately held below schema 7 (tests of older layouts)."""
    return _has_table(conn, "index_snapshots")
