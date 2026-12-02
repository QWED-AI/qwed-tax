from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
import re
from typing import Any, Dict, List, Optional, Tuple

from qwed_tax.audit import (
    ITC_BLOCKED_17_5,
    ITC_ELIGIBLE,
    ITC_GIFT_THRESHOLD,
    ITC_INVALID_AMOUNT,
    ITC_PERSONAL_CONSUMPTION,
    ITC_TAX_ABOVE_MAXIMUM_RATE,
    ITC_UNKNOWN_CATEGORY,
    build_trace,
)
from qwed_tax.diagnostics import TaxDiagnosticResult
from qwed_tax.numeric import (
    decimal_evidence,
    decimal_text,
    exact_product,
    parse_decimal_field,
    quantize_decimal,
    within_exact_range,
)


# Closed vocabulary for expense_category (#66). A category is normalised
# (ASCII only; surrounding whitespace stripped; "&" read as "AND"; runs of
# spaces, hyphens and underscores folded to one "_"; upper case) and then
# looked up here. Anything not listed is UNKNOWN_CATEGORY: the guard cannot
# classify it, so it is never verified as eligible.
_GIFT = "GIFT_TO_EMPLOYEE"
_CATEGORY_ALIASES: Dict[str, str] = {
    # Blocked under CGST Act, Section 17(5)
    "FOOD_AND_BEVERAGE": "FOOD_AND_BEVERAGE",
    "FOOD_AND_BEVERAGES": "FOOD_AND_BEVERAGE",
    "FOOD_BEVERAGE": "FOOD_AND_BEVERAGE",
    "FOOD_BEVERAGES": "FOOD_AND_BEVERAGE",
    "CATERING": "CATERING",
    "CATERING_SERVICE": "CATERING",
    "CATERING_SERVICES": "CATERING",
    "OUTDOOR_CATERING": "CATERING",
    "RESTAURANT_SERVICE": "RESTAURANT_SERVICE",
    "RESTAURANT_SERVICES": "RESTAURANT_SERVICE",
    "RESTAURANT": "RESTAURANT_SERVICE",
    "RESTAURANTS": "RESTAURANT_SERVICE",
    "CLUB_MEMBERSHIP": "CLUB_MEMBERSHIP",
    "CLUB_MEMBERSHIPS": "CLUB_MEMBERSHIP",
    "HEALTH_INSURANCE": "HEALTH_INSURANCE",
    "LIFE_INSURANCE": "HEALTH_INSURANCE",
    "MOTOR_VEHICLE": "MOTOR_VEHICLE",
    "MOTOR_VEHICLES": "MOTOR_VEHICLE",
    "PERSONAL_CONSUMPTION": "PERSONAL_CONSUMPTION",
    # Gifts to employees: eligible up to INR 50,000, blocked above
    "GIFT_TO_EMPLOYEE": _GIFT,
    "GIFT_TO_EMPLOYEES": _GIFT,
    "GIFTS_TO_EMPLOYEE": _GIFT,
    "GIFTS_TO_EMPLOYEES": _GIFT,
    "EMPLOYEE_GIFT": _GIFT,
    "EMPLOYEE_GIFTS": _GIFT,
    # Eligible business inputs
    "OFFICE_SUPPLIES": "OFFICE_SUPPLIES",
    "OFFICE_SUPPLY": "OFFICE_SUPPLIES",
    "RAW_MATERIAL": "RAW_MATERIALS",
    "RAW_MATERIALS": "RAW_MATERIALS",
    "PROFESSIONAL_SERVICE": "PROFESSIONAL_SERVICES",
    "PROFESSIONAL_SERVICES": "PROFESSIONAL_SERVICES",
    "SOFTWARE": "SOFTWARE",
    "SOFTWARE_SUBSCRIPTION": "SOFTWARE",
    "SOFTWARE_SUBSCRIPTIONS": "SOFTWARE",
    "ADVERTISING": "ADVERTISING",
    "ADVERTISEMENT": "ADVERTISING",
    "ADVERTISEMENTS": "ADVERTISING",
    "OFFICE_RENT": "OFFICE_RENT",
}
# The highest GST any supply can carry: CGST and SGST/UTGST are each capped
# at 20% (CGST Act, Section 9(1) and the SGST/UTGST Acts) and IGST at 40%
# (IGST Act, Section 5(1)). Input tax (Section 2(62)) is only these taxes, so
# tax paid above 40% of the taxable value cannot all be creditable GST (#76).
# Compensation cess is not input tax and is outside this check.
_MAX_GST_RATE = Decimal("0.40")
_MAX_HALF_RATE = Decimal("0.20")
_PAISA = Decimal("0.01")
_ELIGIBLE_CATEGORIES = frozenset({"OFFICE_SUPPLIES", "RAW_MATERIALS", "PROFESSIONAL_SERVICES", "SOFTWARE", "ADVERTISING", "OFFICE_RENT"})
_SEPARATORS = re.compile(r"[\s_-]+")
_CATEGORY_CHARS = re.compile(r"[A-Z0-9_]+")


def _canonical_category(expense_category: Any) -> Optional[str]:
    """The canonical category for expense_category, or None if unknown."""
    if not isinstance(expense_category, str) or not expense_category.isascii():
        return None
    text = expense_category.strip().upper().replace("&", " AND ")
    normalized = _SEPARATORS.sub("_", text).strip("_")
    if not _CATEGORY_CHARS.fullmatch(normalized):
        return None
    return _CATEGORY_ALIASES.get(normalized)


class InputCreditGuard:
    """
    Guard for Indirect Tax (GST/VAT) Input Tax Credit (ITC).
    Enforces Section 17(5) blocked credits and verifies GSTIN formats.
    """

    # The category is outside the closed vocabulary: neither blocked nor
    # eligible can be established (#66).
    _UNVERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"UNKNOWN_CATEGORY"})

    def __init__(self):
        # Categories where Input Tax Credit (ITC) is strictly blocked
        # Source: Section 17(5) of CGST Act (India) / VAT Guidelines (UK)
        self.blocked_categories: List[str] = [
            "FOOD_AND_BEVERAGE",
            "CATERING",
            "RESTAURANT_SERVICE",
            "CLUB_MEMBERSHIP",
            "HEALTH_INSURANCE",  # Unless mandatory by law
            "MOTOR_VEHICLE",  # With exceptions
        ]

    def verify_itc_eligibility(
        self, expense_category: str, amount: Any, tax_paid: Any
    ) -> Dict[str, Any]:
        """
        Determines if the tax paid on an expense can be claimed as ITC.

        amount is the taxable value of the expense, excluding GST, and
        tax_paid is the GST charged on it. tax_paid above the statutory
        maximum GST on amount (40%, plus paise rounding) is blocked (#76).
        """
        canonical = _canonical_category(expense_category)
        # The heuristic personal-consumption block still applies to any text
        # that names it, recognised or not.
        is_personal = isinstance(expense_category, str) and "PERSONAL" in expense_category.upper()
        normalized_cat = canonical or "UNKNOWN"
        # Classify before validating amounts, so an unrecognised category is
        # reported as UNKNOWN_CATEGORY (UNVERIFIABLE) even when the amounts
        # are malformed too.
        if canonical is None and not is_personal:
            return self._unknown_category(expense_category)
        # Section 17(5) and personal-consumption blocks need no amounts, so
        # they are decided next and their trace cites the statute even when
        # an amount is also invalid. Only gift and eligible categories depend
        # on the amounts.
        category_block = self._category_block(normalized_cat, is_personal, expense_category)
        if category_block is not None:
            return category_block
        amounts, amount_error = self._validated_amounts(amount, tax_paid)
        if amount_error is not None:
            return amount_error
        parsed_amount, parsed_tax_paid, tax_cap = amounts
        # Evidence for an allowed credit: the amounts and the cap they were
        # checked against, including whether paise rounding was needed, so
        # the proof can be replayed (Devin, cubic on #102).
        allowed_evidence = {
            "expense_category": normalized_cat,
            "amount": decimal_evidence(parsed_amount),
            "tax_paid": decimal_evidence(parsed_tax_paid),
            "tax_cap": tax_cap,
        }

        # Gift threshold: gifts of 50,000 INR or less remain eligible; only amounts above that block.
        if normalized_cat == _GIFT:
            if parsed_amount <= Decimal("50000"):
                return {
                    "verified": True,
                    "eligible_itc": decimal_text(parsed_tax_paid),
                    "note": "Gift of INR 50,000 or less; ITC allowed.",
                    "audit_trace": build_trace(ITC_GIFT_THRESHOLD, "ALLOWED", allowed_evidence),
                }
            return {
                "verified": False,
                "eligible_itc": "0",
                "reason": (
                    "ITC is blocked for gifts to employees exceeding INR 50,000 "
                    "under Section 17(5)(h)."
                ),
                "audit_trace": build_trace(
                    ITC_GIFT_THRESHOLD,
                    "BLOCKED",
                    {"expense_category": normalized_cat, "amount": decimal_evidence(parsed_amount)},
                ),
            }

        if normalized_cat not in _ELIGIBLE_CATEGORIES:
            # Defensive: every recognised category is handled above.
            return self._unknown_category(expense_category)

        return {
            "verified": True,
            "eligible_itc": decimal_text(parsed_tax_paid),
            "note": "Expense is in an eligible category for Input Tax Credit.",
            "audit_trace": build_trace(
                ITC_ELIGIBLE,
                "ALLOWED",
                {**allowed_evidence, "category_match": "eligible_category"},
            ),
        }

    def _category_block(
        self, normalized_cat: str, is_personal: bool, expense_category: Any
    ) -> Optional[Dict[str, Any]]:
        """A BLOCKED result for a Section 17(5) or personal-consumption
        category, or None for a category whose outcome depends on amounts."""
        # Blocked categories
        if normalized_cat in self.blocked_categories:
            return {
                "verified": False,
                "eligible_itc": "0",
                "reason": (
                    f"ITC is blocked for '{expense_category}' under Section 17(5) / VAT Rules."
                ),
                "audit_trace": build_trace(
                    ITC_BLOCKED_17_5,
                    "BLOCKED",
                    {"expense_category": normalized_cat},
                ),
            }

        # Personal consumption check (heuristic)
        if is_personal or normalized_cat == "PERSONAL_CONSUMPTION":
            return {
                "verified": False,
                "eligible_itc": "0",
                "reason": "ITC is blocked for personal consumption.",
                "audit_trace": build_trace(
                    ITC_PERSONAL_CONSUMPTION,
                    "BLOCKED",
                    {"expense_category": normalized_cat},
                ),
            }
        return None

    @staticmethod
    def _validated_amounts(
        amount: Any, tax_paid: Any
    ) -> Tuple[Optional[Tuple[Decimal, Decimal, Dict[str, str]]], Optional[Dict[str, Any]]]:
        """((amount, tax_paid, tax cap evidence), None), or (None, a BLOCKED result).

        A negative amount would land in the gift "<= 50,000" branch, and a
        negative tax_paid would be echoed as eligible credit (#66). A value
        outside the exact range is refused before anything formats it in
        fixed-point, where "1E-999999999" would expand to gigabytes.
        """
        parsed = []
        for name, raw in (("amount", amount), ("tax_paid", tax_paid)):
            value, reason = parse_decimal_field(raw, name)
            if reason is not None:
                return None, {"verified": False, "eligible_itc": "0", "reason": reason}
            if value < 0:
                return None, InputCreditGuard._invalid_amount(
                    name, value, "NEGATIVE_AMOUNT", "must be a non-negative numeric value."
                )
            if not within_exact_range(value):
                return None, InputCreditGuard._invalid_amount(
                    name, value, "OUT_OF_RANGE", "is outside the supported numeric range."
                )
            parsed.append(value)
        parsed_amount, parsed_tax_paid = parsed
        tax_cap, within_cap = InputCreditGuard._tax_cap(parsed_amount, parsed_tax_paid)
        if not within_cap:
            return None, InputCreditGuard._tax_above_maximum(parsed_amount, parsed_tax_paid, tax_cap)
        return (parsed_amount, parsed_tax_paid, tax_cap), None

    @staticmethod
    def _tax_cap(amount: Decimal, tax_paid: Decimal) -> Tuple[Dict[str, str], bool]:
        """(evidence, within): whether tax_paid is within the statutory
        maximum GST on amount, with the caps it was checked against. Before
        #76, amount=100 with tax_paid=1000000 was certified as 1000000 of
        eligible credit. Both values are already in range, so every product
        here is exact.

        An invoice shows each tax leg rounded to the paisa, so tax at the
        maximum rate can exceed the exact 40% by rounding: a value of 999.99
        carries CGST and SGST of 200.00 each (199.998 exact), 400.00 in all.
        Above the exact cap, a paise amount up to the larger of IGST and
        CGST + SGST, each rounded half up as GSTGuard.verify_gst_split rounds
        them, is still allowed. A sub-paise amount above the exact cap is not
        explained by rounding and is blocked.
        """
        exact_maximum = exact_product(amount, _MAX_GST_RATE)
        half = quantize_decimal(exact_product(amount, _MAX_HALF_RATE), _PAISA, ROUND_HALF_UP)
        rounded_maximum = max(
            quantize_decimal(exact_maximum, _PAISA, ROUND_HALF_UP),
            exact_product(half, Decimal(2)),
        )
        evidence = {
            "maximum_rate": "40%",
            "exact_maximum_tax": decimal_evidence(exact_maximum),
            "rounded_maximum_tax": decimal_evidence(rounded_maximum),
        }
        if tax_paid <= exact_maximum:
            return {**evidence, "basis": "WITHIN_EXACT_MAXIMUM"}, True
        in_paise = quantize_decimal(tax_paid, _PAISA, ROUND_DOWN) == tax_paid
        if in_paise and tax_paid <= rounded_maximum:
            return {**evidence, "basis": "WITHIN_PAISE_ROUNDING"}, True
        return evidence, False

    @staticmethod
    def _tax_above_maximum(amount: Decimal, tax_paid: Decimal, tax_cap: Dict[str, str]) -> Dict[str, Any]:
        """The BLOCKED result for tax_paid above the statutory maximum."""
        return {
            "verified": False,
            "eligible_itc": "0",
            "reason": (
                "tax_paid exceeds the maximum GST on amount (40% under IGST Act Section 5(1); "
                "20% each for CGST and SGST), so it cannot all be input tax credit."
            ),
            "audit_trace": build_trace(
                ITC_TAX_ABOVE_MAXIMUM_RATE,
                "TAX_ABOVE_MAXIMUM_RATE",
                {"amount": decimal_evidence(amount), "tax_paid": decimal_evidence(tax_paid), **tax_cap},
            ),
        }

    @staticmethod
    def _invalid_amount(name: str, value: Decimal, outcome: str, problem: str) -> Dict[str, Any]:
        """A negative or out-of-range amount or tax_paid: BLOCKED, never verified.

        A negative value is recorded with decimal_evidence (compact,
        canonical; the sign survives). An out-of-range value is recorded
        exactly, as str() gives it: decimal_evidence strips trailing zeros,
        so "0E-1001" would be recorded as "0", which is in range and would not
        reproduce the rejection. str() never expands beyond the value's own
        digits.
        """
        evidence = str(value) if outcome == "OUT_OF_RANGE" else decimal_evidence(value)
        return {
            "verified": False,
            "eligible_itc": "0",
            "reason": f"{name} {problem}",
            "audit_trace": build_trace(
                ITC_INVALID_AMOUNT, outcome, {"field": name, "value": evidence}
            ),
        }

    @staticmethod
    def _unknown_category(expense_category: Any) -> Dict[str, Any]:
        """Not in the closed vocabulary: the guard cannot tell whether Section
        17(5) blocks it, so it is never verified as eligible (#66)."""
        return {
            "verified": False,
            "eligible_itc": "0",
            "reason": (
                "Expense category is not in the guard's vocabulary, so ITC eligibility "
                "cannot be verified. Use a recognised category."
            ),
            "audit_trace": build_trace(
                ITC_UNKNOWN_CATEGORY,
                "UNKNOWN_CATEGORY",
                {"expense_category": expense_category if isinstance(expense_category, str) else None},
            ),
        }

    # GSTIN check-digit alphabet: digits 0-9 followed by A-Z (base 36).
    _GSTIN_CODES = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

    @staticmethod
    def _gstin_check_digit(first_14: str) -> str:
        """
        Compute the 15th GSTIN check character from the first 14 characters.

        Algorithm (GSTN spec):
          - Map each character to its index in [0-9A-Z] (base 36).
          - Multiply by an alternating factor (1, 2, 1, 2, ... left to right).
          - For each product, add (product // 36) + (product % 36) to a sum.
          - check = (36 - (sum % 36)) % 36, mapped back to the alphabet.
        """
        total = 0
        for index, char in enumerate(first_14):
            value = InputCreditGuard._GSTIN_CODES.index(char)
            factor = 1 if index % 2 == 0 else 2
            product = value * factor
            total += (product // 36) + (product % 36)
        return InputCreditGuard._GSTIN_CODES[(36 - (total % 36)) % 36]

    def verify_gstin_format(self, gstin: str) -> Dict[str, Any]:
        """
        Deterministic GSTIN validation: structural format plus the 15th-digit
        checksum (base-36 GSTN algorithm).

        Format: 22AAAAA0000A1Z5 (15 chars). A string that matches the format but
        carries an incorrect check digit is rejected as a checksum failure.
        """
        pattern = r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$"
        if not re.match(pattern, gstin):
            return {"verified": False, "error": "Invalid GSTIN format."}

        # Do not echo the correct check digit back to the caller: revealing it
        # would turn this validator into an oracle for fabricating GSTINs that
        # pass both format and checksum checks.
        if gstin[14] != self._gstin_check_digit(gstin[:14]):
            return {"verified": False, "error": "Invalid GSTIN checksum."}

        return {"verified": True}

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy verify_itc_eligibility() dict to TaxDiagnosticResult."""
        verified = result.get("verified", False)
        audit_trace = result.get("audit_trace")
        outcome = audit_trace.get("outcome") if isinstance(audit_trace, dict) else None

        if outcome in InputCreditGuard._UNVERIFIABLE_OUTCOMES:
            return TaxDiagnosticResult.unverifiable(
                agent_message="Input tax credit eligibility cannot be verified for this expense category.",
                developer_fields={
                    "constraint_id": audit_trace.get("rule_id") or "ITC_UNKNOWN",
                    "audit_trace": audit_trace,
                    "reason": result.get("reason"),
                },
            )

        if verified is not True:
            return TaxDiagnosticResult.blocked(
                agent_message="Input tax credit eligibility could not be verified.",
                developer_fields={
                    "constraint_id": audit_trace["rule_id"] if audit_trace else "ITC_UNKNOWN",
                    "audit_trace": audit_trace,
                    "reason": result.get("reason"),
                    "eligible_itc": result.get("eligible_itc"),
                },
            )

        if audit_trace is None:
            raise ValueError(
                "VERIFIED result requires audit_trace — "
                "use UNVERIFIABLE if no evidence was established."
            )

        return TaxDiagnosticResult.verified(
            agent_message="Input tax credit eligibility verified.",
            developer_fields={
                "constraint_id": audit_trace["rule_id"],
                "statute": audit_trace.get("statute"),
                "jurisdiction": audit_trace.get("jurisdiction"),
                "audit_trace": audit_trace,
                "eligible_itc": result.get("eligible_itc"),
            },
            evidence=audit_trace,
        )
