"""Spec test 16: canonical JSON equivalence."""

from bcbsma_archive.hashing import canonical_dumps, canonical_sha256, parse_json, sha256_hex


def test_16_semantically_identical_json_shares_canonical_hash():
    a = b'{"b": 1, "a": [1, 2], "c": {"y": null, "x": "t"}}'
    b = b'{\n  "a": [1,2],\n  "c": {"x": "t", "y": null},\n  "b": 1.0\n}'
    assert sha256_hex(a) != sha256_hex(b)
    assert canonical_sha256(parse_json(a)) == canonical_sha256(parse_json(b))


def test_canonical_distinguishes_real_differences():
    assert canonical_sha256(parse_json(b'{"a": [1, 2]}')) != canonical_sha256(parse_json(b'{"a": [2, 1]}'))
    assert canonical_sha256(parse_json(b'{"a": "1"}')) != canonical_sha256(parse_json(b'{"a": 1}'))
    assert canonical_sha256(parse_json(b'{"a": null}')) != canonical_sha256(parse_json(b"{}"))
    assert canonical_sha256(parse_json(b'{"a": 1.5}')) != canonical_sha256(parse_json(b'{"a": 1.05}'))


def test_number_rendering_is_exact():
    assert canonical_dumps(parse_json(b"[100.50, 1e2, 0.10, -0.0, 12345678901234567890.01]")) == \
        "[100.5,100,0.1,0,12345678901234567890.01]"


def test_unicode_preserved():
    assert canonical_dumps(parse_json('{"n": "Zoë"}'.encode())) == '{"n":"Zoë"}'
