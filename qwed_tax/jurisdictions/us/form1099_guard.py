from decimal import Decimal
from ...models import ContractorPayment, PaymentType

# Threshold table: payment_type -> (form, threshold)
_FILING_RULES = {
    PaymentType.NON_EMPLOYEE_COMPENSATION: ("1099-NEC", Decimal("600.00")),
    PaymentType.RENT: ("1099-MISC", Decimal("600.00")),
    PaymentType.ROYALTIES: ("1099-MISC", Decimal("10.00")),
    PaymentType.ATTORNEY_FEES: ("1099-MISC", Decimal("600.00")),
}

class Form1099Guard:
    """
    Verifies IRS 1099 Filing Requirements.
    Determines if logic requires filing 1099-NEC or 1099-MISC.
    """

    def verify_filing_requirement(self, payment: ContractorPayment):
        """
        Returns which form (if any) is required based on payment type and amount.
        Reference: IRS Instructions for Forms 1099-MISC and 1099-NEC.

        ``filing_required`` is one of:

        - ``True``: the amount meets the threshold; ``form`` names the form.
        - ``False``: the amount is below the threshold; ``form`` is None.
        - ``"UNVERIFIABLE"`` (a string, not a bool): the guard cannot answer,
          because no rule is configured for the payment type, or the amount
          is negative or non-finite. ``form`` is None. Callers must check for
          this value explicitly; it is truthy, so ``if filing_required:``
          would wrongly read it as "filing required".
        """
        amount = payment.amount
        ptype = payment.payment_type

        rule = _FILING_RULES.get(ptype)
        if rule is None:
            return {
                "filing_required": "UNVERIFIABLE",
                "form": None,
                "reason": f"No filing rule configured for payment type '{ptype}'. Cannot verify filing requirement — manual determination required.",
            }

        # A negative or non-finite amount is malformed, not "below the
        # threshold": answering "no filing required" would be a guess (#66).
        if not isinstance(amount, Decimal) or not amount.is_finite() or amount < 0:
            return {
                "filing_required": "UNVERIFIABLE",
                "form": None,
                "reason": "Payment amount must be a finite, non-negative value. Cannot verify filing requirement.",
            }

        form_name, threshold = rule
        if amount >= threshold:
            return {
                "filing_required": True,
                "form": form_name,
                "reason": f"{ptype.value} (${amount}) >= ${threshold}"
            }

        return {
            "filing_required": False,
            "form": None,
            "reason": f"{ptype.value} (${amount}) below threshold (${threshold})"
        }
