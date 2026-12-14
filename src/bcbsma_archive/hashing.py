"""Raw and canonical hashing.

Two hashes are kept for every response:

* ``raw_sha256``: SHA-256 of the exact body bytes handed to the capture layer.
* ``canonical_sha256``: SHA-256 of a canonical JSON serialization, used for
  semantic comparison. Two bodies that differ only in whitespace, key order or
  numeric spelling (``1`` / ``1.0`` / ``1.00``) share a canonical hash.

The canonical form is "JCS-like" (inspired by RFC 8785) but is not JCS: keys
are sorted by Python code point order and numbers are rendered from exact
decimals. ``CANONICAL_VERSION`` is stored beside each hash so a future change
to these rules is detectable.
"""

import hashlib
import json
from decimal import Decimal
from typing import Any

CANONICAL_VERSION = "jcs-like-v1"


class JsonParseError(ValueError):
    pass


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reject_constant(name: str) -> Any:
    raise JsonParseError(f"non-standard JSON constant {name!r}")


def parse_json(body: bytes) -> Any:
    """Parse JSON with exact decimals. Never use float for API numbers."""
    try:
        text = body.decode("utf-8-sig") if body.startswith(b"\xef\xbb\xbf") else body.decode("utf-8")
        return json.loads(text, parse_float=Decimal, parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JsonParseError(f"{type(exc).__name__}: {exc}") from None


def _format_number(value: int | Decimal) -> str:
    if isinstance(value, int):
        return str(value)
    if not value.is_finite():
        raise ValueError("non-finite number")
    if value == value.to_integral_value():
        return str(int(value))
    text = format(value.normalize(), "f")
    return text


def canonical_dumps(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, Decimal)):
        return _format_number(value)
    if isinstance(value, float):
        return _format_number(Decimal(repr(value)))
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(canonical_dumps(v) for v in value) + "]"
    if isinstance(value, dict):
        items = sorted(value.items(), key=lambda kv: kv[0])
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + canonical_dumps(v) for k, v in items) + "}"
    raise TypeError(f"unsupported JSON value type {type(value).__name__}")


def canonical_bytes(value: Any) -> bytes:
    return canonical_dumps(value).encode("utf-8")


def canonical_sha256(value: Any) -> str:
    return sha256_hex(canonical_bytes(value))


def to_jsonable(value: Any) -> Any:
    """Convert parsed values (with Decimals) to a structure json.dumps accepts.

    Decimals become strings so precision is never lost when stored as JSON text
    (e.g. previous/current values in ``claim_changes``).
    """
    if isinstance(value, Decimal):
        return _format_number(value)
    if isinstance(value, list):
        return [to_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: to_jsonable(v) for k, v in value.items()}
    return value


def json_text(value: Any) -> str:
    return json.dumps(to_jsonable(value), ensure_ascii=False, sort_keys=True)
