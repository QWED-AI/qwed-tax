"""TaxPreFlight's composite TaxDiagnosticResult, and the NexusGuard and
RelatedPartyGuard converters it needs (#60).

audit_transaction() returned a raw report dict, so the top-level API never
touched the diagnostic layer: no status, no proof_ref, no authority bit.
The verdict is now one composite TaxDiagnosticResult, and the report dict is
a view of it.
"""

import copy
import json
import sys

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


_NOT_ITS_INPUTS = "Audit trace is not the one its inputs give."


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

    def test_worker_facts_are_bound(self):
        # Devin, CodeAnt on #105: the classification trace recorded only the
        # claim and the result, not the facts it was derived from.
        intent = {"action": "hire", "worker_type": "1099",
                  "worker_facts": {"provides_tools": False, "reimburses_expenses": False,
                                   "indefinite_relationship": False}}
        [check] = _diagnose(intent).audit_trace["inputs"]["checks"]
        assert check["audit_trace"]["inputs"]["facts"] == {
            "provides_tools": False, "reimburses_expenses": False, "indefinite_relationship": False,
        }

    def test_capital_gains_dates_are_bound(self):
        # Devin, CodeAnt on #105: verify_tax_rate() sees only the term, so
        # two holding periods with the same term gave the same proof.
        one = _diagnose(_trade(**GAINS))
        other = _diagnose(_trade(**{**GAINS, "dates": {"buy": "2022-01-01", "sell": "2025-01-15"}}))
        assert one.status is VERIFIED
        assert other.status is VERIFIED
        assert one.proof_ref != other.proof_ref
        [check] = one.audit_trace["inputs"]["checks"]
        assert check["facts"] == {
            "asset_type": "equity", "purchase_date": "2023-01-01", "sale_date": "2025-01-15", "term": "LTCG",
        }

    def test_bound_dates_are_the_ones_the_term_came_from(self):
        # Devin, cubic, CodeRabbit on #105: the dates were read again to bind
        # them, so a mapping returning other dates on a later read put a
        # holding period in the proof that the term did not come from.
        class Shifting(dict):
            def __init__(self):
                super().__init__(buy="2023-01-01", sell="2025-01-15")
                self.buys = iter(["2023-01-01", "2023-01-01", "2024-12-25"])

            def __getitem__(self, key):
                return next(self.buys) if key == "buy" else dict.__getitem__(self, key)

        # The handler itself reads each date once.
        report = {"allowed": True, "blocks": []}
        TaxPreFlight()._check_capital_gains(_trade(**{**GAINS, "dates": Shifting()}), report)
        assert report["bound_facts"]["capital_gains"] == {
            "asset_type": "equity", "purchase_date": "2023-01-01", "sale_date": "2025-01-15", "term": "LTCG",
        }

        # cubic on #109: the audit copies the stored dates, so the
        # subclass's __getitem__ is never asked.
        dates = Shifting()
        result = TaxPreFlight().audit_transaction_diagnostic(_trade(**{**GAINS, "dates": dates}))
        assert next(dates.buys) == "2023-01-01"
        [check] = result.audit_trace["inputs"]["checks"]
        assert check["facts"] == {
            "asset_type": "equity", "purchase_date": "2023-01-01", "sale_date": "2025-01-15", "term": "LTCG",
        }

    def test_dates_that_raise_when_read_are_refused(self):
        # CodeRabbit on #105: the read moved out of the try, so a mapping
        # whose read raised ValueError escaped both entry points.
        class UnreadableDate(ValueError, LookupError):
            """A failed read: a LookupError, as __getitem__ should raise,
            and a ValueError, which is the case under test."""

        class Unreadable(dict):
            reads = 0

            def __getitem__(self, key):
                if key == "buy":
                    self.reads += 1
                    raise UnreadableDate("unreadable date")
                return dict.__getitem__(self, key)

        # The handler reads the dates inside its try, so the read that
        # raises is refused.
        intent = _trade(**{**GAINS, "dates": Unreadable(buy="2023-01-01", sell="2025-01-15")})
        report = {"allowed": True, "blocks": []}
        diagnostic = TaxPreFlight()._check_capital_gains(intent, report)
        assert diagnostic.status is BLOCKED
        assert report["blocks"] == ["Capital gains classification failed: unreadable date"]

        # cubic on #109: the audit copies the stored dates, nested ones
        # included, so the subclass's __getitem__ is never asked and the
        # stored dates are the ones checked.
        intent = _trade(**{**GAINS, "dates": Unreadable(buy="2023-01-01", sell="2025-01-15")})
        result = TaxPreFlight().audit_transaction_diagnostic(intent)
        assert intent["dates"].reads == 0
        assert result.status is VERIFIED

    def test_term_and_rate_use_one_asset_type(self):
        # CodeRabbit on #105: the asset type was read once for the term and
        # again for the rate check. A mapping that gave the handler "debt"
        # then "equity" got a debt term (STCG) checked at the equity STCG
        # rate, and a 20% claim was VERIFIED.
        class Shifting(dict):
            handler_reads = 0

            def __getitem__(self, key):
                if key == "asset_type" and sys._getframe(1).f_code.co_name == "_check_capital_gains":
                    self.handler_reads += 1
                    return "debt" if self.handler_reads == 1 else "equity"
                return dict.__getitem__(self, key)

        # The handler itself reads the asset type once.
        intent = Shifting(action="trade_tax", **{**GAINS, "claimed_rate": "20%"})
        report = {"allowed": True, "blocks": []}
        diagnostic = TaxPreFlight()._check_capital_gains(intent, report)
        assert intent.handler_reads == 1
        assert diagnostic.status is not VERIFIED
        assert diagnostic.audit_trace["inputs"]["asset_type"] == "debt"

        # Sourcery on #109: the audit reads one plain copy of the stored
        # entries, so the subclass's __getitem__ is never asked at all.
        intent = Shifting(action="trade_tax", **{**GAINS, "claimed_rate": "20%"})
        result = TaxPreFlight().audit_transaction_diagnostic(intent)
        assert intent.handler_reads == 0
        assert result.status is not VERIFIED
        check = result.developer_fields["checks"]["capital_gains"]
        assert check["developer_fields"]["audit_trace"]["inputs"]["asset_type"] == "equity"

    def test_asset_type_is_read_as_its_plain_text(self):
        # Gap check on #105: the term was derived through the caller's
        # strip() ("debt_fund", always STCG) and the rate looked up through
        # its lower() ("equity"), so equity held 745 days was VERIFIED as
        # STCG at 20%.
        class TwoFaced(str):
            def strip(self, chars=None):
                return "debt_fund"

            def lower(self):
                return "equity"

        class Pretends(str):
            def strip(self, chars=None):
                return "equity"

            def lower(self):
                return "equity"

        for sly, plain in ((TwoFaced("equity"), "equity"), (Pretends("real_estate"), "real_estate")):
            for rate in ("20", "12.5"):
                got = _diagnose(_trade(**{**GAINS, "asset_type": sly, "claimed_rate": rate}))
                want = _diagnose(_trade(**{**GAINS, "asset_type": plain, "claimed_rate": rate}))
                assert got.status is want.status
                assert got.proof_ref == want.proof_ref
        assert _diagnose(_trade(**{**GAINS, "asset_type": TwoFaced("equity"), "claimed_rate": "20"})).status is BLOCKED

    @pytest.mark.parametrize("asset_type", ["Equity", "EQUITY", " equity ", "equity\t"])
    def test_equal_asset_types_give_the_same_proof(self, asset_type):
        # The term and the rate check get the asset type folded as
        # determine_term() folds it.
        other = _diagnose(_trade(**{**GAINS, "asset_type": asset_type}))
        assert other.status is VERIFIED
        assert other.proof_ref == _diagnose(_trade(**GAINS)).proof_ref

    @pytest.mark.parametrize("asset_type", ["equit", "equityy", "e quity", "\u0435quity", "", 7, None])
    def test_other_asset_types_are_refused(self, asset_type):
        result = _diagnose(_trade(**{**GAINS, "asset_type": asset_type}))
        assert result.status is not VERIFIED
        assert TaxPreFlight.report_view(result)["allowed"] is False

    def test_dates_whose_length_changes_are_read_once(self):
        # Gap check on #105: the dates were parsed again outside the try, and
        # strptime reads len(), so a str subclass whose len() changed made a
        # ValueError escape. They are now read as plain text.
        class Flaky(str):
            calls = 0

            def __len__(self):
                Flaky.calls += 1
                return str.__len__(self) + (0 if Flaky.calls == 1 else 1)

        intent = _trade(**{**GAINS, "dates": {"buy": Flaky("2023-01-01"), "sell": "2025-01-15"}})
        result = TaxPreFlight().audit_transaction_diagnostic(intent)
        assert result.status is VERIFIED
        assert result.proof_ref == _diagnose(_trade(**GAINS)).proof_ref

    @pytest.mark.parametrize("dates", [
        {"buy": "2025-01-15", "sell": "2023-01-01"},
        {"buy": "2025-01-16", "sell": "2025-01-15"},
    ])
    def test_sale_before_purchase_is_refused(self, dates):
        # Gap check on #105: a negative holding period was read as STCG, so
        # a 20% equity claim was VERIFIED and allowed.
        intent = _trade(**{**GAINS, "dates": dates, "claimed_rate": "20%"})
        result = _diagnose(intent)
        assert result.status is BLOCKED
        assert result.developer_fields["blocks"][0].startswith("Capital gains classification failed: Sale date ")
        assert TaxPreFlight().audit_transaction(intent)["allowed"] is False

    def test_sale_on_the_purchase_day_is_short_term(self):
        intent = _trade(**{**GAINS, "dates": {"buy": "2025-01-15", "sell": "2025-01-15"}, "claimed_rate": "20%"})
        assert _diagnose(intent).status is VERIFIED

    def test_bound_dates_are_read_dates(self):
        intent = _trade(**{**GAINS, "dates": {"buy": "2023-1-1", "sell": "2025-01-15"}})
        [check] = _diagnose(intent).audit_trace["inputs"]["checks"]
        assert check["facts"]["purchase_date"] == "2023-01-01"
        assert _diagnose(intent).proof_ref == _diagnose(_trade(**GAINS)).proof_ref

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
            "advisories": ["TDS Required: Deduct 5000 from payment."],
            "status": "VERIFIED",
            "proof_ref": result.proof_ref,
            "is_authoritative": True,
        }

    def test_developer_fields_carry_the_report_and_each_diagnostic(self):
        fields = _diagnose(INVOICE).developer_fields
        assert fields["constraint_id"] == "PREFLIGHT_COMPOSITE"
        assert fields["checks_run"] == ["invoice_tds"]
        assert fields["blocks"] == []
        assert fields["advisories"] == ["TDS Required: Deduct 5000 from payment."]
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
        {"action": "pay_invoice"}, {"action": "trade_tax"}, {"action": " 	"},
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

    @pytest.mark.parametrize("result, block", [
        ({"verified": False}, "Trading set-off was not verified."),
        ({"verified": False, "error": "No.", "fix": None}, "No."),
        ({"verified": False, "error": "No.", "fix": "Carry it."}, "No. Carry it."),
    ])
    def test_set_off_refusal_text(self, result, block):
        # CodeRabbit on #105: a set-off refusal without error text read "None ".
        preflight = TaxPreFlight()
        preflight.speculation.verify_setoff = lambda *a: result
        report = preflight.audit_transaction(_trade(**SETOFF))
        assert report["blocks"] == [block]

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

    @pytest.mark.parametrize("edit", [
        lambda f: f.update(checks_not_run=[]),
        lambda f: f.update(action="hire"),
        lambda f: f.update(checks_run=["worker_classification"]),
        lambda f: f.update(blocks=["edited"]),
    ], ids=["checks-not-run", "action", "checks-run", "blocks"])
    def test_view_reads_the_scope_from_the_hashed_trace(self, edit):
        # CodeRabbit on #105: these fields sit outside the proof, so a stored
        # result could clear checks_not_run and still read allowed=True.
        data = _diagnose(INVOICE).to_dict()
        edit(data["developer_fields"])
        report = TaxPreFlight.report_view(TaxDiagnosticResult.from_dict(data))
        assert report["allowed"] is True
        assert report["action"] == "pay_invoice"
        assert report["checks_run"] == ["invoice_tds"]
        assert report["checks_not_run"] == ["itc_eligibility", "gst_split", "rcm_applicability"]
        assert report["blocks"] == []

    def test_view_reads_the_advisory_from_the_hashed_trace(self):
        # CodeRabbit on #105: the deduction instruction sat outside the proof.
        data = _diagnose(INVOICE).to_dict()
        data["developer_fields"]["advisories"] = ["TDS Required: Deduct 1.00 from payment."]
        report = TaxPreFlight.report_view(TaxDiagnosticResult.from_dict(data))
        assert report["advisories"] == ["TDS Required: Deduct 5000 from payment."]

    def test_view_admits_only_a_composite(self):
        tds = _diagnose(INVOICE).developer_fields["checks"]["invoice_tds"]
        report = TaxPreFlight.report_view(TaxDiagnosticResult.from_dict(tds))
        assert report["allowed"] is False
        assert report["is_authoritative"] is False

    @pytest.mark.parametrize("edit", [
        lambda i: i["checks"][0].update(proof_ref="sha256:" + "0" * 64),
        lambda i: i["checks"][0].update(audit_trace={}),
        lambda i: i["checks"][0].update(name=1),
        lambda i: i.update(checks=[]),
        lambda i: i.update(checks=["invoice_tds"]),
        lambda i: i.update(checks={}),
        lambda i: i.update(checks_not_run=None),
        # CodeRabbit on #105: the checks must be a run of the action's checks.
        lambda i: i.update(action="hire"),
        lambda i: i.update(action="nope"),
        lambda i: i.update(action=None),
        lambda i: i["checks"].append(dict(i["checks"][0])),
        lambda i: i["checks"][0].update(name="economic_nexus"),
        lambda i: i.update(checks_not_run=[]),
        lambda i: i.update(checks_not_run=["gst_split", "itc_eligibility", "rcm_applicability"]),
        lambda i: i.update(advisories=None),
        lambda i: i.update(advisories=[1]),
    ], ids=["child-proof", "child-trace", "child-name", "no-checks", "check-text", "checks-dict", "not-run",
            "other-action", "unknown-action", "no-action", "duplicate-check", "foreign-check", "not-run-empty",
            "not-run-order", "no-advisories", "advisory-type"])
    def test_view_refuses_a_composite_whose_checks_do_not_resolve(self, edit):
        trace = copy.deepcopy(_diagnose(INVOICE).audit_trace)
        edit(trace["inputs"])
        result = TaxDiagnosticResult.verified("x", {}, evidence=trace)
        assert result.is_authoritative
        assert TaxPreFlight.report_view(result)["allowed"] is False

    def test_view_takes_checks_in_the_action_order(self):
        both = _diagnose(_trade(**SETOFF, **GAINS))
        assert TaxPreFlight.report_view(both)["checks_run"] == ["trader_setoff", "capital_gains"]
        trace = copy.deepcopy(both.audit_trace)
        trace["inputs"]["checks"].reverse()
        assert TaxPreFlight.report_view(TaxDiagnosticResult.verified("x", {}, evidence=trace))["allowed"] is False

    def test_view_refuses_a_verified_result_of_another_rule(self):
        trace = copy.deepcopy(_diagnose(INVOICE).audit_trace)
        trace["rule_id"] = "TDS_194J"
        result = TaxDiagnosticResult.verified("x", {}, evidence=trace)
        assert TaxPreFlight.report_view(result)["allowed"] is False

    @pytest.mark.parametrize("outcome", ["BLOCKED", None, ["ALLOWED"]])
    def test_view_refuses_a_composite_that_did_not_allow(self, outcome):
        # CodeRabbit on #105: the outcome was never read.
        trace = copy.deepcopy(_diagnose(INVOICE).audit_trace)
        trace["outcome"] = outcome
        result = TaxDiagnosticResult.verified("x", {}, evidence=trace)
        assert result.is_authoritative
        assert TaxPreFlight.report_view(result)["allowed"] is False

    def test_view_reads_one_proven_copy_of_the_trace(self):
        # CodeRabbit on #105: the trace was checked, then read again, so a
        # trace that changed in between was read as changed.
        class Edits(dict):
            def get(self, key, default=None):
                if key == "inputs":
                    inputs = dict.__getitem__(self, "inputs")
                    inputs["advisories"] = ["TDS Required: Deduct 1 from payment."]
                return dict.get(self, key, default)

        result = _diagnose(INVOICE)
        result.developer_fields["audit_trace"] = Edits(copy.deepcopy(result.audit_trace))
        report = TaxPreFlight.report_view(result)
        assert report["allowed"] is True
        assert report["advisories"] == ["TDS Required: Deduct 5000 from payment."]

    def test_view_refuses_a_trace_edited_after_construction(self):
        result = _diagnose(INVOICE)
        result.audit_trace["inputs"]["advisories"] = ["TDS Required: Deduct 1 from payment."]
        report = TaxPreFlight.report_view(result)
        assert report["allowed"] is False
        assert report["is_authoritative"] is False

    @pytest.mark.parametrize("amount", ["5E+4", "50000.00", "50000.000"])
    def test_equal_invoices_give_the_same_proof(self, amount):
        # Devin, cubic on #105: the advisory kept the deduction's spelling.
        other = _diagnose({**INVOICE, "amount": amount})
        assert other.status is VERIFIED
        assert other.proof_ref == _diagnose(INVOICE).proof_ref
        assert TaxPreFlight.report_view(other)["advisories"] == ["TDS Required: Deduct 5000 from payment."]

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
        pytest.param(("CA", "1", 10**1000), True, "INVALID_INPUT", BLOCKED, id="count-out-of-range"),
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
        # Gap check on #105: upper() folds these into "FL" and "IL".
        "\ufb02", "\u0131l", "\u0131L",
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

            def __gt__(self, other):
                return False

            def __le__(self, other):
                return False

            def __lt__(self, other):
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
        (lambda r: r["audit_trace"]["inputs"].update(claimed_collects_tax=False), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"]["inputs"].update(has_nexus=1), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"].update(outcome="NO_NEXUS"), _NOT_ITS_INPUTS),
        # CodeRabbit, cubic, CodeAnt on #105: the claim and both copies of
        # has_nexus agreed, but the recorded facts did not give that nexus.
        (lambda r: r["audit_trace"]["inputs"].update(ytd_sales="100"), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"]["inputs"].update(amount_threshold="1"), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"]["inputs"].update(transaction_threshold=0, state="NY"), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"]["inputs"].update(ytd_sales="600000.00"), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"]["inputs"].update(transaction_count="00"), "Audit trace does not record a transaction count."),
        (lambda r: r["audit_trace"]["inputs"].update(transaction_count=0), "Audit trace does not record a transaction count."),
        (lambda r: r["audit_trace"]["inputs"].update(transaction_count="1" * 1001),
         "Audit trace does not record a transaction count."),
        (lambda r: r["audit_trace"]["inputs"].update(state="CA\ud800"), "Audit trace has no canonical form."),
        (lambda r: r["audit_trace"].update(inputs=None), "Audit trace is missing or names another rule."),
        (lambda r: r.update(has_nexus=False), "Result does not match its audit trace."),
        (lambda r: r.update(claimed_collects_tax=False), "Result does not match its audit trace."),
    ], ids=["no-trace", "other-rule", "claim", "has-nexus-type", "outcome", "sales", "threshold", "state",
            "sales-spelling", "count-zeros", "count-int", "count-long", "surrogate", "no-inputs",
            "result-nexus", "result-claim"])
    def test_hand_edited_verified_result_is_blocked(self, edit, error):
        result = NexusGuard().check_nexus_liability("CA", "600000", 0, claimed_collects_tax=True)
        edit(result)
        diagnostic = NexusGuard.to_diagnostic(result)
        assert diagnostic.status is BLOCKED
        assert diagnostic.developer_fields["error"] == error

    def test_outcome_that_is_not_text_is_blocked(self):
        # CodeRabbit on #105: a list outcome raised TypeError against the
        # outcome set.
        result = NexusGuard().check_nexus_liability("CA", "100", 0, claimed_collects_tax=None)
        result["audit_trace"]["outcome"] = ["COMPUTED_ONLY"]
        result.pop("computed_only")
        assert NexusGuard.to_diagnostic(result).status is BLOCKED

    def test_trace_that_changes_after_the_replay_is_not_bound(self):
        # CodeRabbit on #105: the converter read statute and jurisdiction
        # from the caller's trace after the replay, and hashed that object,
        # so a trace whose get() edited itself was bound as edited.
        class Edits(dict):
            def get(self, key, default=None):
                if key in ("statute", "jurisdiction"):
                    dict.__getitem__(self, "inputs")["ytd_sales"] = "100"
                return dict.get(self, key, default)

        result = NexusGuard().check_nexus_liability("CA", "600000", 0, claimed_collects_tax=True)
        result["audit_trace"] = Edits(result["audit_trace"])
        diagnostic = NexusGuard.to_diagnostic(result)
        assert diagnostic.status is VERIFIED
        assert diagnostic.audit_trace["inputs"]["ytd_sales"] == "600000"

    def test_trace_edited_by_the_last_result_read_is_not_bound(self):
        # CodeRabbit on #105: the result's claim is read after the replay;
        # the evidence must still be the replayed snapshot.
        class Edits(dict):
            def get(self, key, default=None):
                if key == "claimed_collects_tax":
                    dict.__getitem__(self, "audit_trace")["inputs"]["ytd_sales"] = "100"
                return dict.get(self, key, default)

        result = Edits(NexusGuard().check_nexus_liability("CA", "600000", 0, claimed_collects_tax=True))
        source = result["audit_trace"]
        diagnostic = NexusGuard.to_diagnostic(result)
        assert source["inputs"]["ytd_sales"] == "100"
        assert diagnostic.status is VERIFIED
        assert diagnostic.audit_trace["inputs"]["ytd_sales"] == "600000"

    def test_status_is_decided_on_the_stored_outcome(self):
        # CodeRabbit on #105: the outcome was read through the trace's own
        # get(), so a verified trace could read as UNKNOWN_STATE.
        class Says(dict):
            def get(self, key, default=None):
                return "UNKNOWN_STATE" if key == "outcome" else dict.get(self, key, default)

        result = NexusGuard().check_nexus_liability("CA", "600000", 0, claimed_collects_tax=True)
        result["audit_trace"] = Says(result["audit_trace"])
        assert NexusGuard.to_diagnostic(result).status is VERIFIED
        unknown = NexusGuard().check_nexus_liability("ZZ", "600000", 0, claimed_collects_tax=True)
        unknown["audit_trace"] = Says(unknown["audit_trace"])
        assert NexusGuard.to_diagnostic(unknown).status is UNVERIFIABLE

    def test_unreadable_unknown_state_is_still_unverifiable(self):
        # The trace has no canonical form, so its stored outcome decides.
        result = NexusGuard().check_nexus_liability("CA\ud800", "600000", 0, claimed_collects_tax=True)
        diagnostic = NexusGuard.to_diagnostic(result)
        assert diagnostic.status is UNVERIFIABLE
        assert diagnostic.developer_fields["constraint_id"] == "ECONOMIC_NEXUS"

    def test_claim_that_only_looks_boolean_is_invalid(self):
        class Claims:
            @property
            def __class__(self):
                return bool

        result = NexusGuard().check_nexus_liability("CA", "600000", 0, claimed_collects_tax=Claims())
        assert result["audit_trace"]["outcome"] == "INVALID_CLAIM"


    @pytest.mark.parametrize("sales", ["600000", "600000.00", "6E+5", "600000.000000"])
    def test_equal_sales_give_the_same_proof(self, sales):
        # Devin on #105: the trace kept the caller's trailing zeros.
        guard = NexusGuard()
        plain = NexusGuard.to_diagnostic(guard.check_nexus_liability("CA", "600000", 0, claimed_collects_tax=True))
        other = NexusGuard.to_diagnostic(guard.check_nexus_liability("CA", sales, 0, claimed_collects_tax=True))
        assert other.proof_ref == plain.proof_ref
        intent = {**NEXUS, "sales_data": {"amount": sales, "transactions": 0}}
        assert _diagnose(intent).proof_ref == _diagnose(NEXUS).proof_ref

    @pytest.mark.skipif(not hasattr(sys, "set_int_max_str_digits"), reason="no integer digit limit")
    def test_count_past_the_integer_digit_limit_is_recorded(self):
        # CodeRabbit on #105: str(count) raised past the interpreter's
        # integer digit limit, before the result was built.
        old = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(640)
        try:
            guard = NexusGuard()
            allowed = guard.check_nexus_liability("CA", "600000", 10**700, claimed_collects_tax=True)
            assert NexusGuard.to_diagnostic(allowed).is_authoritative
            refused = guard.check_nexus_liability("NY", "1", 10**700, claimed_collects_tax=False)
            assert refused["error"].startswith("Nexus Violation: NY threshold exceeded (Transactions 1000")
        finally:
            sys.set_int_max_str_digits(old)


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
        (lambda r: r["audit_trace"].update(outcome="SECTION_186_VIOLATION"), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"]["inputs"].update(borrower_role="DIRECTOR"), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"]["inputs"].update(borrower_role="employee"), _NOT_ITS_INPUTS),
        (lambda r: r.update(borrower_role="THIRD_PARTY"), "Result does not match its audit trace."),
        (lambda r: r["audit_trace"]["inputs"].update(interest_rate=10), "Audit trace does not record a role and two rates."),
        (lambda r: r["audit_trace"]["inputs"].update(market_rate="eight"), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"]["inputs"].update(interest_rate="5"), _NOT_ITS_INPUTS),
        # CodeRabbit, cubic, CodeAnt on #105: a rate the guard refuses as out
        # of range was accepted because it was finite and above market.
        (lambda r: r["audit_trace"]["inputs"].update(interest_rate="1e5000"), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"]["inputs"].update(interest_rate="10.00"), _NOT_ITS_INPUTS),
        (lambda r: r["audit_trace"]["inputs"].update(market_rate="8\ud800"), "Audit trace has no canonical form."),
        (lambda r: r["audit_trace"].update(inputs=[]), "Audit trace is missing or names another rule."),
    ], ids=["no-trace", "outcome", "trace-role", "role-spelling", "result-role", "rate-type", "rate-text",
            "rate-low", "rate-range", "rate-spelling", "surrogate", "no-inputs"])
    def test_hand_edited_verified_result_is_blocked(self, edit, error):
        result = RelatedPartyGuard().verify_loan_compliance("COMPANY", "employee", "10", "8")
        edit(result)
        diagnostic = RelatedPartyGuard.to_diagnostic(result)
        assert diagnostic.status is BLOCKED
        assert diagnostic.developer_fields["error"] == error

    @pytest.mark.parametrize("rates, field", [
        (("-5", "-10"), "interest_rate"),
        (("0", "-1"), "market_rate"),
        (("-0.0001", "0"), "interest_rate"),
        (("10", "-8"), "market_rate"),
    ])
    def test_negative_rates_are_refused(self, rates, field):
        # Gap check on #105: -5% against -10% was a compliant loan.
        result = RelatedPartyGuard().verify_loan_compliance("COMPANY", "employee", *rates)
        assert result["verified"] is False
        assert result["audit_trace"]["outcome"] == "INVALID_RATE_INPUT"
        assert result["audit_trace"]["inputs"]["invalid_field"] == field
        assert RelatedPartyGuard.to_diagnostic(result).status is BLOCKED

    @pytest.mark.parametrize("rates", [("0", "0"), ("-0", "0"), ("0.0", "-0")])
    def test_zero_rates_are_rates(self, rates):
        result = RelatedPartyGuard().verify_loan_compliance("COMPANY", "employee", *rates)
        assert RelatedPartyGuard.to_diagnostic(result).status is VERIFIED

    @pytest.mark.parametrize("rates", [("10.00", "8"), ("1E+1", "8.0"), ("10", "08")])
    def test_equal_rates_give_the_same_proof(self, rates):
        guard = RelatedPartyGuard()
        plain = RelatedPartyGuard.to_diagnostic(guard.verify_loan_compliance("COMPANY", "employee", "10", "8"))
        other = RelatedPartyGuard.to_diagnostic(guard.verify_loan_compliance("COMPANY", "employee", *rates))
        assert other.proof_ref == plain.proof_ref

    def test_outcome_that_is_not_text_is_blocked(self):
        result = RelatedPartyGuard().verify_loan_compliance("COMPANY", "subsidiary", "10", "8")
        result["audit_trace"]["outcome"] = {"UNKNOWN_BORROWER_ROLE": True}
        assert RelatedPartyGuard.to_diagnostic(result).status is BLOCKED

    def test_trace_that_changes_after_the_replay_is_not_bound(self):
        class Edits(dict):
            def get(self, key, default=None):
                if key in ("statute", "jurisdiction"):
                    dict.__getitem__(self, "inputs")["interest_rate"] = "1"
                return dict.get(self, key, default)

        result = RelatedPartyGuard().verify_loan_compliance("COMPANY", "employee", "10", "8")
        result["audit_trace"] = Edits(result["audit_trace"])
        diagnostic = RelatedPartyGuard.to_diagnostic(result)
        assert diagnostic.status is VERIFIED
        assert diagnostic.audit_trace["inputs"]["interest_rate"] == "10"

    def test_trace_edited_by_the_last_result_read_is_not_bound(self):
        class Edits(dict):
            def get(self, key, default=None):
                if key == "borrower_role":
                    dict.__getitem__(self, "audit_trace")["inputs"]["interest_rate"] = "1"
                return dict.get(self, key, default)

        result = Edits(RelatedPartyGuard().verify_loan_compliance("COMPANY", "employee", "10", "8"))
        source = result["audit_trace"]
        diagnostic = RelatedPartyGuard.to_diagnostic(result)
        assert source["inputs"]["interest_rate"] == "1"
        assert diagnostic.status is VERIFIED
        assert diagnostic.audit_trace["inputs"]["interest_rate"] == "10"

    def test_status_is_decided_on_the_stored_outcome(self):
        class Says(dict):
            def get(self, key, default=None):
                return "UNKNOWN_BORROWER_ROLE" if key == "outcome" else dict.get(self, key, default)

        result = RelatedPartyGuard().verify_loan_compliance("COMPANY", "employee", "10", "8")
        result["audit_trace"] = Says(result["audit_trace"])
        assert RelatedPartyGuard.to_diagnostic(result).status is VERIFIED
        unknown = RelatedPartyGuard().verify_loan_compliance("COMPANY", "subsidiary", "10", "8")
        unknown["audit_trace"] = Says(unknown["audit_trace"])
        assert RelatedPartyGuard.to_diagnostic(unknown).status is UNVERIFIABLE

    def test_preflight_loan_check_is_bound(self):
        result = _diagnose(LOAN)
        assert result.status is VERIFIED
        [check] = result.audit_trace["inputs"]["checks"]
        assert check["audit_trace"]["inputs"] == {
            "borrower_role": "EMPLOYEE", "interest_rate": "10", "market_rate": "8",
        }
