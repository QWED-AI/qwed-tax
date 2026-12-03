"""RFC 8785 (JSON Canonicalization Scheme) serialization for proof_ref hashing (#58).

One canonical form for every proof_ref in the package, so equal evidence
always hashes the same: object keys sorted by UTF-16 code units, no
whitespace, strings as UTF-8, and numbers written the way ECMAScript writes
an IEEE-754 double (so 1 and 1.0 are both "1").

Values that have no single canonical form are refused with ValueError
instead of being hashed: NaN and Infinity, integers that a double cannot
hold exactly, non-string object keys, unpaired UTF-16 surrogates, and any
type other than None, bool, int, float, str, list, tuple and a mapping.

This is a port of the canonicalizer in qwed-verification
(src/qwed_new/core/verification_context.py, _canonical_json), which hashes
VerificationContext documents. QWED-Tax does not depend on that package,
so the code is carried here rather than imported.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any, Tuple


def _reject_unpaired_surrogates(value: str) -> None:
    for ch in value:
        if 0xD800 <= ord(ch) <= 0xDFFF:
            raise ValueError(f"unpaired UTF-16 surrogate not allowed in proof_ref payload: {value!r}")


def _parse_es_decimal(value: float) -> Tuple[int, int]:
    # repr() is the shortest string that round-trips, the same digits
    # ECMAScript's Number.prototype.toString chooses.
    text = repr(abs(value))
    if "e" in text:
        mantissa, exponent = text.split("e")
        e10 = int(exponent)
    else:
        mantissa = text
        e10 = 0
    if "." in mantissa:
        whole, fraction = mantissa.split(".")
        digits = whole + fraction
        coefficient = int(digits) if digits.lstrip("0") else 0
        e10 -= len(fraction)
    else:
        coefficient = int(mantissa)
    while coefficient > 0 and coefficient % 10 == 0:
        coefficient //= 10
        e10 += 1
    return coefficient, e10


def _format_es_decimal(coefficient: int, e10: int) -> str:
    if coefficient == 0:
        return "0"
    digits = str(coefficient)
    k = len(digits)
    n = e10 + k
    if k <= n <= 21:
        return digits + "0" * (n - k)
    if 0 < n <= 21:
        return digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return "0." + "0" * (-n) + digits
    exponent = n - 1
    sign = "+" if exponent >= 0 else "-"
    if k == 1:
        return digits + "e" + sign + str(abs(exponent))
    return digits[0] + "." + digits[1:] + "e" + sign + str(abs(exponent))


def _es_number_to_string(value: float) -> str:
    text = _format_es_decimal(*_parse_es_decimal(value))
    if value < 0 and text != "0":
        return "-" + text
    return text


def _canonical_int(value: int) -> str:
    try:
        as_float = float(value)
    except OverflowError as exc:
        raise ValueError(f"integer not representable as an IEEE-754 double: {value!r}") from exc
    if int(as_float) != value:
        raise ValueError(f"integer not representable as an IEEE-754 double: {value!r}")
    return _es_number_to_string(as_float)


def _canonical_float(value: float) -> str:
    if not math.isfinite(value):
        raise ValueError(f"non-finite number not allowed in proof_ref payload: {value!r}")
    return _es_number_to_string(value)


def _canonical_string(value: str) -> str:
    _reject_unpaired_surrogates(value)
    return json.dumps(value, ensure_ascii=False)


def _canonical_object(value: Mapping[Any, Any]) -> str:
    for key in value:
        if not isinstance(key, str):
            raise ValueError(f"non-string object key not allowed in proof_ref payload: {key!r}")
        _reject_unpaired_surrogates(key)
    items = sorted(value.items(), key=lambda item: item[0].encode("utf-16-be"))
    return "{" + ",".join(_canonical_string(key) + ":" + canonical_json(item) for key, item in items) + "}"


def canonical_json(value: Any) -> str:
    """The RFC 8785 serialization of value, or ValueError if it has none."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return _canonical_int(value)
    if isinstance(value, float):
        return _canonical_float(value)
    if isinstance(value, str):
        return _canonical_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, Mapping):
        return _canonical_object(value)
    raise ValueError(f"unsupported type in proof_ref payload: {type(value).__name__}")


__all__ = ["canonical_json"]
