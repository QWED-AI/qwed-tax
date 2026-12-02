from decimal import Decimal
from typing import Any, Dict

from qwed_tax.numeric import INEXACT_ARITHMETIC_MESSAGE, decimal_text, exact_arithmetic, parse_bounded_decimal_field

class TransferPricingGuard:
    """
    Deterministic Guard for Cross-Border / Related Party Pricing (Arm's Length Price).
    Ref: OECD Guidelines, US Sec 482, India Sec 92C.
    """

    def verify_arms_length_price(self,
                               transaction_price: Any,
                               benchmark_price: Any,
                               method: str = "CUP",
                               tolerance_percent: Any = Decimal("3.0")) -> Dict[str, Any]:
        """
        Verify if a transaction price is within the 'Arm's Length' range.

        Args:
            transaction_price: The actual price charged to/by related party.
            benchmark_price: The Arm's Length Price (ALP) determined by analysis.
            method: Transfer Pricing Method used (e.g., CUP - Comparable Uncontrolled Price).
            tolerance_percent: Safe harbour tolerance (e.g., India allows 1% or 3%).
        """
        # Bounded, so no input can expand in the messages below (#68). Each
        # reason is a fixed message built from the field name.
        parsed = []
        reason = None
        for name, raw in (("transaction_price", transaction_price), ("benchmark_price", benchmark_price),
                          ("tolerance_percent", tolerance_percent)):
            value, reason = parse_bounded_decimal_field(raw, name)
            if reason is not None:
                break
            parsed.append(value)
        if reason is not None:
            return {
                "verified": False,
                "risk": "INVALID_NUMERIC_INPUT",
                "message": reason,
                "safe_harbour_range": [],
                "potential_adjustment": "0",
            }

        # Calculate Safe Harbour Range
        # Lower bound = ALP * (1 - tolerance)
        # Upper bound = ALP * (1 + tolerance)

        tx_price, alp_price, tolerance_value = parsed

        # Exact arithmetic, so the range is not rounded silently; a range that
        # cannot be computed exactly fails closed (#69).
        try:
            with exact_arithmetic(allow_dropped_zeros=True):
                tolerance = tolerance_value / Decimal("100")
                lower_bound = alp_price * (Decimal("1") - tolerance)
                upper_bound = alp_price * (Decimal("1") + tolerance)
                adjustment = alp_price - tx_price
                tolerance_shown = tolerance * Decimal("100")
        except ValueError:
            return {
                "verified": False,
                "risk": "INVALID_NUMERIC_INPUT",
                "message": INEXACT_ARITHMETIC_MESSAGE,
                "safe_harbour_range": [],
                "potential_adjustment": "0",
            }

        if lower_bound <= tx_price <= upper_bound:
            return {
                "verified": True,
                "message": (
                    f"Transaction price {decimal_text(tx_price)} is within Safe Harbour range "
                    f"({decimal_text(lower_bound)} - {decimal_text(upper_bound)}) of ALP {decimal_text(alp_price)}."
                ),
                "safe_harbour_range": [decimal_text(lower_bound), decimal_text(upper_bound)],
                "potential_adjustment": "0",
            }
        else:
            # Adjustment Required (Primary Adjustment)
            # Typically, tax authorities adjust TO the ALP, not the bound.

            # Logic depends on whether it's income or expense.
            # Assuming 'transaction_price' is Income received.
            # If Expense paid, logic inverts.
            # For simplicity in this guard, we flag deviation magnitude.

            return {
                "verified": False,
                "risk": "TRANSFER_PRICING_ADJUSTMENT",
                "message": (
                    f"Price {decimal_text(tx_price)} deviates from ALP {decimal_text(alp_price)} "
                    f"beyond {decimal_text(tolerance_shown)}% tolerance."
                ),
                "safe_harbour_range": [decimal_text(lower_bound), decimal_text(upper_bound)],
                "potential_adjustment": decimal_text(adjustment),
            }
