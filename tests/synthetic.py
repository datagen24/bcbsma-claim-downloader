"""Entirely fictional API responses shaped like the sanitized schemas in reference/.

No value here is derived from real claims data.
"""

import copy
import json
from typing import Any

FAKE_MEMBER = {"name": "JORDAN SAMPLE", "memberSuffix": "01", "type": "SUBSCRIBER", "displayType": "Subscriber",
               "dob": None, "directPayIndicator": False}
FAKE_DEPENDENT = {"name": "RILEY SAMPLE", "memberSuffix": "02", "type": "SPOUSE", "displayType": "Spouse",
                  "dob": None, "directPayIndicator": False}
FAKE_PROVIDER = {"npi": "1000000004", "providerNumber": "P-0001", "name": "EXAMPLE CLINIC", "type": None,
                 "specialty": None, "address": "1 TEST WAY", "city": "SPRINGFIELD", "state": "MA", "zip": "00000",
                 "phoneNumber": "5550100", "isPCP": False}


def index_entry(claim_number: str, *, status: str = "COMPLETED", member: dict | None = None,
                amount_charged: Any = 250, amount_owed: Any = 0) -> dict:
    return {
        "claimNumber": claim_number, "claimName": None, "claimType": "MEDICAL", "displayClaimType": "Medical",
        "dateOfService": "2026-03-01", "startOfService": "2026-03-01", "endOfService": "2026-03-01",
        "status": status, "displayStatus": status.title(), "isMemberSubmitted": False,
        "member": copy.deepcopy(member or FAKE_MEMBER), "provider": copy.deepcopy(FAKE_PROVIDER),
        "rxMedicationName": None, "rxNdcCode": None, "rxMaintenanceFlag": None, "rxDrugStength": None,
        "rxPrescriptionNumber": None, "claimInputSource": None, "copay": None,
        "amountCharged": amount_charged, "amountOwed": amount_owed, "paidByInsurance": None,
        "amountAllowedByInsurance": None, "amountCoveredByInsurance": None, "rxCopayAssistInd": False,
        "isPreDentalEstimate": False,
    }


def index_doc(entries: list[dict]) -> dict:
    return {"claimsSummary": None, "claims": entries}


def service(procedure: str = "99213", *, dos: str = "2026-03-01", units: str = "1", charged: Any = 125,
            allowed: Any = "100.00", owed: Any = 0, diagnosis: str = "Z00.00", npi: str = "1000000004") -> dict:
    return {
        "amountCharged": charged, "amountAllowedByInsurance": _num(allowed), "amountCoveredByInsurance": _num(allowed),
        "amountCoveredByOtherInsurance": 0, "coPayment": 0, "appliedToDeductible": 0, "coInsurance": 0,
        "amountNotCovered": 0, "amountOwed": owed, "blueCrossDiscount": _num("25.00"),
        "firstDateOfService": dos, "lastDateOfService": dos, "lineMessageCode": None, "lineMessageCodeDesc": None,
        "toothNumber": None, "toothSurface": None, "serviceType": "MEDICAL", "procedureCode": procedure,
        "procedureCodeDesc": None, "diagnosticCode": diagnosis, "diagnosticCodeDesc": "FICTIONAL DIAGNOSIS",
        "unitOfService": units,
        "provider": dict(FAKE_PROVIDER, npi=npi, name=None), "hsCopay": "N", "hsCopayApplied": False,
    }


class _Num(str):
    """Marker so `dumps` emits a JSON number with this exact spelling."""


def _num(v: Any) -> Any:
    return _Num(v) if isinstance(v, str) else v


def detail(claim_number: str, *, status: str = "COMPLETED", services: list[dict] | None = None,
           member: dict | None = None, **overrides: Any) -> dict:
    services = [service(), service("80053", charged=125)] if services is None else services
    doc = {
        "variableCopayPlan": False, "claimNumber": claim_number, "eobClaimNumber": "EOB" + claim_number,
        "eobContractId": None, "claimProcessDate": None, "member": copy.deepcopy(member or FAKE_MEMBER),
        "claimType": "MEDICAL", "claimStatus": status, "displayClaimStatus": status.title(),
        "claimStatusDescription": "Fictional status text", "copayAssistFlag": False,
        "dateOfService": "2026-03-01", "firstDateOfService": "2026-03-01", "lastDateOfService": "2026-03-01",
        "recievedDate": "2026-03-05", "completedDate": "2026-03-20", "provider": copy.deepcopy(FAKE_PROVIDER),
        "amountCharged": 250, "amountAllowedByInsurance": _num("200.00"), "amountCoveredByInsurance": _num("200.00"),
        "amountCoveredByOtherInsurance": 0, "coPayment": 0, "appliedToDeductible": 0, "coInsurance": 0,
        "amountNotCovered": 0, "amountOwed": 0, "blueCrossDiscount": _num("50.00"), "network": "IN",
        "isMemberSubmitted": False, "isPreDentalEstimate": False, "hsCopay": "N", "hsCopayStatus": "N",
        "isVariableCopayPlan": False, "services": services,
    }
    doc.update(overrides)
    return doc


def dumps(doc: Any, *, indent: int | None = None, sort_keys: bool = False) -> bytes:
    """Serialize, emitting `_Num` markers as bare JSON numbers (e.g. 200.00 stays 200.00)."""
    text = json.dumps(_mark(doc), indent=indent, sort_keys=sort_keys)
    return text.replace('"\\u0000NUM:', "").replace('\\u0000"', "").encode("utf-8")


def _mark(v: Any) -> Any:
    if isinstance(v, _Num):
        return f"\x00NUM:{v}\x00"
    if isinstance(v, dict):
        return {k: _mark(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_mark(x) for x in v]
    return v
