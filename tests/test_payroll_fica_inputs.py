"""GHSA-x4rh-4vcm-mgj7: verify_fica_tax fails closed on inconsistent inputs.

gross_ytd is the year-to-date gross with this period included. Below
current_gross, the earlier year-to-date gross came out negative, so the wage
base was skipped (or applied to more than the wage base) and that figure was
certified. A negative amount certified a negative tax.
"""
from decimal import ROUND_HALF_EVEN, Decimal

import pytest

from qwed_tax import PayrollGuard

SS_RATE = Decimal("0.062")
SS_LIMIT = Decimal("176100.00")
INCONSISTENT = "gross_ytd must include current_gross"
# Below 500000 by 1E-990, a difference far under a cent.
SUB_CENT_BELOW = "499999." + "9" * 990


class _NeverLess(Decimal):
    """A Decimal whose own comparisons say it is never less than anything."""

    def __lt__(self, other):
        return False

    def __le__(self, other):
        return False

    def __gt__(self, other):
        return True

    def __ge__(self, other):
        return True


class _IntNeverLess(int):
    """An int whose own comparisons say it is never less than anything."""

    def __lt__(self, other):
        return False

    def __le__(self, other):
        return False

    def __gt__(self, other):
        return True

    def __ge__(self, other):
        return True


def _fica(gross_ytd, current_gross, claimed):
    return PayrollGuard().verify_fica_tax(gross_ytd, current_gross, claimed)


def _oracle(gross_ytd: Decimal, current_gross: Decimal) -> Decimal:
    """Social Security tax on this period: the part of it under the wage base."""
    earlier = gross_ytd - current_gross
    taxable = max(Decimal("0"), min(gross_ytd, SS_LIMIT) - min(earlier, SS_LIMIT))
    return (taxable * SS_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


class TestAdvisoryCases:
    """The proof of concept in the advisory: each certified on 0.3.0."""

    def test_consistent_inputs_apply_the_wage_base(self):
        assert _fica(Decimal("500000"), Decimal("500000"), Decimal("10918.20")).verified is True
        assert _fica(Decimal("500000"), Decimal("500000"), Decimal("31000.00")).verified is False

    @pytest.mark.parametrize("gross_ytd, claimed", [
        ("0", "31000.00"),        # the wage base skipped
        ("200000", "29518.20"),   # tax on $476,100, more than the wage base
        ("499999.99", "30999.99"),
        (SUB_CENT_BELOW, "30999.99"),
        ("\uff10", "31000.00"),                                          # fullwidth 0
        ("\u0662\u0660\u0660\u0660\u0660\u0660", "29518.20"),        # Arabic-Indic 200000
        ("200_000", "29518.20"),                                         # underscore separator
        ("\uff12\uff10\uff10_\uff10\uff10\uff10", "29518.20"),        # fullwidth 200_000
        (_NeverLess("0"), "31000.00"),                                   # its own __lt__ says no
        (_IntNeverLess(200000), "29518.20"),
    ], ids=["ytd-zero", "ytd-200000", "ytd-just-below", "ytd-sub-cent-below", "fullwidth", "arabic-indic",
            "underscore", "fullwidth-underscore", "decimal-subclass", "int-subclass"])
    def test_ytd_below_the_period_gross_fails_closed(self, gross_ytd, claimed):
        # The comparison runs on the parsed plain Decimal, whatever form or
        # subclass the caller passes.
        result = _fica(gross_ytd, Decimal("500000"), Decimal(claimed))
        assert result.verified is False
        assert INCONSISTENT in result.message

    def test_period_gross_in_other_digit_forms_is_compared(self):
        fullwidth = "\uff15\uff10\uff10\uff10\uff10\uff10"                 # 500000
        arabic = "\u0665\u0660\u0660\u0660\u0660\u0660"                    # 500000
        for current in (fullwidth, arabic, "500_000", _NeverLess("500000")):
            result = _fica("0", current, Decimal("31000.00"))
            assert result.verified is False
            assert INCONSISTENT in result.message
            # Consistent inputs in the same forms are read as the same numbers.
            assert _fica(current, current, Decimal("10918.20")).verified is True

    def test_negative_period_gross_fails_closed(self):
        result = _fica(Decimal("0"), Decimal("-1000"), Decimal("-62.00"))
        assert result.verified is False
        assert "current_gross must be a non-negative numeric value." in result.message

    def test_negative_ytd_fails_closed(self):
        result = _fica(Decimal("-1"), Decimal("500000"), Decimal("31000.00"))
        assert result.verified is False
        assert "gross_ytd must be a non-negative numeric value." in result.message


class TestNegativeAmounts:
    """Every amount must be non-negative, in every form the parser reads."""

    NEGATIVES = [
        Decimal("-0.01"), Decimal("-1"), Decimal("-1E+3"), -1, -0.5, "-1", " -1 ", "-0.01", "-1E+3", "-1e3",
        "\t-1\n",
        "-\uff11\uff10\uff10\uff10",          # fullwidth digits
        "-\u0661\u0660\u0660\u0660",          # Arabic-Indic digits
        "-1_000", "-\uff11_\uff10\uff10\uff10",
        _NeverLess("-1"), _IntNeverLess(-1),   # their own __lt__ says they are not negative
        "-0." + "0" * 989 + "1",               # -1E-990
    ]

    @pytest.mark.parametrize("value", NEGATIVES, ids=repr)
    def test_negative_ytd(self, value):
        result = _fica(value, Decimal("0"), Decimal("0"))
        assert result.verified is False
        assert "gross_ytd must be a non-negative numeric value." in result.message

    @pytest.mark.parametrize("value", NEGATIVES, ids=repr)
    def test_negative_current(self, value):
        result = _fica(Decimal("1000"), value, Decimal("0"))
        assert result.verified is False
        assert "current_gross must be a non-negative numeric value." in result.message

    @pytest.mark.parametrize("value", NEGATIVES, ids=repr)
    def test_negative_claim(self, value):
        # A negative claim is refused as such, not only as a mismatch.
        result = _fica(Decimal("1000"), Decimal("1000"), value)
        assert result.verified is False
        assert "claimed_ss_tax must be a non-negative numeric value." in result.message

    @pytest.mark.parametrize("zero", [Decimal("-0"), Decimal("-0.00"), "-0", "-0.00", -0.0], ids=repr)
    def test_negative_zero_is_zero(self, zero):
        # -0 is zero, not a negative amount: a zero period gross owes no tax,
        # and no message shows $-0.00.
        for args in ((zero, zero, zero), (Decimal("1000"), zero, Decimal("0")), (Decimal("0"), Decimal("0"), zero)):
            result = _fica(*args)
            assert result.verified is True
            assert "-0" not in result.message
        mismatch = _fica(Decimal("1000"), zero, Decimal("1"))
        assert mismatch.verified is False
        assert "-0" not in mismatch.message


class TestBoundaries:
    """Just under, at and just over each bound."""

    @pytest.mark.parametrize("current", ["0", "0.01", "1000", "176100.00", "500000"])
    def test_ytd_at_and_around_the_period_gross(self, current):
        current = Decimal(current)
        below = current - Decimal("0.01")
        if below >= 0:
            assert INCONSISTENT in _fica(below, current, Decimal("0")).message
        for ytd in (current, current + Decimal("0.01")):
            assert _fica(ytd, current, _oracle(ytd, current)).verified is True

    @pytest.mark.parametrize("gross_ytd, current, expected", [
        ("176100.00", "176100.00", "10918.20"),   # the first period reaches the wage base exactly
        ("176100.01", "176100.01", "10918.20"),   # one cent over: capped
        ("176099.99", "176099.99", "10918.20"),   # one cent under: 10918.19938 rounds to 10918.20
        ("176100.00", "0.01", "0.00"),            # the earlier gross is 176,099.99: one cent taxed
        ("176100.01", "0.01", "0.00"),            # the earlier gross reached the base: nothing taxed
        ("176100.00", "100.00", "6.20"),
        ("180000", "5000", "68.20"),              # the README example
    ])
    def test_wage_base_edges(self, gross_ytd, current, expected):
        gross_ytd, current, expected = Decimal(gross_ytd), Decimal(current), Decimal(expected)
        assert _oracle(gross_ytd, current) == expected
        assert _fica(gross_ytd, current, expected).verified is True
        assert _fica(gross_ytd, current, expected + Decimal("0.01")).verified is False

    def test_empty_inputs_fail_closed(self):
        for args in (("", "0", "0"), ("0", "", "0"), ("0", "0", "")):
            assert _fica(*args).verified is False


class TestOracleSweep:
    """Over a grid around the wage base, a figure is certified only when it
    is the oracle's, and never for inconsistent inputs."""

    AMOUNTS = [Decimal(text) for text in (
        "0", "0.01", "1", "999.99", "5000", "100000", "176099.99", "176100.00", "176100.01", "200000", "500000",
    )]

    @pytest.mark.parametrize("gross_ytd", AMOUNTS, ids=str)
    def test_grid(self, gross_ytd):
        for current in self.AMOUNTS:
            if gross_ytd < current:
                for claimed in (Decimal("0"), current * SS_RATE, _oracle(current, current)):
                    claimed = claimed.quantize(Decimal("0.01"))
                    result = _fica(gross_ytd, current, claimed)
                    assert result.verified is False, (gross_ytd, current, claimed)
                    assert INCONSISTENT in result.message
                continue
            expected = _oracle(gross_ytd, current)
            assert _fica(gross_ytd, current, expected).verified is True, (gross_ytd, current)
            for wrong in (expected + Decimal("0.01"), expected - Decimal("0.01"), current * SS_RATE):
                wrong = wrong.quantize(Decimal("0.01"))
                if wrong != expected:
                    assert _fica(gross_ytd, current, wrong).verified is False, (gross_ytd, current, wrong)
