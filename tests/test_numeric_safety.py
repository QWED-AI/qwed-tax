"""Numeric intake and arithmetic safety (#68, #69).

Every guard must return its own fail-closed result for an extreme, non-finite
or out-of-range number: no decimal.Overflow / InvalidOperation escaping a
public API, no output that expands a short input into megabytes, and no
multi-second solver call.
"""

import json
import time
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext

import pytest

from qwed_tax import TaxPreFlight
from qwed_tax.guards.nexus_guard import NexusGuard
from qwed_tax.guards.remittance_guard import RemittanceGuard
from qwed_tax.guards.speculation_guard import SpeculationGuard
from qwed_tax.guards.transfer_pricing_guard import TransferPricingGuard
from qwed_tax.jurisdictions.india.guards.crypto_guard import CryptoTaxGuard
from qwed_tax.jurisdictions.india.guards.deposit_guard import DepositRateGuard
from qwed_tax.jurisdictions.india.guards.gst_guard import GSTGuard
from qwed_tax.jurisdictions.us.payroll_guard import PayrollGuard
from qwed_tax.jurisdictions.us.withholding_guard import W4Form, WithholdingGuard
from qwed_tax.middleware.gusto_interceptor import QWEDTaxMiddleware
from qwed_tax.models import PayrollEntry
from qwed_tax.numeric import (
    decimal_text,
    parse_bounded_decimal,
    parse_bounded_decimal_field,
    quantize_decimal,
    safe_text,
)

# Out of range (more than 1000 digits either side of the point) or not finite.
EXTREME_TEXT = ["1E+999999", "-1E+999999", "1E-999999", "5E+999999", "1E+1000", "0." + "0" * 1000 + "1",
                "NaN", "Infinity", "-Infinity", "sNaN"]
EXTREME_VALUES = EXTREME_TEXT + [Decimal("1E+999999"), Decimal("5E+999999"), Decimal("1E-999999"),
                                 Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), float("nan"), float("inf")]


def _ids(value):
    try:
        return repr(value)[:24]
    except ValueError:  # an int past the interpreter's str-conversion digit limit
        return f"<huge {type(value).__name__}>"


def _size(result):
    if hasattr(result, "model_dump_json"):
        return len(result.model_dump_json())
    return len(json.dumps(result, default=str))


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


class TestDecimalText:
    @pytest.mark.parametrize("value, text", [
        (Decimal("1000.50"), "1000.50"), (Decimal("1E+3"), "1000"), (Decimal("-0"), "-0"),
        (Decimal("0.001"), "0.001"), (Decimal("9" * 1000), "9" * 1000),
    ], ids=_ids)
    def test_in_range_values_stay_fixed_point(self, value, text):
        assert decimal_text(value) == text

    @pytest.mark.parametrize("value, text", [
        (Decimal("1E+999999"), "1E+999999"), (Decimal("1E-999999"), "1E-999999"), (Decimal("1E+1000"), "1E+1000"),
        (Decimal("NaN"), "NaN"), (Decimal("Infinity"), "Infinity"), (Decimal("-Infinity"), "-Infinity"),
    ], ids=_ids)
    def test_out_of_range_values_stay_compact(self, value, text):
        # Before, format(value, "f") turned "1E+999999" into a million characters.
        assert decimal_text(value) == text


class TestParseBounded:
    @pytest.mark.parametrize("value", ["9" * 1000, "0." + "0" * 999 + "1", "-1E+999", "1E-1000", 0, 7, "1000.50"],
                             ids=_ids)
    def test_values_inside_the_range_parse(self, value):
        assert parse_bounded_decimal(value, "amount") == Decimal(str(value))

    @pytest.mark.parametrize("value", ["1" + "0" * 1000, "1E+1000", "0." + "0" * 1000 + "1", "1E-1001", "1E+999999"],
                             ids=_ids)
    def test_values_just_outside_the_range_are_refused(self, value):
        parsed, reason = parse_bounded_decimal_field(value, "amount")
        assert parsed is None
        assert reason == "amount is outside the supported numeric range."

    @pytest.mark.parametrize("value", ["", "abc", True, None, "NaN", "Infinity", float("nan")], ids=_ids)
    def test_malformed_values_keep_their_reason(self, value):
        _, reason = parse_bounded_decimal_field(value, "amount")
        assert reason in ("amount must be a numeric value.", "amount must be a finite numeric value.")

    def test_quantize_works_past_the_default_precision(self):
        # The default 28-digit context raised InvalidOperation at about 1E+26.
        assert quantize_decimal(Decimal("1E+30") * Decimal("0.3"), Decimal("0.01"), ROUND_HALF_UP) == Decimal("3E+29")

    @pytest.mark.parametrize("value", [Decimal("Infinity"), Decimal("sNaN")], ids=_ids)
    def test_quantize_turns_decimal_errors_into_value_error(self, value):
        with pytest.raises(ValueError):
            quantize_decimal(value, Decimal("0.01"), ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# Guards: each extreme input fails closed with a compact result
# ---------------------------------------------------------------------------


GUARD_CALLS = {
    "gst.value": lambda v: GSTGuard().verify_gst_split("KA", "KA", v, "18", "90", "90", "0"),
    "gst.rate": lambda v: GSTGuard().verify_gst_split("KA", "KA", "1000", v, "90", "90", "0"),
    "gst.cgst": lambda v: GSTGuard().verify_gst_split("KA", "KA", "1000", "18", v, "90", "0"),
    "gst.igst": lambda v: GSTGuard().verify_gst_split("KA", "MH", "1000", "18", "0", "0", v),
    "speculation.loss": lambda v: SpeculationGuard().verify_setoff("intraday", v, "f&o"),
    "tp.price": lambda v: TransferPricingGuard().verify_arms_length_price(v, "100", tolerance_percent="3"),
    "tp.benchmark": lambda v: TransferPricingGuard().verify_arms_length_price("100", v, tolerance_percent="3"),
    "tp.tolerance": lambda v: TransferPricingGuard().verify_arms_length_price("100", "100", tolerance_percent=v),
    "nexus.sales": lambda v: NexusGuard().check_nexus_liability("CA", v, 1, claimed_collects_tax=True),
    "crypto.income": lambda v: CryptoTaxGuard().verify_flat_tax_rate(v, Decimal("300")),
    "crypto.claim": lambda v: CryptoTaxGuard().verify_flat_tax_rate(Decimal("1000"), v),
    "crypto.setoff": lambda v: CryptoTaxGuard().verify_set_off({"VDA": v}),
    "deposit.age": lambda v: DepositRateGuard().verify_fd_rate(v, Decimal("7"), Decimal("7.5")),
    "deposit.base": lambda v: DepositRateGuard().verify_fd_rate(65, v, Decimal("7.5")),
    "deposit.claim": lambda v: DepositRateGuard().verify_fd_rate(65, Decimal("7"), v),
    "deposit.premium": lambda v: DepositRateGuard().verify_fd_rate(65, Decimal("7"), Decimal("7.5"), v),
    "fica.ytd": lambda v: PayrollGuard().verify_fica_tax(v, Decimal("1000"), Decimal("62")),
    "fica.current": lambda v: PayrollGuard().verify_fica_tax(Decimal("1000"), v, Decimal("62")),
    "fica.claim": lambda v: PayrollGuard().verify_fica_tax(Decimal("1000"), Decimal("1000"), v),
}


def _verified(result):
    return result.verified if hasattr(result, "verified") else result.get("verified")


@pytest.mark.parametrize("value", EXTREME_VALUES, ids=_ids)
@pytest.mark.parametrize("call", sorted(GUARD_CALLS))
def test_extreme_input_fails_closed_compactly(call, value):
    started = time.perf_counter()
    result = GUARD_CALLS[call](value)
    assert time.perf_counter() - started < 2
    assert _verified(result) is False
    assert _size(result) < 5000


@pytest.mark.parametrize("count", [10 ** 5000, 10 ** 1000, -(10 ** 400)], ids=["1e5000", "1e1000", "-1e400"])
def test_nexus_huge_integer_count_fails_closed(count):
    # math.isfinite() raised OverflowError for an int too large for a float.
    result = NexusGuard().check_nexus_liability("NY", "600000", count, claimed_collects_tax=True)
    assert result["verified"] is False


def test_nexus_large_in_range_integer_count_is_compared():
    # 10**400 is inside the bound; it used to raise OverflowError and is now
    # simply a count above the threshold.
    result = NexusGuard().check_nexus_liability("NY", "1", 10 ** 400, claimed_collects_tax=True)
    assert result["verified"] is True
    assert result["has_nexus"] is True


class TestGstSplitExactness:
    def test_large_in_range_value_is_computed_exactly(self):
        # In the default 28-digit context the half is off by 0.045, so a guard
        # that rounds would accept the rounded claim. Each leg is the exact
        # half rounded to the paisa, half up (#76).
        value = "1" + "0" * 40 + ".50"
        with localcontext(Context(prec=2000)):
            exact_half = (Decimal(value) * Decimal("18") / Decimal("200")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        default_half = Decimal(value) * Decimal("18") / Decimal("200")
        with localcontext(Context(prec=2000)):
            rounded_half = default_half.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        assert rounded_half != exact_half
        guard = GSTGuard()
        assert guard.verify_gst_split("KA", "KA", value, "18", str(exact_half), str(exact_half), "0")["verified"] is True
        assert guard.verify_gst_split("KA", "KA", value, "18", str(rounded_half), str(rounded_half), "0")["verified"] is False

    def test_padded_zeros_do_not_make_a_product_inexact(self):
        # cubic: a product that drops only trailing zeros past 1000 digits is exact.
        value = "1000." + "0" * 996
        result = GSTGuard().verify_gst_split("KA", "KA", value, "18", "90", "90", "0")
        assert result["verified"] is True

    def test_product_that_needs_more_than_the_exact_digits_fails_closed(self):
        result = GSTGuard().verify_gst_split("KA", "KA", "9" * 999, "1." + "0" * 998 + "1", "0", "0", "0")
        assert result["verified"] is False
        assert "cannot be computed exactly" in result["error"]


class TestCryptoSetOff:
    @pytest.mark.parametrize("losses", [{"vda": Decimal("-100")}, {" Vda ": -5000}, {"VDA": "-1"},
                                        {"EQUITY": Decimal("-200"), "vda": Decimal("-1")}], ids=_ids)
    def test_any_spelling_of_the_vda_key_is_blocked(self, losses):
        # A lower-case "vda" key used to skip the Section 115BBH prohibition.
        result = CryptoTaxGuard().verify_set_off(losses)
        assert result.verified is False
        assert result.audit_trace["outcome"] == "VDA_LOSS_SETOFF_BLOCKED"

    @pytest.mark.parametrize("losses", [{"VDA": float("nan")}, {"VDA": Decimal("NaN")}, {"VDA": "abc"},
                                        {"VDA": True}, {1: Decimal("-1")}, {"": Decimal("-1")}, None, ["VDA"]],
                             ids=_ids)
    def test_unusable_losses_fail_closed(self, losses):
        # float("nan") < 0 is False, so a NaN VDA loss used to verify.
        result = CryptoTaxGuard().verify_set_off(losses)
        assert result.verified is False
        assert result.audit_trace["outcome"] == "INVALID_INPUT"

    def test_ordinary_losses_still_verify(self):
        result = CryptoTaxGuard().verify_set_off({"EQUITY": Decimal("-200"), "VDA": Decimal("0")})
        assert result.verified is True


class TestPayrollExactness:
    def _entry(self, **over):
        data = {"employee_id": "E1", "gross_pay": "5000.00",
                "taxes": [{"name": "FIT", "amount": "800.00"}],
                "deductions": [{"name": "401k", "amount": "500.00", "type": "PRE_TAX"}],
                "net_pay_claimed": "3700.00", "currency": "USD"}
        data.update(over)
        return PayrollEntry.model_validate(data)

    def test_ordinary_entry_still_verifies(self):
        assert PayrollGuard().verify_gross_to_net(self._entry()).verified is True

    def test_a_cent_beyond_28_digits_is_not_rounded_away(self):
        # In the default 28-digit context 1E+28 + 0.01 rounded to 1E+28, so a
        # one-cent discrepancy verified.
        entry = self._entry(gross_pay="1" + "0" * 28 + ".01", taxes=[], deductions=[],
                            net_pay_claimed="1" + "0" * 28 + ".00")
        result = PayrollGuard().verify_gross_to_net(entry)
        assert result.verified is False
        assert result.discrepancy == Decimal("0.01")

    @pytest.mark.parametrize("field, value", [("gross_pay", "1E+999999"), ("net_pay_claimed", "1E-999999"),
                                              ("tax", "5E+999999"), ("deduction", "1E+1000")], ids=_ids)
    def test_out_of_range_amount_fails_closed(self, field, value):
        over = {"gross_pay": value} if field == "gross_pay" else {}
        if field == "net_pay_claimed":
            over = {"net_pay_claimed": value}
        if field == "tax":
            over = {"taxes": [{"name": "A", "amount": value}, {"name": "B", "amount": value}]}
        if field == "deduction":
            over = {"deductions": [{"name": "D", "amount": value, "type": "PRE_TAX"}]}
        result = PayrollGuard().verify_gross_to_net(self._entry(**over))
        assert result.verified is False
        assert "outside the supported numeric range" in result.message

    def test_sum_that_cannot_be_exact_fails_closed(self):
        entry = self._entry(taxes=[{"name": "A", "amount": "1E+999"}, {"name": "B", "amount": "1E-999"}])
        result = PayrollGuard().verify_gross_to_net(entry)
        assert result.verified is False
        assert "cannot be computed exactly" in result.message

    def test_fica_beyond_the_default_precision_is_computed(self):
        # quantize ran in the default 28-digit context. An amount with more
        # significant digits than that context holds is still taxed exactly.
        amount = Decimal("1000.000000000000000000000000001")
        result = PayrollGuard().verify_fica_tax(amount, amount, Decimal("62.00"))
        assert result.verified is True

    def test_fica_period_gross_above_the_ytd_fails_closed(self):
        # This used to certify 6.2E+28: a gross_ytd below current_gross made
        # the earlier gross negative and the wage base was skipped
        # (GHSA-x4rh-4vcm-mgj7).
        result = PayrollGuard().verify_fica_tax(Decimal("1000"), Decimal("1E+30"), Decimal("6.2E+28"))
        assert result.verified is False
        assert "gross_ytd must include current_gross" in result.message

    def test_fica_capped_large_ytd_is_unchanged(self):
        result = PayrollGuard().verify_fica_tax(Decimal("1E+30"), Decimal("1E+30"), Decimal("10918.20"))
        assert result.verified is True


class TestDepositInputs:
    def test_text_rates_compare_numerically(self):
        # A text "7.5" was compared with Decimal("7.50") and never matched.
        assert DepositRateGuard().verify_fd_rate(65, "7", "7.5").verified is True

    def test_decimal_rates_unchanged(self):
        assert DepositRateGuard().verify_fd_rate(65, Decimal("7"), Decimal("7.5")).verified is True
        assert DepositRateGuard().verify_fd_rate(30, Decimal("7"), Decimal("7.5")).verified is False


class TestWithholdingBounds:
    @pytest.mark.parametrize("value", ["1E+999999", "1E-999999", "1E+1000"], ids=_ids)
    def test_validated_form_refuses_extreme_liability(self, value):
        with pytest.raises(ValueError):
            W4Form(employee_id="E1", claim_exempt=True, tax_liability_last_year=value, expect_refund_this_year=True)

    @pytest.mark.parametrize("value", [Decimal("1E+999999"), Decimal("NaN"), Decimal("Infinity"), "0", True],
                             ids=_ids)
    def test_unvalidated_form_fails_closed_quickly(self, value):
        # z3 took seconds on RealVal("1E+999999").
        form = W4Form.model_construct(employee_id="E1", claim_exempt=True, tax_liability_last_year=value,
                                      expect_refund_this_year=True)
        started = time.perf_counter()
        result = WithholdingGuard().verify_exempt_status(form)
        assert time.perf_counter() - started < 1
        assert result["verified"] is False
        assert result["audit_trace"]["outcome"] == "INVALID_INPUT"


# ---------------------------------------------------------------------------
# Entry points: preflight and middleware never raise on extreme numbers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", EXTREME_TEXT, ids=_ids)
@pytest.mark.parametrize("intent", [
    {"action": "pay_invoice", "service_type": "194J", "amount": None, "ytd_payment": "0", "claimed_deduction": "0"},
    {"action": "remit_money", "remittance_amount_usd": None, "purpose": "education", "fy_usage": "0"},
    {"action": "trade_tax", "loss_head": "intraday", "loss_amount": None, "offset_head": "f&o"},
], ids=["pay_invoice", "remit_money", "trade_tax"])
def test_preflight_extreme_amount_blocks(intent, value):
    filled = {key: (value if item is None else item) for key, item in intent.items()}
    report = TaxPreFlight().audit_transaction(filled)
    assert report["allowed"] is False
    # The block must come from the guard, not from a missing-field path.
    assert report["checks_run"]
    assert not any("complete verifiable claim" in block or "missing required fields" in block
                   for block in report["blocks"])
    assert len(json.dumps(report, default=str)) < 5000


@pytest.mark.parametrize("value", ["5E+999999", "1E+1000"], ids=_ids)
def test_middleware_extreme_tax_amount_blocks(value):
    payload = {"payroll_entry": {"employee_id": "E1", "gross_pay": "5000.00",
                                 "taxes": [{"name": "A", "amount": value}, {"name": "B", "amount": value}],
                                 "deductions": [], "net_pay_claimed": "0", "currency": "USD"}}
    result = QWEDTaxMiddleware().process_ai_payroll_request(payload)
    assert result["execution_permitted"] is False
    assert result["status"] != "ARITHMETIC_VERIFIED"


# ---------------------------------------------------------------------------
# Review round 1 on #101
# ---------------------------------------------------------------------------


class TestIntakeEdges:
    @pytest.mark.parametrize("value", [10 ** 5000, -(10 ** 5000), 10 ** 1000], ids=["1e5000", "-1e5000", "1e1000"])
    def test_huge_ints_are_refused_without_str(self, value):
        # str() of an int past 4300 digits raises; the bound must not need it.
        parsed, reason = parse_bounded_decimal_field(value, "amount")
        assert parsed is None
        assert reason == "amount is outside the supported numeric range."

    def test_largest_in_range_int_parses(self):
        assert parse_bounded_decimal(9 * 10 ** 999, "amount") == Decimal(9 * 10 ** 999)

    @pytest.mark.parametrize("value", ["1" * 3000, "0" * 5000 + "1", " " * 3000 + "5"], ids=["digits", "zeros", "spaces"])
    def test_over_long_text_is_refused_before_parsing(self, value):
        assert parse_bounded_decimal_field(value, "amount")[1] == "amount is outside the supported numeric range."

    @pytest.mark.parametrize("value", ["0E+999999999", "0E-999999999", Decimal("0E+999999999")], ids=_ids)
    def test_zero_with_an_extreme_exponent_is_out_of_range(self, value):
        # CodeAnt asked whether a zero passes the range check; its adjusted
        # exponent equals its exponent, so it does not.
        assert parse_bounded_decimal_field(value, "amount")[0] is None
        assert decimal_text(Decimal(str(value))) == str(Decimal(str(value)))

    def test_w4_zero_with_an_extreme_exponent_fails_closed_quickly(self):
        form = W4Form.model_construct(employee_id="E1", claim_exempt=True,
                                      tax_liability_last_year=Decimal("0E+999999999"), expect_refund_this_year=True)
        started = time.perf_counter()
        result = WithholdingGuard().verify_exempt_status(form)
        assert time.perf_counter() - started < 1
        assert result["verified"] is False

    @pytest.mark.parametrize("value, text", [
        (10 ** 5000, "<int too large to display>"), ("abc", "abc"), ("x" * 500, "x" * 100 + "..."), (None, "None"),
    ], ids=_ids)
    def test_safe_text_never_raises(self, value, text):
        assert safe_text(value) == text


@pytest.mark.parametrize("call", [
    lambda v: SpeculationGuard().verify_setoff("intraday", v, "f&o"),
    lambda v: RemittanceGuard().verify_lrs_limit(v, "education", "0"),
    lambda v: RemittanceGuard().verify_lrs_limit("1000", "education", v),
    lambda v: GSTGuard().verify_gst_split("KA", "KA", v, "18", "90", "90", "0"),
    lambda v: TransferPricingGuard().verify_arms_length_price(v, "100"),
    lambda v: NexusGuard().check_nexus_liability("CA", v, 1, claimed_collects_tax=True),
    lambda v: CryptoTaxGuard().verify_flat_tax_rate(v, Decimal("1")),
    lambda v: DepositRateGuard().verify_fd_rate(65, v, Decimal("7.5")),
    lambda v: PayrollGuard().verify_fica_tax(v, Decimal("1"), Decimal("1")),
], ids=["speculation", "lrs.amount", "lrs.usage", "gst", "tp", "nexus", "crypto", "deposit", "fica"])
def test_int_past_the_str_digit_limit_fails_closed(call):
    # cubic, CodeAnt, CodeRabbit: the error path echoed str(value) and raised again.
    result = call(10 ** 5000)
    assert _verified(result) is False
    assert _size(result) < 5000


class TestCryptoKeyForms:
    @pytest.mark.parametrize("key", ["\u200bVDA", "V\u200dDA", "\uff36\uff24\uff21", "vda\u2060", "\ufeffVda"], ids=_ids)
    def test_hidden_or_full_width_vda_key_is_blocked(self, key):
        # cubic: a zero-width or full-width key skipped Section 115BBH.
        result = CryptoTaxGuard().verify_set_off({key: Decimal("-100")})
        assert result.verified is False
        assert result.audit_trace["outcome"] == "VDA_LOSS_SETOFF_BLOCKED"

    def test_proof_does_not_depend_on_the_order_of_losses(self):
        # Devin, cubic: the same losses in another order gave another proof.
        first = CryptoTaxGuard().verify_set_off({"EQUITY": Decimal("-1"), "BUSINESS": Decimal("-2")})
        second = CryptoTaxGuard().verify_set_off({"BUSINESS": Decimal("-2"), "EQUITY": Decimal("-1")})
        assert CryptoTaxGuard.to_diagnostic(first).proof_ref == CryptoTaxGuard.to_diagnostic(second).proof_ref

    @pytest.mark.parametrize("key", ["E" * 257, "VDA" + " " * 300], ids=["257 chars", "padded VDA"])
    def test_over_long_key_fails_closed(self, key):
        # cubic: a key of any length was folded and echoed in the trace.
        result = CryptoTaxGuard().verify_set_off({key: Decimal("-1")})
        assert result.verified is False
        assert result.audit_trace["outcome"] == "INVALID_INPUT"
        assert _size(result) < 2000

    def test_trace_keeps_every_loss_when_keys_collide(self):
        # cubic: "EQUITY" and " equity " used to collapse into one trace entry.
        result = CryptoTaxGuard().verify_set_off({"EQUITY": Decimal("-1"), " equity ": Decimal("-2")})
        assert result.verified is True
        assert result.audit_trace["inputs"]["losses"] == [["EQUITY", "-1"], ["EQUITY", "-2"]]


class TestPaddedZeros:
    # cubic: exact_arithmetic trapped Rounded when only trailing zeros were dropped.
    def test_payroll_padded_amounts_verify(self):
        entry = PayrollEntry.model_validate({
            "employee_id": "E1", "gross_pay": "5000." + "0" * 999, "taxes": [{"name": "A", "amount": "800"}],
            "deductions": [{"name": "D", "amount": "500." + "0" * 999, "type": "PRE_TAX"}],
            "net_pay_claimed": "3700", "currency": "USD"})
        assert PayrollGuard().verify_gross_to_net(entry).verified is True

    def test_deposit_padded_rate_verifies(self):
        assert DepositRateGuard().verify_fd_rate(65, "7." + "0" * 999, "7.5").verified is True

    def test_transfer_pricing_padded_price_verifies(self):
        assert TransferPricingGuard().verify_arms_length_price("100." + "0" * 997, "100." + "0" * 997)["verified"] is True


@pytest.mark.parametrize("amount", ["1E+1000000", "-1E+1000000", "9E+999999999", "1E+1000", 10 ** 5000],
                         ids=_ids)
def test_calculate_tcs_raises_value_error_not_overflow(amount):
    # Sentry: an exponent past the decimal limit raised decimal.Overflow; the
    # documented contract is ValueError.
    with pytest.raises(ValueError):
        RemittanceGuard().calculate_tcs(amount, "education")


def test_calculate_tcs_ordinary_amount_unchanged():
    assert RemittanceGuard().calculate_tcs("900000", "education") == Decimal("10000.00")


def test_calculate_tcs_is_exact_under_a_reduced_caller_precision():
    # Sentry, Devin, cubic: the threshold subtraction ran in the caller's
    # context, so at 8 digits 3,000,000.09 became 3,000,000.1.
    with localcontext() as context:
        context.prec = 8
        tcs = RemittanceGuard().calculate_tcs("3700000.09", "education")
    assert tcs == Decimal("150000.0045")


class TestInexactFallbacks:
    """Results that cannot be computed exactly fail closed (Codecov gaps)."""

    def test_transfer_pricing_range_beyond_the_exact_digits(self):
        result = TransferPricingGuard().verify_arms_length_price("1", "9" * 999, tolerance_percent="1." + "0" * 998 + "1")
        assert result["verified"] is False
        assert result["message"] == "Inputs cannot be computed exactly: the result would be rounded or is out of range."

    def test_crypto_tax_beyond_the_exact_digits(self):
        result = CryptoTaxGuard().verify_flat_tax_rate("9" * 1000, Decimal("1"))
        assert result.verified is False
        assert result.audit_trace["outcome"] == "INEXACT"

    def test_deposit_sum_beyond_the_exact_digits(self):
        result = DepositRateGuard().verify_fd_rate(65, "9" * 999, "1", "0." + "0" * 999 + "1")
        assert result.verified is False
        assert "cannot be computed exactly" in result.message

    def test_fica_tax_beyond_the_exact_digits(self):
        small = "0." + "1" * 1000  # times 0.062 needs 1001 digits
        result = PayrollGuard().verify_fica_tax(small, small, "0")
        assert result.verified is False
        assert "cannot be computed exactly" in result.message

    def test_fica_already_capped_ytd_expects_zero(self):
        result = PayrollGuard().verify_fica_tax("200000", "1000", "0")
        assert result.verified is True
        assert "Already hit YTD Limit" in result.message


@pytest.mark.parametrize("call, field", [
    (lambda: NexusGuard().check_nexus_liability("CA", "abc", 1, claimed_collects_tax=True), "ytd_sales"),
    (lambda: SpeculationGuard().verify_setoff("intraday", "abc", "f&o"), "loss_amount"),
    (lambda: TransferPricingGuard().verify_arms_length_price("100", "abc"), "benchmark_price"),
    (lambda: GSTGuard().verify_gst_split("KA", "KA", "1000", "18", "-1", "90", "0"), "claimed_cgst"),
], ids=["nexus", "speculation", "transfer pricing", "gst"])
def test_invalid_input_reason_is_the_fixed_parser_message(call, field):
    # QWED Security flagged these error paths for echoing the exception
    # text; the message now comes from the parser's fixed reason and stays
    # the same.
    result = call()
    message = result.get("error") or result.get("message")
    assert message.startswith(field)
    assert message.endswith(("must be a numeric value.", "must be non-negative."))

