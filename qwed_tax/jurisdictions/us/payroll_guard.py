from decimal import ROUND_HALF_EVEN, Decimal, getcontext
from typing import Any, List, Tuple

from ...models import PayrollEntry, VerificationResult
from ...numeric import (
    INEXACT_ARITHMETIC_MESSAGE,
    exact_arithmetic,
    parse_bounded_decimal_field,
    quantize_decimal,
    within_exact_range,
)

# Set precision high enough for currency
getcontext().prec = 28

class PayrollGuard:
    """
    Verifies the mathematical accuracy of payroll calculations.
    Ensures that Gross Pay - Taxes - Deductions == Net Pay exactly.
    """

    def verify_gross_to_net(self, entry: PayrollEntry) -> VerificationResult:
        """
        Verifies that net pay matches the sum of its parts.
        """
        # Every amount must be a finite Decimal in the exact range: an extreme
        # value raised decimal.Overflow out of the sums below (#69).
        for name, value in self._entry_amounts(entry):
            if not isinstance(value, Decimal) or not within_exact_range(value):
                return self._invalid(f"{name} is outside the supported numeric range.")

        gross = entry.gross_pay

        # Exact arithmetic: the check is exact equality, so the default
        # 28-digit context must not round a large sum silently. A total that
        # cannot be computed exactly fails closed.
        try:
            with exact_arithmetic(allow_dropped_zeros=True):
                total_tax = sum((t.amount for t in entry.taxes), Decimal("0.00"))
                total_deductions = sum((d.amount for d in entry.deductions), Decimal("0.00"))
                calculated_net = gross - total_tax - total_deductions
                discrepancy = calculated_net - entry.net_pay_claimed
        except ValueError:
            return self._invalid(INEXACT_ARITHMETIC_MESSAGE)

        if discrepancy == Decimal("0.00"):
            return VerificationResult(
                verified=True,
                recalculated_net_pay=calculated_net,
                discrepancy=discrepancy,
                message="✅ VERIFIED: Net Pay matches Gross - Taxes - Deductions."
            )
        else:
            return VerificationResult(
                verified=False,
                recalculated_net_pay=calculated_net,
                discrepancy=discrepancy,
                message=f"❌ ERROR: Mathematical discrepancy detected. Claimed Net: {entry.net_pay_claimed}, Calculated: {calculated_net}. Diff: {discrepancy}"
            )

    def verify_fica_tax(self, gross_ytd: Decimal, current_gross: Decimal, claimed_ss_tax: Decimal) -> VerificationResult:
        """
        Verifies Social Security Tax (6.2%) stops at 2025 Wage Base Limit ($176,100).

        gross_ytd is the year-to-date gross with this period included, so it
        is at least current_gross. All three amounts must be non-negative.
        Inputs that break either rule fail closed (verified=False): with
        gross_ytd below current_gross the earlier year-to-date gross is
        negative, so the wage base was skipped, or applied to more than the
        wage base, and a negative period gross gave a negative tax
        (GHSA-x4rh-4vcm-mgj7). gross_ytd is taken as given: the guard has no
        other source for it, so an overstated year-to-date gross gives a
        smaller expected tax.
        """
        SS_RATE = Decimal("0.062")
        SS_LIMIT = Decimal("176100.00")

        # Finite, in-range inputs only: NaN or an extreme value raised
        # InvalidOperation out of the comparisons or the rounding (#69).
        parsed = []
        for name, value in (("gross_ytd", gross_ytd), ("current_gross", current_gross),
                            ("claimed_ss_tax", claimed_ss_tax)):
            number, reason = parse_bounded_decimal_field(value, name)
            if reason is not None:
                return self._invalid(reason)
            if number < 0:
                return self._invalid(f"{name} must be a non-negative numeric value.")
            # -0 is zero: copy_abs() drops its sign (exactly, with no context
            # rounding), so a message never shows $-0.00.
            parsed.append(number.copy_abs())
        gross_ytd, current_gross, claimed_ss_tax = parsed
        if gross_ytd < current_gross:
            return self._invalid(
                "gross_ytd must include current_gross: the year-to-date gross cannot be less than this period's gross."
            )

        try:
            with exact_arithmetic(allow_dropped_zeros=True):
                # Calculate taxable amount for this period
                previous_ytd = gross_ytd - current_gross

                # If already capped
                if previous_ytd >= SS_LIMIT:
                    expected_tax = Decimal("0.00")
                    msg_suffix = "(Already hit YTD Limit)"

                # If capping in this check
                elif gross_ytd > SS_LIMIT:
                    taxable_portion = SS_LIMIT - previous_ytd
                    expected_tax = taxable_portion * SS_RATE
                    msg_suffix = f"(Hit Limit this period. Taxable: ${taxable_portion})"

                # Normal
                else:
                    expected_tax = current_gross * SS_RATE
                    msg_suffix = ""

            # Round to 2 decimals, in a context wide enough not to fail at
            # the default 28-digit precision.
            expected_tax = quantize_decimal(expected_tax, Decimal("0.01"), ROUND_HALF_EVEN)
            with exact_arithmetic(allow_dropped_zeros=True):
                diff = claimed_ss_tax - expected_tax
        except ValueError:
            return self._invalid(INEXACT_ARITHMETIC_MESSAGE)

        if claimed_ss_tax == expected_tax:
            return VerificationResult(
                verified=True, recalculated_net_pay=Decimal(0), discrepancy=Decimal(0),
                message=f"✅ FICA Tax Correct: ${expected_tax} {msg_suffix}"
            )
        else:
            return VerificationResult(
                verified=False, recalculated_net_pay=Decimal(0), discrepancy=diff,
                message=f"❌ FICA Error: Expected ${expected_tax}, Claimed ${claimed_ss_tax}. Limit logic failed? {msg_suffix}"
            )

    @staticmethod
    def _entry_amounts(entry: PayrollEntry) -> List[Tuple[str, Any]]:
        amounts: List[Tuple[str, Any]] = [("gross_pay", entry.gross_pay), ("net_pay_claimed", entry.net_pay_claimed)]
        amounts += [(f"taxes[{index}].amount", tax.amount) for index, tax in enumerate(entry.taxes)]
        amounts += [(f"deductions[{index}].amount", item.amount) for index, item in enumerate(entry.deductions)]
        return amounts

    @staticmethod
    def _invalid(reason: str) -> VerificationResult:
        """A fail-closed result for an input the guard cannot use."""
        return VerificationResult(
            verified=False,
            recalculated_net_pay=Decimal(0),
            discrepancy=Decimal(0),
            message=f"❌ ERROR: {reason}",
        )
