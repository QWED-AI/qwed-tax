"""Free-text vocabulary gates fail closed on unrecognised text (#66)."""

import pytest

from qwed_tax import TaxPreFlight
from qwed_tax.diagnostics import TaxDiagnosticStatus
from qwed_tax.guards.indirect_tax_guard import InputCreditGuard

VERIFIED = TaxDiagnosticStatus.VERIFIED
UNVERIFIABLE = TaxDiagnosticStatus.UNVERIFIABLE
BLOCKED = TaxDiagnosticStatus.BLOCKED


# ---------------------------------------------------------------------------
# InputCreditGuard expense-category vocabulary (#66 item 1)
# ---------------------------------------------------------------------------


class TestITCCategoryVocabulary:
    def setup_method(self):
        self.guard = InputCreditGuard()

    def _check(self, category, amount="1000", tax_paid="180"):
        res = self.guard.verify_itc_eligibility(category, amount, tax_paid)
        return res, InputCreditGuard.to_diagnostic(res)

    @pytest.mark.parametrize(
        "category",
        ["CATERING_SERVICES", "catering services", "Catering-Service", "outdoor catering",
         "Food & Beverage", "food-and-beverages", "FOOD_BEVERAGE", "restaurant", "Restaurant Services",
         "Motor Vehicles", "club memberships", "life insurance", "personal consumption"],
    )
    def test_blocked_category_spellings_block(self, category):
        # On main, "CATERING_SERVICES" fell through to verified=True.
        res, diag = self._check(category)
        assert res["verified"] is False
        assert diag.status is BLOCKED

    @pytest.mark.parametrize(
        "category",
        ["GIFT_TO_EMPLOYEE", "gifts to employees", "Gift-To-Employees", "employee gifts", "EMPLOYEE_GIFT"],
    )
    def test_gift_ceiling_applies_to_every_gift_spelling(self, category):
        # On main, "GIFTS_TO_EMPLOYEES" skipped the INR 50,000 ceiling.
        assert self._check(category, "60000", "10800")[0]["verified"] is False
        assert self._check(category, "50000.01", "9000")[0]["verified"] is False
        assert self._check(category, "50000", "9000")[0]["verified"] is True
        assert self._check(category, "30000", "5400")[0]["verified"] is True

    @pytest.mark.parametrize(
        "category",
        ["office supplies", "OFFICE_SUPPLIES", "Office-Supplies", "office__supplies", " office  supplies ",
         "office\tsupplies", "office supply", "raw materials", "Professional Services", "software subscription",
         "advertising", "office rent"],
    )
    def test_eligible_category_spellings_are_verified(self, category):
        res, diag = self._check(category)
        assert res["verified"] is True
        assert res["eligible_itc"] == "180"
        assert diag.status is VERIFIED

    @pytest.mark.parametrize(
        "category",
        [
            "CATERING_SVC", "consulting fees", "travel", "miscellaneous", "office supplies and lunch",
            "OFFICE SUPPLIES!", "office/supplies", "office.supplies", "",
            "\u03bfffice supplies",           # Greek omicron
            "\uff2fffice supplies",           # full-width O
            "office\u200bsupplies",           # zero-width space
            "office\u00a0supplies",           # no-break space
            "x" * 10000,
            None, 123, ["office supplies"],
        ],
        ids=lambda v: repr(v)[:24],
    )
    def test_unknown_category_fails_closed(self, category):
        res, diag = self._check(category)
        assert res["verified"] is False
        assert res["eligible_itc"] == "0"
        assert res["audit_trace"]["outcome"] == "UNKNOWN_CATEGORY"
        assert diag.status is UNVERIFIABLE
        assert diag.proof_ref is None

    def test_unknown_category_trace_names_its_own_rule(self):
        res, diag = self._check("consulting fees")
        assert res["audit_trace"]["rule_id"] == "ITC_UNKNOWN_CATEGORY"
        assert diag.constraint_id == "ITC_UNKNOWN_CATEGORY"

    @pytest.mark.parametrize("amount, tax_paid", [("pending", "180"), ("1000", "NaN"), (None, None)])
    def test_unknown_category_with_malformed_amounts_is_still_unverifiable(self, amount, tax_paid):
        res, diag = self._check("consulting fees", amount, tax_paid)
        assert res["audit_trace"]["outcome"] == "UNKNOWN_CATEGORY"
        assert diag.status is UNVERIFIABLE

    @pytest.mark.parametrize(
        "category, rule_id, outcome",
        [("restaurants", "ITC_BLOCKED_17_5", "BLOCKED"), ("advertisement", "ITC_ELIGIBLE", "ALLOWED"),
         ("advertisements", "ITC_ELIGIBLE", "ALLOWED")],
    )
    def test_added_aliases(self, category, rule_id, outcome):
        trace = self._check(category)[0]["audit_trace"]
        assert (trace["rule_id"], trace["outcome"]) == (rule_id, outcome)

    def test_personal_heuristic_still_blocks_unrecognised_text(self):
        res, diag = self._check("personal expense")
        assert res["audit_trace"]["outcome"] == "BLOCKED"
        assert diag.status is BLOCKED

    def test_no_default_allow_flag_remains(self):
        res, _ = self._check("office supplies")
        assert "unverified_category" not in res
        assert res["audit_trace"]["inputs"]["category_match"] == "eligible_category"

    @pytest.mark.parametrize(
        "category, allowed",
        [("CATERING_SERVICES", False), ("consulting fees", False), ("office_supplies", True)],
    )
    def test_preflight_expense_claim(self, category, allowed):
        report = TaxPreFlight().audit_transaction(
            {"action": "expense_claim", "expense_category": category, "amount": "1000", "tax_paid": "180"}
        )
        assert report["allowed"] is allowed


# ---------------------------------------------------------------------------
# Negative amounts: ITC and Form 1099 (#66 item 5)
# ---------------------------------------------------------------------------

from decimal import Decimal  # noqa: E402

from qwed_tax.jurisdictions.us.form1099_guard import Form1099Guard  # noqa: E402
from qwed_tax.models import ContractorPayment, PaymentType  # noqa: E402


class TestITCNegativeAmounts:
    def setup_method(self):
        self.guard = InputCreditGuard()

    @pytest.mark.parametrize("category", ["gift to employee", "office supplies", "catering"])
    @pytest.mark.parametrize("amount, tax_paid", [("-100000", "18000"), ("-0.01", "180"), ("1000", "-180"), ("-1000", "-180")])
    def test_negative_amount_or_tax_paid_fails_closed(self, category, amount, tax_paid):
        # On main, a -100000 gift landed in the "<= 50,000" branch and
        # certified the full 18000 as eligible ITC.
        res = self.guard.verify_itc_eligibility(category, amount, tax_paid)
        assert res["verified"] is False
        assert res["eligible_itc"] == "0"
        assert InputCreditGuard.to_diagnostic(res).status is BLOCKED

    @pytest.mark.parametrize(
        "amount, tax_paid, field, outcome",
        [
            # cubic P1 / CodeAnt: these must not be expanded in fixed-point.
            ("-1E-1000000000", "1", "amount", "NEGATIVE_AMOUNT"),
            ("-1E-999999999", "1", "amount", "NEGATIVE_AMOUNT"),
            ("1000", "-1E-999999999", "tax_paid", "NEGATIVE_AMOUNT"),
            ("-1E+999999999", "1", "amount", "NEGATIVE_AMOUNT"),
            # positive values outside the exact range reached decimal_text in
            # the gift and eligible branches
            ("1E-999999999", "1", "amount", "OUT_OF_RANGE"),
            ("1000", "1E+999999999", "tax_paid", "OUT_OF_RANGE"),
            ("1E+1000", "1", "amount", "OUT_OF_RANGE"),
            ("0." + "0" * 1000 + "1", "1", "amount", "OUT_OF_RANGE"),
        ],
        ids=lambda v: v[:16] if isinstance(v, str) else repr(v),
    )
    @pytest.mark.parametrize("category", ["gift to employee", "office supplies"])
    def test_extreme_values_fail_closed_with_compact_evidence(self, category, amount, tax_paid, field, outcome):
        res = self.guard.verify_itc_eligibility(category, amount, tax_paid)
        assert res["verified"] is False
        assert res["eligible_itc"] == "0"
        trace = res["audit_trace"]
        assert trace["rule_id"] == "ITC_INVALID_AMOUNT"
        assert trace["outcome"] == outcome
        assert trace["inputs"]["field"] == field
        assert len(trace["inputs"]["value"]) < 32
        assert InputCreditGuard.to_diagnostic(res).status is BLOCKED

    @pytest.mark.parametrize(
        "amount",
        ["0E-1001", "-0E-1001", "1." + "0" * 1001, "0." + "0" * 1000 + "1", "1E+1000", "1E-999999999"],
        ids=lambda v: v[:16],
    )
    def test_out_of_range_evidence_reproduces_the_rejection(self, amount):
        # Devin: decimal_evidence recorded "0E-1001" as "0", which is in range,
        # so replaying the trace did not reproduce the rejection.
        from qwed_tax.numeric import within_exact_range

        res = self.guard.verify_itc_eligibility("office supplies", amount, "1")
        trace = res["audit_trace"]
        assert trace["outcome"] == "OUT_OF_RANGE"
        recorded = Decimal(trace["inputs"]["value"])
        assert recorded.as_tuple() == Decimal(amount).as_tuple()
        assert not within_exact_range(recorded)
        replay = self.guard.verify_itc_eligibility("office supplies", trace["inputs"]["value"], "1")
        assert replay["audit_trace"]["outcome"] == "OUT_OF_RANGE"

    @pytest.mark.parametrize("amount, tax_paid", [("abc", "1"), ("1", "NaN"), (True, "1"), ("1", None)])
    def test_malformed_amounts_keep_a_fixed_reason(self, amount, tax_paid):
        res = self.guard.verify_itc_eligibility("office supplies", amount, tax_paid)
        assert res["verified"] is False
        assert res["eligible_itc"] == "0"
        assert res["reason"].split(" ")[0] in ("amount", "tax_paid")

    @pytest.mark.parametrize(
        "amount, tax_paid", [("9" * 1000, "1"), ("0." + "0" * 999 + "1", "0")], ids=["1000 nines", "1E-1000"]
    )
    def test_values_at_the_range_bound_are_still_checked(self, amount, tax_paid):
        # Just inside the exact range: classified normally, not refused. The
        # tax paid stays within 40% of the amount (#76).
        res = self.guard.verify_itc_eligibility("office supplies", amount, tax_paid)
        assert res["verified"] is True

    @pytest.mark.parametrize(
        "category, rule_id",
        [("catering", "ITC_BLOCKED_17_5"), ("food and beverage", "ITC_BLOCKED_17_5"),
         ("personal expense", "ITC_PERSONAL_CONSUMPTION"), ("personal consumption", "ITC_PERSONAL_CONSUMPTION")],
    )
    @pytest.mark.parametrize("amount", ["-5", "abc", "1E-999999999", "0E-1001"], ids=lambda v: v[:12])
    def test_blocked_category_trace_cites_the_statute_even_with_a_bad_amount(self, category, rule_id, amount):
        # cubic: a 17(5) or personal-consumption block needs no amounts, so it
        # is decided first and its trace cites the statute.
        res = self.guard.verify_itc_eligibility(category, amount, "1")
        assert res["verified"] is False
        assert res["eligible_itc"] == "0"
        assert res["audit_trace"]["rule_id"] == rule_id
        assert InputCreditGuard.to_diagnostic(res).status is BLOCKED

    def test_negative_check_names_the_field(self):
        assert "tax_paid" in self.guard.verify_itc_eligibility("office supplies", "1000", "-1")["reason"]
        assert "amount" in self.guard.verify_itc_eligibility("office supplies", "-1", "1")["reason"]

    @pytest.mark.parametrize("amount, tax_paid", [("0", "0"), ("-0", "0"), ("50000", "9000")])
    def test_zero_and_boundary_amounts_still_work(self, amount, tax_paid):
        assert self.guard.verify_itc_eligibility("gift to employee", amount, tax_paid)["verified"] is True

    def test_preflight_blocks_negative_expense(self):
        report = TaxPreFlight().audit_transaction(
            {"action": "expense_claim", "expense_category": "gift to employee", "amount": "-100000", "tax_paid": "18000"}
        )
        assert report["allowed"] is False


class TestForm1099NegativeAmounts:
    def _payment(self, amount, ptype=PaymentType.NON_EMPLOYEE_COMPENSATION):
        return ContractorPayment(contractor_id="C1", payment_type=ptype, amount=Decimal(amount), calendar_year=2025)

    @pytest.mark.parametrize("amount", ["-700", "-0.01", "-600"])
    def test_negative_amount_is_unverifiable(self, amount):
        # On main, -700 NEC gave a confident filing_required=False.
        res = Form1099Guard().verify_filing_requirement(self._payment(amount))
        assert res["filing_required"] == "UNVERIFIABLE"
        # cubic: the reason names the received value.
        assert f"(got {amount})" in res["reason"]

    @pytest.mark.parametrize("amount, type_name", [(700.0, "float"), (700, "int"), ("700", "str"), (None, "NoneType")])
    def test_non_decimal_amount_names_the_type(self, amount, type_name):
        # ContractorPayment does not validate assignment, so a non-Decimal
        # set after construction reaches the guard.
        payment = self._payment("700")
        payment.amount = amount
        res = Form1099Guard().verify_filing_requirement(payment)
        assert res["filing_required"] == "UNVERIFIABLE"
        assert f"must be a Decimal (got {type_name})" in res["reason"]

    def test_long_negative_amount_is_cut_short_in_the_reason(self):
        res = Form1099Guard().verify_filing_requirement(self._payment("-" + "9" * 5000))
        assert res["filing_required"] == "UNVERIFIABLE"
        assert len(res["reason"]) < 200

    @pytest.mark.parametrize("amount", ["NaN", "Infinity", "-Infinity"])
    def test_non_finite_amount_is_unverifiable(self, amount):
        payment = ContractorPayment.model_construct(
            contractor_id="C1", payment_type=PaymentType.NON_EMPLOYEE_COMPENSATION,
            amount=Decimal(amount), calendar_year=2025,
        )
        assert Form1099Guard().verify_filing_requirement(payment)["filing_required"] == "UNVERIFIABLE"

    @pytest.mark.parametrize("amount, required", [("0", False), ("-0", False), ("599.99", False), ("600", True), ("700", True)])
    def test_non_negative_amounts_unchanged(self, amount, required):
        assert Form1099Guard().verify_filing_requirement(self._payment(amount))["filing_required"] is required
