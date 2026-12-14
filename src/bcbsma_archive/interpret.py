"""Interpretation of recorded changes, derived on read and never stored.

The diff rules (``diff.py``) and the recorded ``claim_changes`` rows are evidence of what changed and stay as they
are. This module adds two readings that only a claim's whole version history can support:

* **Return to an earlier version.** A new version whose canonical content is identical to an earlier version's
  restores that version. This is exact: the canonical hashes are equal.

* **Order-dependent claim fields.** Some claim-level values change only when the portal lists the *same* service
  lines in a different order (observed 2026-12-02: ``completedDate`` moved with a swap of two identical-content lines
  and came back when the order came back). A claim-level field is treated as following line order only when the
  history proves it, for versions whose service lines are the same set:
    - every observed line order always shows the same value of the field;
    - at least two orders were observed, with different values;
    - some order recurred after a different one (the value returned with it).
  Until the pattern has recurred, the change stays material and is labelled only as coinciding with a reorder.
  The service lines themselves never say which value the claim field should take, so "follows line order" is an
  observed regularity of this claim's history, not a documented BCBSMA rule.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from .hashing import canonical_sha256, parse_json

ORDER_CONFIRMED = ("follows service-line order: the same lines were reordered with no line changed, and this value"
                   " has returned whenever that line order returned (observed, not a documented rule)")
ORDER_SUSPECTED = ("coincides with a reorder of unchanged service lines; not yet confirmed as order-dependent (it"
                   " would be once the earlier order and value recur)")


@dataclass(frozen=True)
class _Version:
    version_id: str
    seq: int
    canonical: str
    lines_set: tuple
    lines_order: tuple
    fields: dict


def _line_hashes(doc: Any) -> tuple[str, ...]:
    services = doc.get("services") if isinstance(doc, dict) else None
    if not isinstance(services, list):
        return ()
    return tuple(canonical_sha256(s) for s in services)


def _versions(conn: sqlite3.Connection, scope: str, claim: str) -> list[_Version]:
    out = []
    for vid, seq, canon, body in conn.execute(
            "SELECT v.version_id, v.version_seq, v.canonical_sha256, r.body FROM claim_versions v JOIN raw_responses r"
            " ON r.response_id = v.first_response_id WHERE v.scope = ? AND v.claim_number = ? ORDER BY v.version_seq",
            (scope, claim)):
        try:
            doc = parse_json(bytes(body))
        except ValueError:
            continue
        order = _line_hashes(doc)
        fields = {f"$.{k}": json.dumps(v, sort_keys=True, default=str) for k, v in doc.items()
                  if k != "services" and not isinstance(v, (dict, list))} if isinstance(doc, dict) else {}
        out.append(_Version(vid, seq, canon, tuple(sorted(order)), order, fields))
    return out


@dataclass
class ClaimInterpretation:
    returns_to: dict[str, int] = field(default_factory=dict)          # version_id -> earlier version_seq
    order_dependent: set[str] = field(default_factory=set)            # confirmed json paths
    versions: dict[str, _Version] = field(default_factory=dict)
    seq: dict[str, int] = field(default_factory=dict)

    def is_reorder(self, from_vid: str, to_vid: str) -> bool:
        """Same service lines (by content), different order."""
        a, b = self.versions.get(from_vid), self.versions.get(to_vid)
        return bool(a and b and a.lines_set and a.lines_set == b.lines_set and a.lines_order != b.lines_order)

    def classify(self, change: dict) -> tuple[bool, str | None]:
        """(effective materiality, interpretation note) for one change between two versions of this claim.
        ``change`` needs from_version_id, to_version_id, json_path, is_material."""
        material = bool(change["is_material"])
        path = change["json_path"]
        if (self.is_reorder(change["from_version_id"], change["to_version_id"]) and path.startswith("$.")
                and path.count(".") == 1 and path != "$.services"):
            if change["json_path"] in self.order_dependent:
                return False, ORDER_CONFIRMED
            return material, ORDER_SUSPECTED
        return material, None


def interpret_claim(conn: sqlite3.Connection, scope: str, claim: str) -> ClaimInterpretation:
    vs = _versions(conn, scope, claim)
    out = ClaimInterpretation(seq={v.version_id: v.seq for v in vs}, versions={v.version_id: v for v in vs})
    first_by_canon: dict[str, int] = {}
    for v in vs:
        if v.canonical in first_by_canon:
            out.returns_to[v.version_id] = first_by_canon[v.canonical]
        else:
            first_by_canon[v.canonical] = v.seq
    groups: dict[tuple, list[_Version]] = {}
    for v in vs:
        if v.lines_set:
            groups.setdefault(v.lines_set, []).append(v)
    for group in groups.values():
        if len({v.lines_order for v in group}) < 2:
            continue
        for path in set().union(*(v.fields for v in group)):
            by_order: dict[tuple, set] = {}
            for v in group:
                by_order.setdefault(v.lines_order, set()).add(v.fields.get(path))
            if any(len(vals) != 1 for vals in by_order.values()):
                continue
            if len({next(iter(vals)) for vals in by_order.values()}) < 2:
                continue
            orders = [v.lines_order for v in group]
            recurred = any(orders[j] == orders[i] and any(orders[k] != orders[i] for k in range(i + 1, j))
                           for i in range(len(orders)) for j in range(i + 2, len(orders)))
            if recurred:
                out.order_dependent.add(path)
    return out


def annotate_changes(conn: sqlite3.Connection, rows: list[dict]) -> list[dict]:
    """Add ``effective_material`` and ``interpretation`` to claim_changes rows (needs scope, claim_number,
    from/to_version_id, json_path, is_material). The stored is_material is left as recorded."""
    cache: dict[tuple[str, str], ClaimInterpretation] = {}
    for r in rows:
        key = (r["scope"], r["claim_number"])
        if key not in cache:
            cache[key] = interpret_claim(conn, *key)
        r["effective_material"], r["interpretation"] = cache[key].classify(r)
    return rows


def version_returns(conn: sqlite3.Connection, scope: str, claim: str) -> dict[int, int]:
    """version_seq -> the earlier version_seq it is identical to (canonical content)."""
    i = interpret_claim(conn, scope, claim)
    return {i.seq[vid]: earlier for vid, earlier in i.returns_to.items()}
