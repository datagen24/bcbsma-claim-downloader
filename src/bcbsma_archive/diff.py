"""Recursive JSON comparison with conservative service-line matching.

Objects are compared key by key (added / removed / changed). Generic arrays are
compared by position, with a separate ``reordered`` result when only order
differs. The ``services`` array is never matched by index alone: lines are
paired first by identical content, then by attribute keys (procedure code,
service dates, units, provider NPI, service type), then by a looser key that
allows the procedure code or units to change. When a key matches more than one
line on either side, the lines are reported as ``ambiguous`` and no
relationship is invented.
"""

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .hashing import canonical_dumps, to_jsonable

MISSING = object()


@dataclass(frozen=True)
class Change:
    path: str
    change_type: str  # added | removed | changed | type_changed | reordered | service_added | service_removed | service_ambiguous
    category: str
    is_material: bool
    previous: Any = MISSING
    current: Any = MISSING
    note: str | None = None

    def previous_json(self) -> Any:
        return None if self.previous is MISSING else to_jsonable(self.previous)

    def current_json(self) -> Any:
        return None if self.current is MISSING else to_jsonable(self.current)


STATUS_KEYS = {"status", "displayStatus", "claimStatus", "displayClaimStatus", "claimStatusDescription"}
FINANCIAL_KEYS = {
    "amountCharged", "amountAllowedByInsurance", "amountCoveredByInsurance", "amountCoveredByOtherInsurance",
    "coPayment", "copay", "appliedToDeductible", "coInsurance", "amountNotCovered", "amountOwed",
    "blueCrossDiscount", "paidByInsurance", "hsCopay", "hsCopayApplied", "hsCopayStatus",
}
PROCEDURE_KEYS = {"procedureCode", "procedureCodeDesc", "serviceType"}
DIAGNOSIS_KEYS = {"diagnosticCode", "diagnosticCodeDesc"}
QUANTITY_KEYS = {"unitOfService"}
MESSAGE_KEYS = {"lineMessageCode", "lineMessageCodeDesc"}
IDENTIFIER_KEYS = {"claimNumber", "eobClaimNumber", "eobContractId"}
NON_MATERIAL_CATEGORIES = {"ordering", "other"}

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _key_path(path: str, key: str) -> str:
    return f"{path}.{key}" if _IDENT.match(key) else f"{path}[{canonical_dumps(key)}]"


def categorize(path_keys: tuple[str, ...]) -> str:
    leaf = path_keys[-1] if path_keys else ""
    if "provider" in path_keys:
        return "provider"
    if "member" in path_keys:
        return "member"
    if leaf in STATUS_KEYS:
        return "status"
    if leaf in FINANCIAL_KEYS:
        return "financial"
    if leaf in PROCEDURE_KEYS:
        return "procedure"
    if leaf in DIAGNOSIS_KEYS:
        return "diagnosis"
    if leaf in QUANTITY_KEYS:
        return "quantity"
    if leaf in MESSAGE_KEYS:
        return "message"
    if leaf in IDENTIFIER_KEYS:
        return "identifier"
    if "Date" in leaf or "OfService" in leaf or leaf == "dateOfService":
        return "date"
    if leaf == "services":
        return "service_line"
    return "other"


def _change(path: str, keys: tuple[str, ...], ctype: str, prev: Any = MISSING, cur: Any = MISSING,
            note: str | None = None, category: str | None = None) -> Change:
    cat = category or categorize(keys)
    return Change(path, ctype, cat, cat not in NON_MATERIAL_CATEGORIES, prev, cur, note)


def _kind(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, (int, Decimal, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


def diff_values(old: Any, new: Any, path: str = "$", keys: tuple[str, ...] = ()) -> list[Change]:
    if canonical_dumps(old) == canonical_dumps(new):
        return []
    ko, kn = _kind(old), _kind(new)
    if ko == "object" and kn == "object":
        out: list[Change] = []
        for k in old:
            if k not in new:
                out.append(_change(_key_path(path, k), keys + (k,), "removed", prev=old[k]))
        for k in new:
            if k not in old:
                out.append(_change(_key_path(path, k), keys + (k,), "added", cur=new[k]))
            else:
                if k == "services" and isinstance(old[k], list) and isinstance(new[k], list):
                    out.extend(diff_services(old[k], new[k], _key_path(path, k), keys + (k,)))
                else:
                    out.extend(diff_values(old[k], new[k], _key_path(path, k), keys + (k,)))
        return out
    if ko == "array" and kn == "array":
        return _diff_array(old, new, path, keys)
    ctype = "changed" if ko == kn or "null" in (ko, kn) else "type_changed"
    return [_change(path, keys, ctype, prev=old, cur=new)]


def _diff_array(old: list, new: list, path: str, keys: tuple[str, ...]) -> list[Change]:
    co = [canonical_dumps(v) for v in old]
    cn = [canonical_dumps(v) for v in new]
    if sorted(co) == sorted(cn):
        return [_change(path, keys, "reordered", prev=old, cur=new, category="ordering",
                        note="same elements, different order")]
    out: list[Change] = []
    for i in range(min(len(old), len(new))):
        out.extend(diff_values(old[i], new[i], f"{path}[{i}]", keys))
    for i in range(len(new), len(old)):
        out.append(_change(f"{path}[{i}]", keys, "removed", prev=old[i]))
    for i in range(len(old), len(new)):
        out.append(_change(f"{path}[{i}]", keys, "added", cur=new[i]))
    return out


# --- service lines ---------------------------------------------------------


def _get(d: Any, *path: str) -> Any:
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def _norm(v: Any) -> str | None:
    if v is None:
        return None
    return canonical_dumps(v)


def strict_key(s: Any) -> tuple | None:
    k = (_norm(_get(s, "procedureCode")), _norm(_get(s, "firstDateOfService")), _norm(_get(s, "lastDateOfService")),
         _norm(_get(s, "unitOfService")), _norm(_get(s, "provider", "npi")), _norm(_get(s, "serviceType")))
    return k if k[0] is not None and (k[1] is not None or k[2] is not None) else None


def loose_key(s: Any) -> tuple | None:
    k = (_norm(_get(s, "firstDateOfService")), _norm(_get(s, "lastDateOfService")), _norm(_get(s, "provider", "npi")),
         _norm(_get(s, "serviceType")))
    return k if (k[0] is not None or k[1] is not None) else None


@dataclass
class ServiceMatch:
    pairs: list[tuple[int, int, str]]  # (old index, new index, method)
    removed: list[int]
    added: list[int]
    ambiguous: list[tuple[list[int], list[int], str]]


def match_services(old: list, new: list) -> ServiceMatch:
    rem_old = list(range(len(old)))
    rem_new = list(range(len(new)))
    pairs: list[tuple[int, int, str]] = []
    ambiguous: list[tuple[list[int], list[int], str]] = []

    # 1. Identical content. Identical lines are interchangeable, so pairing in order invents nothing.
    by_content: dict[str, list[int]] = {}
    for j in rem_new:
        by_content.setdefault(canonical_dumps(new[j]), []).append(j)
    for i in list(rem_old):
        bucket = by_content.get(canonical_dumps(old[i]))
        if bucket:
            j = bucket.pop(0)
            pairs.append((i, j, "identical"))
            rem_old.remove(i)
            rem_new.remove(j)

    # 2./3. Attribute keys, strict then loose.
    for method, keyfn in (("strict-key", strict_key), ("loose-key", loose_key)):
        go: dict[tuple, list[int]] = {}
        gn: dict[tuple, list[int]] = {}
        for i in rem_old:
            k = keyfn(old[i])
            if k is not None:
                go.setdefault(k, []).append(i)
        for j in rem_new:
            k = keyfn(new[j])
            if k is not None:
                gn.setdefault(k, []).append(j)
        for k, olds in go.items():
            news = gn.get(k)
            if not news:
                continue
            if len(olds) == 1 and len(news) == 1:
                pairs.append((olds[0], news[0], method))
            else:
                ambiguous.append((olds, news, method))
            for i in olds:
                rem_old.remove(i)
            for j in news:
                rem_new.remove(j)

    pairs.sort()
    return ServiceMatch(pairs, rem_old, rem_new, ambiguous)


def diff_services(old: list, new: list, path: str = "$.services", keys: tuple[str, ...] = ("services",)) -> list[Change]:
    m = match_services(old, new)
    out: list[Change] = []
    for i, j, method in m.pairs:
        sub = diff_values(old[i], new[j], f"{path}[{j}]", keys)
        note = f"matched old position {i} ({method})"
        out.extend(Change(c.path, c.change_type, c.category, c.is_material, c.previous, c.current,
                          note if c.note is None else f"{c.note}; {note}") for c in sub)
    for i in m.removed:
        out.append(_change(f"{path}[old {i}]", keys, "service_removed", prev=old[i], category="service_line",
                           note=f"no counterpart for old position {i}"))
    for j in m.added:
        out.append(_change(f"{path}[{j}]", keys, "service_added", cur=new[j], category="service_line",
                           note=f"no counterpart for new position {j}"))
    for olds, news, method in m.ambiguous:
        out.append(_change(path, keys, "service_ambiguous",
                           prev={"positions": olds, "lines": [old[i] for i in olds]},
                           cur={"positions": news, "lines": [new[j] for j in news]},
                           category="service_line",
                           note=f"{len(olds)} old and {len(news)} new lines share a {method}; not paired"))
    if not m.removed and not m.added and not m.ambiguous:
        order = [j for _, j, _ in sorted(m.pairs)]
        if order != sorted(order):
            out.append(_change(path, keys, "reordered", category="ordering",
                               prev=[i for i, _, _ in m.pairs], cur=order,
                               note="service lines appear in a different order"))
    return out


def diff_claims(old_doc: Any, new_doc: Any) -> list[Change]:
    return diff_values(old_doc, new_doc)
