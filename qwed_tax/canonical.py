"""RFC 8785 (JSON Canonicalization Scheme) serialization for proof_ref hashing (#58).

One canonical form for every proof_ref in the package, so equal evidence
always hashes the same: object keys sorted by UTF-16 code units, no
whitespace, strings as UTF-8, and numbers written the way ECMAScript writes
an IEEE-754 double (so 1 and 1.0 are both "1").

Values that have no single canonical form are refused with ValueError
instead of being hashed: NaN and Infinity, integers that a double cannot
hold exactly, non-string object keys, duplicate object keys, unpaired
UTF-16 surrogates, any type other than None, bool, int, float, str, list,
tuple and a mapping (an object that only claims one of these through its
__class__, as a Mock(spec=bool) does, included), and a mapping or sequence
that raises while it is read.
Arrays and objects nested more than MAX_DEPTH levels deep, which includes
any cyclic value, are refused too, so no input can raise RecursionError,
and so is a payload holding more than MAX_VALUES values: one that repeats
a shared container (a tuple of a tuple of ..., each held twice) has text
exponentially longer than itself.

Integers are written as the IEEE-754 double they equal, as RFC 8785
requires. One above 2**53 is accepted only when a double holds it exactly,
and its canonical text can then differ from its digits: 2**68 is written
295147905179352830000. Python's json module and a binary64 JSON parser
both read a result back so that it hashes the same, but code that parses
the canonical text itself as an exact integer does not. The guards record
amounts as decimal strings, so their traces carry no such integers.

This is a port of the canonicalizer in qwed-verification
(src/qwed_new/core/verification_context.py, _canonical_json), which hashes
VerificationContext documents. QWED-Tax does not depend on that package,
so the code is carried here rather than imported. It adds the depth bound,
the value budget,
the duplicate-key check, ValueError for a value that raises while it is
read, reading each value's type from type(value) rather than its __class__,
and writing a str, int or float subclass (keys included) as its plain
value; for plain dicts and lists the output is the same.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any, Tuple

# Deepest array/object nesting accepted. Audit traces nest a few levels; a
# cyclic value never ends, so it is refused here instead of exhausting the
# interpreter stack.
MAX_DEPTH = 100

# Most values (scalars, arrays and objects, each counted) written for one
# payload. Audit traces hold dozens; the bound keeps hashing a payload
# that repeats a shared container linear instead of exponential.
MAX_VALUES = 100_000


def has_unpaired_surrogate(text: str) -> bool:
    """True when text holds a UTF-16 surrogate code point (U+D800-U+DFFF).

    A Python str holds code points, and a supplementary character such as
    U+1F600 is one code point (json.loads and UTF-8 decoding produce it), so
    a surrogate code point in a str is never half of a valid pair, even
    when a high and a low one sit next to each other. Such text has no UTF-8
    form, so it has no canonical JSON form either; the qwed-verification
    canonicalizer refuses it the same way. Guards use this to refuse caller
    text before retaining it in evidence.

    A str subclass is read as its plain text, so its own __iter__ can
    neither hide a surrogate nor raise here (cubic on #103).
    """
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in str.__str__(text))


def _reject_unpaired_surrogates(value: str) -> None:
    if has_unpaired_surrogate(value):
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


class _Budget:
    """Values left to write in one payload (MAX_VALUES)."""

    __slots__ = ("left",)

    def __init__(self) -> None:
        self.left = MAX_VALUES

    def spend(self) -> None:
        self.left -= 1
        self.ensure(0)

    def ensure(self, needed: int) -> None:
        """Refuse unless needed more values can still be written."""
        if needed > self.left:
            raise ValueError(f"proof_ref payload holds more than {MAX_VALUES} values")


def _canonical_object(value: Mapping[Any, Any], depth: int, budget: _Budget) -> str:
    # One read of the mapping, so the keys checked are the keys written.
    entries = []
    names = set()
    for key, item in value.items():
        # Each entry spends at least one value when written, so a mapping
        # with more entries than the budget has left, or whose items()
        # never ends, is refused while it is read (cubic on #103).
        budget.ensure(len(entries) + 1)
        if not issubclass(type(key), str):
            raise ValueError(f"non-string object key not allowed in proof_ref payload: {key!r}")
        # The key's plain text is what is checked, sorted and written, so a
        # str subclass cannot change any of them (its encode, __eq__ or
        # __hash__), even in a dict. RFC 8785 output has unique member names.
        name = str.__str__(key)
        _reject_unpaired_surrogates(name)
        if name in names:
            raise ValueError(f"duplicate object key not allowed in proof_ref payload: {name!r}")
        names.add(name)
        entries.append((name, item))
    entries.sort(key=lambda entry: entry[0].encode("utf-16-be"))
    return "{" + ",".join(
        _canonical_string(name) + ":" + _canonical(item, depth, budget) for name, item in entries
    ) + "}"


def _canonical(value: Any, depth: int, budget: _Budget) -> str:
    # Every value counts, so shared containers cannot multiply the work
    # past MAX_VALUES (Devin, cubic on #103).
    budget.spend()
    # The type comes from type(value), never from the object's own
    # __class__, which isinstance falls back to: an object that only claims
    # a type (a Mock(spec=bool) does) is not written as that type
    # (CodeRabbit on #103). Real subclasses still match.
    kind = type(value)
    if value is None:
        return "null"
    if kind is bool:
        return "true" if value is True else "false"
    # A subclass of int, float or str is written as its plain value (the
    # base type's own conversion), so its overrides (__float__, __ne__,
    # __abs__, __repr__, encode) cannot change the text.
    if issubclass(kind, int):
        return _canonical_int(int.__int__(value))
    if issubclass(kind, float):
        return _canonical_float(float.__float__(value))
    if issubclass(kind, str):
        return _canonical_string(str.__str__(value))
    if issubclass(kind, (list, tuple, Mapping)):
        if depth >= MAX_DEPTH:
            raise ValueError(
                f"proof_ref payload is nested more than {MAX_DEPTH} levels deep, or is cyclic"
            )
        if issubclass(kind, Mapping):
            return _canonical_object(value, depth + 1, budget)
        return "[" + ",".join(_canonical(item, depth + 1, budget) for item in value) + "]"
    raise ValueError(f"unsupported type in proof_ref payload: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """The RFC 8785 serialization of value, or ValueError if it has none."""
    try:
        return _canonical(value, 0, _Budget())
    except ValueError:
        raise
    except RecursionError:
        # Only reachable when the caller's own stack is already near the
        # interpreter limit; the depth bound keeps ordinary calls far below it.
        raise ValueError("proof_ref payload is nested too deeply to serialize") from None
    except Exception as exc:
        # A caller's mapping or sequence failed while being read (its
        # items() or __iter__ raised), so the value has no canonical form.
        raise ValueError(f"proof_ref payload could not be read: {type(exc).__name__}") from exc


__all__ = ["MAX_DEPTH", "MAX_VALUES", "canonical_json", "has_unpaired_surrogate"]
