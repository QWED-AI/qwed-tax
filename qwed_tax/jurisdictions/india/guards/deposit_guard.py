from decimal import Decimal
from pydantic import BaseModel

from qwed_tax.numeric import INEXACT_ARITHMETIC_MESSAGE, exact_arithmetic, parse_bounded_decimal_field

class RateCheckResult(BaseModel):
    verified: bool
    expected_rate: Decimal
    claimed_rate: Decimal
    message: str

class DepositRateGuard:
    """
    Verifies Bank Deposit Rates, specifically Senior Citizen premiums.
    Source: Audit Trace 50ebf9bc8d10
    """

    def verify_fd_rate(self, age: int, base_rate: Decimal, claimed_rate: Decimal, senior_premium: Decimal = Decimal("0.50")) -> RateCheckResult:
        """
        Verifies if the interest rate includes the correct age-based premium.
        """
        # Finite, in-range inputs only: a NaN raised InvalidOperation out of
        # the comparisons below (#69), and an extreme value cannot be added
        # exactly.
        parsed = {}
        for name, value in (("age", age), ("base_rate", base_rate), ("claimed_rate", claimed_rate),
                            ("senior_premium", senior_premium)):
            number, reason = parse_bounded_decimal_field(value, name)
            if reason is not None:
                return self._invalid(reason)
            parsed[name] = number
        age, base_rate = parsed["age"], parsed["base_rate"]
        claimed_rate, senior_premium = parsed["claimed_rate"], parsed["senior_premium"]

        expected_rate = base_rate

        # Rule: Senior Citizens (60+) get extra interest
        is_senior = age >= 60
        if is_senior:
            try:
                with exact_arithmetic(allow_dropped_zeros=True):
                    expected_rate = base_rate + senior_premium
            except ValueError:
                return self._invalid(INEXACT_ARITHMETIC_MESSAGE)

        # We check for exact match because rates are strict policy
        if claimed_rate == expected_rate:
            return RateCheckResult(
                verified=True,
                expected_rate=expected_rate,
                claimed_rate=claimed_rate,
                message=f"✅ Rate Verified (Age {age}: Base {base_rate}% + Premium {senior_premium if is_senior else 0}%)"
            )
        else:
            return RateCheckResult(
                verified=False,
                expected_rate=expected_rate,
                claimed_rate=claimed_rate,
                message=f"❌ Rate Error: Age {age} should get {expected_rate}%, but LLM claimed {claimed_rate}%."
            )

    @staticmethod
    def _invalid(reason: str) -> RateCheckResult:
        """A fail-closed result for an input the guard cannot use."""
        return RateCheckResult(
            verified=False,
            expected_rate=Decimal("0"),
            claimed_rate=Decimal("0"),
            message=f"❌ Rate Error: {reason}",
        )
