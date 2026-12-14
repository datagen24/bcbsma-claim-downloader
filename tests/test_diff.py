"""Spec tests 17-20: change detection semantics."""

import synthetic as syn

from bcbsma_archive.diff import diff_claims, match_services
from bcbsma_archive.hashing import parse_json


def P(doc):
    return parse_json(syn.dumps(doc))


def by_path(changes):
    return {c.path: c for c in changes}


def test_17_status_change_is_material_status_category():
    old = P(syn.detail("C1", status="PENDING"))
    new = P(syn.detail("C1", status="DENIED"))
    ch = by_path(diff_claims(old, new))
    assert ch["$.claimStatus"].category == "status"
    assert ch["$.claimStatus"].previous == "PENDING" and ch["$.claimStatus"].current == "DENIED"
    assert ch["$.claimStatus"].is_material


def test_18_financial_changes_claim_and_line_level():
    old = P(syn.detail("C1"))
    new_doc = syn.detail("C1", amountOwed=syn._num("45.10"))
    new_doc["services"][1]["amountAllowedByInsurance"] = syn._num("80.00")
    ch = by_path(diff_claims(old, P(new_doc)))
    assert ch["$.amountOwed"].category == "financial"
    assert str(ch["$.amountOwed"].current) == "45.10"
    line = ch["$.services[1].amountAllowedByInsurance"]
    assert line.category == "financial" and line.is_material
    assert "matched old position 1" in line.note


def test_19_service_line_added_and_removed():
    a, b, c = syn.service("11111"), syn.service("22222", dos="2026-03-02"), syn.service("33333", dos="2026-03-09")
    changes = diff_claims(P(syn.detail("C1", services=[a, b])), P(syn.detail("C1", services=[a, c])))
    types = sorted(c.change_type for c in changes)
    assert types == ["service_added", "service_removed"]
    assert all(c.category == "service_line" and c.is_material for c in changes)


def test_procedure_code_change_matched_by_loose_key():
    old = syn.detail("C1", services=[syn.service("11111")])
    new = syn.detail("C1", services=[syn.service("11112")])
    ch = diff_claims(P(old), P(new))
    assert len(ch) == 1 and ch[0].path == "$.services[0].procedureCode" and ch[0].category == "procedure"


def test_diagnosis_change_category():
    new = syn.detail("C1")
    new["services"][0]["diagnosticCode"] = "Z99.99"
    ch = by_path(diff_claims(P(syn.detail("C1")), P(new)))
    assert ch["$.services[0].diagnosticCode"].category == "diagnosis"


def test_20_ambiguous_service_matching_is_reported_not_invented():
    # Two lines with the same procedure/date/units/provider; amounts change on both.
    old = [syn.service("99213", charged=100), syn.service("99213", charged=200)]
    new = [syn.service("99213", charged=110), syn.service("99213", charged=210)]
    m = match_services(P({"s": old})["s"], P({"s": new})["s"])
    assert m.pairs == [] and len(m.ambiguous) == 1
    changes = diff_claims(P(syn.detail("C1", services=old)), P(syn.detail("C1", services=new)))
    assert [c.change_type for c in changes] == ["service_ambiguous"]
    assert changes[0].previous["positions"] == [0, 1]


def test_reordered_services_are_ordering_only():
    a, b = syn.service("11111"), syn.service("22222")
    changes = diff_claims(P(syn.detail("C1", services=[a, b])), P(syn.detail("C1", services=[b, a])))
    assert [(c.change_type, c.category, c.is_material) for c in changes] == [("reordered", "ordering", False)]


def test_identical_duplicate_lines_do_not_create_changes():
    a = syn.service("11111")
    assert diff_claims(P(syn.detail("C1", services=[a, a])), P(syn.detail("C1", services=[a, a]))) == []


def test_object_property_added_removed_and_null_vs_missing():
    old = P({"a": 1, "b": None})
    new = P({"a": 1, "c": None})
    ch = by_path(diff_claims(old, new))
    assert ch["$.b"].change_type == "removed" and ch["$.b"].previous is None
    assert ch["$.c"].change_type == "added" and ch["$.c"].current is None


def test_provider_and_date_categories():
    new = syn.detail("C1", completedDate="2026-04-01")
    new["provider"]["npi"] = "1000000012"
    ch = by_path(diff_claims(P(syn.detail("C1")), P(new)))
    assert ch["$.completedDate"].category == "date"
    assert ch["$.provider.npi"].category == "provider"
