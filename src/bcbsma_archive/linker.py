"""Reprocessing linker (issue 0001).

BCBSMA appears to reissue a reprocessed medical claim under a new number with the same 13-digit base and a
higher two-digit adjustment sequence, and to list only the latest. This module links the members of each
family and diffs predecessor against successor. The links are an inference from the number format ("linked by
claim-number pattern"), never something the portal states.

Output lives only in the derived tables ``claim_keys``, ``claim_links`` and ``claim_link_changes``. Evidence
tables are read, never written, except for ``INSERT INTO audit_events``.

Determinism: a pass for run R sees only evidence from runs of R's scope that started at or before R. Replaying
every run in order (``relink --rebuild``) therefore reproduces the links that the passes made after each
capture.
"""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from . import repository as repo
from .db import transaction
from .diff import MISSING, Change, diff_claims
from .hashing import json_text
from .migrations import DERIVED_TABLES
from .models import PARSER_VERSION, parse_claim_number
from .timeutil import now_iso

LINKER_VERSION = "adjustment-suffix-v2"
INFERRED_LABEL = "linked by claim-number pattern (inferred)"
EXPECTED_ID_PATHS = {"$.claimNumber", "$.eobClaimNumber"}
EXPECTED_ID_NOTE = "expected: adjustment of the same base"


def link_diff(old_doc, new_doc) -> list[Change]:
    """diff_claims, with the two identifiers that always differ across an adjustment made non-material."""
    out = []
    for c in diff_claims(old_doc, new_doc):
        if c.path in EXPECTED_ID_PATHS:
            c = Change(c.path, c.change_type, c.category, False, c.previous, c.current, EXPECTED_ID_NOTE)
        out.append(c)
    return out


@dataclass
class _Obs:
    observation_id: str
    run_id: str
    version_id: str
    pos: int
    observed_at: str = ""


@dataclass
class _Pass:
    """Evidence visible to one linker pass."""

    conn: sqlite3.Connection
    run_id: str
    scope: str
    pos: dict[str, int]  # run_id -> order, only runs at or before the run being linked
    _listed: dict[str, set[str]] = field(default_factory=dict)

    def listed(self, run_id: str) -> set[str]:
        if run_id not in self._listed:
            self._listed[run_id] = set(repo.index_claims_for_run(self.conn, run_id))
        return self._listed[run_id]

    def runs_in_order(self) -> list[str]:
        return sorted(self.pos, key=self.pos.get)

    def first_listing_run(self, claim: str) -> str | None:
        return next((r for r in self.runs_in_order() if claim in self.listed(r)), None)

    def observations(self, claim: str) -> list[_Obs]:
        rows = self.conn.execute(
            "SELECT observation_id, run_id, version_id, observed_at FROM claim_observations WHERE scope = ?"
            " AND claim_number = ? ORDER BY observed_at, rowid", (self.scope, claim)).fetchall()
        obs = [_Obs(r[0], r[1], r[2], self.pos[r[1]], r[3]) for r in rows if r[1] in self.pos]
        return sorted(obs, key=lambda o: o.pos)

    def seen(self, claim: str) -> bool:
        return self.first_listing_run(claim) is not None or bool(self.observations(claim))

    def reference_run(self, claim: str) -> str | None:
        """First run whose index listed the number; for a never-listed number, the run that first observed it."""
        run = self.first_listing_run(claim)
        if run is None:
            obs = self.observations(claim)
            run = obs[0].run_id if obs else None
        return run


def _pass_for(conn: sqlite3.Connection, run_id: str) -> _Pass:
    run = repo.get_run(conn, run_id)
    rows = conn.execute("SELECT run_id FROM capture_runs WHERE scope = ? ORDER BY started_at, rowid",
                        (run["scope"],)).fetchall()
    order = [r[0] for r in rows]
    cut = order.index(run_id)
    return _Pass(conn, run_id, run["scope"], {r: i for i, r in enumerate(order[:cut + 1])})


def _key_claim(p: _Pass, claim: str) -> str | None:
    """Ensure a claim_keys row; return the base, or None if the number is not keyed."""
    row = p.conn.execute("SELECT claim_base FROM claim_keys WHERE scope = ? AND claim_number = ?",
                         (p.scope, claim)).fetchone()
    if row is not None:
        return row[0]
    claim_type, source = None, None
    for run in p.runs_in_order():
        if claim in p.listed(run):
            claim_type = repo.index_entries_for_run(p.conn, run)[claim]["claim_type"]
            source = "index"
            break
    if source is None:
        obs = p.observations(claim)
        if obs:
            claim_type = repo.version_row(p.conn, obs[0].version_id)["claim_type"]
            source = "details"
    key = parse_claim_number(claim, claim_type)
    if key is None:
        return None
    p.conn.execute(
        "INSERT INTO claim_keys(scope, claim_number, claim_base, adjustment_seq, embedded_date, claim_type_source,"
        " parser_version) VALUES (?,?,?,?,?,?,?)",
        (p.scope, claim, key.base, key.adjustment_seq, key.embedded_date, source, PARSER_VERSION))
    return key.base


def _members(p: _Pass, base: str) -> list[tuple[int, str, str | None]]:
    rows = p.conn.execute("SELECT adjustment_seq, claim_number, embedded_date FROM claim_keys"
                          " WHERE scope = ? AND claim_base = ?", (p.scope, base)).fetchall()
    return sorted((r[0], r[1], r[2]) for r in rows if p.seen(r[1]))


def _received_date(p: _Pass, claim: str) -> str | None:
    obs = p.observations(claim)
    return repo.version_row(p.conn, obs[0].version_id)["received_date"] if obs else None


def _gap_days(a: str | None, b: str | None) -> int | None:
    from datetime import date

    if not a or not b:
        return None
    try:
        return (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days
    except ValueError:
        return None


def _insert_link(p: _Pass, base: str, lo: tuple | None, hi: tuple, link_type: str, ref: str) -> str:
    link_id = repo.new_id()
    received = _received_date(p, hi[1])
    basis = {
        "rule": "adjacent adjustment sequence" if lo else "lowest observed adjustment is above 00",
        "from_adjustment_seq": lo[0] if lo else None,
        "to_adjustment_seq": hi[0],
        "from_embedded_date": lo[2] if lo else None,
        "to_embedded_date": hi[2],
        "embedded_gap_days": _gap_days(lo[2], hi[2]) if lo else None,
        "to_recievedDate": received,
        "to_embedded_to_received_gap_days": _gap_days(hi[2], received),
        "label": INFERRED_LABEL,
    }
    p.conn.execute(
        "INSERT INTO claim_links(link_id, scope, claim_base, from_claim_number, to_claim_number, link_type,"
        " reference_run_id, basis, status, linker_version, detected_run_id, detected_at)"
        " VALUES (?,?,?,?,?,?,?,?, 'active', ?,?,?)",
        (link_id, p.scope, base, lo[1] if lo else None, hi[1], link_type, ref, json.dumps(basis, sort_keys=True),
         LINKER_VERSION, p.run_id, now_iso()))
    return link_id


def _complete_diff(p: _Pass, link: sqlite3.Row) -> bool:
    lo_obs = p.observations(link["from_claim_number"])
    hi_obs = p.observations(link["to_claim_number"])
    if not lo_obs or not hi_obs:
        return False
    ref_pos = p.pos[link["reference_run_id"]]
    early = [o for o in lo_obs if o.pos <= ref_pos]
    lo = early[-1] if early else lo_obs[0]  # fallback: predecessor first observed after the reference run
    hi = hi_obs[0]
    changes = link_diff(repo.version_document(p.conn, lo.version_id), repo.version_document(p.conn, hi.version_id))
    now = now_iso()
    for c in changes:
        p.conn.execute(
            "INSERT INTO claim_link_changes(link_id, scope, claim_number, from_version_id, to_version_id,"
            " from_observation_id, to_observation_id, detected_at, detected_run_id, json_path, change_type, category,"
            " is_material, previous_value, current_value, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (link["link_id"], p.scope, link["to_claim_number"], lo.version_id, hi.version_id, lo.observation_id,
             hi.observation_id, now, p.run_id, c.path, c.change_type, c.category, int(c.is_material),
             None if c.previous is MISSING else json_text(c.previous),
             None if c.current is MISSING else json_text(c.current), c.note))
    # Retrospective: the predecessor's record comes from a later run than the successor's (e.g. probe-recovered).
    p.conn.execute(
        "UPDATE claim_links SET from_version_id = ?, to_version_id = ?, from_observation_id = ?, to_observation_id = ?,"
        " from_observed_at = ?, to_observed_at = ?, retrospective_comparison = ? WHERE link_id = ?",
        (lo.version_id, hi.version_id, lo.observation_id, hi.observation_id, lo.observed_at, hi.observed_at,
         int(lo.pos > hi.pos), link["link_id"]))
    return True


def _link_family(p: _Pass, base: str, counts: dict[str, int]) -> None:
    members = _members(p, base)
    for lo, hi in zip(members, members[1:]):
        exists = p.conn.execute(
            "SELECT 1 FROM claim_links WHERE scope = ? AND from_claim_number = ? AND to_claim_number = ?",
            (p.scope, lo[1], hi[1])).fetchone()
        if exists:
            continue
        ref = p.reference_run(hi[1])
        link_type = "coexisting" if lo[1] in p.listed(ref) else "superseded"
        new_id = _insert_link(p, base, lo, hi, link_type, ref)
        counts[link_type] += 1
        # Rule 4: keep links adjacent. Any other active link into the same successor is displaced.
        cur = p.conn.execute(
            "UPDATE claim_links SET status = 'replaced', replaced_by_link_id = ? WHERE scope = ? AND"
            " to_claim_number = ? AND status = 'active' AND link_id != ? AND"
            " (from_claim_number IS NULL OR from_claim_number != ?)",
            (new_id, p.scope, hi[1], new_id, lo[1]))
        counts["replaced"] += cur.rowcount
    if members and members[0][0] > 0:
        lowest = members[0]
        exists = p.conn.execute(
            "SELECT 1 FROM claim_links WHERE scope = ? AND to_claim_number = ? AND link_type = 'predecessor_unobserved'",
            (p.scope, lowest[1])).fetchone()
        if not exists:
            _insert_link(p, base, None, lowest, "predecessor_unobserved", p.reference_run(lowest[1]))
            counts["predecessor_unobserved"] += 1
    pending = p.conn.execute(
        "SELECT * FROM claim_links WHERE scope = ? AND claim_base = ? AND status = 'active'"
        " AND from_claim_number IS NOT NULL AND to_version_id IS NULL", (p.scope, base)).fetchall()
    for link in pending:
        if _complete_diff(p, link):
            counts["diffs_completed"] += 1


def link_run(conn: sqlite3.Connection, run_id: str) -> dict[str, int]:
    """One linker pass for ``run_id``. The caller owns the transaction."""
    p = _pass_for(conn, run_id)
    counts = {"superseded": 0, "coexisting": 0, "predecessor_unobserved": 0, "replaced": 0, "diffs_completed": 0}
    touched = set(p.listed(run_id))
    touched |= {r[0] for r in conn.execute("SELECT claim_number FROM claim_observations WHERE run_id = ?", (run_id,))}
    bases = set()
    for claim in sorted(touched):
        base = _key_claim(p, claim)
        if base is not None:
            bases.add(base)
    for base in sorted(bases):
        _link_family(p, base, counts)
    return counts


def run_after_capture(conn: sqlite3.Connection, run_id: str, scrub: Callable[[str], str] = str) -> bool:
    """Linker pass after a capture. Never raises; failure is audited and leaves the capture result untouched."""
    try:
        with transaction(conn):
            # A resumed run can add evidence that later runs' passes have not seen; replaying those passes keeps
            # incremental linking identical to a rebuild. Passes are idempotent, so this is a no-op otherwise.
            counts: dict[str, int] = {}
            for rid in [run_id] + _later_runs(conn, run_id):
                for k, v in link_run(conn, rid).items():
                    counts[k] = counts.get(k, 0) + v
            repo.audit(conn, "linker_completed", run_id, linker_version=LINKER_VERSION,
                       parser_version=PARSER_VERSION, **counts)
        return True
    except Exception as exc:
        try:
            with transaction(conn):
                repo.audit(conn, "linker_failed", run_id, linker_version=LINKER_VERSION,
                           error=scrub(f"{type(exc).__name__}: {exc}")[:500])
        except Exception:
            pass
        return False


def _later_runs(conn: sqlite3.Connection, run_id: str) -> list[str]:
    run = repo.get_run(conn, run_id)
    rows = conn.execute("SELECT run_id FROM capture_runs WHERE scope = ? ORDER BY started_at, rowid",
                        (run["scope"],)).fetchall()
    order = [r[0] for r in rows]
    return order[order.index(run_id) + 1:]


def derived_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in DERIVED_TABLES}


def relink(conn: sqlite3.Connection, rebuild: bool = False) -> dict:
    """Replay every run in order. With ``rebuild``, clear the derived tables first, in the same transaction."""
    with transaction(conn):
        before = derived_counts(conn)
        if rebuild:
            for t in reversed(DERIVED_TABLES):
                conn.execute(f"DELETE FROM {t}")
        totals: dict[str, int] = {}
        runs = [r[0] for r in conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at, rowid")]
        for run_id in runs:
            for k, v in link_run(conn, run_id).items():
                totals[k] = totals.get(k, 0) + v
        after = derived_counts(conn)
        repo.audit(conn, "linker_rebuilt" if rebuild else "relink_completed", None, linker_version=LINKER_VERSION,
                   parser_version=PARSER_VERSION, runs=len(runs), before=before, after=after, **totals)
    return {"runs": len(runs), "before": before, "after": after, **totals}
