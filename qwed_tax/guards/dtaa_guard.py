from decimal import Decimal
from typing import Any, Dict, Optional

from qwed_tax.claims import parse_claimed_amount
from qwed_tax.numeric import decimal_text, exact_arithmetic, parse_decimal_input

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
        try:
            f_income = parse_decimal_input(foreign_income, "foreign_income")
            f_tax_paid = parse_decimal_input(foreign_tax_paid, "foreign_tax_paid")
            parsed_home_tax_rate = parse_decimal_input(home_tax_rate, "home_tax_rate")
        except ValueError as exc:
            return self._invalid(str(exc))
        if f_income < 0:
            return self._invalid("foreign_income must be a non-negative numeric value.")
        if f_tax_paid < 0:
            return self._invalid("foreign_tax_paid must be a non-negative numeric value.")
        if parsed_home_tax_rate < 0:
            return self._invalid("home_tax_rate must be a non-negative numeric value.")

        parsed_limit_rate = None
        if foreign_tax_limit_rate is not None:
            try:
                parsed_limit_rate = parse_decimal_input(
                    foreign_tax_limit_rate, "foreign_tax_limit_rate"
                )
            except ValueError as exc:
                return self._invalid(str(exc))
            if parsed_limit_rate < 0:
                return self._invalid("foreign_tax_limit_rate must be a non-negative numeric value.")

        try:
            with exact_arithmetic():
                h_rate = parsed_home_tax_rate / PERCENT_BASE

                # 1. Tax Payable in Home Country on foreign income
                home_tax_payable = f_income * h_rate

                # 2. Allowable Credit = Min(Foreign Tax Paid, Home Tax Payable)
                allowable_credit = min(f_tax_paid, home_tax_payable)

                # 3. DTAA Treaty Limit — only applied when treaty rate is provided
                if parsed_limit_rate is not None:
                    f_limit_rate = parsed_limit_rate / PERCENT_BASE
                    treaty_limit = f_income * f_limit_rate
                    allowable_credit = min(allowable_credit, treaty_limit)

                excess_tax_lapsed = f_tax_paid - allowable_credit
        except ValueError as exc:
            return self._invalid(str(exc))

        if allowable_credit < f_tax_paid:
            details = f"Home: {decimal_text(home_tax_payable)}"
            if parsed_limit_rate is not None:
                details += f", Treaty: {decimal_text(treaty_limit)}"
            msg = (
                f"FTC Capped. Paid {decimal_text(f_tax_paid)}, allowable credit is "
                f"{decimal_text(allowable_credit)} ({details})."
            )
            result: Dict[str, Any] = {
                "message": msg,
                "allowable_credit": decimal_text(allowable_credit),
                "excess_tax_lapsed": decimal_text(excess_tax_lapsed),
            }
        else:
            result = {
                "message": "Full Foreign Tax Credit allowed.",
                "allowable_credit": decimal_text(allowable_credit),
                "excess_tax_lapsed": "0",
            }

        if claimed_credit is None:
            result.update(
                verified=False,
                computed_only=True,
                error="Computed foreign tax credit only. Provide claimed_credit for deterministic verification.",
            )
            return result

        try:
            claimed = parse_claimed_amount(claimed_credit, "claimed_credit")
        except ValueError as exc:
            result.update(verified=False, error=str(exc))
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
