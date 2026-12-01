from typing import Any, Dict, Optional

from z3 import Solver, Bool, Implies, Not, And, sat, is_true
from enum import Enum

from qwed_tax.claims import canonical_claim_token

class TransactionType(str, Enum):
    INTRADAY = "INTRADAY"
    DELIVERY = "DELIVERY"
    F_O = "F_O" # Futures & Options

# Closed vocabulary for claimed_head (case-insensitive; spaces, hyphens and
# underscores ignored). A bare "CAPITAL_GAINS" is not accepted: it does not
# say whether the gain is short or long term.
_HEAD_CLAIMS: Dict[str, str] = {
    "SPECULATIVEBUSINESS": "SPECULATIVE_BUSINESS",
    "STCG": "STCG",
    "LTCG": "LTCG",
}

class InvestmentGuard:
    """
    Verifies Classification of Stock Market Income for Indian Tax.
    Key Distinction: Intraday is SPECULATIVE BUSINESS INCOME (Slab Rate).
                     Delivery is CAPITAL GAINS (10%/15%).
    Source: Audit Trace 26525cd2c6b6
    """

    def verify_classification(
        self,
        tx_type: TransactionType,
        holding_period_days: int,
        claimed_head: Optional[Any] = None,
    ) -> dict:
        """
        Uses Z3 to determine the correct tax head, and verifies a claimed head
        against it.

        Returns verified=True only when ``claimed_head`` (SPECULATIVE_BUSINESS,
        STCG or LTCG) equals the head the guard determines. Without a claim the
        result carries the determined head with computed_only=True and
        verified=False (#18, #75). holding_period_days must be a non-negative
        integer.
        """
        if (
            isinstance(holding_period_days, bool)
            or not isinstance(holding_period_days, int)
            or holding_period_days < 0
        ):
            return {
                "classification": "Invalid Input",
                "verified": False,
                "error": "holding_period_days must be a non-negative integer.",
            }

        # Only INTRADAY and DELIVERY are modelled. Return Unknown here rather
        # than rely on Z3 leaving both unconstrained heads False for F_O or an
        # unrecognised type.
        if tx_type not in (TransactionType.INTRADAY, TransactionType.DELIVERY):
            return {"classification": "Unknown", "verified": False}

        s = Solver()

        # Variables
        is_intraday = Bool('is_intraday')
        is_delivery = Bool('is_delivery')

        # Outputs (Tax Heads)
        tax_head_speculative = Bool('head_speculative_business')
        tax_head_capital_gains = Bool('head_capital_gains')

        # Rules
        # Rule 1: Intraday is ALWAYS Speculative Business (Sec 43(5))
        s.add(Implies(is_intraday, tax_head_speculative))

        # Rule 2: Delivery is Capital Gains
        s.add(Implies(is_delivery, tax_head_capital_gains))

        # Rule 3: Mutually Exclusive Heads (Simplified)
        s.add(Not(And(tax_head_speculative, tax_head_capital_gains)))

        # Add Input Facts
        s.add(is_intraday == (tx_type == TransactionType.INTRADAY))
        s.add(is_delivery == (tx_type == TransactionType.DELIVERY))

        # Check
        if s.check() != sat:
            return {"classification": "Logic Error", "verified": False}

        m = s.model()
        is_spec = is_true(m[tax_head_speculative])
        is_cg = is_true(m[tax_head_capital_gains])

        if is_spec:
            result: Dict[str, Any] = {
                "classification": "Speculative Business Income",
                "tax_treatment": "Added to Total Income (Slab Rate)",
                "head": "SPECULATIVE_BUSINESS",
            }
        elif is_cg:
            term = "LTCG" if holding_period_days > 365 else "STCG"
            result = {
                "classification": f"Capital Gains ({term})",
                "tax_treatment": "Special Rates (10%/12.5% or 15%/20%)",
                "head": term,
            }
        else:
            return {"classification": "Unknown", "verified": False}

        if claimed_head is None:
            result.update(
                verified=False,
                computed_only=True,
                error=(
                    "Computed classification only. Provide claimed_head "
                    "(SPECULATIVE_BUSINESS, STCG or LTCG) for deterministic verification."
                ),
            )
            return result

        claimed = canonical_claim_token(claimed_head, _HEAD_CLAIMS)
        if claimed is None:
            result.update(
                verified=False,
                error="Invalid claimed_head. Expected SPECULATIVE_BUSINESS, STCG or LTCG.",
            )
            return result

        verified = claimed == result["head"]
        result.update(
            verified=verified,
            claimed_head=claimed,
            error=None if verified else (
                f"Classification mismatch: determined {result['head']}, claimed {claimed}."
            ),
        )
        return result
