"""Tolerant normalization of parsed API JSON.

Normalization never decides what is preserved: raw bytes are archived before
any of this runs. Every field is optional, nullable fields may be populated,
unknown fields are ignored here but remain in the raw evidence. Money is kept
as exact decimal strings.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any


class IndexValidationError(ValueError):
    pass


def _str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Decimal):
        from .hashing import _format_number

        return _format_number(value)
    if isinstance(value, (str, int)):
        return str(value)
    return None


def money(value: Any) -> str | None:
    """Exact decimal string for a monetary value, or None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).replace(",", "").replace("$", "").strip())
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite():
        return None
    return format(d, "f")


def _obj(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def claim_number_of(entry: Any) -> tuple[str | None, bool]:
    """Return (claim number as string, whether it was delivered as a JSON string)."""
    if not isinstance(entry, dict):
        return None, False
    raw = entry.get("claimNumber")
    if isinstance(raw, str):
        return (raw if raw.strip() else None), True
    if isinstance(raw, int) and not isinstance(raw, bool):
        return str(raw), False
    return None, False


@dataclass(frozen=True)
class IndexEntry:
    position: int
    claim_number: str | None
    claim_number_was_string: bool
    member_suffix: str | None
    claim_type: str | None
    status: str | None
    display_status: str | None
    date_of_service: str | None
    amount_charged: str | None
    amount_owed: str | None
    raw: Any


@dataclass(frozen=True)
class ClaimsIndex:
    entries: list[IndexEntry]
    unique_claim_numbers: list[str]  # first-seen order
    duplicate_claim_numbers: list[str]
    invalid_positions: list[int]


def parse_index(doc: Any) -> ClaimsIndex:
    if not isinstance(doc, dict):
        raise IndexValidationError("claims index is not a JSON object")
    if "claims" not in doc:
        raise IndexValidationError("claims index has no 'claims' member")
    claims = doc["claims"]
    if claims is None:
        raise IndexValidationError("claims index 'claims' member is null")
    if not isinstance(claims, list):
        raise IndexValidationError("claims index 'claims' member is not an array")
    entries: list[IndexEntry] = []
    seen: dict[str, int] = {}
    duplicates: list[str] = []
    invalid: list[int] = []
    for pos, raw in enumerate(claims):
        number, was_string = claim_number_of(raw)
        if number is None:
            invalid.append(pos)
        elif number in seen:
            if number not in duplicates:
                duplicates.append(number)
        else:
            seen[number] = pos
        e = _obj(raw)
        entries.append(
            IndexEntry(
                position=pos,
                claim_number=number,
                claim_number_was_string=was_string,
                member_suffix=_str(_obj(e.get("member")).get("memberSuffix")),
                claim_type=_str(e.get("claimType")),
                status=_str(e.get("status")),
                display_status=_str(e.get("displayStatus")),
                date_of_service=_str(e.get("dateOfService")),
                amount_charged=money(e.get("amountCharged")),
                amount_owed=money(e.get("amountOwed")),
                raw=raw,
            )
        )
    return ClaimsIndex(entries, list(seen), duplicates, invalid)


MONEY_FIELDS = {
    "amount_charged": "amountCharged",
    "amount_allowed": "amountAllowedByInsurance",
    "amount_covered": "amountCoveredByInsurance",
    "amount_covered_other": "amountCoveredByOtherInsurance",
    "copayment": "coPayment",
    "applied_to_deductible": "appliedToDeductible",
    "coinsurance": "coInsurance",
    "amount_not_covered": "amountNotCovered",
    "amount_owed": "amountOwed",
    "blue_cross_discount": "blueCrossDiscount",
}


@dataclass(frozen=True)
class ServiceLine:
    position: int
    values: dict[str, str | None]
    raw: Any


@dataclass(frozen=True)
class ClaimDetail:
    claim_number: str | None
    claim_number_was_string: bool
    values: dict[str, str | None]
    services: list[ServiceLine]


def parse_detail(doc: Any) -> ClaimDetail:
    if not isinstance(doc, dict):
        raise ValueError("claim detail is not a JSON object")
    number, was_string = claim_number_of(doc)
    member = _obj(doc.get("member"))
    provider = _obj(doc.get("provider"))
    # The API spells this "recievedDate"; accept a corrected spelling if it ever appears.
    received = doc.get("recievedDate", doc.get("receivedDate"))
    values: dict[str, str | None] = {
        "member_suffix": _str(member.get("memberSuffix")),
        "claim_type": _str(doc.get("claimType")),
        "claim_status": _str(doc.get("claimStatus")),
        "display_claim_status": _str(doc.get("displayClaimStatus")),
        "claim_status_description": _str(doc.get("claimStatusDescription")),
        "eob_claim_number": _str(doc.get("eobClaimNumber")),
        "date_of_service": _str(doc.get("dateOfService")),
        "first_date_of_service": _str(doc.get("firstDateOfService")),
        "last_date_of_service": _str(doc.get("lastDateOfService")),
        "received_date": _str(received),
        "completed_date": _str(doc.get("completedDate")),
        "claim_process_date": _str(doc.get("claimProcessDate")),
        "provider_npi": _str(provider.get("npi")),
    }
    values.update({col: money(doc.get(key)) for col, key in MONEY_FIELDS.items()})
    services_raw = doc.get("services")
    services: list[ServiceLine] = []
    if isinstance(services_raw, list):
        for pos, s in enumerate(services_raw):
            so = _obj(s)
            sv: dict[str, str | None] = {
                "service_type": _str(so.get("serviceType")),
                "procedure_code": _str(so.get("procedureCode")),
                "procedure_code_desc": _str(so.get("procedureCodeDesc")),
                "diagnostic_code": _str(so.get("diagnosticCode")),
                "diagnostic_code_desc": _str(so.get("diagnosticCodeDesc")),
                "first_date_of_service": _str(so.get("firstDateOfService")),
                "last_date_of_service": _str(so.get("lastDateOfService")),
                "unit_of_service": _str(so.get("unitOfService")),
                "provider_npi": _str(_obj(so.get("provider")).get("npi")),
                "line_message_code": _str(so.get("lineMessageCode")),
                "line_message_code_desc": _str(so.get("lineMessageCodeDesc")),
            }
            sv.update({col: money(so.get(key)) for col, key in MONEY_FIELDS.items()})
            services.append(ServiceLine(pos, sv, s))
    return ClaimDetail(number, was_string, values, services)


# --- claim-number key (issue 0001) ---------------------------------------------

PARSER_VERSION = "medical-15-v1"


@dataclass(frozen=True)
class ClaimKey:
    """Inferred structure of a medical claim number: a 13-digit base plus a 2-digit adjustment sequence.

    This is an inference from observed numbers, not a documented BCBSMA format.
    """

    base: str
    adjustment_seq: int
    embedded_date: str | None


def _yyddd(text: str) -> str | None:
    year, day = 2000 + int(text[:2]), int(text[2:])
    if not 1 <= day <= 366:
        return None
    d = date(year, 1, 1) + timedelta(days=day - 1)
    return d.isoformat() if d.year == year else None


def parse_claim_number(claim_number: str | None, claim_type: str | None) -> ClaimKey | None:
    """Key a claim number only when it is a 15-digit medical number; every other format gets None."""
    if claim_number is None or claim_type is None or claim_type.strip().lower() != "medical":
        return None
    if len(claim_number) != 15 or not claim_number.isascii() or not claim_number.isdigit():
        return None
    return ClaimKey(claim_number[:13], int(claim_number[13:]), _yyddd(claim_number[3:8]))
