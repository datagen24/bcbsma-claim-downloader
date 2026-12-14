"""Historical queries.

Every report separates what was directly observed (a value present in an
archived response at a recorded UTC time) from what is inferred (a transition
happened somewhere between two observations). Insurer-reported dates are
reported as values, never as evidence of when a change occurred.
"""

import json
import sqlite3
from typing import Any

from . import repository as repo
from .diff import diff_values
from .linker import INFERRED_LABEL, link_diff
from .hashing import parse_json, to_jsonable

DENIAL_MARKERS = ("deni", "reject")
PROBE_LABEL = "requested by number, not listed in the index"
LOOKUP_LABEL = "claim number supplied by the operator and requested by number; never listed in the index"


def probe_recovered(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """(scope, claim) observed only through the predecessor probe: an earlier adjudication, not a current claim."""
    return {(r[0], r[1]) for r in conn.execute(
        "SELECT DISTINCT pr.scope, pr.claim_number FROM probe_requests pr WHERE pr.outcome = 'matched'"
        " AND NOT EXISTS (SELECT 1 FROM index_entries e JOIN capture_runs r ON r.index_response_id = e.response_id"
        " WHERE r.scope = pr.scope AND e.claim_number = pr.claim_number)")}


def lookup_recovered(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """(scope, claim) observed only because the operator supplied the number: never listed, not a probe match."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'operator_lookups'").fetchone() is None:
        return set()
    return {(r[0], r[1]) for r in conn.execute(
        "SELECT DISTINCT ol.scope, ol.claim_number FROM operator_lookups ol WHERE ol.outcome = 'retrieved'"
        " AND NOT EXISTS (SELECT 1 FROM index_entries e JOIN capture_runs r ON r.index_response_id = e.response_id"
        " WHERE r.scope = ol.scope AND e.claim_number = ol.claim_number)")} - probe_recovered(conn)


def listing_of(scope: str, claim: str, probe: set, lookup: set) -> str:
    """'index' (the portal listed it), 'probe' (earlier adjudication recovered by number) or 'lookup' (number
    supplied by the operator, never listed)."""
    return "probe" if (scope, claim) in probe else "lookup" if (scope, claim) in lookup else "index"


def successors(conn: sqlite3.Connection, scope: str, claim: str) -> tuple[str | None, str | None]:
    """(immediate successor, latest known successor) of ``claim`` along active links. Different relationships:
    for a chain 00 -> 02 -> 04 the immediate successor of 00 is 02 and the latest is 04."""
    seen, cur, immediate = {claim}, claim, None
    while True:
        row = conn.execute("SELECT to_claim_number FROM claim_links WHERE scope = ? AND from_claim_number = ?"
                           " AND status = 'active' ORDER BY detected_at LIMIT 1", (scope, cur)).fetchone()
        if row is None or row[0] in seen:
            return immediate, (cur if cur != claim else None)
        cur = row[0]
        seen.add(cur)
        immediate = immediate or cur


def _rows(cur) -> list[dict]:
    return [dict(r) for r in cur.fetchall()]


MEMBER_SOURCE = "member as named by BCBSMA in the captured claims index"


def members(conn: sqlite3.Connection, scope: str | None = None, run_id: str | None = None) -> list[dict]:
    """Members per scope as BCBSMA named them in the captured index entries (``member.name``,
    ``member.displayType``). Derived at query time, not evidence of anything beyond what the index said."""
    where, params = [], []
    if scope is not None:
        where.append("r.scope = ?")
        params.append(scope)
    if run_id is not None:
        where.append("r.run_id = ?")
        params.append(run_id)
    return _rows(conn.execute(
        "SELECT r.scope, e.member_suffix, json_extract(e.entry_json, '$.member.name') AS member_name,"
        " json_extract(e.entry_json, '$.member.displayType') AS member_role,"
        " COUNT(DISTINCT e.claim_number) AS claims, COUNT(DISTINCT r.run_id) AS runs,"
        " MIN(r.started_at) AS first_run_at, MAX(r.started_at) AS last_run_at"
        " FROM index_entries e JOIN capture_runs r ON r.index_response_id = e.response_id"
        + (" WHERE " + " AND ".join(where) if where else "")
        + " GROUP BY r.scope, e.member_suffix, member_name, member_role"
          " ORDER BY r.scope, e.member_suffix, member_name", params))


def member_label(m: dict) -> str:
    name = m.get("member_name") or "(no name in index)"
    return f"{name} ({m['member_role']})" if m.get("member_role") else name


class MemberLookup:
    """(scope, claim) -> (member name, role). The latest index entry listing the claim wins; a claim never listed
    (recovered by the probe) falls back to its member suffix, then to the scope's only member."""

    def __init__(self, conn: sqlite3.Connection):
        self.by_claim: dict[tuple, tuple] = {}
        for r in conn.execute(
                "SELECT r.scope, e.claim_number, json_extract(e.entry_json, '$.member.name'),"
                " json_extract(e.entry_json, '$.member.displayType') FROM index_entries e"
                " JOIN capture_runs r ON r.index_response_id = e.response_id"
                " WHERE e.claim_number IS NOT NULL ORDER BY r.started_at, e.position"):
            self.by_claim[(r[0], r[1])] = (r[2], r[3])
        self.suffix = {(r[0], r[1]): r[2] for r in conn.execute(
            "SELECT scope, claim_number, member_suffix FROM claim_versions ORDER BY version_seq")}
        self.by_suffix: dict[tuple, tuple] = {}
        per_scope: dict[str, set] = {}
        for m in members(conn):
            self.by_suffix.setdefault((m["scope"], m["member_suffix"]), (m["member_name"], m["member_role"]))
            per_scope.setdefault(m["scope"], set()).add((m["member_name"], m["member_role"]))
        self.only = {s: next(iter(v)) for s, v in per_scope.items() if len(v) == 1}

    def of(self, scope: str, claim: str | None) -> tuple:
        if (scope, claim) in self.by_claim:
            return self.by_claim[(scope, claim)]
        hit = self.by_suffix.get((scope, self.suffix.get((scope, claim))))
        return hit or self.only.get(scope, (None, None))


def with_member(conn: sqlite3.Connection, rows: list[dict], claim_key: str = "claim_number",
                lookup: MemberLookup | None = None) -> list[dict]:
    """Insert ``member_name`` and ``member_role`` right after ``scope`` in each row."""
    lookup = lookup or MemberLookup(conn)
    out = []
    for r in rows:
        name, role = lookup.of(r["scope"], r.get(claim_key))
        out.append(_after_scope(r, member_name=name, member_role=role))
    return out


def run_members(conn: sqlite3.Connection) -> dict[str, str]:
    """run_id -> the members named in that run's captured index, as display text."""
    out: dict[str, list[str]] = {}
    for r in conn.execute(
            "SELECT r.run_id, json_extract(e.entry_json, '$.member.name') AS member_name,"
            " json_extract(e.entry_json, '$.member.displayType') AS member_role, COUNT(*) AS n"
            " FROM index_entries e JOIN capture_runs r ON r.index_response_id = e.response_id"
            " GROUP BY r.run_id, member_name, member_role ORDER BY r.run_id, member_name"):
        out.setdefault(r["run_id"], []).append(member_label(dict(r)))
    return {k: "; ".join(v) for k, v in out.items()}


def runs(conn: sqlite3.Connection) -> list[dict]:
    rows = _rows(conn.execute("SELECT * FROM capture_runs ORDER BY started_at"))
    names = run_members(conn)
    return [_after_scope(r, members=names.get(r["run_id"])) for r in rows]


def _after_scope(row: dict, **extra) -> dict:
    new: dict = {}
    for k, v in row.items():
        new[k] = v
        if k == "scope":
            new.update(extra)
    return new


def current_claims(conn: sqlite3.Connection, member: str | None = None, scope: str | None = None,
                   listing: str | None = None) -> list[dict]:
    """Last observed state per (scope, claim). The same claim number in two scopes is two rows.

    ``member`` matches a member suffix exactly or part of the member's name (case-insensitive).

    ``listing`` is ``index`` for numbers the portal listed, ``probe`` for earlier adjudications recovered by
    the predecessor probe, ``lookup`` for numbers the operator supplied; pass a value to filter.
    """
    sql = """
    WITH latest AS (
        SELECT o.*, ROW_NUMBER() OVER (PARTITION BY o.scope, o.claim_number
                                       ORDER BY o.observed_at DESC, o.rowid DESC) AS rn
        FROM claim_observations o
    )
    SELECT l.scope, l.claim_number, l.observed_at AS last_observed_at, l.run_id AS last_run_id, v.version_seq,
           v.member_suffix, v.claim_type, v.claim_status, v.display_claim_status, v.claim_status_description,
           v.date_of_service,
           v.received_date, v.completed_date, v.amount_charged, v.amount_allowed, v.amount_covered,
           v.amount_owed, v.service_count, v.provider_npi,
           (SELECT COUNT(*) FROM claim_observations o2 WHERE o2.scope = l.scope
                AND o2.claim_number = l.claim_number) AS observation_count,
           (SELECT COUNT(*) FROM claim_versions v2 WHERE v2.scope = l.scope
                AND v2.claim_number = l.claim_number) AS version_count,
           (SELECT MIN(observed_at) FROM claim_observations o3 WHERE o3.scope = l.scope
                AND o3.claim_number = l.claim_number) AS first_observed_at,
           k.claim_base, k.adjustment_seq,
           (SELECT GROUP_CONCAT(cl.from_claim_number) FROM claim_links cl WHERE cl.scope = l.scope
                AND cl.to_claim_number = l.claim_number AND cl.status = 'active'
                AND cl.from_claim_number IS NOT NULL) AS supersedes,
           (SELECT GROUP_CONCAT(cl.to_claim_number) FROM claim_links cl WHERE cl.scope = l.scope
                AND cl.from_claim_number = l.claim_number AND cl.status = 'active') AS superseded_by
    FROM latest l JOIN claim_versions v ON v.version_id = l.version_id
    LEFT JOIN claim_keys k ON k.scope = l.scope AND k.claim_number = l.claim_number
    WHERE l.rn = 1 {member_filter}
    ORDER BY l.scope, v.date_of_service, l.claim_number
    """
    params: list = []
    member_filter = ""
    if scope is not None:
        member_filter += " AND l.scope = ?"
        params.append(scope)
    rows = with_member(conn, _rows(conn.execute(sql.format(member_filter=member_filter), params)))
    if member is not None:
        rows = [r for r in rows if r["member_suffix"] == member
                or member.casefold() in (r["member_name"] or "").casefold()]
    recovered, looked_up = probe_recovered(conn), lookup_recovered(conn)
    for r in rows:
        r["listing"] = listing_of(r["scope"], r["claim_number"], recovered, looked_up)
        r["latest_successor"] = successors(conn, r["scope"], r["claim_number"])[1] if r["claim_base"] else None
    return [r for r in rows if listing is None or r["listing"] == listing]


def claim_history(conn: sqlite3.Connection, claim: str, scope: str | None = None) -> dict:
    """History of one claim number. Each scope keeps its own version sequence; rows carry their scope."""
    sf, sp = ("", ()) if scope is None else (" AND {a}scope = ?", (scope,))
    observations = _rows(conn.execute(
        "SELECT o.scope, o.observation_id, o.run_id, s.segment_no, o.observed_at, v.version_seq, o.raw_changed,"
        " o.canonical_changed, r.raw_sha256, r.canonical_sha256, r.archive_path, v.claim_status, v.display_claim_status, v.amount_owed"
        " FROM claim_observations o JOIN claim_versions v USING (version_id) JOIN raw_responses r USING (response_id)"
        " JOIN capture_segments s ON s.segment_id = o.segment_id"
        " WHERE o.claim_number = ?" + sf.format(a="o.") + " ORDER BY o.scope, o.observed_at", (claim, *sp)))
    versions = _rows(conn.execute(
        "SELECT * FROM claim_versions WHERE claim_number = ?" + sf.format(a="")
        + " ORDER BY scope, version_seq", (claim, *sp)))
    changes = _rows(conn.execute(
        "SELECT c.*, vf.version_seq AS from_seq, vt.version_seq AS to_seq, ofr.observed_at AS from_observed_at"
        " FROM claim_changes c JOIN claim_versions vf ON vf.version_id = c.from_version_id"
        " JOIN claim_versions vt ON vt.version_id = c.to_version_id"
        " LEFT JOIN claim_observations ofr ON ofr.observation_id = c.from_observation_id"
        " WHERE c.claim_number = ?" + sf.format(a="c.") + " ORDER BY c.scope, c.change_id", (claim, *sp)))
    index_presence = _rows(conn.execute(
        "SELECT r.run_id, r.started_at, r.scope, EXISTS (SELECT 1 FROM index_entries e WHERE e.response_id ="
        " r.index_response_id AND e.claim_number = ?) AS present FROM capture_runs r WHERE r.index_response_id IS"
        " NOT NULL AND r.scope IN (SELECT r2.scope FROM index_entries e2 JOIN capture_runs r2 ON"
        " r2.index_response_id = e2.response_id WHERE e2.claim_number = ?)"
        + sf.format(a="r.") + " ORDER BY r.started_at", (claim, claim, *sp)))
    issues = _rows(conn.execute(
        "SELECT r.scope, i.run_id, i.severity, i.reason, i.detail FROM claim_validation_issues i"
        " JOIN capture_runs r ON r.run_id = i.run_id WHERE i.claim_number = ?" + sf.format(a="r.")
        + " ORDER BY r.started_at", (claim, *sp)))
    from .interpret import annotate_changes, version_returns

    changes = annotate_changes(conn, changes)
    returns = {sc: version_returns(conn, sc, claim) for sc in {v["scope"] for v in versions}}
    for v in versions:
        v["same_as_version"] = returns.get(v["scope"], {}).get(v["version_seq"])
    family = claim_family(conn, claim, scope)
    lookup = MemberLookup(conn)
    observations = with_member(conn, [dict(o, claim_number=claim) for o in observations], lookup=lookup)
    versions = with_member(conn, versions, lookup=lookup)
    return {"claim_number": claim, "family": family, "observations": observations, "versions": versions,
            "changes": changes,
            "index_presence": index_presence, "validation_issues": issues}


def claim_family(conn: sqlite3.Connection, claim: str, scope: str | None = None) -> list[dict]:
    """Every family (scope + base) the number belongs to: members, links and link diffs. Inferred."""
    keys = _rows(conn.execute("SELECT scope, claim_base FROM claim_keys WHERE claim_number = ?"
                              + ("" if scope is None else " AND scope = ?"), (claim,) if scope is None else (claim, scope)))
    out = []
    for k in keys:
        members = _rows(conn.execute(
            "SELECT claim_number, adjustment_seq, embedded_date, claim_type_source FROM claim_keys"
            " WHERE scope = ? AND claim_base = ? ORDER BY adjustment_seq, claim_number", (k["scope"], k["claim_base"])))
        recovered, looked_up = probe_recovered(conn), lookup_recovered(conn)
        for mbr in members:
            mbr["listing"] = listing_of(k["scope"], mbr["claim_number"], recovered, looked_up)
        links = _rows(conn.execute(
            "SELECT * FROM claim_links WHERE scope = ? AND claim_base = ? ORDER BY detected_at, rowid",
            (k["scope"], k["claim_base"])))
        for link in links:
            link["changes"] = _rows(conn.execute(
                "SELECT json_path, change_type, category, is_material, previous_value, current_value, note"
                " FROM claim_link_changes WHERE link_id = ? ORDER BY change_id", (link["link_id"],)))
        out.append({"scope": k["scope"], "claim_base": k["claim_base"], "members": members, "links": links,
                    "label": "linked by claim-number pattern; basis shown per link"})
    return out


MONEY_COLUMNS = ("amount_charged", "amount_allowed", "amount_covered", "amount_covered_other", "copayment",
                 "applied_to_deductible", "coinsurance", "amount_not_covered", "amount_owed", "blue_cross_discount")
RELATIONSHIP_BASIS = "claim_number_pattern"
RELATIONSHIP_TEXT = "relationship inferred from claim-number pattern"
RETRIEVAL_TEXT = {
    "predecessor_retrieved_from_index": "predecessor retrieved from index; relationship inferred",
    "predecessor_retrieved_by_probe": "predecessor retrieved by probe; relationship inferred",
    "predecessor_listed_not_retrieved": "relationship inferred; predecessor listed but not retrieved",
    "predecessor_not_retrieved": "relationship inferred; predecessor not retrieved",
}
LINK_TYPE_TEXT = {"superseded": "suspected supersession", "coexisting": "coexisting adjustments",
                  "predecessor_unobserved": "predecessor not captured"}


def display_money(value: str | None) -> str | None:
    """Two decimals for display when that loses nothing ("1913.0" -> "1913.00"); stored values are untouched."""
    from decimal import Decimal, InvalidOperation

    if value is None:
        return None
    try:
        d = Decimal(value)
    except InvalidOperation:
        return value
    q = d.quantize(Decimal("0.01"))
    return format(q if q == d else d, "f")


def _dec(value):
    from decimal import Decimal

    return None if value is None else Decimal(value)


def is_reversal(conn: sqlite3.Connection, from_version_id: str | None, to_version_id: str | None) -> bool:
    """True when every amount of the later version, claim-level and per service line, exactly negates the
    earlier one, and at least one amount is non-zero. Such an entry backs out an adjudication; it is not a new
    adjudication."""
    if not from_version_id or not to_version_id:
        return False
    vf, vt = repo.version_row(conn, from_version_id), repo.version_row(conn, to_version_id)
    nonzero = False
    for col in MONEY_COLUMNS:
        a, b = _dec(vf[col]), _dec(vt[col])
        if a is None and b is None:
            continue
        if a is None or b is None or b != -a:
            return False
        nonzero = nonzero or a != 0

    def lines(vid):
        return sorted((tuple(_dec(r[c]) for c in MONEY_COLUMNS) for r in conn.execute(
            f"SELECT {', '.join(MONEY_COLUMNS)} FROM claim_services WHERE version_id = ?", (vid,))), key=repr)

    negated = sorted((tuple(None if x is None else -x for x in t) for t in lines(from_version_id)), key=repr)
    return nonzero and negated == lines(to_version_id)


def retrieval_status(conn: sqlite3.Connection, scope: str, predecessor: str | None) -> str:
    """How the predecessor record was obtained. Says nothing about whether BCBSMA relates the two numbers."""
    if predecessor is None:
        return "predecessor_not_retrieved"
    if (scope, predecessor) in probe_recovered(conn):
        return "predecessor_retrieved_by_probe"
    observed = conn.execute("SELECT 1 FROM claim_observations WHERE scope = ? AND claim_number = ?",
                            (scope, predecessor)).fetchone()
    return "predecessor_retrieved_from_index" if observed else "predecessor_listed_not_retrieved"


def link_basis(conn: sqlite3.Connection, scope: str, from_claim: str | None, to_claim: str) -> str:
    """Display text: how the predecessor was retrieved, and that the relationship itself is inferred."""
    return RETRIEVAL_TEXT[retrieval_status(conn, scope, from_claim)]


def _version_summary(conn, vid):
    if vid is None:
        return {}
    v = repo.version_row(conn, vid)
    return {"status": v["claim_status"], **{c: v[c] for c in MONEY_COLUMNS}}


def reprocessed(conn: sqlite3.Connection) -> dict:
    """Reprocessed claim families.

    ``adjudications`` (default view) compares each adjudication with the next one, stepping over reversal
    entries (all amounts negated), so a reversal's negative amounts never show up as a change in what is owed.
    ``steps`` lists every active link, adjacent numbers, with its reversal flag.
    """
    links = _rows(conn.execute(
        "SELECT l.link_id, l.scope, l.claim_base, l.from_claim_number, l.to_claim_number, l.link_type,"
        " l.reference_run_id, l.from_version_id, l.to_version_id, l.from_observation_id, l.to_observation_id,"
        " kf.adjustment_seq AS from_seq,"
        " kt.adjustment_seq AS to_seq,"
        " (SELECT COUNT(*) FROM claim_link_changes c WHERE c.link_id = l.link_id AND c.is_material = 1)"
        "   AS material_changes"
        " FROM claim_links l JOIN claim_keys kf ON kf.scope = l.scope AND kf.claim_number = l.from_claim_number"
        " JOIN claim_keys kt ON kt.scope = l.scope AND kt.claim_number = l.to_claim_number"
        " WHERE l.status = 'active' AND l.from_claim_number IS NOT NULL"
        " ORDER BY l.scope, l.claim_base, kt.adjustment_seq"))
    recovered = probe_recovered(conn)
    steps = []
    for lk in links:
        f, t = _version_summary(conn, lk["from_version_id"]), _version_summary(conn, lk["to_version_id"])
        lk["reversal"] = is_reversal(conn, lk["from_version_id"], lk["to_version_id"])
        lk["relationship_basis"] = RELATIONSHIP_BASIS
        lk["retrieval_status"] = retrieval_status(conn, lk["scope"], lk["from_claim_number"])
        lk["basis"] = RETRIEVAL_TEXT[lk["retrieval_status"]]
        lk["link_label"] = LINK_TYPE_TEXT[lk["link_type"]]
        lk.update(_comparison_times(conn, lk))
        lk["from_listing"] = "probe" if (lk["scope"], lk["from_claim_number"]) in recovered else "index"
        lk["diff"] = "complete" if lk["to_version_id"] else "pending observation"
        steps.append(_pair_row(lk, f, t))

    adjudications = []
    families: dict[tuple, list[dict]] = {}
    for lk in links:
        families.setdefault((lk["scope"], lk["claim_base"]), []).append(lk)
    for (scope, _base), fam in families.items():
        out_of = {lk["from_claim_number"]: lk for lk in fam}
        into = {lk["to_claim_number"]: lk for lk in fam}
        reversal_entries = {lk["to_claim_number"] for lk in fam if lk["reversal"]}
        members = sorted({m for lk in fam for m in (lk["from_claim_number"], lk["to_claim_number"])},
                         key=lambda m: m[-2:])
        adjs = [m for m in members if m not in reversal_entries]
        for a, c in zip(adjs, adjs[1:]):
            between = [m for m in members if a < m < c]
            fvid = out_of[a]["from_version_id"] if a in out_of else None
            tvid = into[c]["to_version_id"] if c in into else None
            f, t = _version_summary(conn, fvid), _version_summary(conn, tvid)
            material = None
            if fvid and tvid:
                from .linker import link_diff

                material = sum(1 for ch in link_diff(repo.version_document(conn, fvid),
                                                     repo.version_document(conn, tvid)) if ch.is_material)
            status = retrieval_status(conn, scope, a)
            row = {"scope": scope, "from_claim_number": a, "to_claim_number": c,
                   "via_reversal": ",".join(m for m in between if m in reversal_entries) or None,
                   "relationship_basis": RELATIONSHIP_BASIS, "retrieval_status": status,
                   "basis": RETRIEVAL_TEXT[status],
                   **_pair_times(conn, out_of.get(a), into.get(c)),
                   "from_listing": "probe" if (scope, a) in recovered else "index",
                   "material_changes": material, "diff": "complete" if fvid and tvid else "pending observation",
                   "state": "re-adjudicated"}
            adjudications.append(_pair_row(row, f, t))
        # A family whose latest entries are reversals: the last adjudication was backed out and nothing has
        # replaced it yet. Never step over this; it is the state most worth seeing.
        if adjs and members and members[-1] in reversal_entries:
            a = adjs[-1]
            trailing = [m for m in members if m > a]
            rev = trailing[-1]
            fvid = out_of[a]["from_version_id"] if a in out_of else None
            tvid = into[rev]["to_version_id"] if rev in into else None
            f, t = _version_summary(conn, fvid), _version_summary(conn, tvid)
            status = retrieval_status(conn, scope, a)
            row = {"scope": scope, "from_claim_number": a, "to_claim_number": rev,
                   "via_reversal": ",".join(trailing),
                   "relationship_basis": RELATIONSHIP_BASIS, "retrieval_status": status,
                   "basis": RETRIEVAL_TEXT[status],
                   **_pair_times(conn, out_of.get(a), into.get(rev)),
                   "from_listing": "probe" if (scope, a) in recovered else "index",
                   "material_changes": None, "diff": "complete" if fvid and tvid else "pending observation",
                   "state": "reversed, no re-adjudication"}
            row = _pair_row(row, f, t)
            # The reversal's negated amounts are not a change in what is owed; report the net instead.
            for key, col in (("owed", "amount_owed"), ("allowed", "amount_allowed"), ("covered", "amount_covered")):
                row[f"{key}_delta"] = None
                net = _sum(f.get(col), t.get(col))
                row[f"net_{key}_after_reversal"] = display_money(net)
            adjudications.append(row)

    unobserved = _rows(conn.execute(
        "SELECT scope, to_claim_number, reference_run_id, basis FROM claim_links"
        " WHERE status = 'active' AND link_type = 'predecessor_unobserved' ORDER BY scope, to_claim_number"))
    lookup = MemberLookup(conn)
    adjudications = with_member(conn, adjudications, "to_claim_number", lookup)
    steps = with_member(conn, steps, "to_claim_number", lookup)
    unobserved = with_member(conn, unobserved, "to_claim_number", lookup)
    return {"label": INFERRED_LABEL, "relationship_text": RELATIONSHIP_TEXT, "adjudications": adjudications,
            "steps": steps, "links": steps, "predecessor_unobserved": unobserved}


def _obs_time(conn: sqlite3.Connection, observation_id: str | None) -> tuple[str | None, str | None]:
    if observation_id is None:
        return None, None
    row = conn.execute("SELECT o.observed_at, r.started_at FROM claim_observations o JOIN capture_runs r"
                       " USING (run_id) WHERE o.observation_id = ?", (observation_id,)).fetchone()
    return (row[0], row[1]) if row else (None, None)


def _link_observations(conn: sqlite3.Connection, link: dict) -> tuple[str | None, str | None]:
    """Observation IDs a link's diff compared (stored by linker v2; read from the diff rows for older links)."""
    if link.get("from_observation_id") or link.get("to_observation_id"):
        return link.get("from_observation_id"), link.get("to_observation_id")
    row = conn.execute("SELECT from_observation_id, to_observation_id FROM claim_link_changes WHERE link_id = ?"
                       " LIMIT 1", (link["link_id"],)).fetchone()
    return (row[0], row[1]) if row else (None, None)


def _times(conn, from_obs: str | None, to_obs: str | None) -> dict:
    (f_at, f_run), (t_at, t_run) = _obs_time(conn, from_obs), _obs_time(conn, to_obs)
    return {"from_observed_at": f_at, "to_observed_at": t_at,
            # The earlier claim's record was captured in a later run than the later claim's record (typically a
            # probe-recovered predecessor): a retrospective reconstruction, not a contemporaneous comparison.
            "retrospective_comparison": bool(f_run and t_run and f_run > t_run)}


def _comparison_times(conn, link: dict) -> dict:
    return _times(conn, *_link_observations(conn, link))


def _pair_times(conn, out_link: dict | None, in_link: dict | None) -> dict:
    f = _link_observations(conn, out_link)[0] if out_link else None
    t = _link_observations(conn, in_link)[1] if in_link else None
    return _times(conn, f, t)


def _pair_row(base: dict, f: dict, t: dict) -> dict:
    row = {k: v for k, v in base.items() if k not in ("link_id", "from_version_id", "to_version_id", "claim_base",
                                                      "from_observation_id", "to_observation_id")}
    row["from_status"], row["to_status"] = f.get("status"), t.get("status")
    for key, col in (("owed", "amount_owed"), ("allowed", "amount_allowed"), ("covered", "amount_covered")):
        row[f"from_{key}"] = display_money(f.get(col))
        row[f"to_{key}"] = display_money(t.get(col))
        row[f"{key}_delta"] = display_money(_delta(f.get(col), t.get(col)))
    return row


def _sum(a: str | None, b: str | None) -> str | None:
    from decimal import Decimal, InvalidOperation

    if a is None or b is None:
        return None
    try:
        return format(Decimal(a) + Decimal(b), "f")
    except InvalidOperation:
        return None


def _delta(a: str | None, b: str | None) -> str | None:
    from decimal import Decimal, InvalidOperation

    if a is None or b is None:
        return None
    try:
        return format(Decimal(b) - Decimal(a), "f")
    except InvalidOperation:
        return None


def default_diff_runs(conn: sqlite3.Connection, scope: str | None = None) -> tuple[str, str] | None:
    sql = "SELECT run_id, scope FROM capture_runs WHERE index_response_id IS NOT NULL"
    params: tuple = ()
    if scope:
        sql += " AND scope = ?"
        params = (scope,)
    rows = conn.execute(sql + " ORDER BY started_at DESC", params).fetchall()
    if not rows:
        return None
    latest = rows[0]
    for r in rows[1:]:
        if r["scope"] == latest["scope"]:
            return r["run_id"], latest["run_id"]
    return None


def _observation_in_run(conn: sqlite3.Connection, run_id: str) -> dict[str, sqlite3.Row]:
    rows = conn.execute(
        "SELECT o.claim_number, o.observed_at, o.version_id, r.body, r.raw_sha256, r.canonical_sha256"
        " FROM claim_observations o JOIN raw_responses r USING (response_id) WHERE o.run_id = ?", (run_id,)).fetchall()
    return {r["claim_number"]: r for r in rows}


def diff_runs(conn: sqlite3.Connection, from_run: str, to_run: str) -> dict:
    a = repo.get_run(conn, from_run)
    b = repo.get_run(conn, to_run)
    if a is None or b is None:
        raise ValueError("unknown run id")
    from_run, to_run = a["run_id"], b["run_id"]
    result: dict[str, Any] = {
        "from_run": dict(a), "to_run": dict(b), "same_scope": a["scope"] == b["scope"],
        "index_membership": None, "index_entry_changes": [], "claims": [],
        "observed_only_in_from": [], "observed_only_in_to": [], "observed_by_recheck": [],
    }
    ia = repo.index_entries_for_run(conn, from_run)
    ib = repo.index_entries_for_run(conn, to_run)
    if result["same_scope"] and a["index_response_id"] and b["index_response_id"]:
        result["index_membership"] = {
            "absent_from_to_index": sorted(set(ia) - set(ib)),
            "appeared_in_to_index": sorted(set(ib) - set(ia)),
        }
        for claim in sorted(set(ia) & set(ib)):
            if ia[claim]["entry_canonical_sha256"] != ib[claim]["entry_canonical_sha256"]:
                ch = diff_values(json.loads(ia[claim]["entry_json"]), json.loads(ib[claim]["entry_json"]))
                for c in ch:
                    result["index_entry_changes"].append(_change_dict(claim, c))

    result["from_window"] = repo.observation_window(conn, from_run)
    result["to_window"] = repo.observation_window(conn, to_run)
    result["from_segments"] = len(repo.run_segments(conn, from_run))
    result["to_segments"] = len(repo.run_segments(conn, to_run))
    oa = _observation_in_run(conn, from_run)
    ob = _observation_in_run(conn, to_run)
    if not result["same_scope"]:
        # Claim histories are per scope; never pair claims across scopes.
        result["observed_only_in_from"] = sorted(oa)
        result["observed_only_in_to"] = sorted(ob)
        result["claims_compared"] = 0
        result["reprocessed"] = []
        return result
    for claim in sorted(set(oa) & set(ob)):
        ra, rb = oa[claim], ob[claim]
        entry = {
            "claim_number": claim,
            "from_observed_at": ra["observed_at"],
            "to_observed_at": rb["observed_at"],
            "raw_bytes_changed": ra["raw_sha256"] != rb["raw_sha256"],
            "canonical_changed": ra["canonical_sha256"] != rb["canonical_sha256"],
            "changes": [],
        }
        if entry["canonical_changed"]:
            from .interpret import interpret_claim

            changes = diff_values(parse_json(bytes(ra["body"])), parse_json(bytes(rb["body"])))
            entry["changes"] = [_change_dict(claim, c) for c in changes]
            interp = interpret_claim(conn, a["scope"], claim)
            for x in entry["changes"]:
                x["effective_material"], x["interpretation"] = interp.classify(
                    {"from_version_id": ra["version_id"], "to_version_id": rb["version_id"], "json_path": x["path"],
                     "is_material": x["is_material"]})
            back = interp.returns_to.get(rb["version_id"])
            entry["returns_to_version"] = back
            if back is None and interp.versions.get(ra["version_id"]) and interp.versions.get(rb["version_id"]) \
                    and ra["canonical_sha256"] == interp.versions[rb["version_id"]].canonical:
                entry["returns_to_version"] = interp.seq[ra["version_id"]]
        if entry["raw_bytes_changed"] or entry["canonical_changed"]:
            result["claims"].append(entry)
    result["reprocessed"] = []
    paired_old: set[str] = set()
    paired_new: set[str] = set()
    m = result["index_membership"]
    if m is not None:
        appeared = set(m["appeared_in_to_index"])
        for old in m["absent_from_to_index"]:
            new = _successor_in(conn, a["scope"], old, appeared)
            if new is None:
                continue
            entry = {"from_claim_number": old, "to_claim_number": new,
                     "label": f"suspected supersession; {link_basis(conn, a['scope'], old, new)}",
                     "comparison": "run diff: run A's observation of the old number vs run B's of the new",
                     "changes": []}
            if old in oa and new in ob:
                entry["changes"] = [_change_dict(new, c) for c in
                                    link_diff(parse_json(bytes(oa[old]["body"])), parse_json(bytes(ob[new]["body"])))]
            else:
                entry["note"] = "not compared: one of the numbers was not observed in its run"
            result["reprocessed"].append(entry)
            paired_old.add(old)
            paired_new.add(new)
        m["absent_from_to_index"] = [c for c in m["absent_from_to_index"] if c not in paired_old]
        m["appeared_in_to_index"] = [c for c in m["appeared_in_to_index"] if c not in paired_new]
    recovered = {c for s, c in probe_recovered(conn) if s == a["scope"]}
    rechecked = _rechecked_in(conn, a["run_id"]) | _rechecked_in(conn, b["run_id"])
    result["observed_only_in_from"] = sorted(set(oa) - set(ob) - paired_old - recovered - rechecked)
    result["observed_only_in_to"] = sorted(set(ob) - set(oa) - paired_new - recovered - rechecked)
    # Claims retrieved by number although that run's index no longer listed them (--recheck-absent).
    result["observed_by_recheck"] = sorted(rechecked & (set(oa) ^ set(ob)))
    result["claims_compared"] = len(set(oa) & set(ob))
    return result


def _rechecked_in(conn: sqlite3.Connection, run_id: str) -> set[str]:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'direct_retrievals'").fetchone() is None:
        return set()
    return {r[0] for r in conn.execute("SELECT claim_number FROM direct_retrievals WHERE run_id = ?"
                                       " AND outcome = 'retrieved'", (run_id,))}


def _successor_in(conn: sqlite3.Connection, scope: str, claim: str, targets: set[str]) -> str | None:
    """Follow active pair links forward from ``claim`` until reaching a number in ``targets``."""
    seen = {claim}
    frontier = [claim]
    while frontier:
        nxt = []
        for c in frontier:
            for (to,) in conn.execute("SELECT to_claim_number FROM claim_links WHERE scope = ? AND"
                                      " from_claim_number = ? AND status = 'active'", (scope, c)):
                if to in targets:
                    return to
                if to not in seen:
                    seen.add(to)
                    nxt.append(to)
        frontier = nxt
    return None


def _change_dict(claim: str, c) -> dict:
    return {"claim_number": claim, "path": c.path, "change_type": c.change_type, "category": c.category,
            "is_material": c.is_material, "previous": c.previous_json(), "current": c.current_json(),
            "note": c.note}


def denial_history(conn: sqlite3.Connection) -> list[dict]:
    """Claims whose observed status text has ever contained a denial marker, with every observed status."""
    rows = _rows(conn.execute(
        "SELECT o.scope, o.claim_number, o.observed_at, o.run_id, v.version_seq, v.claim_status, v.display_claim_status,"
        " v.claim_status_description, v.amount_owed FROM claim_observations o JOIN claim_versions v USING (version_id)"
        " ORDER BY o.scope, o.claim_number, o.observed_at"))

    def denied(r: dict) -> bool:
        text = " ".join(str(r[k] or "") for k in ("claim_status", "display_claim_status", "claim_status_description"))
        return any(m in text.lower() for m in DENIAL_MARKERS)

    # Reprocessing families (inferred): a denied number's successors are shown with it, so a reversal is visible.
    base_of = {(r[0], r[1]): r[2] for r in conn.execute("SELECT scope, claim_number, claim_base FROM claim_keys")}
    flagged = {(r["scope"], r["claim_number"]) for r in rows if denied(r)}
    flagged_bases = {(s, base_of[(s, c)]) for s, c in flagged if (s, c) in base_of}

    def include(r: dict) -> bool:
        key = (r["scope"], r["claim_number"])
        return key in flagged or (key in base_of and (r["scope"], base_of[key]) in flagged_bases)

    return _label_probe_rows(conn, with_member(conn, [
        dict(r, denial_marker=denied(r), claim_base=base_of.get((r["scope"], r["claim_number"])),
             family_note=None if (r["scope"], r["claim_number"]) in flagged else f"same family ({INFERRED_LABEL})")
        for r in rows if include(r)]))


def _label_probe_rows(conn: sqlite3.Connection, rows: list[dict]) -> list[dict]:
    recovered, looked_up = probe_recovered(conn), lookup_recovered(conn)
    for r in rows:
        if (r["scope"], r["claim_number"]) in looked_up:
            r["listing"], r["listing_note"] = "lookup", LOOKUP_LABEL
        elif (r["scope"], r["claim_number"]) in recovered:
            r["listing"] = "probe"
            imm, latest = successors(conn, r["scope"], r["claim_number"])
            r["immediate_successor"], r["latest_successor"] = imm, latest
            r["listing_note"] = (f"{PROBE_LABEL}; suspected supersession: immediate successor {imm},"
                                 f" latest successor {latest} (relationship inferred)")
        else:
            r["listing"], r["listing_note"] = "index", None
    return rows


def changes_by_category(conn: sqlite3.Connection, categories: tuple[str, ...]) -> list[dict]:
    return _label_probe_rows(conn, with_member(conn, _changes_by_category(conn, categories)))


def _changes_by_category(conn: sqlite3.Connection, categories: tuple[str, ...]) -> list[dict]:
    q = ",".join("?" for _ in categories)
    return _rows(conn.execute(
        "SELECT c.scope, c.claim_number, c.json_path, c.change_type, c.category, c.previous_value, c.current_value, c.note,"
        " ofr.observed_at AS previous_observed_at, oto.observed_at AS current_observed_at, c.detected_run_id"
        " FROM claim_changes c LEFT JOIN claim_observations ofr ON ofr.observation_id = c.from_observation_id"
        " JOIN claim_observations oto ON oto.observation_id = c.to_observation_id"
        f" WHERE c.category IN ({q}) ORDER BY c.scope, c.claim_number, c.change_id", categories)) + [
        dict(r, source=f"reprocessing link ({INFERRED_LABEL})") for r in _rows(conn.execute(
            "SELECT c.scope, c.claim_number, l.from_claim_number, c.json_path, c.change_type, c.category,"
            " c.previous_value, c.current_value, c.note, ofr.observed_at AS previous_observed_at,"
            " oto.observed_at AS current_observed_at, c.detected_run_id, l.link_type"
            " FROM claim_link_changes c JOIN claim_links l USING (link_id)"
            " LEFT JOIN claim_observations ofr ON ofr.observation_id = c.from_observation_id"
            " JOIN claim_observations oto ON oto.observation_id = c.to_observation_id"
            f" WHERE c.category IN ({q}) AND c.is_material = 1 ORDER BY c.scope, c.claim_number, c.change_id",
            categories))]


def absences(conn: sqlite3.Connection, *, tz: str = "America/New_York", months: int = 24,
             basis: str = "first_date_of_service") -> list[dict]:
    """Index membership changes. An absence is "superseded" when a link (inferred) explains it, and "date-based"
    when it fits the rolling window (oldest listed claim, at its candidate boundary; see retention.explain_dropout)."""
    from .retention import explain_dropout

    cache: dict = {}
    rows = _rows(conn.execute(
        "SELECT m.*, r.started_at AS run_started_at,"
        " (SELECT GROUP_CONCAT(l.to_claim_number) FROM claim_links l WHERE l.scope = m.scope"
        "   AND l.from_claim_number = m.claim_number AND l.status = 'active') AS superseded_by"
        " FROM index_membership_changes m JOIN capture_runs r USING (run_id)"
        " ORDER BY r.started_at, m.claim_number"))
    for r in rows:
        if r["change"] == "absent_from_index":
            w = explain_dropout(conn, r["scope"], r["claim_number"], r["run_id"], tz=tz, months=months, basis=basis,
                                _cache=cache)
            r.update(date_of_service=w["date_of_service"], age_days=w["age_days"], oldest_listed=w["oldest_listed"],
                     candidate_boundary=w["candidate_boundary"], date_based=w["fits_window"])
            if r["superseded_by"]:
                r["explanation"] = f"superseded by {r['superseded_by']} ({INFERRED_LABEL})"
            else:
                r["explanation"] = w["explanation"] if w["fits_window"] else f"unexplained; {w['explanation']}"
        else:
            r["explanation"] = ""
    return with_member(conn, rows)


def _observed_in_run(conn: sqlite3.Connection, run_id: str, scope: str, claim: str) -> dict | None:
    row = conn.execute(
        "SELECT o.observation_id, o.version_id, v.claim_status, v.display_claim_status, v.claim_status_description,"
        " v.date_of_service, v.amount_charged, v.amount_owed FROM claim_observations o JOIN claim_versions v"
        " USING (version_id) WHERE o.run_id = ? AND o.scope = ? AND o.claim_number = ?"
        " ORDER BY o.observed_at DESC, o.rowid DESC LIMIT 1", (run_id, scope, claim)).fetchone()
    return dict(row) if row else None


def _observed_summary(o: dict | None) -> str:
    if o is None:
        return "not observed in this run"
    status = " / ".join(dict.fromkeys(str(o[k]) for k in ("display_claim_status", "claim_status_description")
                                      if o[k] not in (None, "")))
    return (f"as observed in this run: status {status or '-'}, date of service {o['date_of_service'] or '-'},"
            f" charged {o['amount_charged'] if o['amount_charged'] is not None else '-'},"
            f" owed {o['amount_owed'] if o['amount_owed'] is not None else '-'}")


def membership_changes(conn: sqlite3.Connection, run_id: str | None = None) -> list[dict]:
    """Index appearances and absences with what the run observed for each claim. ``run_id`` limits to one run."""
    rows = [r for r in absences(conn) if run_id is None or r["run_id"] == run_id]
    for r in rows:
        o = _observed_in_run(conn, r["run_id"], r["scope"], r["claim_number"])
        r["observed"] = o
        prev = r["previous_run_id"][:8]
        if r["change"] == "appeared_in_index":
            r["note"] = f"appeared in the claims index (not listed in run {prev}); {_observed_summary(o)}"
        else:
            r["note"] = f"absent from the claims index (listed in run {prev}); {r['explanation']}"
    return rows


def run_changes(conn: sqlite3.Connection, run_id: str) -> dict:
    """What one run found: field-level changes, and claims that appeared in or left the index."""
    from .interpret import annotate_changes

    rows = annotate_changes(conn, _rows(conn.execute(
        "SELECT scope, claim_number, from_version_id, to_version_id, json_path, is_material FROM claim_changes"
        " WHERE detected_run_id = ?", (run_id,))))
    field = (len(rows), len({(r["scope"], r["claim_number"]) for r in rows}),
             sum(1 for r in rows if r["effective_material"]))
    reclassified = sum(1 for r in rows if r["is_material"] and not r["effective_material"])
    returned = conn.execute(
        "SELECT COUNT(*) FROM claim_versions v WHERE v.first_run_id = ? AND EXISTS (SELECT 1 FROM claim_versions e"
        " WHERE e.scope = v.scope AND e.claim_number = v.claim_number AND e.version_seq < v.version_seq"
        " AND e.canonical_sha256 = v.canonical_sha256)", (run_id,)).fetchone()[0]
    first = conn.execute(
        "SELECT COUNT(*) FROM claim_observations o WHERE o.run_id = ? AND NOT EXISTS (SELECT 1 FROM claim_observations"
        " p WHERE p.scope = o.scope AND p.claim_number = o.claim_number AND (p.observed_at < o.observed_at"
        " OR (p.observed_at = o.observed_at AND p.rowid < o.rowid)))", (run_id,)).fetchone()[0]
    m = membership_changes(conn, run_id)
    return {"field_changes": field[0], "claims_with_field_changes": field[1], "material_field_changes": field[2],
            "reclassified_order_dependent": reclassified, "versions_returning_to_earlier": returned,
            "first_observed_claims": first,
            "appeared": [r for r in m if r["change"] == "appeared_in_index"],
            "absent": [r for r in m if r["change"] == "absent_from_index"]}


def run_change_lines(conn: sqlite3.Connection, run_id: str) -> list[str]:
    """Plain-text change summary for one run. Never raises: a summary failure must not cost the run's output."""
    try:
        c = run_changes(conn, run_id)
    except Exception as exc:  # noqa: BLE001 - reporting only
        return [f"Change summary:     unavailable ({type(exc).__name__})"]
    lines = [f"Field changes:      {c['field_changes']} in {c['claims_with_field_changes']} claim(s)"
             f" ({c['material_field_changes']} material"
             + (f"; {c['reclassified_order_dependent']} follow service-line order, not counted"
                if c["reclassified_order_dependent"] else "") + ")",
             *([f"Returned:           {c['versions_returning_to_earlier']} claim(s) now identical to an earlier"
                " version (see 'bcbsma claim <n>')"] if c["versions_returning_to_earlier"] else []),
             f"New in index:       {len(c['appeared'])} claim(s) listed that the previous index of this scope did"
             " not list",
             *(f"  + {r['claim_number']}  {r['note'].split('; ', 1)[1]}" for r in c["appeared"]),
             f"First observed:     {c['first_observed_claims']} claim(s) archived for the first time in this run"]
    if c["absent"]:
        lines.append(f"Absent from index:  {len(c['absent'])} claim(s) listed before but not now. This is a change in"
                     " what search showed, not evidence of deletion; see 'bcbsma report absent'.")
    from .authorizations import run_change_lines as auth_lines

    return lines + auth_lines(conn, run_id)


def lookups(conn: sqlite3.Connection) -> list[dict]:
    """Every operator-supplied claim number requested, with its outcome and, when retrieved, its service date."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'operator_lookups'").fetchone() is None:
        return []
    rows = _rows(conn.execute(
        "SELECT ol.requested_at, ol.scope, ol.claim_number, ol.source, ol.outcome, ol.http_status, ol.run_id,"
        " ol.control_response_id, ol.detail_control_claim_number, ol.error,"
        " (SELECT x.retrieved_at FROM raw_responses x WHERE x.response_id = ol.detail_control_response_id)"
        "   AS detail_control_at, v.date_of_service,"
        " CAST(julianday(ol.requested_at) - julianday(v.date_of_service) AS INTEGER) AS days_since_service"
        " FROM operator_lookups ol LEFT JOIN claim_observations o ON o.response_id = ol.response_id"
        " LEFT JOIN claim_versions v ON v.version_id = o.version_id ORDER BY ol.requested_at, ol.rowid"))
    for r in rows:
        index_ok, served_at, why = r.pop("control_response_id"), r.pop("detail_control_at"), r.pop("error")
        if r["outcome"] == "forbidden":
            r["control"] = (f"then served claim {r['detail_control_claim_number']} at {served_at} over the same"
                            " login; claims index also answered")
        elif r["outcome"] == "forbidden_unconfirmed":
            r["control"] = why or ("claims index answered; claim-detail control failed" if index_ok
                                   else "control request failed")
        else:
            r["control"] = ""
    return with_member(conn, rows)


def jsonify(value: Any) -> Any:
    return to_jsonable(value)


def documents(conn: sqlite3.Connection, scope: str | None = None) -> list[dict]:
    """Per (scope, claim): document retrievals, the latest outcome, and whether the latest listing names it."""
    from .documents import has_documents

    if not has_documents(conn):
        return []
    rows = _rows(conn.execute(
        "SELECT scope, claim_number, MAX(portal_document_id) AS portal_document_id, MAX(category) AS category,"
        " COUNT(*) AS retrievals, COUNT(DISTINCT document_sha256) AS distinct_documents"
        " FROM document_retrievals WHERE claim_number IS NOT NULL" + (" AND scope = ?" if scope else "")
        + " GROUP BY scope, claim_number ORDER BY scope, claim_number", (scope,) if scope else ()))
    listed_claims = {r[0]: r[1] for r in conn.execute(
        "SELECT l.scope, l.listing_id FROM document_listings l WHERE l.completeness = 'complete'"
        " AND l.retrieved_at = (SELECT MAX(l2.retrieved_at) FROM document_listings l2 WHERE l2.scope = l.scope"
        " AND l2.completeness = 'complete')")}
    for r in rows:
        last = conn.execute(
            "SELECT outcome, retrieved_at, requested_at, acquisition, document_sha256 FROM document_retrievals"
            " WHERE scope = ? AND claim_number = ? ORDER BY requested_at DESC, rowid DESC LIMIT 1",
            (r["scope"], r["claim_number"])).fetchone()
        r.update(last_outcome=last["outcome"], last_retrieved_at=last["retrieved_at"] or last["requested_at"],
                 acquisition=last["acquisition"], document_sha256=(last["document_sha256"] or "")[:16] or None)
        lid = listed_claims.get(r["scope"])
        r["listed_in_latest_listing"] = None if lid is None else bool(conn.execute(
            "SELECT 1 FROM document_listing_entries WHERE listing_id = ? AND claim_number = ?",
            (lid, r["claim_number"])).fetchone())
    return rows
