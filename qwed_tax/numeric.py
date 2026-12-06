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
    except Exception:
        # Not a number, or an object whose own __str__ raises: neither has
        # a numeric value, and this never raises (#109 review).
        return None, f"{field_name} must be a numeric value."

    if not parsed.is_finite():
        return None, f"{field_name} must be a finite numeric value."

    return parsed, None


def _plain_text(value: Any, kind: type) -> str:
    """str(value), read through the base type for text and numbers."""
    if kind is bool or value is None:
        return str(value)
    if issubclass(kind, str):
        return str.__str__(value)
    if issubclass(kind, int):
        return int.__repr__(value)
    if issubclass(kind, float):
        return float.__repr__(value)
    if issubclass(kind, Decimal):
        return Decimal.__str__(value)
    return str.__str__(str(value))


def parse_decimal_input(value: Any, field_name: str) -> Decimal:
    """Parse a numeric input into a finite Decimal or raise ValueError."""
    parsed, reason = parse_decimal_field(value, field_name)
    if reason is not None:
        raise ValueError(reason)
    return parsed


def within_exact_range(value: Decimal) -> bool:
    """True when value has at most EXACT_DIGITS digits either side of the point.

    Values outside this range cannot take part in exact arithmetic, and
    formatting them in fixed-point notation could expand a short input such
    as "1E-999999999" into gigabytes. A non-finite value is never in range.
    """
    if not value.is_finite():
        return False
    return value.adjusted() < EXACT_DIGITS and value.as_tuple().exponent >= -EXACT_DIGITS


# The longest text an in-range number needs: 2 * EXACT_DIGITS digits, plus a
# sign, a point, an exponent and some padding. Longer text is refused before
# it is parsed.
_MAX_NUMBER_TEXT = 2 * EXACT_DIGITS + 64
# An int with more bits than this has more than EXACT_DIGITS digits.
_MAX_INT_BITS = int(EXACT_DIGITS * 3.33) + 8


def parse_bounded_decimal_field(value: Any, field_name: str) -> Tuple[Optional[Decimal], Optional[str]]:
    """parse_decimal_field, plus the exact range: (value, None) or (None, reason).

    A value with more than EXACT_DIGITS digits either side of the point
    ("1E+999999", "1E-999999") is refused before any arithmetic or
    formatting can overflow, run out of precision or expand it (#68, #69).
    Over-long text and huge ints are refused before they are parsed, so
    rejecting them costs little; an int is converted without str(), which
    raises past the interpreter's 4300-digit limit. The reason is a fixed
    message built from the field name only.
    """
    out_of_range = f"{field_name} is outside the supported numeric range."
    if isinstance(value, str) and len(value) > _MAX_NUMBER_TEXT:
        return None, out_of_range
    if isinstance(value, int) and not isinstance(value, bool):
        if value.bit_length() > _MAX_INT_BITS:
            return None, out_of_range
        parsed, reason = Decimal(value), None
    else:
        parsed, reason = parse_decimal_field(value, field_name)
    if reason is None and not within_exact_range(parsed):
        return None, out_of_range
    return parsed, reason


def parse_bounded_decimal(value: Any, field_name: str) -> Decimal:
    """parse_bounded_decimal_field, raising ValueError with the fixed reason."""
    parsed, reason = parse_bounded_decimal_field(value, field_name)
    if reason is not None:
        raise ValueError(reason)
    return parsed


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


# What safe_text() shows for a value whose own __str__ raises.
_UNSHOWN = "<value that cannot be shown>"


def safe_text(value: Any, limit: int = 100) -> str:
    """A short text form of a caller-supplied value, for traces and messages.

    str() of an int past the interpreter's digit limit raises ValueError, so
    an error path that echoes the raw input could raise again; this never
    raises and never returns more than `limit` characters. A subclass of
    str, int, float or Decimal is shown as its plain value (the base type's
    own conversion), and a value whose own __str__ raises, or returns a str
    subclass, cannot make this raise (cubic, CodeRabbit on #109).
    """
    kind = type(value)
    try:
        text = _plain_text(value, kind)
    except ValueError:
        if issubclass(kind, int):
            return "<int too large to display>"
        return _UNSHOWN
    except Exception:
        return _UNSHOWN
    return text if len(text) <= limit else text[:limit] + "..."


def decimal_text(value: Decimal) -> str:
    """Return a stable plain-string representation for Decimal outputs.

    Within the exact range this is plain fixed-point. Outside it, and for a
    non-finite value, it is the compact scientific form str() gives, so no
    caller can turn a short input such as "1E+999999" into a megabyte string
    (#68). Guards also refuse such inputs; this is the safety net.
    """
    if within_exact_range(value):
        return format(value, "f")
    return str(value)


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


# Wide enough that rounding any product of two in-range values to a fixed
# exponent never runs out of precision.
_ROUNDING_CONTEXT = Context(
    prec=4 * EXACT_DIGITS + 10,
    rounding=ROUND_HALF_EVEN,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


def quantize_decimal(value: Decimal, exponent: Decimal, rounding: str) -> Decimal:
    """value rounded to exponent's places with the given rounding mode.

    Done in a context wide enough for any in-range value, so it does not hit
    the default 28-digit precision (InvalidOperation at about 1E+26). Any
    Decimal error still raises ValueError with the fixed inexact message.
    """
    try:
        with localcontext(_ROUNDING_CONTEXT):
            return value.quantize(exponent, rounding=rounding)
    except DecimalException as exc:
        raise ValueError(INEXACT_ARITHMETIC_MESSAGE) from exc


# An in-range value has at most 2 * EXACT_DIGITS significant digits, so the
# product of two of them always fits this precision.
_PRODUCT_CONTEXT = Context(
    prec=4 * EXACT_DIGITS + 10,
    rounding=ROUND_HALF_EVEN,
    traps=[InvalidOperation, DivisionByZero, Overflow, Inexact, Rounded],
)


def exact_product(left: Decimal, right: Decimal) -> Decimal:
    """left * right, exactly, for two values within the exact range.

    exact_arithmetic() refuses a product wider than EXACT_DIGITS digits, such
    as 1000 nines times 0.4; this one never rounds an in-range product. For
    an input outside the range it raises ValueError with the fixed inexact
    message instead of rounding.
    """
    if not (within_exact_range(left) and within_exact_range(right)):
        raise ValueError(INEXACT_ARITHMETIC_MESSAGE)
    with localcontext(_PRODUCT_CONTEXT):
        return left * right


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
