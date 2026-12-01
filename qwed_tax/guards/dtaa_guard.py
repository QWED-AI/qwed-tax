from decimal import Decimal
from typing import Any, Dict, Optional, Tuple

from qwed_tax.claims import invalid_amount_claim_message, parse_claimed_amount
from qwed_tax.numeric import (
    INEXACT_ARITHMETIC_MESSAGE,
    decimal_text,
    exact_arithmetic,
    parse_decimal_field,
    within_exact_range,
)

PERCENT_BASE = Decimal("100")

class DTAAGuard:
    """
    Deterministic Guard for Double Taxation Avoidance Agreements (DTAA).
    Verifies Foreign Tax Credit (FTC) claims under Article 23 (Methods for Elimination of Double Taxation).
    """

    @staticmethod
    def _invalid(message: str) -> Dict[str, Any]:
        return {
            "verified": False,
            "message": message,
            "error": message,
            "allowable_credit": "0",
            "excess_tax_lapsed": "0",
        }

    def verify_foreign_tax_credit(self,
                                foreign_income: Any,
                                foreign_tax_paid: Any,
                                home_tax_rate: Any,
                                foreign_tax_limit_rate: Optional[Any] = None,
                                claimed_credit: Optional[Any] = None) -> Dict[str, Any]:
        """
        Verify a claimed Foreign Tax Credit (FTC).
        Rule: Credit is Lower of (Actual Foreign Tax Paid) OR (Tax Payable in Home Country on that income).

        Returns verified=True only when ``claimed_credit`` equals the computed
        allowable credit exactly. Without a claim the result carries the
        computed credit with computed_only=True and verified=False (#18, #75).

        Args:
            foreign_income: Income earned in source country.
            foreign_tax_paid: Actual tax withheld/paid in source country.
            home_tax_rate: Tax rate applicable in resident country (home).
            foreign_tax_limit_rate: Max tax rate allowed under DTAA (e.g., 15% for dividends/royalty).
            claimed_credit: The foreign tax credit being claimed.
        """
        values, reason = self._parse_inputs(
            foreign_income, foreign_tax_paid, home_tax_rate, foreign_tax_limit_rate
        )
        if reason is not None:
            return self._invalid(reason)

        try:
            with exact_arithmetic():
                credit = self._compute_credit(values)
        except ValueError:
            return self._invalid(INEXACT_ARITHMETIC_MESSAGE)

        result = self._credit_result(values["foreign_tax_paid"], credit)
        return self._apply_claim(result, credit["allowable_credit"], claimed_credit)

    @staticmethod
    def _parse_inputs(
        foreign_income: Any,
        foreign_tax_paid: Any,
        home_tax_rate: Any,
        foreign_tax_limit_rate: Optional[Any],
    ) -> Tuple[Dict[str, Optional[Decimal]], Optional[str]]:
        """Return (values, None) or ({}, reason); reason is a fixed message."""
        values: Dict[str, Optional[Decimal]] = {}
        for name, raw in (
            ("foreign_income", foreign_income),
            ("foreign_tax_paid", foreign_tax_paid),
            ("home_tax_rate", home_tax_rate),
        ):
            parsed, reason = DTAAGuard._parse_field(raw, name)
            if reason is not None:
                return {}, reason
            values[name] = parsed
        for name in ("foreign_income", "foreign_tax_paid", "home_tax_rate"):
            if values[name] < 0:
                return {}, f"{name} must be a non-negative numeric value."
        if values["home_tax_rate"] > PERCENT_BASE:
            return {}, "home_tax_rate must not exceed 100."

        values["foreign_tax_limit_rate"] = None
        if foreign_tax_limit_rate is not None:
            parsed, reason = DTAAGuard._parse_rate(foreign_tax_limit_rate, "foreign_tax_limit_rate")
            if reason is not None:
                return {}, reason
            values["foreign_tax_limit_rate"] = parsed
        return values, None

    @staticmethod
    def _parse_field(raw: Any, name: str) -> Tuple[Optional[Decimal], Optional[str]]:
        """Parse one amount; outputs are fixed-point, so a tiny or huge
        exponent outside the exact range is rejected (it would expand to
        gigabytes)."""
        parsed, reason = parse_decimal_field(raw, name)
        if reason is None and not within_exact_range(parsed):
            reason = f"{name} is out of the supported range."
        return parsed, reason

    @staticmethod
    def _parse_rate(raw: Any, name: str) -> Tuple[Optional[Decimal], Optional[str]]:
        """Parse a percentage between 0 and 100."""
        parsed, reason = DTAAGuard._parse_field(raw, name)
        if reason is not None:
            return None, reason
        if parsed < 0:
            return None, f"{name} must be a non-negative numeric value."
        if parsed > PERCENT_BASE:
            return None, f"{name} must not exceed 100."
        return parsed, None

    @staticmethod
    def _compute_credit(values: Dict[str, Optional[Decimal]]) -> Dict[str, Optional[Decimal]]:
        """Compute the allowable credit; call under exact_arithmetic()."""
        f_income = values["foreign_income"]
        f_tax_paid = values["foreign_tax_paid"]

        # 1. Tax Payable in Home Country on foreign income
        home_tax_payable = f_income * (values["home_tax_rate"] / PERCENT_BASE)

        # 2. Allowable Credit = Min(Foreign Tax Paid, Home Tax Payable)
        allowable_credit = min(f_tax_paid, home_tax_payable)

        # 3. DTAA Treaty Limit — only applied when treaty rate is provided
        treaty_limit = None
        if values["foreign_tax_limit_rate"] is not None:
            treaty_limit = f_income * (values["foreign_tax_limit_rate"] / PERCENT_BASE)
            allowable_credit = min(allowable_credit, treaty_limit)

        return {
            "home_tax_payable": home_tax_payable,
            "treaty_limit": treaty_limit,
            "allowable_credit": allowable_credit,
            "excess_tax_lapsed": f_tax_paid - allowable_credit,
        }

    @staticmethod
    def _credit_result(f_tax_paid: Decimal, credit: Dict[str, Optional[Decimal]]) -> Dict[str, Any]:
        allowable_credit = credit["allowable_credit"]
        if allowable_credit < f_tax_paid:
            details = f"Home: {decimal_text(credit['home_tax_payable'])}"
            if credit["treaty_limit"] is not None:
                details += f", Treaty: {decimal_text(credit['treaty_limit'])}"
            return {
                "message": (
                    f"FTC Capped. Paid {decimal_text(f_tax_paid)}, allowable credit is "
                    f"{decimal_text(allowable_credit)} ({details})."
                ),
                "allowable_credit": decimal_text(allowable_credit),
                "excess_tax_lapsed": decimal_text(credit["excess_tax_lapsed"]),
            }
        return {
            "message": "Full Foreign Tax Credit allowed.",
            "allowable_credit": decimal_text(allowable_credit),
            "excess_tax_lapsed": "0",
        }

    @staticmethod
    def _apply_claim(
        result: Dict[str, Any], allowable_credit: Decimal, claimed_credit: Optional[Any]
    ) -> Dict[str, Any]:
        if claimed_credit is None:
            result.update(
                verified=False,
                computed_only=True,
                error="Computed foreign tax credit only. Provide claimed_credit for deterministic verification.",
            )
            return result

        try:
            claimed = parse_claimed_amount(claimed_credit, "claimed_credit")
        except ValueError:
            result.update(verified=False, error=invalid_amount_claim_message("claimed_credit"))
            return result

        verified = claimed == allowable_credit
        result.update(
            verified=verified,
            claimed_credit=decimal_text(claimed),
            error=None if verified else (
                f"FTC mismatch: allowable credit is {result['allowable_credit']}, "
                f"claimed credit is {decimal_text(claimed)}."
            ),
        )
        return result
