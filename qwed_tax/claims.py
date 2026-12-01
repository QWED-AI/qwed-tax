"""
Parsing for caller-supplied claims (#18, #75).

A guard returns ``verified: True`` only when a claim equals the value the guard
computed. A claim is compared for exact equality, so these parsers reject any
input that a different parser could read as a different value, instead of
interpreting it.
"""

import re
from decimal import Decimal
from typing import Any, Mapping, Optional

from qwed_tax.numeric import EXACT_DIGITS, within_exact_range

_INT_CLAIM_LIMIT = 10**EXACT_DIGITS

# A claimed amount in string form: ASCII digits with an optional fractional
# part. Python's Decimal also accepts signs, exponents ("1e3"), underscores
# ("10_000"), surrounding whitespace and non-ASCII digits ("１０００"), which
# other parsers (JavaScript's parseInt, for one) read differently, so those
# are rejected. re.ASCII is load-bearing: without it \d matches any Unicode
# decimal digit.
_CLAIM_AMOUNT_PATTERN = re.compile(r"\d+(?:\.\d+)?", re.ASCII)

# A claimed enum value: ASCII letters, digits, spaces, hyphens and underscores.
# Separators are ignored and case is folded, as for ClassificationGuard claims.
_CLAIM_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9 _-]+")
_CLAIM_TOKEN_SEPARATORS = re.compile(r"[ _-]+")


def invalid_amount_claim_message(field_name: str) -> str:
    """Fixed, caller-safe reason for a claimed amount that failed to parse."""
    return (
        f"Invalid {field_name}. Expected a non-negative plain decimal string such as "
        "\"1000.50\", an int or a Decimal (no float, boolean, sign, exponent, "
        "separators or whitespace)."
    )


def parse_claimed_amount(value: Any, field_name: str) -> Decimal:
    """Parse a claimed non-negative amount for exact comparison.

    Accepts a plain ASCII decimal string ("10000", "10000.00"), an int, or a
    finite Decimal. Rejects bool, float (binary, not an exact decimal) and
    every other type. Raises ValueError on anything else.
    """
    if isinstance(value, (bool, float)):
        raise ValueError(
            f"{field_name} must be a decimal string, int or Decimal "
            "(floats and booleans are not accepted as claims)."
        )
    if isinstance(value, str):
        if not _CLAIM_AMOUNT_PATTERN.fullmatch(value):
            raise ValueError(
                f"{field_name} must be a plain decimal string such as \"1000\" or "
                "\"1000.50\" (ASCII digits only; no sign, exponent, separators or whitespace)."
            )
        parsed = Decimal(value)
    elif isinstance(value, int):
        # int.__index__ reads the plain value even for an int subclass, and
        # the bound keeps a huge int from a slow Decimal conversion.
        as_int = int.__index__(value)
        if not -_INT_CLAIM_LIMIT < as_int < _INT_CLAIM_LIMIT:
            raise ValueError(f"{field_name} is out of the supported range.")
        parsed = Decimal(as_int)
    elif isinstance(value, Decimal):
        # Copy into a plain Decimal so a subclass cannot bring its own
        # __eq__ / __ne__ / is_finite to the comparison.
        parsed = Decimal(value)
        if not parsed.is_finite():
            raise ValueError(f"{field_name} must be a finite value.")
    else:
        raise ValueError(f"{field_name} must be a decimal string, int or Decimal.")

    if parsed < 0:
        raise ValueError(f"{field_name} must be non-negative.")
    # Guards format claims in fixed-point notation, so a short Decimal with a
    # huge exponent (Decimal("1E+999999999")) would expand to gigabytes.
    if not within_exact_range(parsed):
        raise ValueError(f"{field_name} is out of the supported range.")
    return parsed


def is_valid_claimed_amount(value: Any) -> bool:
    """True when value would be accepted by parse_claimed_amount."""
    try:
        parse_claimed_amount(value, "claim")
    except ValueError:
        return False
    return True


def canonical_claim_token(value: Any, vocabulary: Mapping[str, str]) -> Optional[str]:
    """Map a claimed enum value through a closed vocabulary, or return None.

    ``vocabulary`` maps upper-case keys with separators removed (for example
    "NONRESIDENT") to the canonical value. The claim must be ASCII: case
    mapping of some non-ASCII letters yields ASCII ("ı".upper() == "I",
    "ﬂ".upper() == "FL"), so look-alikes would otherwise match.
    """
    if not isinstance(value, str) or not value.isascii():
        return None
    stripped = value.strip(" \t\r\n")
    if not _CLAIM_TOKEN_PATTERN.fullmatch(stripped):
        return None
    return vocabulary.get(_CLAIM_TOKEN_SEPARATORS.sub("", stripped).upper())
