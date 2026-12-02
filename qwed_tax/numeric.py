import math
from contextlib import contextmanager
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    Rounded,
    localcontext,
)
from typing import Any, Iterable, Iterator, Optional, Tuple

# Arithmetic whose result is compared for exact equality with a claim must not
# round silently. The default Decimal context keeps 28 significant digits, so
# e.g. 30000 + 1E-28 rounds to 30000 and can flip a threshold check. Under this
# context any operation that would round, overflow or divide by zero raises.
EXACT_DIGITS = 1000

_EXACT_CONTEXT = Context(
    prec=EXACT_DIGITS,
    rounding=ROUND_HALF_EVEN,
    traps=[InvalidOperation, DivisionByZero, Overflow, Inexact, Rounded],
)
# The same, except that dropping only zeros (Rounded without Inexact) is
# allowed: the value stays exact. Used where only the value matters, such as
# a sum whose carry adds trailing zeros past the precision.
_EXACT_VALUE_CONTEXT = Context(
    prec=EXACT_DIGITS,
    rounding=ROUND_HALF_EVEN,
    traps=[InvalidOperation, DivisionByZero, Overflow, Inexact],
)


def parse_decimal_field(value: Any, field_name: str) -> Tuple[Optional[Decimal], Optional[str]]:
    """Parse a numeric input into a finite Decimal without raising.

    Returns (value, None), or (None, reason) where reason is a fixed message
    built from the field name only, safe to return to callers.
    """
    if isinstance(value, bool):
        return None, f"{field_name} must be a numeric value."

    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None, f"{field_name} must be a numeric value."

    if not parsed.is_finite():
        return None, f"{field_name} must be a finite numeric value."

    return parsed, None


def parse_decimal_input(value: Any, field_name: str) -> Decimal:
    """Parse a numeric input into a finite Decimal or raise ValueError."""
    parsed, reason = parse_decimal_field(value, field_name)
    if reason is not None:
        raise ValueError(reason)
    return parsed


def within_exact_range(value: Decimal) -> bool:
    """True when value has at most EXACT_DIGITS digits either side of the point.

    Values outside this range cannot take part in exact arithmetic, and
    formatting them in fixed-point notation (decimal_text) could expand a
    short input such as "1E-999999999" into gigabytes.
    """
    return value.adjusted() < EXACT_DIGITS and value.as_tuple().exponent >= -EXACT_DIGITS


def minimal_decimal(value: Decimal) -> Decimal:
    """The same finite value with trailing coefficient zeros stripped.

    Exact and independent of any decimal context: "1000.00" becomes 1E+3 and
    every zero ("0E-1000", "-0") becomes 0. Exact arithmetic on minimal forms
    cannot fail just because an operand carried padding zeros.
    """
    sign, digits, exponent = value.as_tuple()
    if not any(digits):
        return Decimal(0)
    kept = len(digits)
    while digits[kept - 1] == 0:
        kept -= 1
    return Decimal((sign, digits[:kept], exponent + len(digits) - kept))


def decimal_evidence(value: Decimal) -> str:
    """Canonical text for a finite Decimal in audit evidence.

    Equal values always give the same text ("1E+3", "1000" and "1000.00" all
    give "1000"), independent of the caller's decimal context, so a proof_ref
    depends on the value and not on how it was spelled. Within the exact
    range the text is plain fixed-point; outside it, a compact scientific
    form, so a short input like "1E-999999999" cannot expand to gigabytes.
    """
    canonical = minimal_decimal(value)
    sign, digits, exponent = canonical.as_tuple()
    if not any(digits):
        return "0"
    if within_exact_range(canonical):
        return format(canonical, "f")
    return f"{'-' if sign else ''}{''.join(map(str, digits))}E{exponent}"


def same_decimal_values(values: Iterable[Any]) -> bool:
    """True when every value parses as the same finite Decimal.

    Used by to_diagnostic() to check that a claim, the computed value and
    their copies in the audit trace agree. Only str, int and Decimal are
    accepted, as for claims; a missing, float, bool or malformed value gives
    False (fail closed).
    """
    parsed = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
            return False
        candidate, reason = parse_decimal_field(value, "value")
        if reason is not None:
            return False
        parsed.append(candidate)
    return bool(parsed) and all(item == parsed[0] for item in parsed)


def decimal_text(value: Decimal) -> str:
    """Return a stable plain-string representation for Decimal outputs."""
    return format(value, "f")


# Fixed, caller-safe reason for a computation that exact_arithmetic() or
# exact_quotient() refused.
INEXACT_ARITHMETIC_MESSAGE = (
    "Inputs cannot be computed exactly: the result would be rounded or is out of range."
)


@contextmanager
def exact_arithmetic(allow_dropped_zeros: bool = False) -> Iterator[None]:
    """Run Decimal arithmetic that is either exact or raises ValueError.

    With allow_dropped_zeros, a result whose coefficient loses only trailing
    zeros is accepted, since its value is still exact; losing a nonzero digit
    still raises.
    """
    context = _EXACT_VALUE_CONTEXT if allow_dropped_zeros else _EXACT_CONTEXT
    try:
        with localcontext(context):
            yield
    except DecimalException as exc:
        raise ValueError(INEXACT_ARITHMETIC_MESSAGE) from exc


def _coefficient(value: Decimal) -> int:
    """The integer coefficient of a finite Decimal, exactly (no context)."""
    return int(Decimal((0, value.as_tuple().digits, 0)))


def _terminates(dividend: Decimal, divisor: Decimal) -> bool:
    """True when dividend / divisor has a finite decimal expansion.

    The quotient is (c1 / c2) * 10**k for the coefficients c1, c2, so it
    terminates exactly when c2 / gcd(c1, c2) has no prime factors but 2 and 5.
    The exponents are never expanded, so huge exponents cost nothing.
    """
    c1, c2 = _coefficient(dividend), _coefficient(divisor)
    if c1 == 0:
        return True
    remainder = c2 // math.gcd(c1, c2)
    for factor in (2, 5):
        while remainder % factor == 0:
            remainder //= factor
    return remainder == 1


def exact_quotient(dividend: Decimal, divisor: Decimal) -> Optional[Decimal]:
    """Return dividend / divisor when it is a terminating decimal, else None.

    Raises ValueError when the division cannot be attempted (zero divisor),
    or when the quotient terminates but is outside the exact precision or
    exponent range, so it cannot be represented exactly.
    """
    try:
        with localcontext(_EXACT_CONTEXT):
            return dividend / divisor
    except Overflow as exc:
        raise ValueError(INEXACT_ARITHMETIC_MESSAGE) from exc
    except (Inexact, Rounded) as exc:
        if _terminates(dividend, divisor):
            raise ValueError(INEXACT_ARITHMETIC_MESSAGE) from exc
        return None
    except DecimalException as exc:
        raise ValueError(INEXACT_ARITHMETIC_MESSAGE) from exc
