"""Numeric-domain gaps (#76).

Each guard here used to return a confident verified result for an input that
is out of its domain:

* InputCreditGuard certified a credit larger than the invoice could carry.
* CryptoTaxGuard rounded the claim before comparing, so 300.004 verified.
* GSTGuard allowed two paise per leg, so the total could be off by four, and
  verified a split at any rate, such as 500%.
* CapitalGainsGuard compared rates as text, so a correct "12.50" was refused.
* NexusGuard accepted a fractional transaction count.

ValuationGuard accepting "Infinity", the issue's first item, was fixed by #95;
the tests here cover every input and the TaxPreFlight route the issue named.
"""

import pathlib
import runpy
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    Rounded,
    localcontext,
)

import pytest

import qwed_tax
from qwed_tax import TaxPreFlight
from qwed_tax.diagnostics import TaxDiagnosticStatus
from qwed_tax.guards.capital_gains_guard import CapitalGainsGuard
from qwed_tax.guards.indirect_tax_guard import InputCreditGuard
from qwed_tax.guards.nexus_guard import NexusGuard
from qwed_tax.guards.valuation_guard import ValuationGuard
from qwed_tax.jurisdictions.india.guards.crypto_guard import CryptoTaxGuard
from qwed_tax.jurisdictions.india import gst_limits
from qwed_tax.jurisdictions.india.guards.gst_guard import GSTGuard
from qwed_tax.numeric import INEXACT_ARITHMETIC_MESSAGE, exact_product


def _digits(text, zero):
    """text with its ASCII digits moved to the Unicode block starting at zero."""
    return "".join(chr(zero + int(ch)) if ch.isdigit() else ch for ch in text)


def _short_id(value):
    """A short test id; repr() of an int past the str() digit limit raises."""
    try:
        return repr(value)[:20]
    except ValueError:
        return "<huge int>"


# --- InputCreditGuard: tax paid capped at 40% of amount -----------------------


class TestITCMaximumRate:
    def setup_method(self):
        self.guard = InputCreditGuard()

    @pytest.mark.parametrize(
        "amount, tax_paid",
        [
            ("100", "1000000"),  # the issue's reproduction
            ("100", "40.01"),  # one paisa above 40%
            ("100", "40.0000000001"),
            ("0", "0.01"),  # no amount, some tax
            ("100", "4.0001E+1"),  # exponent form
            (" 100 ", " 40.01 "),  # padded text
            (100, 41),  # ints
            ("0." + "0" * 999 + "1", "1"),  # tax on the smallest in-range amount
        ],
    )
    def test_tax_above_the_maximum_rate_blocks(self, amount, tax_paid):
        res = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", amount, tax_paid)
        assert res["verified"] is False
        assert res["eligible_itc"] == "0"
        assert res["audit_trace"]["rule_id"] == "ITC_TAX_ABOVE_MAXIMUM_RATE"
        assert res["audit_trace"]["outcome"] == "TAX_ABOVE_MAXIMUM_RATE"
        assert "Section 9(1)" in res["audit_trace"]["statute"]
        assert InputCreditGuard.to_diagnostic(res).status == TaxDiagnosticStatus.BLOCKED

    @pytest.mark.parametrize(
        "amount, tax_paid, eligible",
        [
            ("100", "40", "40"),  # exactly 40% is allowed
            ("100", "40.000", "40.000"),  # trailing zeros keep the value
            ("100", "18", "18"),
            ("1000", "0", "0"),
            ("0", "0", "0"),
            ("9" * 1000, "1", "1"),  # the 40% product is wider than 1000 digits
        ],
        ids=["40%", "40.000", "18%", "zero tax", "zero both", "1000 nines"],
    )
    def test_tax_within_the_maximum_rate_is_still_eligible(self, amount, tax_paid, eligible):
        res = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", amount, tax_paid)
        assert res["verified"] is True
        assert res["eligible_itc"] == eligible
        assert InputCreditGuard.to_diagnostic(res).status == TaxDiagnosticStatus.VERIFIED

    @pytest.mark.parametrize(
        "tax_paid",
        [_digits("40.01", 0xFF10), _digits("40.01", 0x660), "4_0.01", "+40.01"],
        ids=["fullwidth", "arabic-indic", "underscore", "plus sign"],
    )
    def test_cap_applies_to_every_spelling_of_the_number(self, tax_paid):
        res = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", "100", tax_paid)
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "TAX_ABOVE_MAXIMUM_RATE"

    def test_zero_width_character_in_tax_paid_fails_closed(self):
        res = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", "100", "40" + chr(0x200B))
        assert res["verified"] is False
        assert res["reason"] == "tax_paid must be a numeric value."

    def test_allowed_credit_records_the_cap_it_was_checked_against(self):
        # Devin, cubic: a credit allowed only by paise rounding left no
        # evidence of it, and got the same proof as a routine one.
        rounded = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", "999.99", "400.00")
        inputs = rounded["audit_trace"]["inputs"]
        assert inputs["amount"] == "999.99"
        assert inputs["tax_paid"] == "400"
        assert inputs["tax_cap"] == {
            "maximum_rate": "40%",
            "exact_maximum_tax": "399.996",
            "rounded_maximum_tax": "400",
            "basis": "WITHIN_PAISE_ROUNDING",
        }
        routine = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", "1000", "180")
        assert routine["audit_trace"]["inputs"]["tax_cap"]["basis"] == "WITHIN_EXACT_MAXIMUM"
        rounded_proof = InputCreditGuard.to_diagnostic(rounded).proof_ref
        assert rounded_proof != InputCreditGuard.to_diagnostic(routine).proof_ref

    def test_allowed_gift_records_the_cap_too(self):
        res = self.guard.verify_itc_eligibility("gift to employee", "30000", "5400")
        assert res["verified"] is True
        assert res["audit_trace"]["inputs"]["tax_paid"] == "5400"
        assert res["audit_trace"]["inputs"]["tax_cap"]["basis"] == "WITHIN_EXACT_MAXIMUM"

    def test_allowed_evidence_does_not_depend_on_number_spelling(self):
        plain = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", "1000", "180")
        spelled = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", "1E+3", "180.00")
        assert InputCreditGuard.to_diagnostic(plain).proof_ref == InputCreditGuard.to_diagnostic(spelled).proof_ref

    def test_gift_category_is_capped_too(self):
        # A gift of at most INR 50,000 is eligible, but not with tax above 40%.
        res = self.guard.verify_itc_eligibility("gift to employee", "100", "1000000")
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "TAX_ABOVE_MAXIMUM_RATE"

    def test_blocked_category_still_cites_section_17_5(self):
        # Section 17(5) blocks need no amounts, so they are decided first.
        res = self.guard.verify_itc_eligibility("catering", "100", "1000000")
        assert res["audit_trace"]["rule_id"] == "ITC_BLOCKED_17_5"

    def test_trace_records_the_cap(self):
        res = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", "100", "1000000")
        assert res["audit_trace"]["inputs"] == {
            "amount": "100",
            "tax_paid": "1000000",
            "maximum_rate": "40%",
            "exact_maximum_tax": "40",
            "rounded_maximum_tax": "40",
        }

    @pytest.mark.parametrize(
        "amount, tax_paid",
        [
            ("999.99", "400.00"),  # CGST and SGST 199.998 each, rounded to 200.00
            ("999.99", "400"),
            ("1000.0125", "400.01"),  # IGST 400.005, rounded to 400.01
            ("0.0125", "0.01"),  # IGST 0.005, rounded to 0.01
            ("999.99", "399.996"),  # the exact 40%
            ("999.99", "399.99"),
        ],
    )
    def test_tax_rounded_to_the_paisa_at_the_maximum_rate_is_allowed(self, amount, tax_paid):
        # Devin, cubic: an invoice at 40% shows each leg rounded to the paisa,
        # which can exceed the exact 40% of the value.
        res = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", amount, tax_paid)
        assert res["verified"] is True

    @pytest.mark.parametrize(
        "amount, tax_paid, rounded_maximum",
        [
            ("999.99", "400.01", "400"),  # one paisa beyond the rounded legs
            ("999.99", "399.997", "400"),  # sub-paise above the exact cap: not rounding
            ("999.99", "399.9999", "400"),
            ("1000.0125", "400.02", "400.01"),
            ("1000.0125", "400.006", "400.01"),
            ("0.0125", "0.02", "0.01"),
        ],
    )
    def test_tax_beyond_the_rounding_allowance_blocks(self, amount, tax_paid, rounded_maximum):
        res = self.guard.verify_itc_eligibility("OFFICE_SUPPLIES", amount, tax_paid)
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "TAX_ABOVE_MAXIMUM_RATE"
        assert res["audit_trace"]["inputs"]["rounded_maximum_tax"] == rounded_maximum

    def test_preflight_expense_claim_blocks(self):
        report = TaxPreFlight().audit_transaction(
            {"action": "expense_claim", "expense_category": "OFFICE_SUPPLIES", "amount": "100", "tax_paid": "1000000"}
        )
        assert report["allowed"] is False
        assert any("40%" in block for block in report["blocks"])


class TestExactProduct:
    def test_product_wider_than_the_exact_digits_is_exact(self):
        with localcontext(Context(prec=5000)):
            expected = Decimal("9" * 1000) * Decimal("0.40")
        assert exact_product(Decimal("9" * 1000), Decimal("0.40")) == expected
        assert str(expected).endswith("9.60")
        assert len(str(expected)) == 1003

    @pytest.mark.parametrize("left", ["1E+1000", "1E-1001", "Infinity", "NaN"])
    def test_input_outside_the_range_raises_value_error(self, left):
        with pytest.raises(ValueError, match="cannot be computed exactly"):
            exact_product(Decimal(left), Decimal("0.40"))
        assert INEXACT_ARITHMETIC_MESSAGE.startswith("Inputs cannot be computed exactly")


# --- CryptoTaxGuard: claims compared exactly at paise ---------------------------


class TestCryptoClaimPrecision:
    def setup_method(self):
        self.guard = CryptoTaxGuard()

    @pytest.mark.parametrize(
        "claim",
        ["300.004", "300.005", "299.995", "300.0001", "300.00000001", "299.999", "300.01", "299.99"],
    )
    def test_claim_that_only_rounds_to_the_expected_tax_blocks(self, claim):
        res = self.guard.verify_flat_tax_rate(Decimal("1000"), Decimal(claim))
        assert res.verified is False
        assert res.audit_trace["outcome"] == "FLAT_TAX_MISMATCH"
        assert CryptoTaxGuard.to_diagnostic(res).status == TaxDiagnosticStatus.BLOCKED

    @pytest.mark.parametrize("claim", ["300", "300.00", "300.000", "3E+2", "3.0E+2", "300.0000000000"])
    def test_claim_equal_to_the_expected_tax_verifies(self, claim):
        res = self.guard.verify_flat_tax_rate(Decimal("1000"), Decimal(claim))
        assert res.verified is True
        assert res.audit_trace["outcome"] == "FLAT_TAX_VERIFIED"

    @pytest.mark.parametrize("claim", ["300.00", "300.000", "3E+2", "3.0E+2"])
    def test_proof_does_not_depend_on_how_the_claim_is_spelled(self, claim):
        # CodeRabbit (same point as capital gains): equal values, same proof.
        first = self.guard.verify_flat_tax_rate(Decimal("1000"), Decimal("300"))
        second = self.guard.verify_flat_tax_rate(Decimal("1E+3"), Decimal(claim))
        assert CryptoTaxGuard.to_diagnostic(first).proof_ref == CryptoTaxGuard.to_diagnostic(second).proof_ref
        assert second.audit_trace["inputs"] == {"vda_income": "1000", "expected_tax": "300", "claimed_tax": "300"}

    def test_sub_paise_claim_is_explained(self):
        res = self.guard.verify_flat_tax_rate(Decimal("1000"), Decimal("300.004"))
        assert "below one paisa" in res.message

    def test_whole_paise_mismatch_has_no_precision_note(self):
        res = self.guard.verify_flat_tax_rate(Decimal("1000"), Decimal("301"))
        assert "below one paisa" not in res.message

    def test_expected_tax_is_rounded_half_up_and_the_claim_is_not(self):
        # 30% of 1000.005 is 300.0015: the expected tax is 300.00, and the
        # exact 300.0015 is not a paise amount, so it does not match.
        assert self.guard.verify_flat_tax_rate(Decimal("1000.005"), Decimal("300.00")).verified is True
        assert self.guard.verify_flat_tax_rate(Decimal("1000.005"), Decimal("300.0015")).verified is False
        # 30% of 1000.05 is 300.015, half up to 300.02.
        assert self.guard.verify_flat_tax_rate(Decimal("1000.05"), Decimal("300.02")).verified is True
        assert self.guard.verify_flat_tax_rate(Decimal("1000.05"), Decimal("300.01")).verified is False

    @pytest.mark.parametrize("claim", ["0.004", "0.001", "-0.004"])
    def test_zero_income_needs_an_exactly_zero_claim(self, claim):
        assert self.guard.verify_flat_tax_rate(Decimal("0"), Decimal(claim)).verified is False

    @pytest.mark.parametrize("claim", ["0", "0.00", "-0"])
    def test_zero_income_zero_claim_verifies(self, claim):
        assert self.guard.verify_flat_tax_rate(Decimal("0"), Decimal(claim)).verified is True


# --- GSTGuard: each leg rounded to the paisa, no tolerance ------------------------


class TestGSTSplitPolicy:
    def setup_method(self):
        self.guard = GSTGuard()

    @pytest.mark.parametrize(
        "cgst, sgst",
        [
            ("90.02", "90.02"),  # the issue's reproduction: four paise over
            ("90.01", "90"),
            ("90", "89.99"),
            ("90.004", "90"),  # below a paisa is not rounded away
            ("90.0000001", "90"),
            ("90", "90.005"),
        ],
    )
    def test_intra_state_leg_off_by_any_amount_blocks(self, cgst, sgst):
        res = self.guard.verify_gst_split("KA", "KA", "1000", "18", cgst, sgst, "0")
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "SPLIT_MISMATCH"

    @pytest.mark.parametrize("igst", ["180.01", "179.99", "180.004", "180.0001"])
    def test_inter_state_leg_off_by_any_amount_blocks(self, igst):
        res = self.guard.verify_gst_split("KA", "MH", "1000", "18", "0", "0", igst)
        assert res["verified"] is False

    @pytest.mark.parametrize(
        "cgst, sgst, igst",
        [("90", "90", "0"), ("90.00", "90.00", "0.00"), ("90.000", "90.0", "0E-5"), ("9E+1", "9.0E+1", "0")],
    )
    def test_exact_claims_in_any_notation_verify(self, cgst, sgst, igst):
        res = self.guard.verify_gst_split("KA", "KA", "1000", "18", cgst, sgst, igst)
        assert res["verified"] is True
        assert res["audit_trace"]["outcome"] == "SPLIT_VERIFIED"

    def test_exact_sub_paise_half_is_not_a_paise_claim(self):
        # 5% of 999 is 49.95, so each leg is 24.975 exactly; the leg amount
        # is 24.98 (half up), and the unrounded 24.975 does not match it.
        res = self.guard.verify_gst_split("KA", "KA", "999", "5", "24.975", "24.975", "0")
        assert res["verified"] is False

    def test_half_up_not_half_even(self):
        # 5% of 1001 is 50.05, so each leg is 25.025: half up gives 25.03,
        # half even would give 25.02.
        assert self.guard.verify_gst_split("KA", "KA", "1001", "5", "25.03", "25.03", "0")["verified"] is True
        assert self.guard.verify_gst_split("KA", "KA", "1001", "5", "25.02", "25.02", "0")["verified"] is False

    def test_policy_and_exact_amounts_are_in_the_trace(self):
        res = self.guard.verify_gst_split("KA", "KA", "999", "5", "24.98", "24.98", "0")
        trace = res["audit_trace"]
        assert trace["rule_id"] == "GST_SPLIT"
        assert "IGST Act" in trace["statute"]
        inputs = trace["inputs"]
        assert inputs["rounding"] == GSTGuard.SPLIT_ROUNDING_POLICY
        assert "no tolerance" in inputs["rounding"]
        assert inputs["exact"] == {"cgst": "24.975", "sgst": "24.975", "igst": "0"}
        assert inputs["expected"] == {"cgst": "24.98", "sgst": "24.98", "igst": "0"}
        assert inputs["supply_type"] == "INTRA_STATE"
        assert (inputs["supplier_state"], inputs["place_of_supply"]) == ("KA", "KA")

    def test_trace_records_the_compared_locations(self):
        # Devin, cubic: KA->MH and KA->TN gave the same trace.
        guard = self.guard
        to_mh = guard.verify_gst_split("KA", "MH", "1000", "18", "0", "0", "180")["audit_trace"]["inputs"]
        to_tn = guard.verify_gst_split("KA", "TN", "1000", "18", "0", "0", "180")["audit_trace"]["inputs"]
        assert (to_mh["supplier_state"], to_mh["place_of_supply"]) == ("KA", "MH")
        assert to_tn["place_of_supply"] == "TN"
        padded = guard.verify_gst_split(" ka ", "mh\t", "1000", "18", "0", "0", "180")["audit_trace"]["inputs"]
        assert padded == to_mh

    @pytest.mark.parametrize("field", ["supplier", "place"])
    def test_over_long_location_fails_closed(self, field):
        # cubic: the locations are traced in full, so they are bounded.
        long_name = "K" * 65
        supplier, place = (long_name, "KA") if field == "supplier" else ("KA", long_name)
        res = self.guard.verify_gst_split(supplier, place, "1000", "18", "0", "0", "180")
        assert res["verified"] is False
        assert "at most 64 characters" in res["error"]
        assert "audit_trace" not in res

    def test_longest_state_name_is_accepted(self):
        name = "Dadra and Nagar Haveli and Daman and Diu"
        res = self.guard.verify_gst_split(name, " " + name.lower() + " ", "1000", "18", "90", "90", "0")
        assert res["verified"] is True
        assert res["audit_trace"]["inputs"]["supplier_state"] == name.upper()

    def test_trace_does_not_depend_on_number_spelling(self):
        plain = self.guard.verify_gst_split("KA", "KA", "1000", "18", "90", "90", "0")["audit_trace"]
        spelled = self.guard.verify_gst_split("KA", "KA", "1E+3", "18.0", "90.000", "9E+1", "0.00")["audit_trace"]
        assert plain == spelled

    @pytest.mark.parametrize(
        "claim, verified",
        [(_digits("90", 0xFF10), True), (_digits("90.02", 0xFF10), False), ("9_0.02", False),
         ("90" + chr(0x200B), False)],
        ids=["fullwidth exact", "fullwidth off", "underscore off", "zero-width"],
    )
    def test_claim_spellings(self, claim, verified):
        res = self.guard.verify_gst_split("KA", "KA", "1000", "18", claim, claim, "0")
        assert res["verified"] is verified

    def test_wrong_type_note_is_kept(self):
        res = self.guard.verify_gst_split("KA", "KA", "1000", "18", "90", "90", "0.001")
        assert res["verified"] is False
        assert "IGST claimed on an intra-state supply" in res["error"]

    @pytest.mark.parametrize(
        "rate",
        [
            "40.01",
            "40.0000000001",
            "41",
            "100",
            "500",  # verified on main with 2500 per leg
            "1E+6",
            "4.0001E+1",
            " 41 ",
            "41\n",
            41,
            40.5,
            Decimal("40.000001"),
            _digits("41", 0x0660),  # Arabic-Indic digits
            _digits("41", 0xFF10),  # fullwidth digits
            "9" * 1000,
        ],
        ids=_short_id,
    )
    def test_rate_above_the_statutory_maximum_fails_closed(self, rate):
        # A claim computed correctly for the rate given used to verify.
        res = self.guard.verify_gst_split("KA", "KA", "1000", rate, "250", "250", "0")
        assert res["verified"] is False
        assert res["error"] == GSTGuard.MAX_GST_RATE_MESSAGE
        assert "audit_trace" not in res

    @pytest.mark.parametrize("supplier, place", [("KA", "KA"), ("KA", "MH")])
    def test_rate_above_maximum_blocks_both_supply_types(self, supplier, place):
        legs = ("2500", "2500", "0") if supplier == place else ("0", "0", "5000")
        res = self.guard.verify_gst_split(supplier, place, "1000", "500", *legs)
        assert res["verified"] is False
        assert res["error"] == GSTGuard.MAX_GST_RATE_MESSAGE

    @pytest.mark.parametrize(
        "rate, legs",
        [
            ("40", ("200", "200", "0")),
            ("40.00", ("200", "200", "0")),
            ("4E+1", ("200", "200", "0")),
            (_digits("40", 0xFF10), ("200", "200", "0")),
            ("28", ("140", "140", "0")),  # the top rate before 22.09.2025
            ("0", ("0", "0", "0")),
            ("0.25", ("1.25", "1.25", "0")),
        ],
        ids=repr,
    )
    def test_rate_at_or_below_the_maximum_still_verifies(self, rate, legs):
        res = self.guard.verify_gst_split("KA", "KA", "1000", rate, *legs)
        assert res["verified"] is True

    @pytest.mark.parametrize("rate", ["NaN", "Infinity", "40%", "4" + chr(0x200B) + "1", "", None, True])
    def test_malformed_rate_still_fails_closed(self, rate):
        res = self.guard.verify_gst_split("KA", "KA", "1000", rate, "200", "200", "0")
        assert res["verified"] is False
        assert "gst_rate" in res["error"]

    def test_rate_bound_is_shared_with_the_itc_cap(self):
        # cubic: one definition of the 40% bound for both guards. The forms
        # are literals (see gst_limits), so check here that they agree.
        with localcontext(Context(prec=28)):
            assert gst_limits.MAX_GST_RATE == Decimal("0.40")
            assert gst_limits.MAX_HALF_GST_RATE * 2 == gst_limits.MAX_GST_RATE
            assert gst_limits.MAX_GST_RATE * 100 == gst_limits.MAX_GST_RATE_PERCENT
            assert gst_limits.MAX_GST_RATE_TEXT == f"{gst_limits.MAX_GST_RATE_PERCENT}%"
        assert GSTGuard.MAX_GST_RATE_MESSAGE == (
            "gst_rate must not exceed 40 (percent), the statutory maximum GST rate."
        )
        itc = InputCreditGuard().verify_itc_eligibility("OFFICE_SUPPLIES", "100", "40.01")
        assert itc["audit_trace"]["inputs"]["maximum_rate"] == gst_limits.MAX_GST_RATE_TEXT
        assert "(40% under IGST Act Section 5(1)" in itc["reason"]

    @pytest.mark.parametrize("precision", [1, 3])
    def test_import_time_code_and_guards_work_under_a_strict_decimal_context(self, precision):
        # Devin: deriving the limits with Decimal arithmetic at import time
        # raised decimal.Rounded under a caller's strict context, so
        # `import qwed_tax` failed. The top-level code of the modules this
        # change touches is run again here under such a context (runpy, in
        # a fresh namespace, without touching sys.modules), and the guards
        # are then called under it.
        strict = Context(prec=precision, traps=[Rounded, Inexact, InvalidOperation, DivisionByZero, Overflow])
        root = pathlib.Path(qwed_tax.__file__).parent
        paths = (
            "jurisdictions/india/gst_limits.py",
            "jurisdictions/india/guards/gst_guard.py",
            "guards/indirect_tax_guard.py",
        )
        with localcontext(strict):
            namespaces = {path: runpy.run_path(str(root / path), run_name="__strict_decimal_check__") for path in paths}
            assert namespaces[paths[0]]["MAX_GST_RATE_TEXT"] == "40%"
            for split_guard in (GSTGuard(), namespaces[paths[1]]["GSTGuard"]()):
                assert split_guard.verify_gst_split("KA", "KA", "1000", "18", "90", "90", "0")["verified"] is True
                assert split_guard.verify_gst_split("KA", "KA", "1000", "500", "2500", "2500", "0")["verified"] is False
            for itc_guard in (InputCreditGuard(), namespaces[paths[2]]["InputCreditGuard"]()):
                assert itc_guard.verify_itc_eligibility("OFFICE_SUPPLIES", "999.99", "400.00")["verified"] is True
                assert itc_guard.verify_itc_eligibility("OFFICE_SUPPLIES", "100", "40.01")["verified"] is False

    def test_malformed_claim_is_reported_before_the_rate(self):
        res = self.guard.verify_gst_split("KA", "KA", "1000", "500", "abc", "2500", "0")
        assert res["verified"] is False
        assert "claimed_cgst" in res["error"]


# --- CapitalGainsGuard: rates compared as numbers ---------------------------------


class TestCapitalGainsRate:
    def setup_method(self):
        self.guard = CapitalGainsGuard()

    @pytest.mark.parametrize(
        "claim",
        ["12.5", "12.50", "12.500", "12.5%", "12.50%", " 12.5 % ", "12.5\t", "\n12.5%",
         "1.25E+1", "125E-1", Decimal("12.5"), Decimal("12.50"), 12.5],
        ids=repr,
    )
    def test_correct_ltcg_rate_in_any_notation_verifies(self, claim):
        res = self.guard.verify_tax_rate("equity", "LTCG", claim)
        assert res["verified"] is True
        assert res["audit_trace"]["outcome"] == "RATE_VERIFIED"
        assert CapitalGainsGuard.to_diagnostic(res).status == TaxDiagnosticStatus.VERIFIED

    @pytest.mark.parametrize("claim", ["20", "20.0", "20%", 20, Decimal("2E+1")], ids=repr)
    def test_correct_stcg_rate_verifies(self, claim):
        assert self.guard.verify_tax_rate("equity", "STCG", claim)["verified"] is True

    @pytest.mark.parametrize("claim", ["12.51", "12.49", "12.5000001", "0.125", "125", "13%", "-12.5"], ids=repr)
    def test_wrong_rate_blocks(self, claim):
        res = self.guard.verify_tax_rate("equity", "LTCG", claim)
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "RATE_MISMATCH"
        assert CapitalGainsGuard.to_diagnostic(res).status == TaxDiagnosticStatus.BLOCKED

    @pytest.mark.parametrize(
        "claim",
        ["%12.5", "12.5%%", "12%.5", "12.5 percent", "12.5 pct", "", "%", "   ", "NaN", "Infinity", "-Infinity",
         "1E+999999", None, True, False, [12.5], 10 ** 5000, "9" * 3000],
        ids=_short_id,
    )
    def test_malformed_rate_blocks_without_raising(self, claim):
        res = self.guard.verify_tax_rate("equity", "LTCG", claim)
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] in ("INVALID_RATE", "RATE_MISMATCH")
        assert CapitalGainsGuard.to_diagnostic(res).status == TaxDiagnosticStatus.BLOCKED
        assert len(res["error"]) < 500

    @pytest.mark.parametrize(
        "claim, verified",
        [
            (_digits("12.5", 0x660), True),  # Arabic-Indic digits: compared by value
            (_digits("12.51", 0x660), False),
            (_digits("12.5", 0xFF10), True),  # fullwidth digits
            (_digits("12.5", 0xFF10) + "%", True),
            ("12.5" + chr(0xA0) + "%", True),  # no-break space is whitespace
        ],
        ids=["arabic-indic", "arabic-indic wrong", "fullwidth", "fullwidth with %", "nbsp"],
    )
    def test_unicode_digits_are_compared_by_value(self, claim, verified):
        assert self.guard.verify_tax_rate("equity", "LTCG", claim)["verified"] is verified

    @pytest.mark.parametrize(
        "claim",
        ["12.5" + chr(0x200B) + "%", "12" + chr(0x200B) + ".5", "12.5" + chr(0xFEFF), "12.5" + chr(0xFF05), "12,5"],
        ids=["zero-width before %", "zero-width inside", "BOM", "fullwidth percent", "decimal comma"],
    )
    def test_hidden_or_foreign_characters_fail_closed(self, claim):
        res = self.guard.verify_tax_rate("equity", "LTCG", claim)
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "INVALID_RATE"

    def test_trace_records_the_claim_canonically(self):
        res = self.guard.verify_tax_rate("equity", "LTCG", "12.50%")
        assert res["audit_trace"]["inputs"]["claimed"] == "12.5"
        assert res["audit_trace"]["inputs"]["expected"] == "12.5"

    @pytest.mark.parametrize("claim", ["12.50", "12.5%", "1.25E+1", Decimal("12.500")], ids=repr)
    def test_proof_does_not_depend_on_how_the_rate_is_spelled(self, claim):
        # CodeRabbit: "12.5%" and "12.50%" both verified with different proof_refs.
        first = CapitalGainsGuard.to_diagnostic(self.guard.verify_tax_rate("equity", "LTCG", "12.5"))
        second = CapitalGainsGuard.to_diagnostic(self.guard.verify_tax_rate("equity", "LTCG", claim))
        assert first.proof_ref == second.proof_ref

    def test_no_rate_trace_is_bounded(self):
        # cubic: the NO_RATE trace copied unbounded text.
        res = self.guard.verify_tax_rate("x" * 100000, "LTCG" * 10000, "12.5")
        assert res["audit_trace"]["outcome"] == "NO_RATE"
        assert len(res["audit_trace"]["inputs"]["asset_type"]) <= 103  # 100 plus "..."
        assert len(res["audit_trace"]["inputs"]["term"]) <= 103

    @pytest.mark.parametrize("asset_type, term", [(None, "LTCG"), (5, "LTCG"), ("equity", None), ("equity", 1)])
    def test_non_text_asset_type_or_term_is_unverifiable_not_a_crash(self, asset_type, term):
        res = self.guard.verify_tax_rate(asset_type, term, "12.5")
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "NO_RATE"
        assert CapitalGainsGuard.to_diagnostic(res).status == TaxDiagnosticStatus.UNVERIFIABLE

    def test_slab_rate_does_not_echo_a_huge_int(self):
        res = self.guard.verify_tax_rate("debt", "LTCG", 10 ** 5000)
        assert res["audit_trace"]["outcome"] == "SLAB_RATE"
        assert len(res["error"]) < 500

    def test_preflight_numeric_rate_is_checked_not_a_crash(self):
        intent = {
            "action": "trade_tax",
            "asset_type": "equity",
            "dates": {"buy": "2020-01-01", "sell": "2024-06-01"},
            "claimed_rate": 12.5,
        }
        assert TaxPreFlight().audit_transaction(intent)["allowed"] is True
        intent["claimed_rate"] = "12.50%"
        assert TaxPreFlight().audit_transaction(intent)["allowed"] is True
        intent["claimed_rate"] = "12.51"
        assert TaxPreFlight().audit_transaction(intent)["allowed"] is False


# --- ValuationGuard: non-finite inputs (issue item 1, fixed by #95) -------------

_CONVERSION = {"investment": "100000", "cap_price": "10", "discount": "0.2", "next_round_price": "5"}
_PREFLIGHT_FIELDS = {
    "investment": "investment_amount",
    "cap_price": "cap_price",
    "discount": "discount",
    "next_round_price": "next_round_price",
}
_NON_FINITE = ["Infinity", "-Infinity", "inf", "NaN", "sNaN", " Infinity "]


class TestValuationNonFinite:
    def setup_method(self):
        self.guard = ValuationGuard()

    def test_baseline_conversion_verifies(self):
        # The cap gives 10, the discount gives 4, so 100000 converts at 4.
        res = self.guard.verify_conversion(*_CONVERSION.values(), claimed_shares="25000")
        assert res["verified"] is True
        assert ValuationGuard.to_diagnostic(res).status is TaxDiagnosticStatus.VERIFIED

    @pytest.mark.parametrize("value", _NON_FINITE)
    @pytest.mark.parametrize("field", list(_CONVERSION))
    def test_non_finite_input_fails_closed(self, field, value):
        args = {**_CONVERSION, field: value}
        res = self.guard.verify_conversion(*args.values(), claimed_shares="25000")
        assert res["verified"] is False
        assert res["error"] == "Invalid numerical input for valuation."
        assert ValuationGuard.to_diagnostic(res).status is not TaxDiagnosticStatus.VERIFIED

    @pytest.mark.parametrize("value", ["Infinity", "NaN"])
    @pytest.mark.parametrize("claim", ["claimed_shares", "claimed_price"])
    def test_non_finite_claim_does_not_verify(self, claim, value):
        res = self.guard.verify_conversion(*_CONVERSION.values(), **{claim: value})
        assert res["verified"] is False


class TestPreflightCorporateActionNonFinite:
    def _intent(self, **overrides):
        intent = {
            "action": "corporate_action",
            "investment_round": "convertible_note",
            **{_PREFLIGHT_FIELDS[field]: value for field, value in _CONVERSION.items()},
            "claimed_shares": "25000",
        }
        intent.update(overrides)
        return intent

    def test_baseline_is_allowed(self):
        report = TaxPreFlight().audit_transaction(self._intent())
        assert report["allowed"] is True

    @pytest.mark.parametrize("value", _NON_FINITE)
    @pytest.mark.parametrize("field", list(_PREFLIGHT_FIELDS.values()))
    def test_non_finite_input_blocks(self, field, value):
        # The issue's reproduction: an "Infinity" investment was allowed.
        report = TaxPreFlight().audit_transaction(self._intent(**{field: value}))
        assert report["allowed"] is False
        assert report["blocks"] == ["Invalid numerical input for valuation."]


# --- NexusGuard: whole-number transaction counts ------------------------------


class TestNexusTransactionCount:
    def setup_method(self):
        self.guard = NexusGuard()

    @pytest.mark.parametrize("count", [2.5, 199.9, 200.5, 0.1, 1e-300, 99.99999999])
    def test_fractional_count_blocks(self, count):
        res = self.guard.check_nexus_liability("NY", "0", count, claimed_collects_tax=False)
        assert res["verified"] is False
        assert res["error"] == "transaction_count must be a whole number."

    @pytest.mark.parametrize("count, has_nexus", [(200.0, True), (99.0, False), (0.0, False), (1e20, True)])
    def test_integral_float_is_a_count(self, count, has_nexus):
        res = self.guard.check_nexus_liability("NY", "0", count, claimed_collects_tax=has_nexus)
        assert res["verified"] is True
        assert res["has_nexus"] is has_nexus

    def test_integral_float_is_echoed_as_an_int(self):
        res = self.guard.check_nexus_liability("NY", "0", 200.0, claimed_collects_tax=False)
        assert "Transactions 200 >= 100" in res["error"]

    @pytest.mark.parametrize("count", [100, 0, 10 ** 30])
    def test_int_count_unchanged(self, count):
        res = self.guard.check_nexus_liability("NY", "0", count, claimed_collects_tax=count >= 100)
        assert res["verified"] is True

    @pytest.mark.parametrize("count", [-0.5, -2.5])
    def test_negative_fraction_is_reported_as_negative(self, count):
        res = self.guard.check_nexus_liability("NY", "0", count, claimed_collects_tax=False)
        assert res["error"] == "transaction_count must be a non-negative numeric value."

    def test_preflight_fractional_count_blocks(self):
        report = TaxPreFlight().audit_transaction(
            {"action": "economic_nexus", "state": "NY", "sales_data": {"amount": 0, "transactions": 99.5},
             "claimed_collects_tax": False}
        )
        assert report["allowed"] is False
        assert "whole number" in " ".join(report["blocks"])
