"""Spec tests 1-8: index and detail parsing / normalization."""

from decimal import Decimal

import pytest
import synthetic as syn

from bcbsma_archive.hashing import JsonParseError, canonical_sha256, parse_json
from bcbsma_archive.models import IndexValidationError, parse_detail, parse_index


def test_01_valid_index_parsing():
    doc = parse_json(syn.dumps(syn.index_doc([syn.index_entry("26001AAA00"), syn.index_entry("26002BBB00")])))
    idx = parse_index(doc)
    assert idx.unique_claim_numbers == ["26001AAA00", "26002BBB00"]
    assert idx.entries[0].status == "COMPLETED"
    assert idx.entries[0].amount_charged == "250"
    assert idx.entries[0].member_suffix == "01"


def test_02_empty_claims_list_is_valid():
    idx = parse_index(parse_json(b'{"claimsSummary": null, "claims": []}'))
    assert idx.unique_claim_numbers == [] and idx.entries == []


@pytest.mark.parametrize("body", [b"[]", b'{"claimsSummary": null}', b'{"claims": null}', b'{"claims": {}}'])
def test_index_structure_rejected(body):
    with pytest.raises(IndexValidationError):
        parse_index(parse_json(body))


def test_03_duplicate_claim_identifiers_are_enumerated_once():
    entries = [syn.index_entry("A1"), syn.index_entry("B2"), syn.index_entry("A1", status="PENDING")]
    idx = parse_index(parse_json(syn.dumps(syn.index_doc(entries))))
    assert idx.unique_claim_numbers == ["A1", "B2"]
    assert idx.duplicate_claim_numbers == ["A1"]
    assert len(idx.entries) == 3  # every position is still represented


def test_04_leading_zero_identifiers_stay_strings():
    idx = parse_index(parse_json(syn.dumps(syn.index_doc([syn.index_entry("000123"), syn.index_entry("0001230")]))))
    assert idx.unique_claim_numbers == ["000123", "0001230"]
    d = parse_detail(parse_json(syn.dumps(syn.detail("000123"))))
    assert d.claim_number == "000123" and d.claim_number_was_string


def test_numeric_claim_number_is_flagged_not_trusted():
    idx = parse_index(parse_json(b'{"claims": [{"claimNumber": 123}]}'))
    assert idx.unique_claim_numbers == ["123"]
    assert idx.entries[0].claim_number_was_string is False


def test_05_nullable_fields_may_be_populated():
    doc = syn.detail("C1", claimProcessDate="2026-03-19", eobContractId="X9")
    doc["services"][0]["lineMessageCode"] = "M01"
    doc["services"][0]["procedureCodeDesc"] = "FICTIONAL PROCEDURE"
    d = parse_detail(parse_json(syn.dumps(doc)))
    assert d.values["claim_process_date"] == "2026-03-19"
    assert d.services[0].values["line_message_code"] == "M01"
    assert d.services[0].values["procedure_code_desc"] == "FICTIONAL PROCEDURE"


def test_06_unknown_fields_tolerated_and_hashed():
    base = syn.detail("C1")
    extra = dict(base, brandNewField={"nested": [1, 2]})
    d = parse_detail(parse_json(syn.dumps(extra)))
    assert d.claim_number == "C1"
    assert canonical_sha256(parse_json(syn.dumps(base))) != canonical_sha256(parse_json(syn.dumps(extra)))


def test_07_multiple_service_lines_preserve_position():
    doc = syn.detail("C1", services=[syn.service("A"), syn.service("B"), syn.service("C")])
    d = parse_detail(parse_json(syn.dumps(doc)))
    assert [s.position for s in d.services] == [0, 1, 2]
    assert [s.values["procedure_code"] for s in d.services] == ["A", "B", "C"]


def test_08_missing_optional_fields():
    d = parse_detail(parse_json(b'{"claimNumber": "C1"}'))
    assert d.claim_number == "C1"
    assert d.services == []
    assert d.values["amount_owed"] is None and d.values["received_date"] is None


def test_recieved_date_spelling_is_mapped():
    d = parse_detail(parse_json(syn.dumps(syn.detail("C1"))))
    assert d.values["received_date"] == "2026-03-05"


def test_money_is_exact_decimal():
    d = parse_detail(parse_json(syn.dumps(syn.detail("C1", amountOwed=syn._num("12.10")))))
    assert d.values["amount_owed"] == "12.10"
    assert isinstance(parse_json(b'{"a": 0.1}')["a"], Decimal)


def test_non_json_and_nan_rejected():
    with pytest.raises(JsonParseError):
        parse_json(b"<html>login</html>")
    with pytest.raises(JsonParseError):
        parse_json(b'{"a": NaN}')
