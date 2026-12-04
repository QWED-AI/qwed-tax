"""TaxPreFlight's composite TaxDiagnosticResult, and the NexusGuard and
RelatedPartyGuard converters it needs (#60).

audit_transaction() returned a raw report dict, so the top-level API never
touched the diagnostic layer: no status, no proof_ref, no authority bit.
The verdict is now one composite TaxDiagnosticResult, and the report dict is
a view of it.
"""

import copy
import json

import pytest

from qwed_tax import NexusGuard, RelatedPartyGuard, TaxPreFlight, resolve_proof_ref
from qwed_tax.diagnostics import (
    TaxDiagnosticResult,
    TaxDiagnosticStatus,
    compute_proof_ref,
)

VERIFIED = TaxDiagnosticStatus.VERIFIED
UNVERIFIABLE = TaxDiagnosticStatus.UNVERIFIABLE
BLOCKED = TaxDiagnosticStatus.BLOCKED

INVOICE = {
    "action": "pay_invoice", "service_type": "PROFESSIONAL_FEES", "amount": "50000",
    "ytd_payment": "60000", "claimed_deduction": "5000",
}
NEXUS = {
    "action": "economic_nexus", "state": "CA",
    "sales_data": {"amount": "600000", "transactions": 0}, "claimed_collects_tax": True,
}
SETOFF = {"loss_head": "f&o", "offset_head": "capital_gains", "loss_amount": "5000"}
GAINS = {"asset_type": "equity", "dates": {"buy": "2023-01-01", "sell": "2025-01-15"}, "claimed_rate": "12.5%"}
LOAN = {
    "action": "corporate_action", "lender_type": "COMPANY", "borrower_role": "employee",
    "interest_rate": "10", "market_rate": "8",
}


def _diagnose(intent):
    return TaxPreFlight().audit_transaction_diagnostic(copy.deepcopy(intent))


def _trade(**fields):
    return {"action": "trade_tax", **fields}


class _ClaimsDict:
    """Not a dict, but claims to be one through __class__."""

    @property
    def __class__(self):
        return dict

    def __repr__(self):
        return "_ClaimsDict()"


class _ClaimsText:
    """Not text, but claims to be through __class__."""

    @property
    def __class__(self):
        return str

    def __repr__(self):
        return "_ClaimsText()"


class _SlyText(str):
    """Text whose own methods lie about it."""

    def __iter__(self):
        return iter(())

    def strip(self, *args):
        return "EMPLOYEE"

    def upper(self):
        return "EMPLOYEE"

    def lower(self):
        return "zz"


class TestCompositeVerifiedResult:
    def test_admitted_intent_is_verified_with_a_resolving_proof(self):
        result = _diagnose(INVOICE)
        assert result.status is VERIFIED
        assert result.is_authoritative
        assert resolve_proof_ref(result)
        assert resolve_proof_ref(json.loads(json.dumps(result.to_dict())))

    def test_trace_binds_each_check_and_what_did_not_run(self):
        result = _diagnose(INVOICE)
        inputs = result.audit_trace["inputs"]
        assert result.audit_trace["rule_id"] == "PREFLIGHT_COMPOSITE"
        assert result.audit_trace["outcome"] == "ALLOWED"
        assert inputs["action"] == "pay_invoice"
        assert inputs["checks_not_run"] == ["itc_eligibility", "gst_split", "rcm_applicability"]
        [check] = inputs["checks"]
        assert check["name"] == "invoice_tds"
        # Each check's own proof resolves from the composite trace alone,
        # and is the one its diagnostic in developer_fields carries.
        assert compute_proof_ref(check["audit_trace"]) == check["proof_ref"]
        assert result.developer_fields["checks"]["invoice_tds"]["proof_ref"] == check["proof_ref"]

    def test_two_checks_are_both_bound(self):
        result = _diagnose(_trade(**SETOFF, **GAINS))
        assert result.status is VERIFIED
        names = [check["name"] for check in result.audit_trace["inputs"]["checks"]]
        assert names == ["trader_setoff", "capital_gains"]
        assert result.audit_trace["inputs"]["checks_not_run"] == []

    @pytest.mark.parametrize("edit", ["checks_not_run", "check_proof_ref", "check_trace", "action"])
    def test_an_edited_trace_no_longer_resolves(self, edit):
        data = _diagnose(INVOICE).to_dict()
        inputs = data["developer_fields"]["audit_trace"]["inputs"]
        if edit == "checks_not_run":
            inputs["checks_not_run"] = []
        elif edit == "check_proof_ref":
            inputs["checks"][0]["proof_ref"] = "sha256:" + "0" * 64
        elif edit == "check_trace":
            inputs["checks"][0]["audit_trace"]["inputs"]["claimed_deduction"] = "1"
        else:
            inputs["action"] = "hire"
        assert resolve_proof_ref(data) is False

    def test_report_is_a_view_of_the_composite(self):
        result = _diagnose(INVOICE)
        report = TaxPreFlight().audit_transaction(copy.deepcopy(INVOICE))
        assert report == TaxPreFlight.report_view(result)
        assert report == {
            "allowed": True,
            "action": "pay_invoice",
            "blocks": [],
            "checks_run": ["invoice_tds"],
            "checks_not_run": ["itc_eligibility", "gst_split", "rcm_applicability"],
            "advisories": ["TDS Required: Deduct 5000.00 from payment."],
            "status": "VERIFIED",
            "proof_ref": result.proof_ref,
            "is_authoritative": True,
        }

    def test_developer_fields_carry_the_report_and_each_diagnostic(self):
        fields = _diagnose(INVOICE).developer_fields
        assert fields["constraint_id"] == "PREFLIGHT_COMPOSITE"
        assert fields["checks_run"] == ["invoice_tds"]
        assert fields["blocks"] == []
        assert fields["advisories"] == ["TDS Required: Deduct 5000.00 from payment."]
        assert fields["checks"]["invoice_tds"]["status"] == "VERIFIED"
        assert fields["checks"]["invoice_tds"]["is_authoritative"] is True

    def test_agent_message_names_no_rule_or_statute(self):
        for intent in (INVOICE, {**INVOICE, "claimed_deduction": "1"}, {"action": "nope"}):
            message = _diagnose(intent).agent_message
            assert "TDS" not in message
            assert "Section" not in message
            assert "194" not in message


class TestCompositeRefusals:
    def test_issue_example_is_blocked_without_a_proof(self):
        # The intent from #60: no claimed deduction.
        intent = {"action": "pay_invoice", "service_type": "PROFESSIONAL_FEES", "amount": "100000", "ytd_payment": "0"}
        result = _diagnose(intent)
        report = TaxPreFlight.report_view(result)
        assert result.status is BLOCKED
        assert result.proof_ref is None
        assert report["allowed"] is False
        assert report["status"] == "BLOCKED"
        assert report["is_authoritative"] is False
        assert "claimed_deduction" in report["blocks"][0]

    def test_refuted_claim_is_blocked(self):
        result = _diagnose({**INVOICE, "claimed_deduction": "1"})
        assert result.status is BLOCKED
        assert result.developer_fields["checks"]["invoice_tds"]["status"] == "BLOCKED"
        assert "advisories" not in TaxPreFlight.report_view(result)

    @pytest.mark.parametrize("intent", [
        None, {}, [], "pay_invoice", _ClaimsDict(), {"action": "nope"}, {"action": _ClaimsText()},
        {"action": "pay_invoice"}, {"action": "trade_tax"},
        {"action": "corporate_action", "investment_round": "series_a"},
    ], ids=repr)
    def test_intent_that_runs_no_check_is_blocked(self, intent):
        result = _diagnose(intent)
        assert result.status is BLOCKED
        assert result.proof_ref is None
        assert result.developer_fields["checks"] == {}
        assert result.developer_fields["checks_run"] == []
        assert TaxPreFlight.report_view(result)["allowed"] is False

    def test_worst_of_unverifiable_and_verified_is_unverifiable(self):
        result = _diagnose(_trade(**{**SETOFF, "loss_head": "lottery"}, **GAINS))
        checks = result.developer_fields["checks"]
        assert checks["trader_setoff"]["status"] == "UNVERIFIABLE"
        assert checks["capital_gains"]["status"] == "VERIFIED"
        assert result.status is UNVERIFIABLE
        assert result.proof_ref is None

    def test_worst_of_unverifiable_and_blocked_is_blocked(self):
        result = _diagnose(_trade(**{**SETOFF, "loss_head": "lottery"}, **{**GAINS, "claimed_rate": "20%"}))
        checks = result.developer_fields["checks"]
        assert checks["trader_setoff"]["status"] == "UNVERIFIABLE"
        assert checks["capital_gains"]["status"] == "BLOCKED"
        assert result.status is BLOCKED

    def test_valuation_handler_refuses_an_unsupported_round_itself(self):
        # The intent path blocks such a round before any check runs; the
        # handler still refuses it on its own.
        report = {"allowed": True, "blocks": []}
        diagnostic = TaxPreFlight()._check_startup_valuation({"investment_round": "series_a"}, report)
        assert diagnostic.status is BLOCKED
        assert report["allowed"] is False
        assert report["blocks"][0].startswith('investment_round must be exactly "convertible_note"')

    def test_capital_gains_term_that_cannot_be_determined_is_blocked(self):
        result = _diagnose(_trade(**{**GAINS, "dates": {"buy": "2023-13-01", "sell": "2025-01-15"}}))
        assert result.status is BLOCKED
        check = result.developer_fields["checks"]["capital_gains"]
        assert check["developer_fields"]["constraint_id"] == "PREFLIGHT_CHECK_REFUSED"
        assert result.developer_fields["blocks"][0].startswith("Capital gains classification failed:")


class TestAdmissionNeedsAProof:
    """A check is admitted only when its guard's to_diagnostic() gives a
    VERIFIED result whose proof resolves, not on verified=True alone."""

    def test_verified_flag_without_a_trace_is_blocked(self):
        preflight = TaxPreFlight()
        # The pre-#60 result shape: verified=True and nothing to prove it.
        preflight.nexus.check_nexus_liability = lambda *a, **k: {
            "verified": True, "has_nexus": True, "claimed_collects_tax": True, "error": None,
        }
        report = preflight.audit_transaction(copy.deepcopy(NEXUS))
        assert report["allowed"] is False
        assert report["blocks"] == ["Economic nexus was not verified against a claim with a proof."]
        assert report["status"] == "BLOCKED"

    def test_result_that_cannot_be_converted_is_blocked(self):
        preflight = TaxPreFlight()
        preflight.classifier.verify_classification_claim = lambda *a, **k: {"verified": True}
        report = preflight.audit_transaction({
            "action": "hire", "worker_type": "W2",
            "worker_facts": {"provides_tools": True, "reimburses_expenses": True, "indefinite_relationship": True},
        })
        assert report["allowed"] is False
        assert report["blocks"] == ["Worker classification was not verified: no proof could be bound to the result."]

    def test_refused_result_never_keeps_a_verified_diagnostic(self):
        verified = _diagnose(INVOICE).developer_fields["checks"]["invoice_tds"]
        diagnostic, refusal = TaxPreFlight._admission(
            {"verified": False, "error": "no"}, lambda _: TaxDiagnosticResult.from_dict(verified), "Check"
        )
        assert refusal == "no"
        assert diagnostic.status is BLOCKED

    def test_refusal_without_error_text_names_the_check(self):
        blocked = TaxDiagnosticResult.blocked("x")
        _, refusal = TaxPreFlight._admission({"verified": False}, lambda _: blocked, "Check")
        assert refusal == "Check was not verified."

    def test_recorded_block_refuses_even_verified_checks(self):
        preflight = TaxPreFlight()
        report, diagnostics = preflight._run(copy.deepcopy(INVOICE))
        report["blocks"].append("refused elsewhere")
        assert preflight._composite(report, diagnostics).status is BLOCKED


class TestReportMatchesTheComposite:
    @pytest.mark.parametrize("intent", [
        INVOICE, {**INVOICE, "claimed_deduction": "1"}, NEXUS, {**NEXUS, "claimed_collects_tax": False},
        {**NEXUS, "state": "ZZ"}, LOAN, {**LOAN, "borrower_role": "director"}, {**LOAN, "interest_rate": "5"},
        _trade(**SETOFF), _trade(**GAINS), {"action": "hire"}, {},
    ], ids=repr)
    def test_allowed_is_the_authority_bit(self, intent):
        result = _diagnose(intent)
        report = TaxPreFlight().audit_transaction(copy.deepcopy(intent))
        assert report["allowed"] is result.is_authoritative
        assert report["allowed"] is (result.status is VERIFIED)
        assert report == TaxPreFlight.report_view(result)

    def test_view_of_a_hand_built_result_reads_missing_fields_as_empty(self):
        result = TaxDiagnosticResult.blocked("x", {"blocks": None, "checks_run": "abc", "advisories": ()})
        assert TaxPreFlight.report_view(result) == {
            "allowed": False, "action": None, "blocks": [], "checks_run": [], "checks_not_run": [],
            "status": "BLOCKED", "proof_ref": None, "is_authoritative": False,
        }

    def test_text_subclass_action_is_read_as_its_plain_text(self):
        # Its own strip() and lower() lie; the plain text is the action.
        assert _diagnose({**INVOICE, "action": _SlyText("pay_invoice")}).status is VERIFIED


class TestNexusGuardDiagnostic:
    @pytest.mark.parametrize("args, claim, outcome, status", [
        (("CA", "600000", 0), True, "NEXUS_COLLECTS", VERIFIED),
        (("NY", "1", 150), True, "NEXUS_COLLECTS", VERIFIED),
        (("CA", "100", 0), False, "NO_NEXUS", VERIFIED),
        (("CA", "600000", 0), False, "NEXUS_NOT_COLLECTED", BLOCKED),
        (("CA", "100", 0), True, "COLLECTS_WITHOUT_NEXUS", BLOCKED),
        (("CA", "100", 0), None, "COMPUTED_ONLY", UNVERIFIABLE),
        (("CA", "100", 0), 1, "INVALID_CLAIM", BLOCKED),
        (("ZZ", "100", 0), True, "UNKNOWN_STATE", UNVERIFIABLE),
        ((7, "100", 0), True, "INVALID_INPUT", BLOCKED),
        (("CA", "-1", 0), True, "INVALID_INPUT", BLOCKED),
        (("CA", "1e5000", 0), True, "INVALID_INPUT", BLOCKED),
        (("CA", "1", "3"), True, "INVALID_INPUT", BLOCKED),
        (("CA", "1", True), True, "INVALID_INPUT", BLOCKED),
        (("CA", "1", 10**1000), True, "INVALID_INPUT", BLOCKED),
        (("CA", "1", -1), True, "INVALID_INPUT", BLOCKED),
        (("CA", "1", -0.5), True, "INVALID_INPUT", BLOCKED),
        (("CA", "1", 2.5), True, "INVALID_INPUT", BLOCKED),
        (("CA", "1", float("inf")), True, "INVALID_INPUT", BLOCKED),
    ], ids=repr)
    def test_each_outcome_converts(self, args, claim, outcome, status):
        result = NexusGuard().check_nexus_liability(*args, claimed_collects_tax=claim)
        assert result["audit_trace"]["outcome"] == outcome
        diagnostic = NexusGuard.to_diagnostic(result)
        assert diagnostic.status is status
        assert diagnostic.is_authoritative is (status is VERIFIED)

    @pytest.mark.parametrize("state", [
        "\u0421\u0410",  # Cyrillic look-alikes of "CA"
        "C\u200bA", "\uff23\uff21", " CA", "CA\n", "C A", "C_A", "CAL", "C", "", "CA\ud800",
    ], ids=repr)
    def test_state_variants_have_no_threshold(self, state):
        result = NexusGuard().check_nexus_liability(state, "600000", 0, claimed_collects_tax=True)
        assert result["audit_trace"]["outcome"] == "UNKNOWN_STATE"
        assert NexusGuard.to_diagnostic(result).status is UNVERIFIABLE

    @pytest.mark.parametrize("claim", [0, 1, "true", "True", "", [], None.__class__], ids=repr)
    def test_claim_that_is_not_a_bool_is_never_verified(self, claim):
        result = NexusGuard().check_nexus_liability("CA", "600000", 0, claimed_collects_tax=claim)
        assert NexusGuard.to_diagnostic(result).status is BLOCKED

    def test_count_bound(self):
        guard = NexusGuard()
        under = guard.check_nexus_liability("NY", "1", 10**1000 - 1, claimed_collects_tax=True)
        assert NexusGuard.to_diagnostic(under).is_authoritative
        over = guard.check_nexus_liability("NY", "1", 10**1000, claimed_collects_tax=True)
        assert over["error"] == "transaction_count is outside the supported numeric range."

    def test_count_at_the_threshold_crosses_it(self):
        guard = NexusGuard()
        assert guard.check_nexus_liability("NY", "1", 99, claimed_collects_tax=False)["verified"] is True
        assert guard.check_nexus_liability("NY", "1", 100, claimed_collects_tax=True)["verified"] is True

    def test_count_too_large_for_a_json_number_is_recorded_as_text(self):
        result = NexusGuard().check_nexus_liability("NY", "1", 2**53 + 1, claimed_collects_tax=True)
        assert result["audit_trace"]["inputs"]["transaction_count"] == "9007199254740993"
        assert NexusGuard.to_diagnostic(result).is_authoritative

    def test_integral_float_count_is_a_count(self):
        result = NexusGuard().check_nexus_liability("NY", "1", 100.0, claimed_collects_tax=True)
        assert result["audit_trace"]["inputs"]["transaction_count"] == "100"
        assert NexusGuard.to_diagnostic(result).status is VERIFIED

    def test_number_subclasses_are_read_as_their_plain_values(self):
        class Count(int):
            def __ge__(self, other):
                return False

        class Floating(float):
            def is_integer(self):
                return True

        guard = NexusGuard()
        assert guard.check_nexus_liability("NY", "1", Count(150), claimed_collects_tax=True)["verified"] is True
        result = guard.check_nexus_liability("NY", "1", Floating(2.5), claimed_collects_tax=True)
        assert result["error"] == "transaction_count must be a whole number."

    def test_state_subclass_is_read_as_its_plain_text(self):
        class State(str):
            def upper(self):
                return "ZZ"

        plain = NexusGuard.to_diagnostic(NexusGuard().check_nexus_liability("CA", "600000", 0, claimed_collects_tax=True))
        sly = NexusGuard.to_diagnostic(NexusGuard().check_nexus_liability(State("CA"), "600000", 0, claimed_collects_tax=True))
        assert sly.proof_ref == plain.proof_ref

    @pytest.mark.parametrize("edit, error", [
        (lambda r: r.pop("audit_trace"), "Audit trace is missing or names another rule."),
        (lambda r: r["audit_trace"].update(rule_id="TDS_194J"), "Audit trace is missing or names another rule."),
        (lambda r: r["audit_trace"]["inputs"].update(claimed_collects_tax=False),
         "Claimed tax collection does not match the computed nexus."),
        (lambda r: r["audit_trace"]["inputs"].update(has_nexus=1),
         "Claimed tax collection does not match the computed nexus."),
        (lambda r: r["audit_trace"].update(outcome="NO_NEXUS"),
         "Audit trace outcome is not one a verified nexus claim can have."),
        (lambda r: r.update(has_nexus=False), "Result does not match its audit trace."),
        (lambda r: r.update(claimed_collects_tax=False), "Result does not match its audit trace."),
    ], ids=["no-trace", "other-rule", "claim", "has-nexus-type", "outcome", "result-nexus", "result-claim"])
    def test_hand_edited_verified_result_is_blocked(self, edit, error):
        result = NexusGuard().check_nexus_liability("CA", "600000", 0, claimed_collects_tax=True)
        edit(result)
        diagnostic = NexusGuard.to_diagnostic(result)
        assert diagnostic.status is BLOCKED
        assert diagnostic.developer_fields["error"] == error

    def test_claim_that_only_looks_boolean_is_invalid(self):
        class Claims:
            @property
            def __class__(self):
                return bool

        result = NexusGuard().check_nexus_liability("CA", "600000", 0, claimed_collects_tax=Claims())
        assert result["audit_trace"]["outcome"] == "INVALID_CLAIM"


class TestRelatedPartyGuardDiagnostic:
    @pytest.mark.parametrize("args, outcome, status", [
        (("COMPANY", "employee", "10", "8"), "LOAN_COMPLIANT", VERIFIED),
        (("COMPANY", "third party", "8", "8"), "LOAN_COMPLIANT", VERIFIED),
        (("COMPANY", "director", "10", "8"), "SECTION_185_VIOLATION", BLOCKED),
        (("COMPANY", "subsidiary", "10", "8"), "UNKNOWN_BORROWER_ROLE", UNVERIFIABLE),
        (("COMPANY", None, "10", "8"), "UNKNOWN_BORROWER_ROLE", UNVERIFIABLE),
        (("COMPANY", "employee", "ten", "8"), "INVALID_RATE_INPUT", BLOCKED),
        (("COMPANY", "employee", "10", "1e5000"), "INVALID_RATE_INPUT", BLOCKED),
        (("COMPANY", "employee", "5", "8"), "SECTION_186_VIOLATION", BLOCKED),
    ], ids=repr)
    def test_each_outcome_converts(self, args, outcome, status):
        result = RelatedPartyGuard().verify_loan_compliance(*args)
        assert result["audit_trace"]["outcome"] == outcome
        assert result["risk" if outcome != "LOAN_COMPLIANT" else "borrower_role"]
        diagnostic = RelatedPartyGuard.to_diagnostic(result)
        assert diagnostic.status is status
        assert diagnostic.is_authoritative is (status is VERIFIED)

    def test_role_hiding_a_director_from_its_own_methods_is_refused(self):
        # Its iterator hid "director" from the Section 185 scan and its
        # strip()/upper() said EMPLOYEE, so it was verified as compliant.
        result = RelatedPartyGuard().verify_loan_compliance("COMPANY", _SlyText("director"), "10", "8")
        assert result["verified"] is False
        assert result["risk"] == "SECTION_185_VIOLATION"

    def test_role_subclass_gives_the_proof_of_its_plain_text(self):
        guard = RelatedPartyGuard()
        plain = RelatedPartyGuard.to_diagnostic(guard.verify_loan_compliance("COMPANY", "director", "10", "8"))
        assert plain.status is BLOCKED

        class Role(str):
            def __iter__(self):
                return iter(())

        sly = RelatedPartyGuard.to_diagnostic(guard.verify_loan_compliance("COMPANY", Role("employee"), "10", "8"))
        assert sly.proof_ref == RelatedPartyGuard.to_diagnostic(
            guard.verify_loan_compliance("COMPANY", "employee", "10", "8")
        ).proof_ref

    @pytest.mark.parametrize("lender", [_ClaimsText(), 7, _SlyText("bank")], ids=repr)
    def test_lender_that_is_not_plain_text_never_raises(self, lender):
        assert RelatedPartyGuard().verify_loan_compliance(lender, "director", "10", "8")["verified"] is False
        assert RelatedPartyGuard().verify_loan_compliance(lender, "employee", "10", "8")["verified"] is True

    def test_role_that_only_claims_to_be_text_is_unknown(self):
        result = RelatedPartyGuard().verify_loan_compliance("COMPANY", _ClaimsText(), "10", "8")
        assert result["risk"] == "UNKNOWN_BORROWER_ROLE"

    @pytest.mark.parametrize("edit, error", [
        (lambda r: r.pop("audit_trace"), "Audit trace is missing or names another rule."),
        (lambda r: r["audit_trace"].update(outcome="SECTION_186_VIOLATION"),
         "Audit trace outcome is not one a compliant loan can have."),
        (lambda r: r["audit_trace"]["inputs"].update(borrower_role="DIRECTOR"),
         "Borrower role is not one the guard can treat as outside Section 185."),
        (lambda r: r.update(borrower_role="THIRD_PARTY"),
         "Borrower role is not one the guard can treat as outside Section 185."),
        (lambda r: r["audit_trace"]["inputs"].update(interest_rate=10), "Audit trace rates are not valid rates."),
        (lambda r: r["audit_trace"]["inputs"].update(market_rate="eight"), "Audit trace rates are not valid rates."),
        (lambda r: r["audit_trace"]["inputs"].update(interest_rate="5"), "Interest rate is below the market rate."),
    ], ids=["no-trace", "outcome", "trace-role", "result-role", "rate-type", "rate-text", "rate-low"])
    def test_hand_edited_verified_result_is_blocked(self, edit, error):
        result = RelatedPartyGuard().verify_loan_compliance("COMPANY", "employee", "10", "8")
        edit(result)
        diagnostic = RelatedPartyGuard.to_diagnostic(result)
        assert diagnostic.status is BLOCKED
        assert diagnostic.developer_fields["error"] == error

    def test_preflight_loan_check_is_bound(self):
        result = _diagnose(LOAN)
        assert result.status is VERIFIED
        [check] = result.audit_trace["inputs"]["checks"]
        assert check["audit_trace"]["inputs"] == {
            "borrower_role": "EMPLOYEE", "interest_rate": "10", "market_rate": "8",
        }
