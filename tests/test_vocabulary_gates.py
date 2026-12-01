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
