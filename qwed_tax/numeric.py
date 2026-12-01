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
from typing import Any, Iterator, Optional, Tuple

# Arithmetic whose result is compared for exact equality with a claim must not
# round silently. The default Decimal context keeps 28 significant digits, so
# e.g. 30000 + 1E-28 rounds to 30000 and can flip a threshold check. Under this
# context any operation that would round, overflow or divide by zero raises.
_EXACT_CONTEXT = Context(
    prec=1000,
    rounding=ROUND_HALF_EVEN,
    traps=[InvalidOperation, DivisionByZero, Overflow, Inexact, Rounded],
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


def decimal_text(value: Decimal) -> str:
    """Return a stable plain-string representation for Decimal outputs."""
    return format(value, "f")


# Fixed, caller-safe reason for a computation that exact_arithmetic() or
# exact_quotient() refused.
INEXACT_ARITHMETIC_MESSAGE = (
    "Inputs cannot be computed exactly: the result would be rounded or is out of range."
)


@contextmanager
def exact_arithmetic() -> Iterator[None]:
    """Run Decimal arithmetic that is either exact or raises ValueError."""
    try:
        with localcontext(_EXACT_CONTEXT):
            yield
    except DecimalException as exc:
        raise ValueError(INEXACT_ARITHMETIC_MESSAGE) from exc


def exact_quotient(dividend: Decimal, divisor: Decimal) -> Optional[Decimal]:
    """Return dividend / divisor when it is a terminating decimal, else None.

    Raises ValueError when the division cannot be attempted (zero divisor,
    out-of-range result).
    """
    try:
        with localcontext(_EXACT_CONTEXT):
            return dividend / divisor
    except Overflow as exc:
        raise ValueError("Quotient is out of range.") from exc
    except (Inexact, Rounded):
        return None
    except DecimalException as exc:
        raise ValueError("Quotient cannot be computed.") from exc
