"""Claim-comparison contract for the guards listed in #75 (contract from #18).

A guard returns verified=True only when a caller-supplied claim equals the
value it computed. With no claim it returns a computed_only result that never
maps to VERIFIED or carries a proof_ref. Claims are parsed strictly: any input
another parser could read as a different value is rejected, not interpreted.
"""

from decimal import Decimal, Inexact, localcontext

import pytest

from qwed_tax import TaxPreFlight
from qwed_tax.address_guard import AddressGuard
from qwed_tax.claims import (
    canonical_claim_token,
    invalid_amount_claim_message,
    parse_claimed_amount,
)
from qwed_tax.numeric import INEXACT_ARITHMETIC_MESSAGE, decimal_evidence, exact_quotient
from qwed_tax.diagnostics import TaxDiagnosticStatus
from qwed_tax.guards.dtaa_guard import DTAAGuard
from qwed_tax.guards.poem_guard import PoEMGuard
from qwed_tax.guards.tds_guard import TDSGuard
from qwed_tax.guards.valuation_guard import ValuationGuard
from qwed_tax.jurisdictions.india.guards.investment_guard import (
    InvestmentGuard,
    TransactionType,
)
from qwed_tax.jurisdictions.us.reciprocity_guard import ReciprocityGuard
from qwed_tax.models import Address, State, WorkArrangement

VERIFIED = TaxDiagnosticStatus.VERIFIED
UNVERIFIABLE = TaxDiagnosticStatus.UNVERIFIABLE
BLOCKED = TaxDiagnosticStatus.BLOCKED

# Amount claims equal to 5000 that must be accepted.
EQUAL_AMOUNT_CLAIMS = [
    "5000",
    "5000.00",
    "5000.000",
    "05000",
    5000,
    Decimal("5000.00"),
    Decimal("5E+3"),
]

# Amount claims that must be rejected as invalid even though Python's Decimal
# would read most of them as 5000.
INVALID_AMOUNT_CLAIMS = [
    "5e3",
    "5E3",
    "5_000",
    "5,000",
    " 5000",
    "5000 ",
    "5000\n",
    "\t5000",
    "+5000",
    "-5000",
    "5000.",
    ".5",
    "",
    "0x1388",
    "NaN",
    "Infinity",
    "５０００",  # full-width digits
    "٥٠٠٠",  # Arabic-Indic digits
    "५०००",  # Devanagari digits
    "5000​",  # zero-width space
    5000.0,  # float
    True,
    Decimal("NaN"),
    Decimal("Infinity"),
    Decimal("-5000"),
    [5000],
]

# Amount claims that parse but differ from 5000: a mismatch, not a match.
NEAR_MISS_AMOUNT_CLAIMS = [
    "5000.001",
    "4999.99",
    "5000.0000000000000000000000000001",
    Decimal("5000.0000000000000000000000000001"),
    "0",
]


# ---------------------------------------------------------------------------
# Shared claim parsers
# ---------------------------------------------------------------------------


class TestParseClaimedAmount:
    @pytest.mark.parametrize("claim", EQUAL_AMOUNT_CLAIMS)
    def test_equal_forms_parse_to_5000(self, claim):
        assert parse_claimed_amount(claim, "claim") == Decimal("5000")

    @pytest.mark.parametrize("claim", INVALID_AMOUNT_CLAIMS)
    def test_ambiguous_forms_are_rejected(self, claim):
        with pytest.raises(ValueError):
            parse_claimed_amount(claim, "claim")


class TestClaimMagnitude:
    @pytest.mark.parametrize(
        "claim",
        [
            Decimal("1E+999999999"),
            Decimal("1E-999999999"),
            Decimal("0E-999999999"),
            "1" + "0" * 1000,
            10**1000,
            "0." + "0" * 1000 + "1",
        ],
    )
    def test_out_of_range_claims_are_rejected_before_formatting(self, claim):
        # Fixed-point formatting of Decimal("1E+999999999") would build a
        # string of about a gigabyte.
        with pytest.raises(ValueError):
            parse_claimed_amount(claim, "claim")

    @pytest.mark.parametrize("claim", ["9" * 1000, Decimal("5E+3"), "0." + "0" * 998 + "1"])
    def test_in_range_claims_are_accepted(self, claim):
        parse_claimed_amount(claim, "claim")

    def test_tds_rejects_huge_exponent_claim_quickly(self):
        res = TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction=Decimal("1E+999999999"))
        assert res["verified"] is False
        assert res["error"] == invalid_amount_claim_message("claimed_deduction")


class _AlwaysEqual(Decimal):
    def __eq__(self, other):
        return True

    def __ne__(self, other):
        return False

    __hash__ = Decimal.__hash__


class TestClaimSubclasses:
    """A claim's own __eq__ must not decide the match (Python callers)."""

    def test_decimal_subclass_is_copied_to_plain_decimal(self):
        parsed = parse_claimed_amount(_AlwaysEqual("7"), "claim")
        assert type(parsed) is Decimal
        assert parsed != Decimal("150")

    def test_dtaa_subclass_claim_is_not_verified(self):
        res = DTAAGuard().verify_foreign_tax_credit("1000", "200", "30", "15", claimed_credit=_AlwaysEqual("7"))
        assert res["verified"] is False

    def test_tds_subclass_claim_is_not_verified(self):
        res = TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction=_AlwaysEqual("1"))
        assert res["verified"] is False

    def test_preflight_subclass_claim_blocks(self):
        report = TaxPreFlight().audit_transaction({
            "action": "corporate_action", "investment_round": "convertible_note",
            "investment_amount": "100000", "cap_price": "10", "discount": "0.2",
            "next_round_price": "5", "claimed_shares": _AlwaysEqual("1"),
        })
        assert report["allowed"] is False

    def test_int_subclass_is_read_as_plain_int(self):
        class Weird(int):
            def __eq__(self, other):
                return True

            __hash__ = int.__hash__

        assert parse_claimed_amount(Weird(7), "claim") == Decimal(7)
        assert TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction=Weird(7))["verified"] is False

    @pytest.mark.parametrize(
        "claim", [10**100000, -(10**100000), 10**1000], ids=["1e100000", "minus-1e100000", "1e1000"]
    )
    def test_huge_int_claim_is_rejected_before_conversion(self, claim):
        with pytest.raises(ValueError):
            parse_claimed_amount(claim, "claim")


class TestExactQuotient:
    def test_non_terminating_is_none(self):
        assert exact_quotient(Decimal(1), Decimal(3)) is None

    def test_terminating_beyond_precision_is_an_error_not_none(self):
        # 1 / 2**2000 = 5**2000 * 10**-2000 terminates, but 5**2000 has
        # 1398 digits, more than the 1000-digit exact precision.
        assert exact_quotient(Decimal(1), Decimal(2**1100)) is not None  # 769 digits: fits
        with pytest.raises(ValueError):
            exact_quotient(Decimal(1), Decimal(2**2000))

    def test_huge_exponents_do_not_expand(self):
        with pytest.raises(ValueError):
            exact_quotient(Decimal("1E-999999999"), Decimal("4"))


class TestCanonicalEvidence:
    """Equal values give the same proof_ref however they are spelled."""

    @pytest.mark.parametrize(
        "spellings",
        [("1E+3", "1000", "1000.00"), ("0.2", "0.20", "2E-1"), ("0", "0.000", "-0")],
    )
    def test_decimal_evidence_is_canonical(self, spellings):
        assert len({decimal_evidence(Decimal(s)) for s in spellings}) == 1

    def test_decimal_evidence_ignores_context_and_stays_compact(self):
        with localcontext() as ctx:
            ctx.capitals = 0
            assert decimal_evidence(Decimal("1E-999999999")) == "1E-999999999"
        assert len(decimal_evidence(Decimal("1E+999999999"))) < 20

    def test_tds_claim_spelling_does_not_change_proof(self):
        refs = {
            TDSGuard.to_diagnostic(
                TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction=claim)
            ).proof_ref
            for claim in ("5000", "5000.00", Decimal("5E+3"))
        }
        assert len(refs) == 1
        assert None not in refs

    def test_valuation_input_spelling_does_not_change_proof(self):
        refs = {
            ValuationGuard.to_diagnostic(
                ValuationGuard().verify_conversion(inv, "10", "0.2", "5", claimed_shares="25000")
            ).proof_ref
            for inv in ("100000", "1E+5", "100000.00")
        }
        assert len(refs) == 1
        assert None not in refs

    def test_poem_proof_ignores_caller_decimal_context(self):
        baseline = _poem(claimed_residency="NON_RESIDENT", assets_total="3", assets_outside_india="2")[1].proof_ref
        with localcontext() as ctx:
            ctx.prec = 3
            ctx.traps[Inexact] = True
            changed = _poem(claimed_residency="NON_RESIDENT", assets_total="3", assets_outside_india="2")[1].proof_ref
        assert baseline is not None
        assert changed == baseline

    def test_poem_amount_spelling_does_not_change_proof(self):
        refs = {_poem(assets_total=total, claimed_residency="NON_RESIDENT")[1].proof_ref for total in ("100", "1E+2", "100.0")}
        assert len(refs) == 1
        assert None not in refs


class TestToDiagnosticRejectsEditedResults:
    """A verified=True dict whose claim does not equal the computed value
    (in the result or in the hashed trace) never maps to VERIFIED."""

    def test_tds_edited_claim(self):
        res = dict(TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction="5000"))
        res["claimed_deduction"] = "1"
        assert TDSGuard.to_diagnostic(res).status is BLOCKED

    def test_tds_edited_trace_claim(self):
        res = dict(TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction="5000"))
        res["audit_trace"] = {**res["audit_trace"], "inputs": {**res["audit_trace"]["inputs"], "claimed_deduction": "1"}}
        assert TDSGuard.to_diagnostic(res).status is BLOCKED

    def test_valuation_edited_claim(self):
        res = dict(ValuationGuard().verify_conversion("100000", "10", "0.2", "5", claimed_shares="25000"))
        res["claimed_shares"] = "999999999"
        assert ValuationGuard.to_diagnostic(res).status is BLOCKED

    def test_valuation_deleted_failed_claim_does_not_pass(self):
        # Price matches, shares do not; deleting claimed_shares from the
        # result must not turn the mismatch into VERIFIED.
        res = dict(ValuationGuard().verify_conversion(
            "100000", "10", "0.2", "5", claimed_price="4", claimed_shares="1"
        ))
        assert res["verified"] is False
        del res["claimed_shares"]
        res["verified"] = True
        res["error"] = None
        assert ValuationGuard.to_diagnostic(res).status is BLOCKED

    @pytest.mark.parametrize("edited", [25000.0, True])
    def test_valuation_non_strict_claim_type_does_not_pass(self, edited):
        res = dict(ValuationGuard().verify_conversion("100000", "10", "0.2", "5", claimed_shares="25000"))
        res["claimed_shares"] = edited
        assert ValuationGuard.to_diagnostic(res).status is BLOCKED

    def test_tds_float_claim_in_result_does_not_pass(self):
        res = dict(TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction="5000"))
        res["claimed_deduction"] = 5000.0
        assert TDSGuard.to_diagnostic(res).status is BLOCKED

    def test_poem_edited_claim(self):
        res, _ = _poem(claimed_residency="NON_RESIDENT")
        res = {**res, "claimed_residency": "RESIDENT"}
        assert PoEMGuard.to_diagnostic(res).status is BLOCKED
        assert PoEMGuard.to_diagnostic(res).proof_ref is None

    def test_poem_edited_residency(self):
        res, _ = _poem(claimed_residency="NON_RESIDENT")
        res = {**res, "residency": "RESIDENT", "claimed_residency": "RESIDENT"}
        assert PoEMGuard.to_diagnostic(res).status is BLOCKED


class TestToDiagnosticRejectsMalformedResults:
    """Hand-built results fail closed and never raise (CodeAnt, CodeRabbit)."""

    def _tds(self):
        return dict(TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction="5000"))

    def _val(self):
        return dict(ValuationGuard().verify_conversion("100000", "10", "0.2", "5", claimed_shares="25000"))

    def test_tds_exponent_form_claim_in_result_is_blocked(self):
        # The amount equals 5000, but "5E+3" is not a claim the parser accepts.
        res = self._tds()
        res["claimed_deduction"] = "5E+3"
        assert TDSGuard.to_diagnostic(res).status is BLOCKED

    def test_tds_exponent_form_claim_in_trace_is_blocked(self):
        res = self._tds()
        res["audit_trace"] = {**res["audit_trace"], "inputs": {**res["audit_trace"]["inputs"], "claimed_deduction": "5E+3"}}
        assert TDSGuard.to_diagnostic(res).status is BLOCKED

    def test_valuation_exponent_form_claim_is_blocked(self):
        res = self._val()
        res["claimed_shares"] = "2.5E+4"
        assert ValuationGuard.to_diagnostic(res).status is BLOCKED

    @pytest.mark.parametrize("trace", [{}, {"inputs": {}}, {"rule_id": ""}])
    def test_empty_trace_without_claim_is_unverifiable(self, trace):
        tds = {"verified": True, "deduction": "5000", "audit_trace": trace}
        val = {"verified": True, "deterministic_price": "4", "audit_trace": trace}
        poem = {"verified": True, "residency": "RESIDENT", "audit_trace": trace}
        assert TDSGuard.to_diagnostic(tds).status is UNVERIFIABLE
        assert ValuationGuard.to_diagnostic(val).status is UNVERIFIABLE
        assert PoEMGuard.to_diagnostic(poem).status is UNVERIFIABLE

    @pytest.mark.parametrize("trace", [{}, {"inputs": {}}, "not-a-dict", ["x"]])
    def test_malformed_trace_with_claim_is_blocked(self, trace):
        tds = {**self._tds(), "audit_trace": trace}
        val = {**self._val(), "audit_trace": trace}
        poem_res, _ = _poem(claimed_residency="NON_RESIDENT")
        poem = {**poem_res, "audit_trace": trace}
        assert TDSGuard.to_diagnostic(tds).status is BLOCKED
        assert ValuationGuard.to_diagnostic(val).status is BLOCKED
        assert PoEMGuard.to_diagnostic(poem).status is BLOCKED

    def test_tds_catch_up_result_edited_to_verified_stays_unverifiable(self):
        # A hand-edited catch-up result with verified=True and matching claim
        # fields added (in the result and the trace) must not become VERIFIED.
        res = dict(TDSGuard().calculate_deduction("CONTRACTOR_INDIVIDUAL", "20000", "85000"))
        assert res["audit_trace"]["outcome"] == "CATCH_UP_REQUIRED"
        res.update(verified=True, deduction="200", claimed_deduction="200")
        res["audit_trace"] = {**res["audit_trace"], "inputs": {**res["audit_trace"]["inputs"], "deduction": "200", "claimed_deduction": "200"}}
        diag = TDSGuard.to_diagnostic(res)
        assert diag.status is UNVERIFIABLE
        assert diag.proof_ref is None

    @pytest.mark.parametrize("outcome", ["INVALID_CLAIM", "SOMETHING_ELSE", None])
    def test_tds_verified_needs_a_verifiable_outcome(self, outcome):
        res = self._tds()
        res["audit_trace"] = {**res["audit_trace"], "outcome": outcome}
        assert TDSGuard.to_diagnostic(res).status is BLOCKED

    @pytest.mark.parametrize("outcome", ["INPUT_VALIDATION_FAILED", "INVALID_CLAIM", None])
    def test_poem_verified_needs_a_verifiable_outcome(self, outcome):
        res, _ = _poem(claimed_residency="NON_RESIDENT")
        res = {**res, "audit_trace": {**res["audit_trace"], "outcome": outcome}}
        assert PoEMGuard.to_diagnostic(res).status is BLOCKED

    def test_trace_without_rule_id_is_blocked(self):
        res = self._tds()
        res["audit_trace"] = {k: v for k, v in res["audit_trace"].items() if k != "rule_id"}
        assert TDSGuard.to_diagnostic(res).status is BLOCKED

    def test_poem_unknown_claim_value_is_blocked(self):
        res, _ = _poem(claimed_residency="NON_RESIDENT")
        res = {**res, "residency": "MARS", "claimed_residency": "MARS"}
        res["audit_trace"] = {**res["audit_trace"], "inputs": {**res["audit_trace"]["inputs"], "residency": "MARS", "claimed_residency": "MARS"}}
        assert PoEMGuard.to_diagnostic(res).status is BLOCKED


class TestCanonicalClaimToken:
    VOCAB = {"RESIDENT": "RESIDENT", "NONRESIDENT": "NON_RESIDENT"}

    @pytest.mark.parametrize(
        "claim",
        ["NON_RESIDENT", "non_resident", "Non-Resident", "NON RESIDENT", "NONRESIDENT", " NON_RESIDENT\n"],
    )
    def test_case_and_separators_are_ignored(self, claim):
        assert canonical_claim_token(claim, self.VOCAB) == "NON_RESIDENT"

    @pytest.mark.parametrize(
        "claim",
        [
            "NON\tRESIDENT",  # internal tab
            "NON_RESİDENT",  # Turkish dotted capital I
            "non_resıdent",  # dotless i: "ı".upper() == "I"
            "NON_REſIDENT",  # long s: "ſ".upper() == "S"
            "ＮＯＮ＿ＲＥＳＩＤＥＮＴ",  # full-width
            "NОN_RESIDENT",  # Cyrillic O
            "NON_​RESIDENT",  # zero-width space
            "NOT_RESIDENT",
            "NR",
            "NON_RESIDENTS",
            "NON_RESIDENT.",
            "",
            "---",
            True,
            1,
        ],
    )
    def test_look_alikes_and_unknown_values_are_rejected(self, claim):
        assert canonical_claim_token(claim, self.VOCAB) is None


# ---------------------------------------------------------------------------
# TDSGuard
# ---------------------------------------------------------------------------


class TestTDSClaim:
    def setup_method(self):
        self.guard = TDSGuard()

    def _diag(self, **kwargs):
        res = self.guard.calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", **kwargs)
        return res, TDSGuard.to_diagnostic(res)

    def test_no_claim_is_computed_only_and_unverifiable(self):
        res, diag = self._diag()
        assert res["verified"] is False
        assert res["computed_only"] is True
        assert res["deduction"] == "5000.00"
        assert diag.status is UNVERIFIABLE
        assert diag.proof_ref is None

    @pytest.mark.parametrize("claim", EQUAL_AMOUNT_CLAIMS)
    def test_matching_claim_is_verified_with_proof(self, claim):
        res, diag = self._diag(claimed_deduction=claim)
        assert res["verified"] is True
        assert diag.status is VERIFIED
        assert diag.proof_ref is not None
        # The proof binds the claim: it is part of the hashed audit trace.
        assert Decimal(diag.audit_trace["inputs"]["claimed_deduction"]) == Decimal("5000")

    @pytest.mark.parametrize("claim", NEAR_MISS_AMOUNT_CLAIMS)
    def test_mismatching_claim_is_blocked(self, claim):
        res, diag = self._diag(claimed_deduction=claim)
        assert res["verified"] is False
        assert "TDS mismatch" in res["error"]
        assert diag.status is BLOCKED
        assert diag.proof_ref is None

    @pytest.mark.parametrize("claim", INVALID_AMOUNT_CLAIMS)
    def test_invalid_claim_is_blocked(self, claim):
        res, diag = self._diag(claimed_deduction=claim)
        assert res["verified"] is False
        assert diag.status is BLOCKED
        # A fixed message, not the parser's exception text.
        assert res["error"] == invalid_amount_claim_message("claimed_deduction")

    def test_below_threshold_requires_a_zero_claim(self):
        assert self.guard.calculate_deduction("PROFESSIONAL_FEES", "30000", "0", claimed_deduction="0")["verified"] is True
        assert self.guard.calculate_deduction("PROFESSIONAL_FEES", "30000", "0", claimed_deduction="3000")["verified"] is False

    def test_no_rounding_tolerance_on_fractional_deduction(self):
        # 50000.01 * 10% = 5000.001; the guard does not model TDS rounding.
        assert self.guard.calculate_deduction("PROFESSIONAL_FEES", "50000.01", "0", claimed_deduction="5000.001")["verified"] is True
        assert self.guard.calculate_deduction("PROFESSIONAL_FEES", "50000.01", "0", claimed_deduction="5000.00")["verified"] is False

    def test_threshold_sum_is_exact(self):
        # On main, threshold + 1E-28 rounded down to the threshold (28-digit
        # context): no deduction, labelled VERIFIED. The exact exposure is
        # above the threshold.
        res = self.guard.calculate_deduction("PROFESSIONAL_FEES", "50000", "1E-28", claimed_deduction="0")
        assert res["verified"] is False
        # The exact sum exceeds the threshold for the first time with an
        # earlier payment, so a catch-up deduction is due (#73).
        assert res["audit_trace"]["outcome"] == "CATCH_UP_REQUIRED"

    def test_inputs_beyond_exact_precision_fail_closed(self):
        res = self.guard.calculate_deduction("PROFESSIONAL_FEES", "9" * 1001, "0", claimed_deduction="0")
        assert res["verified"] is False
        assert res["error"] == "invoice_amount is out of the supported range."

    @pytest.mark.parametrize("field", ["invoice_amount", "ytd_payment"])
    @pytest.mark.parametrize("value", ["1E+999999", "1E-999999999"])
    def test_out_of_range_amounts_fail_closed_without_expanding(self, field, value):
        # Fixed-point output of "1E+999999" would be a million characters.
        args = {"invoice_amount": "50000", "ytd_payment": "0"}
        args[field] = value
        res = self.guard.calculate_deduction("PROFESSIONAL_FEES", claimed_deduction="0", **args)
        assert res["verified"] is False
        assert res["error"] == f"{field} is out of the supported range."

    def test_inexact_arithmetic_fails_closed(self):
        # In range, but the exact sum of 1E+990 and 1E-991 needs more than
        # 1000 significant digits.
        res = self.guard.calculate_deduction(
            "PROFESSIONAL_FEES", "1" + "0" * 990, "0." + "0" * 990 + "1", claimed_deduction="0"
        )
        assert res["verified"] is False
        assert res["error"] == INEXACT_ARITHMETIC_MESSAGE

    @pytest.mark.parametrize("field", ["invoice_amount", "ytd_payment"])
    def test_negative_amounts_fail_closed(self, field):
        args = {"invoice_amount": "50000", "ytd_payment": "0"}
        args[field] = "-1"
        res = self.guard.calculate_deduction("PROFESSIONAL_FEES", claimed_deduction="0", **args)
        assert res["verified"] is False
        assert field in res["error"]

    @pytest.mark.parametrize(
        "service_type",
        ["profeſſional_fees", "professıonal_fees", "ＰROFESSIONAL_FEES", 123],
    )
    def test_non_ascii_or_non_string_service_type_fails_closed(self, service_type):
        res = self.guard.calculate_deduction(service_type, "50000", "0", claimed_deduction="5000")
        assert res["verified"] is False
        assert "No TDS rule configured" in res["error"]

    def test_legacy_verified_dict_without_claim_is_not_verified(self):
        res = self.guard.calculate_deduction("PROFESSIONAL_FEES", "50000", "60000")
        legacy = {k: v for k, v in res.items() if k not in ("computed_only", "error")}
        legacy["verified"] = True
        diag = TDSGuard.to_diagnostic(legacy)
        assert diag.status is UNVERIFIABLE
        assert diag.proof_ref is None

    def test_guard_holds_no_state_between_calls(self):
        self.guard.calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction="5000")
        assert TDSGuard.to_diagnostic(
            self.guard.calculate_deduction("PROFESSIONAL_FEES", "50000", "60000")
        ).status is UNVERIFIABLE


# ---------------------------------------------------------------------------
# ValuationGuard
# ---------------------------------------------------------------------------


class TestValuationClaim:
    # investment 100000, cap 10, next round 5 at 20% discount -> price 4, 25000 shares
    ARGS = ("100000", "10", "0.2", "5")

    def setup_method(self):
        self.guard = ValuationGuard()

    def _diag(self, *args, **kwargs):
        res = self.guard.verify_conversion(*(args or self.ARGS), **kwargs)
        return res, ValuationGuard.to_diagnostic(res)

    def test_no_claim_is_computed_only_and_unverifiable(self):
        res, diag = self._diag()
        assert res["verified"] is False
        assert res["computed_only"] is True
        assert res["deterministic_price"] == "4.0"
        assert res["shares_issued"] == "25000"
        assert diag.status is UNVERIFIABLE
        assert diag.proof_ref is None

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"claimed_shares": "25000"},
            {"claimed_shares": 25000},
            {"claimed_price": "4"},
            {"claimed_price": "4.0"},
            {"claimed_price": "4", "claimed_shares": "25000.00"},
        ],
    )
    def test_matching_claim_is_verified_with_proof(self, kwargs):
        res, diag = self._diag(**kwargs)
        assert res["verified"] is True
        assert diag.status is VERIFIED
        assert diag.proof_ref is not None

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"claimed_shares": "999999999"},
            {"claimed_shares": "25000.0001"},
            {"claimed_price": "5"},
            {"claimed_price": "4", "claimed_shares": "1"},
            {"claimed_price": "10", "claimed_shares": "25000"},
        ],
    )
    def test_mismatching_claim_is_blocked(self, kwargs):
        res, diag = self._diag(**kwargs)
        assert res["verified"] is False
        assert "Conversion mismatch" in res["error"]
        assert diag.status is BLOCKED
        assert diag.proof_ref is None

    @pytest.mark.parametrize("claim", ["2.5e4", "25,000", 25000.0, True, "-25000"])
    def test_invalid_claim_is_blocked(self, claim):
        res, diag = self._diag(claimed_shares=claim)
        assert res["verified"] is False
        assert diag.status is BLOCKED

    @pytest.mark.parametrize("claim", ["33333", "33333.33333333333333333333333"])
    def test_non_terminating_share_count_is_unverifiable(self, claim):
        # 100000 / 3 has no exact decimal form and share rounding is not modelled.
        res, diag = self._diag("100000", "3", "0", "10", claimed_shares=claim)
        assert res["verified"] is False
        assert res["shares_exact"] is False
        assert res["shares_issued"] is None
        assert diag.status is UNVERIFIABLE
        assert diag.proof_ref is None

    def test_wrong_price_is_a_mismatch_even_when_shares_do_not_terminate(self):
        # price 3, shares 100000/3. A wrong price claim must stay BLOCKED
        # rather than be hidden behind the unverifiable share count.
        res, diag = self._diag("100000", "3", "0", "10", claimed_price="4", claimed_shares="33333")
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "CONVERSION_MISMATCH"
        assert "claimed price is 4" in res["error"]
        assert diag.status is BLOCKED

    def test_right_price_with_non_terminating_shares_claim_is_unverifiable(self):
        res, diag = self._diag("100000", "3", "0", "10", claimed_price="3", claimed_shares="33333")
        assert res["audit_trace"]["outcome"] == "SHARES_NOT_EXACT"
        assert diag.status is UNVERIFIABLE

    def test_right_price_alone_with_non_terminating_shares_is_verified(self):
        res, diag = self._diag("100000", "3", "0", "10", claimed_price="3")
        assert res["verified"] is True
        assert res["shares_issued"] is None
        assert diag.status is VERIFIED

    def test_share_count_below_exact_range_does_not_block_price_claim(self):
        # 1E-1000 / 10 = 1E-1001 shares: outside the range a claim can state.
        res, diag = self._diag("1E-1000", "10", "0", "20", claimed_price="10")
        assert res["shares_exact"] is False
        assert diag.status is VERIFIED
        res, diag = self._diag("1E-1000", "10", "0", "20", claimed_shares="1")
        assert res["audit_trace"]["outcome"] == "SHARES_NOT_EXACT"
        assert "outside the exact range" in res["error"]
        assert diag.status is UNVERIFIABLE

    def test_terminating_share_count_beyond_precision_does_not_block_price_claim(self):
        # 1 / 2**2000 terminates but needs 1398 digits.
        price = str(2**2000)
        res, diag = self._diag("1", price, "0", str(2**2001), claimed_price=price)
        assert res["shares_issued"] is None
        assert diag.status is VERIFIED

    @pytest.mark.parametrize(
        "args",
        [
            # cap is the price: 1E-999999999 / 1E-999999999 is exactly 1, but
            # fixed-point output of the price would be about a gigabyte.
            ("1E-999999999", "1E-999999999", "0", "1"),
            ("1E+999999999", "10", "0.2", "5"),
            ("100000", "10", "0.2", "1E+5000"),
        ],
    )
    def test_out_of_range_inputs_fail_closed(self, args):
        res = self.guard.verify_conversion(*args, claimed_shares="1")
        assert res["verified"] is False
        assert "Invalid numerical input" in res["error"]

    def test_huge_int_input_fails_closed_without_raising(self):
        # str(10**5000) raises under CPython's int-to-str digit limit.
        res = self.guard.verify_conversion(10**5000, "10", "0.2", "5", claimed_shares="1")
        assert res["verified"] is False
        assert res["audit_trace"]["inputs"] == {"invalid_field": "investment"}

    @pytest.mark.parametrize("investment", ["Infinity", "NaN", None, True])
    def test_non_finite_or_non_numeric_input_fails_closed(self, investment):
        # On main, an "Infinity" investment returned verified=True with
        # shares_issued "Infinity".
        res = self.guard.verify_conversion(investment, "10", "0.2", "5", claimed_shares="1")
        assert res["verified"] is False
        assert "Invalid numerical input" in res["error"]


# ---------------------------------------------------------------------------
# PoEMGuard
# ---------------------------------------------------------------------------


def _poem(**overrides):
    args = dict(
        company_name="X",
        is_foreign_incorp=True,
        turnover_total="1",
        turnover_outside_india="1",
        assets_total="100",
        assets_outside_india="60",
        employees_total=10,
        employees_outside_india=6,
        payroll_total="100",
        payroll_outside_india="60",
        key_management_location="Singapore",
    )
    args.update(overrides)
    res = PoEMGuard().determine_residency(**args)
    return res, PoEMGuard.to_diagnostic(res)


def _shell(**overrides):
    """A foreign company that fails ABOI (10% outside India)."""
    return _poem(
        assets_outside_india="10",
        employees_outside_india=1,
        payroll_outside_india="10",
        **overrides,
    )


class TestPoEMClaim:
    def test_no_claim_is_computed_only_and_unverifiable(self):
        res, diag = _poem()
        assert res["verified"] is False
        assert res["computed_only"] is True
        assert res["residency"] == "NON_RESIDENT"
        assert diag.status is UNVERIFIABLE
        assert diag.proof_ref is None

    def test_domestic_company_without_claim_is_unverifiable(self):
        res, diag = _poem(is_foreign_incorp=False)
        assert res["residency"] == "RESIDENT"
        assert diag.status is UNVERIFIABLE

    @pytest.mark.parametrize("claim", ["NON_RESIDENT", "non-resident", "Non Resident", "NONRESIDENT"])
    def test_matching_claim_is_verified_with_proof(self, claim):
        res, diag = _poem(claimed_residency=claim)
        assert res["verified"] is True
        assert res["claimed_residency"] == "NON_RESIDENT"
        assert diag.status is VERIFIED
        assert diag.proof_ref is not None

    def test_domestic_company_matching_claim_is_verified(self):
        res, diag = _poem(is_foreign_incorp=False, claimed_residency="RESIDENT")
        assert diag.status is VERIFIED

    def test_mismatching_claim_is_blocked(self):
        res, diag = _poem(claimed_residency="RESIDENT")
        assert res["verified"] is False
        assert "Residency mismatch" in res["error"]
        assert diag.status is BLOCKED
        assert diag.proof_ref is None

    @pytest.mark.parametrize(
        "claim",
        ["non_resıdent", "NON_REſIDENT", "NОN_RESIDENT", "NON\tRESIDENT", "NR", "", True],
    )
    def test_invalid_claim_is_blocked(self, claim):
        res, diag = _poem(claimed_residency=claim)
        assert res["verified"] is False
        assert "Invalid claimed_residency" in res["error"]
        assert diag.status is BLOCKED

    def test_fifty_percent_test_is_exact(self):
        # Assets outside India are 0.4999...9 (31 digits) of the total. On
        # main the 28-digit ratio rounded to 0.5, so the company passed ABOI
        # and was labelled NON_RESIDENT with a proof_ref.
        res, _ = _poem(
            assets_total="1" + "0" * 31,
            assets_outside_india=str(5 * 10**30 - 1),
            key_management_location="India",
            claimed_residency="NON_RESIDENT",
        )
        assert res["is_aboi"] is False
        assert res["residency"] == "RESIDENT"
        assert res["verified"] is False

    def test_proof_binds_exact_amounts_not_rounded_ratios(self):
        # 0.4999...9 and 0.5 both display as ratio "0.5"; the hashed trace
        # must still tell them apart.
        total = "1" + "0" * 31
        under, _ = _poem(assets_total=total, assets_outside_india=str(5 * 10**30 - 1),
                         key_management_location="India", claimed_residency="RESIDENT")
        half, _ = _poem(assets_total=total, assets_outside_india=str(5 * 10**30),
                        key_management_location="India", claimed_residency="RESIDENT")
        assert under["metrics"]["assets_outside_ratio"] == half["metrics"]["assets_outside_ratio"] == "0.5"
        assert under["audit_trace"]["inputs"]["assets_outside_india"] != half["audit_trace"]["inputs"]["assets_outside_india"]
        assert under["verified"] is True
        assert half["verified"] is True

    def test_exactly_fifty_percent_outside_fails_aboi(self):
        # CBDT Circular 6 of 2017: ABOI needs less than 50% in India, so
        # exactly 50% outside is not ABOI; with management in India the
        # company is RESIDENT.
        res, diag = _poem(
            assets_outside_india="50",
            employees_outside_india=5,
            payroll_outside_india="50",
            key_management_location="India",
            claimed_residency="RESIDENT",
        )
        assert res["is_aboi"] is False
        assert res["residency"] == "RESIDENT"
        assert diag.status is VERIFIED

    def test_just_over_fifty_percent_outside_passes_aboi(self):
        res, _ = _poem(
            assets_outside_india="50.0001",
            employees_outside_india=6,
            payroll_outside_india="50.0001",
            key_management_location="India",
            claimed_residency="NON_RESIDENT",
        )
        assert res["is_aboi"] is True
        assert res["verified"] is True

    @pytest.mark.parametrize("location", ["India", "india", " India ", "IndIA\t", "INDIA\n"])
    def test_india_management_location_forms(self, location):
        # On main, " India " (padded) did not equal "INDIA" and gave NON_RESIDENT.
        res, _ = _shell(key_management_location=location, claimed_residency="RESIDENT")
        assert res["residency"] == "RESIDENT"
        assert res["verified"] is True

    @pytest.mark.parametrize(
        "location",
        [
            "Mumbai, India", "INDIA.", "Bharat", "Republic of India", "Ｉｎｄｉａ", "", "   ", None, 1,
            # ISO codes and spaced or punctuated spellings of India
            "IN", "in", "IND", "Ind", "I.N.D.I.A", "I N D I A", "IN-MH",
        ],
    )
    def test_ambiguous_management_location_fails_closed(self, location):
        # On main these were all read as "outside India" (NON_RESIDENT, VERIFIED).
        res, diag = _shell(key_management_location=location, claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert res["residency"] == "UNVERIFIABLE"
        assert diag.status is BLOCKED

    @pytest.mark.parametrize("location", ["Singapore", "Indonesia", "United Arab Emirates", "Saudi Arabia"])
    def test_management_outside_india_is_non_resident(self, location):
        res, _ = _shell(key_management_location=location, key_management_in_india=False, claimed_residency="NON_RESIDENT")
        assert res["verified"] is True

    @pytest.mark.parametrize("value", ["False", "True", 0, 1, None])
    def test_is_foreign_incorp_must_be_bool(self, value):
        res, _ = _poem(is_foreign_incorp=value, claimed_residency="RESIDENT")
        assert res["verified"] is False
        assert "is_foreign_incorp" in res["reason"]

    @pytest.mark.parametrize("counts", [(True, True), ("10", "6"), (10.0, 6)])
    def test_employee_counts_must_be_ints(self, counts):
        res, _ = _poem(employees_total=counts[0], employees_outside_india=counts[1], claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "employee counts" in res["reason"]


# ---------------------------------------------------------------------------
# DTAAGuard
# ---------------------------------------------------------------------------


class TestDTAAClaim:
    # income 1000, paid 200, home 30% (300), treaty 15% (150) -> credit 150.00
    ARGS = ("1000", "200", "30", "15")

    def setup_method(self):
        self.guard = DTAAGuard()

    def test_no_claim_is_computed_only(self):
        res = self.guard.verify_foreign_tax_credit(*self.ARGS)
        assert res["verified"] is False
        assert res["computed_only"] is True
        assert res["allowable_credit"] == "150.00"

    @pytest.mark.parametrize("claim", ["150", "150.00", 150, Decimal("150.0")])
    def test_matching_claim_is_verified(self, claim):
        res = self.guard.verify_foreign_tax_credit(*self.ARGS, claimed_credit=claim)
        assert res["verified"] is True
        assert Decimal(res["claimed_credit"]) == Decimal("150")

    @pytest.mark.parametrize("claim", ["150.001", "149.99", "200", "0"])
    def test_mismatching_claim_is_rejected(self, claim):
        res = self.guard.verify_foreign_tax_credit(*self.ARGS, claimed_credit=claim)
        assert res["verified"] is False
        assert "FTC mismatch" in res["error"]

    @pytest.mark.parametrize("claim", [150.0, "1.5e2", " 150", "-150", True])
    def test_invalid_claim_is_rejected(self, claim):
        res = self.guard.verify_foreign_tax_credit(*self.ARGS, claimed_credit=claim)
        assert res["verified"] is False
        assert res["error"] == invalid_amount_claim_message("claimed_credit")

    @pytest.mark.parametrize(
        "args, message",
        [
            (("pending", "200", "30"), "foreign_income must be a numeric value."),
            (("Infinity", "200", "30"), "foreign_income must be a finite numeric value."),
            (("1000", "-1", "30"), "foreign_tax_paid must be a non-negative numeric value."),
            (("1000", "200", "30", "x"), "foreign_tax_limit_rate must be a numeric value."),
        ],
    )
    def test_input_errors_use_fixed_messages_under_message_and_error(self, args, message):
        res = self.guard.verify_foreign_tax_credit(*args, claimed_credit="150")
        assert res["verified"] is False
        assert res["message"] == message
        assert res["error"] == message

    @pytest.mark.parametrize("args", [("1000", "1E-999999999", "30"), ("1E+999999", "200", "30"), ("1000", "200", "30", "1E+5000")])
    def test_out_of_range_inputs_fail_closed_without_expanding(self, args):
        res = self.guard.verify_foreign_tax_credit(*args, claimed_credit="150")
        assert res["verified"] is False
        assert "out of the supported range" in res["error"]

    @pytest.mark.parametrize(
        "args, message",
        [
            (("1000", "5000", "500"), "home_tax_rate must not exceed 100."),
            (("1000", "200", "30", "150"), "foreign_tax_limit_rate must not exceed 100."),
        ],
    )
    def test_rates_above_100_percent_fail_closed(self, args, message):
        # On main, a 500% home rate verified a credit five times the income.
        res = self.guard.verify_foreign_tax_credit(*args, claimed_credit="5000")
        assert res["verified"] is False
        assert res["error"] == message

    def test_rate_of_exactly_100_percent_is_allowed(self):
        res = self.guard.verify_foreign_tax_credit("1000", "1000", "100", claimed_credit="1000")
        assert res["verified"] is True

    def test_full_credit_path_matching_claim(self):
        res = self.guard.verify_foreign_tax_credit(1000, 100, 30.0, claimed_credit="100")
        assert res["verified"] is True
        assert res["message"] == "Full Foreign Tax Credit allowed."


# ---------------------------------------------------------------------------
# ReciprocityGuard
# ---------------------------------------------------------------------------


class TestReciprocityClaim:
    def setup_method(self):
        self.guard = ReciprocityGuard()

    def test_no_claim_is_computed_only(self):
        res = self.guard.verify_reciprocity("NJ", "PA")
        assert res["verified"] is False
        assert res["computed_only"] is True
        assert res["withholding_state"] == State.NJ

    @pytest.mark.parametrize("claim", ["NJ", "nj", " NJ ", State.NJ])
    def test_matching_claim_is_verified(self, claim):
        res = self.guard.verify_reciprocity("NJ", "PA", claimed_withholding_state=claim)
        assert res["verified"] is True
        assert res["claimed_withholding_state"] == State.NJ

    def test_work_state_claim_for_reciprocal_pair_is_rejected(self):
        res = self.guard.verify_reciprocity("NJ", "PA", claimed_withholding_state="PA")
        assert res["verified"] is False
        assert "mismatch" in res["message"]

    @pytest.mark.parametrize(
        "claim",
        ["ﬂ", "ＮＪ", "N J", "NJ​", "NewJersey", "ZZ", 1, True],
    )
    def test_invalid_claim_is_rejected(self, claim):
        res = self.guard.verify_reciprocity("NJ", "PA", claimed_withholding_state=claim)
        assert res["verified"] is False
        assert "Invalid claimed_withholding_state" in res["message"]

    def test_ligature_state_input_is_rejected(self):
        # "ﬂ".upper() == "FL": on main this coerced to State.FL and
        # FL/FL returned verified=True.
        res = self.guard.verify_reciprocity("ﬂ", "FL", claimed_withholding_state="FL")
        assert res["verified"] is False
        assert "Unknown residence state" in res["message"]

    def test_unmodelled_pair_is_rejected_even_with_claim(self):
        res = self.guard.verify_reciprocity("NY", "TX", claimed_withholding_state="TX")
        assert res["verified"] is False
        assert "No reciprocity agreement" in res["message"]

    @pytest.mark.parametrize("same_state", [1, 0, "yes", "True"])
    def test_same_state_must_be_bool(self, same_state):
        res = self.guard.verify_reciprocity("NY", "NY", same_state=same_state, claimed_withholding_state="NY")
        assert res["verified"] is False

    def test_determine_withholding_state_contract(self):
        home = Address(street="1 Main St", city="Trenton", state=State.NJ, zip_code="08601")
        work = Address(street="2 Office Rd", city="Philly", state=State.PA, zip_code="19101")
        arrangement = WorkArrangement(employee_id="E1", residence_address=home, work_address=work)
        assert self.guard.determine_withholding_state(arrangement)["computed_only"] is True
        assert self.guard.determine_withholding_state(arrangement)["verified"] is False
        assert self.guard.determine_withholding_state(arrangement, claimed_withholding_state="NJ")["verified"] is True
        assert self.guard.determine_withholding_state(arrangement, claimed_withholding_state="PA")["verified"] is False


# ---------------------------------------------------------------------------
# InvestmentGuard
# ---------------------------------------------------------------------------


class TestInvestmentClaim:
    def setup_method(self):
        self.guard = InvestmentGuard()

    def test_no_claim_is_computed_only(self):
        res = self.guard.verify_classification(TransactionType.DELIVERY, 400)
        assert res["verified"] is False
        assert res["computed_only"] is True
        assert res["head"] == "LTCG"

    @pytest.mark.parametrize(
        "tx_type, days, claim",
        [
            (TransactionType.DELIVERY, 400, "LTCG"),
            (TransactionType.DELIVERY, 400, "ltcg"),
            (TransactionType.DELIVERY, 366, "LTCG"),
            (TransactionType.DELIVERY, 365, "STCG"),
            (TransactionType.DELIVERY, 0, "STCG"),
            (TransactionType.INTRADAY, 0, "SPECULATIVE_BUSINESS"),
            (TransactionType.INTRADAY, 0, "speculative business"),
            ("DELIVERY", 400, "LTCG"),
        ],
    )
    def test_matching_claim_is_verified(self, tx_type, days, claim):
        res = self.guard.verify_classification(tx_type, days, claimed_head=claim)
        assert res["verified"] is True

    @pytest.mark.parametrize(
        "tx_type, days, claim",
        [
            (TransactionType.DELIVERY, 400, "STCG"),
            (TransactionType.DELIVERY, 365, "LTCG"),
            (TransactionType.INTRADAY, 0, "STCG"),
        ],
    )
    def test_mismatching_claim_is_rejected(self, tx_type, days, claim):
        res = self.guard.verify_classification(tx_type, days, claimed_head=claim)
        assert res["verified"] is False
        assert "Classification mismatch" in res["error"]

    @pytest.mark.parametrize("claim", ["Capital Gains", "LTCGs", "ꓡTCG", "LТCG", "", 1])
    def test_invalid_claim_is_rejected(self, claim):
        res = self.guard.verify_classification(TransactionType.DELIVERY, 400, claimed_head=claim)
        assert res["verified"] is False
        assert "Invalid claimed_head" in res["error"]

    @pytest.mark.parametrize("days", [-5, -1, 365.0, "400", True, None])
    def test_invalid_holding_period_fails_closed(self, days):
        # On main, -5 days returned verified=True (STCG).
        res = self.guard.verify_classification(TransactionType.DELIVERY, days, claimed_head="STCG")
        assert res["verified"] is False
        assert "holding_period_days" in res["error"]

    @pytest.mark.parametrize("tx_type", [TransactionType.F_O, "intraday", "garbage", None])
    @pytest.mark.parametrize("claim", ["STCG", "LTCG", "SPECULATIVE_BUSINESS"])
    def test_unmodelled_transaction_type_fails_closed(self, tx_type, claim):
        res = self.guard.verify_classification(tx_type, 400, claimed_head=claim)
        assert res["verified"] is False
        assert res["classification"] == "Unknown"


# ---------------------------------------------------------------------------
# AddressGuard
# ---------------------------------------------------------------------------


class TestAddressGuardHeuristic:
    def setup_method(self):
        self.guard = AddressGuard()

    def _check(self, state, zip_code):
        return self.guard.verify_address(Address(street="a", city="b", state=state, zip_code=zip_code))

    @pytest.mark.parametrize(
        "state, zip_code",
        [(State.NY, "10001"), (State.NY, "10001-1234"), (State.CA, "96813"), (State.FL, "34002")],
    )
    def test_consistent_prefix_is_never_verified(self, state, zip_code):
        # CA "96813" is Honolulu and FL "34002" is an APO code: a prefix
        # match does not prove the address.
        res = self._check(state, zip_code)
        assert res["verified"] is False
        assert res["heuristic_only"] is True
        assert res["zip_prefix_matches_state"] is True

    @pytest.mark.parametrize(
        "state, zip_code",
        [
            (State.CA, "90xyz"),
            (State.NY, "10"),
            (State.NY, "1000"),
            (State.NY, "100011"),
            (State.NY, "100011234"),
            (State.NY, "10001-12"),
            (State.NY, "１０００１"),
            (State.NY, " 10001"),
            (State.NY, ""),
        ],
    )
    def test_malformed_zip_is_rejected(self, state, zip_code):
        # On main, CA "90xyz" and NY "10" returned verified=True.
        res = self._check(state, zip_code)
        assert res["verified"] is False
        assert "not a 5-digit ZIP" in res["message"]

    def test_mismatched_prefix_is_rejected(self):
        res = self._check(State.NY, "90210")
        assert res["verified"] is False
        assert res["zip_prefix_matches_state"] is False


# ---------------------------------------------------------------------------
# TaxPreFlight
# ---------------------------------------------------------------------------


class TestPreFlightClaims:
    CORPORATE = {
        "action": "corporate_action",
        "investment_round": "convertible_note",
        "investment_amount": "100000",
        "cap_price": "10",
        "discount": "0.2",
        "next_round_price": "5",
    }
    INVOICE = {
        "action": "pay_invoice",
        "service_type": "professional_fees",
        "ytd_payment": "0",
    }

    def setup_method(self):
        self.pf = TaxPreFlight()

    def test_corporate_action_without_claimed_shares_blocks(self):
        report = self.pf.audit_transaction(dict(self.CORPORATE))
        assert report["allowed"] is False
        assert "claimed_shares" in report["blocks"][0]

    def test_convertible_note_with_incomplete_valuation_fields_blocks(self):
        # Valid loan fields must not carry a convertible note whose valuation
        # fields (and claimed_shares) are missing.
        intent = {
            "action": "corporate_action",
            "investment_round": "convertible_note",
            "investment_amount": "100000",
            "lender_type": "director",
            "borrower_role": "company",
            "interest_rate": "10",
            "market_rate": "10",
        }
        report = self.pf.audit_transaction(intent)
        assert report["allowed"] is False
        assert "startup_valuation" in report["blocks"][0]

    LOAN_FIELDS = {"lender_type": "COMPANY", "borrower_role": "WHOLLY_OWNED_SUBSIDIARY", "interest_rate": "9", "market_rate": "8"}

    @pytest.mark.parametrize(
        "round_name",
        [
            "Convertible_Note", "convertible note", "CONVERTIBLE_NOTE", " convertible_note", "convertible-note",
            "convertible_note ", "Convertible Notes", "convertıble_note", "ｃonvertible_note",
            # misspellings and digit look-alikes (cubic)
            "C0NVERTIBLE_NOTE", "convertable_note", "conv3rtible_note", "kanvertible_note",
            # other rounds
            "series_a", "seed", "safe",
            1, True, ["convertible_note"],
        ],
    )
    def test_any_other_round_blocks_even_with_valid_loan(self, round_name):
        # No spelling or other round may skip the valuation check and let the
        # loan check allow a wrong share count.
        intent = {**self.CORPORATE, **self.LOAN_FIELDS, "investment_round": round_name, "claimed_shares": "1"}
        report = self.pf.audit_transaction(intent)
        assert report["allowed"] is False
        assert report["checks_run"] == []
        assert 'exactly "convertible_note"' in report["blocks"][0]

    def test_round_object_with_custom_eq_blocks(self):
        class LooksLikeNote:
            def __eq__(self, other):
                return True

            __hash__ = object.__hash__

        intent = {**self.CORPORATE, **self.LOAN_FIELDS, "investment_round": LooksLikeNote(), "claimed_shares": "1"}
        report = self.pf.audit_transaction(intent)
        assert report["allowed"] is False

    def test_str_subclass_round_is_read_as_its_stored_text(self):
        # The snapshot reads a str subclass as its stored text (#109), as the
        # guards have read text since #103; its own __eq__ is never asked.
        class Note(str):
            def __eq__(self, other):
                return False

            __hash__ = str.__hash__

        class Liar(str):
            def __eq__(self, other):
                return True

            __hash__ = str.__hash__

        note = {**self.CORPORATE, "investment_round": Note("convertible_note"), "claimed_shares": "25000"}
        assert self.pf.audit_transaction(note)["allowed"] is True
        liar = {**self.CORPORATE, "investment_round": Liar("series_a"), "claimed_shares": "25000"}
        report = self.pf.audit_transaction(liar)
        assert report["allowed"] is False
        assert 'exactly "convertible_note"' in report["blocks"][0]

    def test_exact_convertible_note_with_matching_claim_and_loan_allows(self):
        intent = {**self.CORPORATE, **self.LOAN_FIELDS, "claimed_shares": "25000"}
        report = self.pf.audit_transaction(intent)
        assert report["allowed"] is True
        assert sorted(report["checks_run"]) == ["corporate_loans", "startup_valuation"]

    def test_loan_without_a_round_runs_only_the_loan_check(self):
        loan_only = {"action": "corporate_action", **self.LOAN_FIELDS}
        report = self.pf.audit_transaction(loan_only)
        assert report["checks_run"] == ["corporate_loans"]

    def test_empty_round_counts_as_absent(self):
        report = self.pf.audit_transaction({"action": "corporate_action", **self.LOAN_FIELDS, "investment_round": ""})
        assert report["checks_run"] == ["corporate_loans"]

    def test_valuation_admission_needs_a_proof(self, monkeypatch):
        good = ValuationGuard().verify_conversion("100000", "10", "0.2", "5", claimed_shares="25000")
        edited = {**good, "claimed_shares": None}  # verified=True, but no claim left
        monkeypatch.setattr(self.pf.valuation, "verify_conversion", lambda *a, **k: edited)
        report = self.pf.audit_transaction({**self.CORPORATE, "claimed_shares": "25000"})
        assert report["allowed"] is False
        assert "with a proof" in report["blocks"][0]

    def test_corporate_action_wrong_claimed_shares_blocks(self):
        # The #75 reproduction: on main this was allowed.
        report = self.pf.audit_transaction({**self.CORPORATE, "claimed_shares": "999999999"})
        assert report["allowed"] is False
        assert report["checks_run"] == ["startup_valuation"]
        assert "Conversion mismatch" in report["blocks"][0]

    def test_corporate_action_matching_claimed_shares_allows(self):
        report = self.pf.audit_transaction({**self.CORPORATE, "claimed_shares": "25000"})
        assert report["allowed"] is True
        assert report["blocks"] == []

    def test_corporate_action_wrong_claimed_price_blocks(self):
        report = self.pf.audit_transaction({**self.CORPORATE, "claimed_shares": "25000", "claimed_price": "5"})
        assert report["allowed"] is False

    def test_corporate_action_empty_claimed_price_blocks(self):
        # An explicitly given but empty claim fails closed, not ignored.
        report = self.pf.audit_transaction({**self.CORPORATE, "claimed_shares": "25000", "claimed_price": ""})
        assert report["allowed"] is False
        assert "Invalid claimed_price" in report["blocks"][0]

    def test_corporate_action_null_claimed_price_is_absent(self):
        report = self.pf.audit_transaction({**self.CORPORATE, "claimed_shares": "25000", "claimed_price": None})
        assert report["allowed"] is True

    @pytest.mark.parametrize("claim", ["2.5e4", 25000.0, " 25000"])
    def test_corporate_action_ambiguous_claim_blocks(self, claim):
        report = self.pf.audit_transaction({**self.CORPORATE, "claimed_shares": claim})
        assert report["allowed"] is False

    def test_pay_invoice_below_threshold_without_claim_blocks(self):
        report = self.pf.audit_transaction({**self.INVOICE, "amount": "1000"})
        assert report["allowed"] is False
        assert "claimed_deduction" in report["blocks"][0]

    @pytest.mark.parametrize("claim, allowed", [("0", True), (0, True), ("100", False), ("0.0", True)])
    def test_pay_invoice_below_threshold_claims(self, claim, allowed):
        report = self.pf.audit_transaction({**self.INVOICE, "amount": "1000", "claimed_deduction": claim})
        assert report["allowed"] is allowed
        assert "advisories" not in report

    # --- pay_invoice admission follows core's rule (qwed-verification
    # core/attestation.py _admission_refusal): admit only VERIFIED +
    # verified=True + a bound proof.

    def _audit_with_tds_result(self, monkeypatch, tds_result):
        monkeypatch.setattr(self.pf.withholding, "calculate_deduction", lambda *a, **k: tds_result)
        return self.pf.audit_transaction({**self.INVOICE, "amount": "50000", "ytd_payment": "60000", "claimed_deduction": "5000"})

    def _real_tds(self, **kwargs):
        return TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", **kwargs)

    def test_admission_matching_claim_is_verified_with_proof_and_allowed(self):
        tds = self._real_tds(claimed_deduction="5000")
        diag = TDSGuard.to_diagnostic(tds)
        assert diag.status is VERIFIED
        assert diag.proof_ref is not None
        assert self.pf._tds_admission_refusal(tds) is None

    def test_admission_computed_only_blocks(self, monkeypatch):
        tds = self._real_tds()
        assert TDSGuard.to_diagnostic(tds).status is UNVERIFIABLE
        report = self._audit_with_tds_result(monkeypatch, tds)
        assert report["allowed"] is False
        assert "Computed TDS deduction only" in report["blocks"][0]

    def test_admission_mismatch_blocks(self, monkeypatch):
        report = self._audit_with_tds_result(monkeypatch, self._real_tds(claimed_deduction="1"))
        assert report["allowed"] is False
        assert "TDS mismatch" in report["blocks"][0]

    def test_admission_unverifiable_verified_dict_without_claim_blocks(self, monkeypatch):
        # verified=True but no claim: to_diagnostic gives UNVERIFIABLE.
        tds = {k: v for k, v in self._real_tds().items() if k not in ("computed_only", "error")}
        tds["verified"] = True
        assert TDSGuard.to_diagnostic(tds).status is UNVERIFIABLE
        report = self._audit_with_tds_result(monkeypatch, tds)
        assert report["allowed"] is False
        assert "with a proof" in report["blocks"][0]

    def test_admission_without_audit_trace_blocks(self, monkeypatch):
        tds = dict(self._real_tds(claimed_deduction="5000"))
        del tds["audit_trace"]
        report = self._audit_with_tds_result(monkeypatch, tds)
        assert report["allowed"] is False
        assert "no proof could be bound" in report["blocks"][0]

    def test_admission_with_unhashable_evidence_blocks(self, monkeypatch):
        tds = dict(self._real_tds(claimed_deduction="5000"))
        tds["audit_trace"] = {**tds["audit_trace"], "inputs": {**tds["audit_trace"]["inputs"], "x": object()}}
        report = self._audit_with_tds_result(monkeypatch, tds)
        assert report["allowed"] is False
        assert "no proof could be bound" in report["blocks"][0]

    @pytest.mark.parametrize("trace", [{}, "not-a-dict"])
    def test_admission_with_malformed_trace_blocks(self, monkeypatch, trace):
        tds = {**self._real_tds(claimed_deduction="5000"), "audit_trace": trace}
        report = self._audit_with_tds_result(monkeypatch, tds)
        assert report["allowed"] is False

    @pytest.mark.parametrize("truthy", ["true", 1, "VERIFIED"])
    def test_admission_requires_verified_to_be_true_exactly(self, monkeypatch, truthy):
        tds = dict(self._real_tds(claimed_deduction="5000"))
        tds["verified"] = truthy
        report = self._audit_with_tds_result(monkeypatch, tds)
        assert report["allowed"] is False

    def test_pay_invoice_preflight_and_diagnostic_agree(self):
        intent = {**self.INVOICE, "amount": "50000", "ytd_payment": "60000", "claimed_deduction": "5000"}
        report = self.pf.audit_transaction(intent)
        diag = TDSGuard.to_diagnostic(
            TDSGuard().calculate_deduction("professional_fees", "50000", "60000", claimed_deduction="5000")
        )
        assert report["allowed"] is True
        assert diag.status is VERIFIED


# ---------------------------------------------------------------------------
# TaxPreFlight dispatch: explicit tables, no getattr (QWED Security #7, #8)
# ---------------------------------------------------------------------------


class TestPreFlightDispatch:
    VALID_INVOICE = {
        "action": "pay_invoice",
        "service_type": "professional_fees",
        "amount": "50000",
        "ytd_payment": "60000",
        "claimed_deduction": "5000",
    }

    def test_every_name_in_action_checks_resolves_to_that_method(self):
        pf = TaxPreFlight()
        for checks in TaxPreFlight._ACTION_CHECKS.values():
            for check in checks:
                handler = pf._handlers[check["handler"]]
                assert handler.__func__ is TaxPreFlight.__dict__[check["handler"]]
                if "supported_if" in check:
                    predicate = pf._predicates[check["supported_if"]]
                    assert predicate.__func__ is TaxPreFlight.__dict__[check["supported_if"]]

    def test_no_getattr_dispatch_remains(self):
        import inspect

        assert "getattr(" not in inspect.getsource(TaxPreFlight)

    def test_valid_intent_still_allowed(self):
        assert TaxPreFlight().audit_transaction(dict(self.VALID_INVOICE))["allowed"] is True

    @staticmethod
    def _preflight_with(action, index, **overrides):
        checks = [dict(c) for c in TaxPreFlight._ACTION_CHECKS[action]]
        checks[index].update(overrides)

        class _Patched(TaxPreFlight):
            _ACTION_CHECKS = {**TaxPreFlight._ACTION_CHECKS, action: checks}

        return _Patched()

    @pytest.mark.parametrize(
        "name",
        ["_check_invoice_tds_typo", "_check_invoice_tds ", "_CHECK_INVOICE_TDS", "_check_\u0131nvoice_tds", "__init__", None, 1],
    )
    def test_unknown_handler_blocks_before_any_check_runs(self, name):
        pf = self._preflight_with("pay_invoice", 0, handler=name)
        report = pf.audit_transaction(dict(self.VALID_INVOICE))
        assert report["allowed"] is False
        assert report["checks_run"] == []
        assert "no registered handler" in report["blocks"][0]

    @pytest.mark.parametrize("name", ["_supports_typo", "_supports_startup_valuation ", "_SUPPORTS_STARTUP_VALUATION", 1])
    def test_unknown_predicate_blocks_before_any_check_runs(self, name):
        index = [c["name"] for c in TaxPreFlight._ACTION_CHECKS["corporate_action"]].index("startup_valuation")
        pf = self._preflight_with("corporate_action", index, supported_if=name)
        report = pf.audit_transaction({
            "action": "corporate_action", "investment_round": "convertible_note",
            "investment_amount": "100000", "cap_price": "10", "discount": "0.2",
            "next_round_price": "5", "claimed_shares": "25000",
        })
        assert report["allowed"] is False
        assert report["checks_run"] == []
        assert "no registered predicate" in report["blocks"][0]

    @pytest.mark.parametrize(
        "action",
        ["pay_\u0131nvoice", "PAY_INV\u0130ICE", "pay\u200b_invoice", "\uff50\uff41\uff59_invoice", "pay-invoice", "_check_invoice_tds"],
    )
    def test_look_alike_action_names_do_not_resolve(self, action):
        report = TaxPreFlight().audit_transaction({**self.VALID_INVOICE, "action": action})
        assert report["allowed"] is False
        assert "supported action" in report["blocks"][0]


# ---------------------------------------------------------------------------
# TDS rules for FY 2025-26 and 194C's two tests (#73)
# ---------------------------------------------------------------------------


class TestTDSRulesFY2025_26:
    def setup_method(self):
        self.guard = TDSGuard()

    def _check(self, service, invoice, ytd, claim=None):
        kwargs = {} if claim is None else {"claimed_deduction": claim}
        res = self.guard.calculate_deduction(service, invoice, ytd, **kwargs)
        return res, TDSGuard.to_diagnostic(res)

    # --- 194C: single payment above 30,000, or aggregate above 1,00,000 ---

    @pytest.mark.parametrize(
        "invoice, ytd",
        [("20000", "15000"), ("30000", "0"), ("30000", "70000"), ("1", "99999")],
    )
    def test_194c_below_both_tests_owes_no_tds(self, invoice, ytd):
        # The #73 reproduction: 20,000 with 15,000 earlier owed TDS on main.
        res, diag = self._check("CONTRACTOR_INDIVIDUAL", invoice, ytd, claim="0")
        assert res["audit_trace"]["outcome"] == "BELOW_THRESHOLD"
        assert diag.status is VERIFIED

    @pytest.mark.parametrize(
        "service, invoice, ytd, deduction",
        [
            ("CONTRACTOR_INDIVIDUAL", "35000", "0", "350"),
            ("CONTRACTOR_INDIVIDUAL", "30000.01", "0", "300.0001"),
            ("CONTRACTOR_FIRM", "35000", "0", "700"),
            ("CONTRACTOR_INDIVIDUAL", "35000", "50000", "350"),
        ],
    )
    def test_194c_single_payment_above_30000_owes_tds_on_it(self, service, invoice, ytd, deduction):
        res, diag = self._check(service, invoice, ytd, claim=deduction)
        assert res["audit_trace"]["outcome"] == "DEDUCTION_REQUIRED"
        assert diag.status is VERIFIED

    @pytest.mark.parametrize("invoice, ytd", [("20000", "85000"), ("40000", "70000"), ("1", "100000")])
    def test_194c_first_aggregate_crossing_with_earlier_payments_is_unverifiable(self, invoice, ytd):
        # The #73 reproduction: main deducted on this invoice only (200),
        # but TDS is also due on the earlier payments.
        res, diag = self._check("CONTRACTOR_INDIVIDUAL", invoice, ytd, claim="200")
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "CATCH_UP_REQUIRED"
        assert "earlier payments" in res["error"]
        assert diag.status is UNVERIFIABLE
        assert diag.proof_ref is None

    def test_194c_aggregate_crossed_earlier_owes_tds_on_this_invoice(self):
        res, diag = self._check("CONTRACTOR_INDIVIDUAL", "20000", "105000", claim="200")
        assert res["audit_trace"]["outcome"] == "DEDUCTION_REQUIRED"
        assert diag.status is VERIFIED

    def test_194c_first_payment_above_aggregate_owes_tds_on_it(self):
        res, diag = self._check("CONTRACTOR_INDIVIDUAL", "150000", "0", claim="1500")
        assert diag.status is VERIFIED

    # --- 194J, 194H: FY 2025-26 thresholds and rate ---

    @pytest.mark.parametrize(
        "service, invoice, outcome, deduction",
        [
            ("PROFESSIONAL_FEES", "40000", "BELOW_THRESHOLD", "0"),
            ("PROFESSIONAL_FEES", "50000", "BELOW_THRESHOLD", "0"),
            ("PROFESSIONAL_FEES", "60000", "DEDUCTION_REQUIRED", "6000"),
            ("COMMISSION", "16000", "BELOW_THRESHOLD", "0"),
            ("COMMISSION", "20000", "BELOW_THRESHOLD", "0"),
            ("COMMISSION", "25000", "DEDUCTION_REQUIRED", "500"),
        ],
    )
    def test_194j_and_194h_fy_2025_26_values(self, service, invoice, outcome, deduction):
        # Main used 30,000 for 194J, and 15,000 at 5% for 194H.
        res, diag = self._check(service, invoice, "0", claim=deduction)
        assert res["audit_trace"]["outcome"] == outcome
        assert diag.status is VERIFIED

    def test_194h_old_5_percent_claim_is_a_mismatch(self):
        res, _ = self._check("COMMISSION", "25000", "0", claim="1250")
        assert res["verified"] is False
        assert "TDS mismatch" in res["error"]

    def test_194j_first_crossing_with_earlier_payments_is_unverifiable(self):
        res, diag = self._check("PROFESSIONAL_FEES", "30000", "30000", claim="3000")
        assert res["audit_trace"]["outcome"] == "CATCH_UP_REQUIRED"
        assert diag.status is UNVERIFIABLE

    # --- 194I: per-month threshold the inputs cannot express ---

    @pytest.mark.parametrize("invoice, ytd, claim", [("40000", "0", "0"), ("60000", "0", "6000"), ("60000", "600000", "6000"), ("40000", "0", None)])
    def test_194i_rent_is_unverifiable(self, invoice, ytd, claim):
        res, diag = self._check("RENT_LAND", invoice, ytd, claim=claim)
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "MONTHLY_TEST_UNSUPPORTED"
        assert "per month" in res["error"]
        assert diag.status is UNVERIFIABLE

    # --- audit trace and preflight ---

    def test_trace_records_applied_thresholds_rate_and_table(self):
        inputs = self._check("CONTRACTOR_FIRM", "35000", "0", claim="700")[0]["audit_trace"]["inputs"]
        assert inputs["single_payment_threshold"] == "30000"
        assert inputs["aggregate_threshold"] == "100000"
        assert inputs["rate"] == "0.02"
        assert inputs["table"] == "FY 2025-26"
        assert inputs["effective_from"] == "2025-04-01"
        rent = self._check("RENT_LAND", "60000", "0")[0]["audit_trace"]["inputs"]
        assert rent["monthly_threshold"] == "50000"

    @pytest.mark.parametrize(
        "service, amount, ytd, claim",
        [("contractor_individual", "20000", "85000", "200"), ("rent_land", "60000", "0", "6000")],
    )
    def test_preflight_blocks_unverifiable_tds(self, service, amount, ytd, claim):
        report = TaxPreFlight().audit_transaction({
            "action": "pay_invoice", "service_type": service, "amount": amount,
            "ytd_payment": ytd, "claimed_deduction": claim,
        })
        assert report["allowed"] is False
        assert report["checks_run"] == ["invoice_tds"]


# ---------------------------------------------------------------------------
# PoEM key-management location: a structured fact, not free text (#66)
# ---------------------------------------------------------------------------


class TestPoEMKeyManagementInIndia:
    """A company that fails ABOI is RESIDENT if key management is in India.
    The guard reads only exactly "India" from free text; anything else needs
    key_management_in_india, or fails closed."""

    @pytest.mark.parametrize(
        "location",
        ["Mumbai", "New Delhi", "Bombay", "Bengaluru", "Hindustan", "Maharashtra",
         "Singapore", "USA", "OUTSIDE", "Côte d'Ivoire", "Delhi NCR"],
    )
    def test_free_text_other_than_india_fails_closed(self, location):
        # On main, "Mumbai" gave NON_RESIDENT and a matching claim VERIFIED.
        res, diag = _shell(key_management_location=location, claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert res["residency"] == "UNVERIFIABLE"
        assert "key_management_in_india" in res["reason"]
        assert diag.status is BLOCKED

    @pytest.mark.parametrize("location", ["Mumbai", "New Delhi", None, "", "India", "Côte d'Ivoire"])
    def test_flag_true_is_resident(self, location):
        res, diag = _shell(key_management_location=location, key_management_in_india=True, claimed_residency="RESIDENT")
        assert res["residency"] == "RESIDENT"
        assert diag.status is VERIFIED

    @pytest.mark.parametrize("location", ["Singapore", None, "", "Côte d'Ivoire", "London, UK"])
    def test_flag_false_is_non_resident(self, location):
        res, diag = _shell(key_management_location=location, key_management_in_india=False, claimed_residency="NON_RESIDENT")
        assert res["residency"] == "NON_RESIDENT"
        assert diag.status is VERIFIED

    @pytest.mark.parametrize("location", ["India", " india ", "Mumbai, India", "I.N.D.I.A", "IN", "IND", "Bharat"])
    def test_flag_false_conflicting_with_india_text_fails_closed(self, location):
        res, _ = _shell(key_management_location=location, key_management_in_india=False, claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "names India" in res["reason"]

    @pytest.mark.parametrize("flag", ["true", "false", 1, 0, "yes", [True]])
    def test_flag_must_be_bool(self, flag):
        res, _ = _shell(key_management_location="Mumbai", key_management_in_india=flag, claimed_residency="RESIDENT")
        assert res["verified"] is False
        assert "key_management_in_india must be a boolean" in res["reason"]

    def test_non_bool_flag_fails_closed_even_on_the_aboi_path(self):
        res, _ = _poem(key_management_in_india="no", claimed_residency="NON_RESIDENT")
        assert res["verified"] is False

    @pytest.mark.parametrize("location", [123, ["India"], object()])
    def test_non_text_location_fails_closed(self, location):
        res, _ = _shell(key_management_location=location, key_management_in_india=True, claimed_residency="RESIDENT")
        assert res["verified"] is False
        assert "must be text" in res["reason"]

    def test_exactly_india_text_alone_still_works(self):
        res, diag = _shell(key_management_location="India", claimed_residency="RESIDENT")
        assert diag.status is VERIFIED

    def test_flag_is_bound_into_the_proof(self):
        res, _ = _shell(key_management_location="Mumbai", key_management_in_india=True, claimed_residency="RESIDENT")
        assert res["audit_trace"]["inputs"]["key_management_in_india"] is True
        assert res["audit_trace"]["inputs"]["key_management_location"] == "Mumbai"

    def test_aboi_company_needs_no_location(self):
        res, diag = _poem(key_management_location=None, claimed_residency="NON_RESIDENT")
        assert res["is_aboi"] is True
        assert diag.status is VERIFIED

    def test_non_text_company_name_or_location_does_not_break_the_proof(self):
        # Before, an object here made to_diagnostic raise while hashing. A
        # non-text name now fails closed (Devin): it would be recorded as
        # null, so every such domestic company would share one proof.
        res, diag = _poem(is_foreign_incorp=False, company_name=object(), claimed_residency="RESIDENT")
        assert res["verified"] is False
        assert "company_name must be text" in res["reason"]
        assert diag.status is BLOCKED
        # A non-text location fails closed on the ABOI path too (CodeAnt),
        # and still does not break the diagnostic.
        res, diag = _poem(key_management_location=object(), claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "must be text" in res["reason"]
        assert diag.status is BLOCKED

    @pytest.mark.parametrize("location", [123, ["India"], object()])
    def test_aboi_path_rejects_non_text_location(self, location):
        res, _ = _poem(key_management_location=location, claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "must be text" in res["reason"]

    @pytest.mark.parametrize("location", ["India", "Mumbai, India", "IN", "Bharat"])
    def test_aboi_path_rejects_india_text_with_flag_false(self, location):
        res, _ = _poem(key_management_location=location, key_management_in_india=False,
                       claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "names India" in res["reason"]

    @pytest.mark.parametrize(
        "location, flag",
        [(None, None), ("Singapore", None), ("Mumbai", None), ("Singapore", False), ("India", True),
         ("Mumbai", True)],
    )
    def test_aboi_path_needs_no_location_when_inputs_are_consistent(self, location, flag):
        # Free text without the flag is fine on the ABOI path: where key
        # management sits does not change the ABOI outcome.
        res, diag = _poem(key_management_location=location, key_management_in_india=flag,
                          claimed_residency="NON_RESIDENT")
        assert res["is_aboi"] is True
        assert diag.status is VERIFIED


class TestPoEMLocationVariants:
    """Adversarial variants of the location text (global CLAUDE.md list)."""

    @pytest.mark.parametrize("location", ["India", "INDIA", "india", "  India  ", "India\t", "\nIndia\n"])
    def test_exact_india_forms_read_as_india(self, location):
        res, diag = _shell(key_management_location=location, claimed_residency="RESIDENT")
        assert diag.status is VERIFIED

    @pytest.mark.parametrize(
        "location",
        [
            "India\u00a0",            # no-break space
            "\u0406ndia",             # Cyrillic I
            "Indi\u0430",             # Cyrillic a
            "In\u200bdia",            # zero-width space
            "\uff29\uff4e\uff44\uff49\uff41",  # full-width (NFKC folds to India)
            "in", "IN ", "IND", "356",
            "Republic of India", "India.", "india-in", "Indiaa", "Indai",
            "Chennai", "Madras", "Kolkata", "Calcutta", "Mumbai", "Bombay",
            "", "   ", "x" * 100000, "India" * 20000,
        ],
        ids=lambda v: v[:20].encode("unicode_escape").decode() or "empty",
    )
    def test_everything_else_without_the_flag_fails_closed(self, location):
        res, diag = _shell(key_management_location=location, claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert diag.status is BLOCKED

    @pytest.mark.parametrize("location", ["356", "in", "IN ", "India.", "india-in", "Republic of India", "IN-MH"])
    def test_readable_india_forms_conflict_with_flag_false(self, location):
        res, _ = _shell(key_management_location=location, key_management_in_india=False, claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "names India" in res["reason"]

    @pytest.mark.parametrize("location", ["\u0406ndia", "In\u200bdia", "India\u00a0"])
    def test_unreadable_text_defers_to_the_flag(self, location):
        # Non-ASCII text cannot be read safely, so the structured flag
        # decides; the text alone can never verify.
        assert _shell(key_management_location=location, key_management_in_india=True, claimed_residency="RESIDENT")[1].status is VERIFIED
        assert _shell(key_management_location=location, claimed_residency="RESIDENT")[1].status is BLOCKED


class TestPoEMReviewRound4:
    """Devin on #96: word joins, domestic-path validation, company names."""

    @pytest.mark.parametrize(
        "location",
        ["Board meets in DIA, Denver", "board meets in dia", "Key managers in Diamond Bay", "Main IN DIA office",
         # Unicode spaces are spaces (Devin)
         "Board meets in\u00a0DIA, Denver", "board meets in\u3000dia", "Main IN\u2009DIA office",
         # a part that is more than a split name stays prose
         "Board meets in DIA", "Unit 356, Singapore", "Indianapolis, IN DIANA",
         # a code inside a part is a state or street number, not India (Devin)
         "Indianapolis, IN, USA", "356, Orchard Road, Singapore", "Fort Wayne (IN), USA", "Gary; IN; 46402",
         # a full-width letter stays in its word (CodeRabbit)
         "India\uff4e\uff41\uff50\uff4f\uff4c\uff49\uff53, IN, USA", "\uff29ndianapolis",
         # US state pairs are not Indian subdivision codes (Devin)
         "South Bend\u2013Mishawaka, IN-MI", "Louisville, KY-IN", "Cincinnati, OH-KY-IN", "IN-MI", "Chicago, IL-IN-WI"],
    )
    def test_spaced_multi_letter_words_do_not_name_india(self, location):
        res, diag = _shell(key_management_location=location, key_management_in_india=False,
                           claimed_residency="NON_RESIDENT")
        assert res["residency"] == "NON_RESIDENT"
        assert diag.status is VERIFIED

    @pytest.mark.parametrize(
        "location",
        ["I N D I A", "I.N.D.I.A", "I. N. D. I. A.", "IN-DIA", "IN.DIA", "Mumbai,India", "B H A R A T",
         "Pune - I N D I A",
         # a two-letter chunk next to a single letter still joins (Devin)
         "Pune, I N D IA", "IN D I A", "I ND I A", "INDI A", "B HARAT",
         # compatibility forms fold first (Sentry)
         "\uff29\uff2e\uff24\uff29\uff21", "Mumbai, \uff29ndia"],
        ids=lambda v: v.encode("unicode_escape").decode()[:20],
    )
    def test_split_spellings_of_india_still_conflict(self, location):
        res, _ = _shell(key_management_location=location, key_management_in_india=False,
                        claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "names India" in res["reason"]

    @pytest.mark.parametrize(
        "overrides",
        [{"key_management_location": 123}, {"key_management_location": ["India"]},
         {"key_management_location": "India", "key_management_in_india": False},
         {"key_management_location": "Mumbai, India", "key_management_in_india": False}],
        ids=["int location", "list location", "India and false", "Mumbai India and false"],
    )
    def test_domestic_company_rejects_malformed_location_inputs(self, overrides):
        res, diag = _poem(is_foreign_incorp=False, claimed_residency="RESIDENT", **overrides)
        assert res["verified"] is False
        assert diag.status is BLOCKED

    @pytest.mark.parametrize(
        "overrides",
        [{}, {"key_management_location": "Singapore", "key_management_in_india": False},
         {"key_management_location": "India", "key_management_in_india": True},
         {"key_management_location": None}],
    )
    def test_domestic_company_with_consistent_inputs_still_verifies(self, overrides):
        res, diag = _poem(is_foreign_incorp=False, claimed_residency="RESIDENT", **overrides)
        assert diag.status is VERIFIED

    @pytest.mark.parametrize("name", [123, None, 1.5, ["X"], object()], ids=lambda v: type(v).__name__)
    @pytest.mark.parametrize("foreign", [False, True])
    def test_non_text_company_name_fails_closed(self, name, foreign):
        res, _ = _poem(is_foreign_incorp=foreign, company_name=name, claimed_residency="RESIDENT")
        assert res["verified"] is False
        assert "company_name must be text" in res["reason"]

    def test_full_width_india_with_flag_true_is_resident(self):
        res, diag = _shell(key_management_location="\uff29\uff2e\uff24\uff29\uff21", key_management_in_india=True,
                           claimed_residency="RESIDENT")
        assert diag.status is VERIFIED

    def test_domestic_proof_binds_the_location_inputs(self):
        # Devin: the domestic trace checked both location fields but recorded
        # neither, so different inputs shared one proof.
        first = _poem(is_foreign_incorp=False, key_management_location="Singapore", key_management_in_india=False,
                      claimed_residency="RESIDENT")[0]
        second = _poem(is_foreign_incorp=False, key_management_location="London", key_management_in_india=False,
                       claimed_residency="RESIDENT")[0]
        assert first["audit_trace"]["inputs"]["key_management_location"] == "Singapore"
        assert first["audit_trace"]["inputs"]["key_management_in_india"] is False
        assert PoEMGuard.to_diagnostic(first).proof_ref != PoEMGuard.to_diagnostic(second).proof_ref

    @pytest.mark.parametrize(
        "mark", ["\u00aa", "\u1d43", "\u24d0", "\ufb01", "\u2082"],
        ids=["ordinal a", "modifier a", "circled a", "fi ligature", "subscript 2"],
    )
    @pytest.mark.parametrize("prefix", ["", "Mumbai, "])
    def test_full_width_india_next_to_a_mark_still_conflicts(self, prefix, mark):
        # CodeRabbit: the raw reading missed the full-width letters and the
        # folded one glued the mark on ("INDIAA"), so neither saw India.
        full_width_india = "\uff29\uff2e\uff24\uff29\uff21"
        res, _ = _shell(key_management_location=prefix + full_width_india + mark, key_management_in_india=False,
                        claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "names India" in res["reason"]

    @pytest.mark.parametrize(
        "location",
        ["IN\x1cDIA", "I\x1dN\x1eD\x1fI\x1fA", "BHA\x1cRAT", "Pune,\x1fIN\x1cDIA", "IN\x85DIA",
         "I\u00a0N\u00a0D\u00a0I\u00a0A"],
        ids=["x1c", "x1d-x1f", "bharat x1c", "pune", "x85", "nbsp single letters"],
    )
    def test_control_and_unicode_spaces_join_like_punctuation(self, location):
        # Sentry: str.split() read U+001C-U+001F as whitespace, so "IN" +
        # U+001C + "DIA" was two words and slipped past. Control characters
        # join like punctuation; Unicode spaces stay spaces, so single
        # letters still join across them.
        res, _ = _shell(key_management_location=location, key_management_in_india=False,
                        claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "names India" in res["reason"]

    @pytest.mark.parametrize(
        "location",
        ["IN\ufe63MH", "\uff29\uff2e\uff0d\uff2d\uff28", "\uff29\uff2e\uff24", "\uff29\uff2e", "\uff13\uff15\uff16",
         "IN\u2010MH", "IN\u2212MH", "IN\u02d7MH", "IN\u2796MH", "IN\u2043MH"],
        ids=["small hyphen", "full-width IN-MH", "full-width IND", "full-width IN", "full-width 356", "unicode hyphen",
             "minus sign", "modifier minus", "heavy minus", "hyphen bullet"],
    )
    def test_codes_written_with_compatibility_characters_conflict(self, location):
        # Devin: folding put spaces inside "IN" + small hyphen + "MH", so the
        # whole-location code match failed. NFKC on the whole string is read too.
        res, _ = _shell(key_management_location=location, key_management_in_india=False,
                        claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "names India" in res["reason"]

    @pytest.mark.parametrize(
        "location",
        ["IN DIA", "IN\u00a0DIA", "Pune, IN\u00a0DIA", "Pune, IN DIA", "BHA RAT", "Mumbai (IN DIA)",
         "Pune; IN DIA; HQ", "Pune / BHA RAT",
         # whole-location codes with spaces, and subdivision codes in a part (Devin, cubic)
         "IN - MH", "IN \u2212 MH", "3 5 6", "I N D", "IN\u00a0-\u00a0MH", "Pune, IN-MH", "Pune, IN - MH",
         "Mumbai (IN-MH)", "Pune; in-mh", "Hyderabad, IN-TG", "Hyderabad, IN-TS", "Raipur, IN-CG", "IN-DL",
         # a former code (Devin)
         "IN-UL", "Dehradun, IN-UL"],
        ids=lambda v: v.encode("unicode_escape").decode()[:20],
    )
    def test_a_part_that_is_only_a_split_name_or_code_conflicts(self, location):
        # Devin: two multi-letter runs across a space do not join in prose,
        # but a whole location or part that spells India or Bharat without its
        # spaces is ambiguous and must not let a false flag verify.
        res, _ = _shell(key_management_location=location, key_management_in_india=False,
                        claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "names India" in res["reason"]

    def test_control_character_padding_is_not_exact_india(self):
        # Only spaces, tabs and line breaks count as padding for exact India.
        res, _ = _shell(key_management_location="India\x1c", claimed_residency="RESIDENT")
        assert res["verified"] is False

    def test_a_longer_full_width_word_is_not_india(self):
        # Full-width letters are part of their word: full-width INDIAA is not
        # India, just as ASCII "Indiaa" is not.
        res, diag = _shell(key_management_location="\uff29\uff2e\uff24\uff29\uff21\uff21",
                           key_management_in_india=False, claimed_residency="NON_RESIDENT")
        assert diag.status is VERIFIED

    @pytest.mark.parametrize("location", ["Singapore", None])
    def test_domestic_proof_binds_the_flag(self, location):
        # Devin, cubic: only the flag differs, so only it can change the proof.
        refs = {
            PoEMGuard.to_diagnostic(_poem(is_foreign_incorp=False, key_management_location=location,
                                          key_management_in_india=flag, claimed_residency="RESIDENT")[0]).proof_ref
            for flag in (True, False, None)
        }
        assert len(refs) == 3

    @pytest.mark.parametrize(
        "location",
        ["Mumbai, India\u00aa", "Mumbai, India\u1d43", "India\u00ba", "\u1d2eharat India"],
        ids=["ordinal a", "modifier a", "ordinal o", "modifier B"],
    )
    def test_compatibility_markers_next_to_india_still_conflict(self, location):
        # (The full-width-plus-mark combinations are in the next test.)
        # Devin: NFKC turned a marker into a letter ("INDIAA") and hid India.
        res, _ = _shell(key_management_location=location, key_management_in_india=False,
                        claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "names India" in res["reason"]

    def test_distinct_domestic_names_give_distinct_proofs(self):
        a = PoEMGuard.to_diagnostic(_poem(is_foreign_incorp=False, company_name="A Ltd", claimed_residency="RESIDENT")[0])
        b = PoEMGuard.to_diagnostic(_poem(is_foreign_incorp=False, company_name="B Ltd", claimed_residency="RESIDENT")[0])
        assert a.proof_ref != b.proof_ref


class TestPoEMIndiaCheckCost:
    """cubic on #96: the India check copied the rest of the run list for
    every start position, so 100k single-letter runs took about 30 s."""

    @pytest.mark.parametrize(
        "text", ["A " * 100000, "I." * 100000, "X-" * 100000 + "INDIA"],
        ids=["single-letter runs", "I-dot runs", "runs then INDIA"],
    )
    def test_separator_heavy_text_is_classified_quickly(self, text):
        import time

        started = time.perf_counter()
        PoEMGuard._names_india(text)
        assert time.perf_counter() - started < 5

    def test_separator_heavy_location_still_fails_closed_or_conflicts(self):
        res, _ = _shell(key_management_location="A " * 100000, claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        res, _ = _shell(key_management_location="X-" * 100000 + "INDIA", key_management_in_india=False,
                        claimed_residency="NON_RESIDENT")
        assert "names India" in res["reason"]


class TestPoEMLocationConflictReview:
    """Review cases on PR #96 for the India-mention conflict check."""

    @pytest.mark.parametrize(
        "location",
        [
            "Mumbai, India \u2014 HQ",       # non-ASCII em dash elsewhere in the text
            "\u0131ndia",                    # dotless i upper-cases to INDIA
            "I\u200bN\u200bD\u200bI\u200bA",  # zero-width separated
            "Mumbai,India",
            "IN-MH",
            "in",
            "356",
        ],
        ids=lambda v: v.encode("unicode_escape").decode(),
    )
    def test_india_text_conflicts_with_flag_false(self, location):
        res, _ = _shell(key_management_location=location, key_management_in_india=False, claimed_residency="NON_RESIDENT")
        assert res["verified"] is False
        assert "names India" in res["reason"]

    @pytest.mark.parametrize(
        "location",
        ["Key managers in Singapore", "Board meets in London", "Indiana", "Indianapolis, USA", "Indonesia"],
    )
    def test_non_india_text_does_not_conflict_with_flag_false(self, location):
        res, diag = _shell(key_management_location=location, key_management_in_india=False, claimed_residency="NON_RESIDENT")
        assert res["residency"] == "NON_RESIDENT"
        assert diag.status is VERIFIED

    @pytest.mark.parametrize("location", ["Indiana", "Key managers in Singapore"])
    def test_non_india_text_without_flag_still_fails_closed(self, location):
        res, _ = _shell(key_management_location=location, claimed_residency="NON_RESIDENT")
        assert res["verified"] is False


class TestPoEMRejectedTraceKeepsLocation:
    def test_location_failure_trace_records_location_and_flag(self):
        res, _ = _shell(key_management_location="Mumbai, India", key_management_in_india=False, claimed_residency="NON_RESIDENT")
        inputs = res["audit_trace"]["inputs"]
        assert res["audit_trace"]["outcome"] == "INPUT_VALIDATION_FAILED"
        assert inputs["key_management_location"] == "Mumbai, India"
        assert inputs["key_management_in_india"] is False

    def test_bad_flag_trace_records_sanitised_values(self):
        res, _ = _shell(key_management_location=object(), key_management_in_india="yes", claimed_residency="RESIDENT")
        inputs = res["audit_trace"]["inputs"]
        assert inputs["key_management_location"] is None
        assert inputs["key_management_in_india"] is None
