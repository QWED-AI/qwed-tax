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
from typing import Any, Iterator, Optional

# Arithmetic whose result is compared for exact equality with a claim must not
# round silently. The default Decimal context keeps 28 significant digits, so
# e.g. 30000 + 1E-28 rounds to 30000 and can flip a threshold check. Under this
# context any operation that would round, overflow or divide by zero raises.
_EXACT_CONTEXT = Context(
    prec=1000,
    rounding=ROUND_HALF_EVEN,
    traps=[InvalidOperation, DivisionByZero, Overflow, Inexact, Rounded],
)


def parse_decimal_input(value: Any, field_name: str) -> Decimal:
    """Parse a numeric input into a finite Decimal or raise ValueError."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a numeric value.")

    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field_name} must be a numeric value.") from exc

    if not parsed.is_finite():
        raise ValueError(f"{field_name} must be a finite numeric value.")

    return parsed


def decimal_text(value: Decimal) -> str:
    """Return a stable plain-string representation for Decimal outputs."""
    return format(value, "f")


@contextmanager
def exact_arithmetic() -> Iterator[None]:
    """Run Decimal arithmetic that is either exact or raises ValueError."""
    try:
        with localcontext(_EXACT_CONTEXT):
            yield
    except DecimalException as exc:
        raise ValueError(
            "Inputs cannot be computed exactly: the result would be rounded or is out of range."
        ) from exc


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
