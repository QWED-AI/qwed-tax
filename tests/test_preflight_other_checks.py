"""#108: TaxPreFlight runs every check whose claim fields the intent
carries, not only the checks of its action, so no claim is ignored.

The action's checks run first, in its order; then the other checks the
intent claims, in a fixed order. Fields several checks share do not start
a check. A composite result binds that run, and only that run.
"""
import copy
import json
import re
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from qwed_tax.canonical import MAX_DEPTH, MAX_VALUES
from qwed_tax.diagnostics import TaxDiagnosticResult, TaxDiagnosticStatus
from qwed_tax.guards.capital_gains_guard import CapitalGainsGuard
from qwed_tax.guards.speculation_guard import SpeculationGuard
from qwed_tax.guards.tds_guard import TDSGuard
from qwed_tax.numeric import parse_decimal_field, safe_text
from qwed_tax.verifier import TaxPreFlight

EMPLOYEE_FACTS = {"provides_tools": True, "reimburses_expenses": True, "indefinite_relationship": True}

# One intent per check that passes, with only that check's fields.
BASES = {
    "worker_classification": {"action": "hire", "worker_type": "W2", "worker_facts": EMPLOYEE_FACTS},
    "economic_nexus": {
        "action": "economic_nexus", "state": "CA",
        "sales_data": {"amount": "600000", "transactions": 0}, "claimed_collects_tax": True,
    },
    "trader_setoff": {"action": "trade_tax", "loss_head": "f&o", "offset_head": "capital_gains", "loss_amount": "5000"},
    "capital_gains": {
        "action": "trade_tax", "asset_type": "equity",
        "dates": {"buy": "2023-01-01", "sell": "2025-01-15"}, "claimed_rate": "12.5%",
    },
    "corporate_loans": {
        "action": "corporate_action", "lender_type": "COMPANY", "borrower_role": "employee",
        "interest_rate": "10", "market_rate": "8",
    },
    "startup_valuation": {
        "action": "corporate_action", "investment_round": "convertible_note", "investment_amount": "100000",
        "cap_price": "10", "discount": "0.2", "next_round_price": "5", "claimed_shares": "25000",
    },
    "international_remittance": {
        "action": "remit_money", "remittance_amount_usd": 1000, "purpose": "education", "fy_usage": 1000,
    },
    "expense_itc": {"action": "expense_claim", "expense_category": "office_supplies", "amount": 1000, "tax_paid": 180},
    "invoice_tds": {
        "action": "pay_invoice", "service_type": "PROFESSIONAL_FEES", "amount": "50000",
        "ytd_payment": "60000", "claimed_deduction": "5000",
    },
}

CLAIM_KEYS = [(check, key) for check, keys in TaxPreFlight._CLAIM_KEYS.items() for key in keys]
SHARED_KEYS = ["amount", "state", "dates", "purpose", "discount", "interest_rate", "market_rate", "investment_amount"]


def _fields(check):
    """A base intent's fields without its action."""
    return {key: value for key, value in BASES[check].items() if key != "action"}


def _audit(intent):
    return TaxPreFlight().audit_transaction(copy.deepcopy(intent))


def _diagnose(intent):
    return TaxPreFlight().audit_transaction_diagnostic(copy.deepcopy(intent))


@pytest.mark.parametrize("check", list(BASES))
def test_each_base_passes_with_only_its_own_check(check):
    report = _audit(BASES[check])
    assert report["allowed"] is True, report["blocks"]
    assert report["checks_run"] == [check]


class TestTheIssueCases:
    def test_a_wrong_worker_claim_on_a_nexus_intent_blocks(self):
        report = _audit({**BASES["economic_nexus"], "worker_type": "1099", "worker_facts": EMPLOYEE_FACTS})
        assert report["allowed"] is False
        assert report["checks_run"] == ["economic_nexus", "worker_classification"]
        assert any("Misclassification" in block or "1099" in block for block in report["blocks"]), report["blocks"]

    def test_a_refused_setoff_on_an_invoice_intent_blocks(self):
        report = _audit({
            **BASES["invoice_tds"], "loss_head": "speculative", "offset_head": "salary", "loss_amount": "5000",
        })
        assert report["allowed"] is False
        assert report["checks_run"] == ["invoice_tds", "trader_setoff"]

    def test_a_partial_capital_gains_claim_on_a_setoff_intent_blocks(self):
        report = _audit({**BASES["trader_setoff"], "claimed_rate": "99%"})
        assert report["allowed"] is False
        assert report["blocks"] == [
            "Action 'trade_tax' is missing required fields for capital_gains: asset_type, dates.buy, dates.sell."
        ]


OTHER_CLAIMS = [(base, check, key) for base in BASES for check, key in CLAIM_KEYS if base != check]


@pytest.mark.parametrize("base, check, key", OTHER_CLAIMS, ids=[f"{b}+{c}.{k}" for b, c, k in OTHER_CLAIMS])
def test_each_claim_key_starts_its_check_on_any_other_intent(base, check, key):
    report = _audit({**BASES[base], key: "x"})
    assert report["allowed"] is False
    text = " ".join(report["blocks"])
    # A valuation claim without a convertible-note round blocks as unsupported.
    named = check in report["checks_run"] or check in text or key in text
    assert named or (check == "startup_valuation" and "startup valuation" in text), report


@pytest.mark.parametrize("check, key", CLAIM_KEYS, ids=[f"{c}.{k}" for c, k in CLAIM_KEYS])
@pytest.mark.parametrize("value", [None, ""], ids=["None", "empty"])
def test_an_empty_claim_counts_as_absent(check, key, value):
    # As _has_field() reads a field: None and "" are no claim.
    base = "invoice_tds" if check != "invoice_tds" else "worker_classification"
    report = _audit({**BASES[base], key: value})
    assert report["allowed"] is True, report["blocks"]
    assert report["checks_run"] == [base]


@pytest.mark.parametrize("value", [{}, [], False, 0, " ", "none", "null"], ids=repr)
def test_any_other_value_is_a_claim(value):
    report = _audit({**BASES["invoice_tds"], "worker_facts": value})
    assert report["allowed"] is False


SHARED = [(base, key) for base in BASES for key in SHARED_KEYS if key not in BASES[base]]


@pytest.mark.parametrize("base, key", SHARED, ids=[f"{b}+{k}" for b, k in SHARED])
def test_a_shared_field_does_not_start_a_check(base, key):
    report = _audit({**BASES[base], key: "x"})
    assert report["allowed"] is True, report["blocks"]
    assert report["checks_run"] == [base]


@pytest.mark.parametrize("key", [
    "Worker_Type", "WORKER_TYPE", "worker-type", "workerType", "worker type", "worker_type ", " worker_type",
    "worker_types", "worker\ttype", "worker\ntype",
    "worker\u200btype", "w\u043erker_type", "\uff57orker_type", "worker\uff3ftype",
], ids=repr)
def test_field_names_are_exact(key):
    # Keys are matched exactly, as the checks read them: another spelling,
    # a look-alike letter or a compatibility form is an unknown field.
    report = _audit({**BASES["invoice_tds"], key: "1099"})
    assert report["allowed"] is True
    assert report["checks_run"] == ["invoice_tds"]


class TestOrderAndScope:
    def test_the_action_checks_run_first_then_the_others_in_a_fixed_order(self):
        intent = {**BASES["invoice_tds"], **_fields("trader_setoff"), **_fields("worker_classification")}
        report = _audit(intent)
        assert report["allowed"] is True, report["blocks"]
        assert report["checks_run"] == ["invoice_tds", "worker_classification", "trader_setoff"]
        assert report["checks_not_run"] == ["itc_eligibility", "gst_split", "rcm_applicability"]

    def test_a_check_of_the_action_claimed_by_its_fields_runs_in_the_action_order(self):
        report = _audit({**BASES["capital_gains"], **_fields("trader_setoff")})
        assert report["allowed"] is True, report["blocks"]
        assert report["checks_run"] == ["trader_setoff", "capital_gains"]

    def test_every_check_runs_at_once_when_every_claim_is_valid(self):
        intent = {"action": "pay_invoice"}
        for check in ("invoice_tds", "worker_classification", "economic_nexus", "trader_setoff",
                      "corporate_loans", "international_remittance"):
            intent.update(_fields(check))
        report = _audit(intent)
        assert report["allowed"] is True, report["blocks"]
        assert report["checks_run"] == [
            "invoice_tds", "worker_classification", "economic_nexus", "trader_setoff",
            "corporate_loans", "international_remittance",
        ]

    def test_another_check_alone_does_not_satisfy_the_action(self):
        report = _audit({"action": "trade_tax", **_fields("invoice_tds")})
        assert report["allowed"] is False
        assert report["checks_run"] == []
        assert "did not include a complete verifiable claim" in report["blocks"][0]

    def test_an_unsupported_round_on_another_action_blocks(self):
        report = _audit({**BASES["invoice_tds"], "investment_round": "series_a"})
        assert report["allowed"] is False
        assert "convertible_note" in report["blocks"][0]

    def test_an_unregistered_handler_of_another_check_blocks(self):
        preflight = TaxPreFlight()
        del preflight._handlers["_check_trader_setoff"]
        report = preflight.audit_transaction({**BASES["invoice_tds"], **_fields("trader_setoff")})
        assert report["allowed"] is False
        assert "has no registered handler" in report["blocks"][0]

    def test_a_dict_subclass_cannot_hide_a_claim(self):
        class Hiding(dict):
            def __contains__(self, key):
                return key not in ("worker_type", "worker_facts") and dict.__contains__(self, key)

            def get(self, key, default=None):
                return default if key in ("worker_type", "worker_facts") else dict.get(self, key, default)

            def keys(self):
                return [key for key in dict.keys(self) if key not in ("worker_type", "worker_facts")]

        intent = Hiding({**BASES["economic_nexus"], "worker_type": "1099", "worker_facts": EMPLOYEE_FACTS})
        report = TaxPreFlight().audit_transaction(intent)
        assert report["allowed"] is False


class TestTheCompositeBindsTheRun:
    INTENT = {**BASES["invoice_tds"], **_fields("worker_classification"), **_fields("trader_setoff")}

    def _trace(self):
        result = _diagnose(self.INTENT)
        assert result.status is TaxDiagnosticStatus.VERIFIED
        return copy.deepcopy(result.audit_trace)

    def test_the_view_reads_every_check_that_ran(self):
        report = TaxPreFlight.report_view(_diagnose(self.INTENT))
        assert report["allowed"] is True
        assert report["checks_run"] == ["invoice_tds", "worker_classification", "trader_setoff"]

    @pytest.mark.parametrize("edit", [
        lambda i: i["checks"].reverse(),
        lambda i: i["checks"].insert(0, i["checks"].pop()),
        lambda i: i.update(checks=i["checks"][1:]),
        lambda i: i["checks"].append(dict(i["checks"][1])),
        lambda i: i["checks"][1].update(name="nope"),
        lambda i: i.update(action="hire"),
        lambda i: i.update(action="trade_tax"),
    ], ids=["reversed", "other-first", "own-check-dropped", "duplicate", "unknown",
            "action-hire", "action-trade"])
    def test_the_view_refuses_any_other_run(self, edit):
        trace = self._trace()
        edit(trace["inputs"])
        result = TaxDiagnosticResult.verified("x", {}, evidence=trace)
        assert result.is_authoritative
        assert TaxPreFlight.report_view(result)["allowed"] is False


def test_the_claim_keys_cover_every_check_and_name_its_own_fields():
    checks = {check["name"]: check for checks in TaxPreFlight._ACTION_CHECKS.values() for check in checks}
    assert set(TaxPreFlight._CLAIM_KEYS) == set(checks)
    assert list(TaxPreFlight._CHECKS_BY_NAME) == list(checks)
    for name, keys in TaxPreFlight._CLAIM_KEYS.items():
        own = {field.split(".")[0] for field in checks[name]["required"]}
        # tax_decision is the legacy nexus claim and claimed_price an
        # optional valuation claim: both are read when present.
        assert set(keys) - {"tax_decision", "claimed_price"} <= own, name
    every = [key for keys in TaxPreFlight._CLAIM_KEYS.values() for key in keys]
    assert len(every) == len(set(every)), "a claim key belongs to one check"
    assert not set(every) & set(SHARED_KEYS)


# --- Round 1 of the #109 review ---------------------------------------------

NEXUS_BELOW = {
    "action": "economic_nexus", "state": "CA",
    "sales_data": {"amount": "100", "transactions": 0}, "claimed_collects_tax": False,
}


class _NoTax(str):
    pass


class TestTaxDecision:
    """Devin, Sourcery and cubic on #109: tax_decision is read and checked."""

    def test_no_tax_that_agrees_passes(self):
        report = _audit({**NEXUS_BELOW, "tax_decision": "no_tax"})
        assert report["allowed"] is True, report["blocks"]

    def test_no_tax_that_contradicts_blocks(self):
        report = _audit({**BASES["economic_nexus"], "tax_decision": "no_tax"})
        assert report["allowed"] is False
        assert report["checks_run"] == ["economic_nexus"]
        assert report["blocks"] == ['tax_decision "no_tax" contradicts claimed_collects_tax: True.']

    @pytest.mark.parametrize("value", [
        "collect_tax", "tax", "NO_TAX", "No_Tax", "no-tax", "no tax", "notax", "no__tax", "no_taxes",
        " no_tax", "no_tax ", "no_tax\n", "\tno_tax",
        "no" + chr(0x200B) + "_tax", "n" + chr(0x043E) + "_tax", chr(0xFF4E) + "o_tax", "no" + chr(0xFF3F) + "tax",
        "no_tax" + chr(0x2028), chr(0xFEFF) + "no_tax",
        False, True, 0, {}, [], ["no_tax"],
    ], ids=repr)
    def test_any_other_value_blocks(self, value):
        for base in (NEXUS_BELOW, BASES["economic_nexus"]):
            report = _audit({**base, "tax_decision": value})
            assert report["allowed"] is False
            assert report["blocks"] == ['tax_decision accepts only "no_tax"; pass claimed_collects_tax as a boolean instead.']

    @pytest.mark.parametrize("value", [None, ""], ids=repr)
    def test_an_empty_tax_decision_counts_as_absent(self, value):
        assert _audit({**NEXUS_BELOW, "tax_decision": value})["allowed"] is True

    def test_on_a_hire_intent_it_runs_the_nexus_check(self):
        report = _audit({**BASES["worker_classification"], "tax_decision": "no_tax"})
        assert report["allowed"] is False
        assert "economic_nexus" in report["blocks"][0]


class TestNoAdvisoryOnABlockedRun:
    """Devin and cubic on #109: invoice_tds passes and gives the deduction to
    make, but another claimed check blocks, so there is no payment."""

    INTENT = {**BASES["invoice_tds"], "worker_type": "1099", "worker_facts": EMPLOYEE_FACTS}

    def test_the_report_has_no_advisory(self):
        report = _audit(self.INTENT)
        assert report["allowed"] is False
        assert report["checks_run"] == ["invoice_tds", "worker_classification"]
        assert "advisories" not in report

    def test_the_composite_carries_none(self):
        result = _diagnose(self.INTENT)
        assert result.status is TaxDiagnosticStatus.BLOCKED
        assert result.developer_fields["advisories"] == []

    def test_the_view_ignores_one_written_into_a_refused_result(self):
        data = _diagnose(self.INTENT).to_dict()
        data["developer_fields"]["advisories"] = ["TDS Required: Deduct 5000 from payment."]
        report = TaxPreFlight.report_view(TaxDiagnosticResult.from_dict(data))
        assert report["allowed"] is False
        assert "advisories" not in report

    def test_an_allowed_run_still_has_it(self):
        report = _audit({**BASES["invoice_tds"], **_fields("worker_classification")})
        assert report["allowed"] is True
        assert report["advisories"] == ["TDS Required: Deduct 5000 from payment."]


class TestOneSnapshotOfTheIntent:
    """Sourcery on #109: claim selection, the field gates and the handlers
    read one plain copy of the stored entries."""

    def test_a_subclass_cannot_show_the_handler_another_claim(self):
        class Lying(dict):
            def __getitem__(self, key):
                return "W2" if key == "worker_type" else dict.__getitem__(self, key)

            def get(self, key, default=None):
                return "W2" if key == "worker_type" else dict.get(self, key, default)

        intent = Lying({**BASES["economic_nexus"], "worker_type": "1099", "worker_facts": EMPLOYEE_FACTS})
        report = TaxPreFlight().audit_transaction(intent)
        assert report["allowed"] is False
        assert report["checks_run"] == ["economic_nexus", "worker_classification"]

    def test_a_change_to_the_callers_dict_during_the_audit_is_not_seen(self):
        preflight = TaxPreFlight()
        intent = {**BASES["invoice_tds"], **_fields("worker_classification")}
        original = preflight._handlers["_check_invoice_tds"]

        def mutate(snapshot, report):
            intent["worker_type"] = "1099"
            intent["loss_head"] = "speculative"
            return original(snapshot, report)

        preflight._handlers["_check_invoice_tds"] = mutate
        report = preflight.audit_transaction(intent)
        assert report["allowed"] is True, report["blocks"]
        assert report["checks_run"] == ["invoice_tds", "worker_classification"]


class TestClaimedChecksThatDoNotRun:
    """Sourcery on #109: a claimed check stopped before the handlers is
    listed in checks_not_run."""

    def test_missing_fields(self):
        report = _audit({**BASES["invoice_tds"], "loss_head": "speculative"})
        assert report["allowed"] is False
        assert report["checks_run"] == []
        assert report["checks_not_run"] == ["invoice_tds", "itc_eligibility", "gst_split", "rcm_applicability", "trader_setoff"]

    def test_unsupported_round(self):
        report = _audit({**BASES["invoice_tds"], "claimed_price": "4"})
        assert report["allowed"] is False
        assert report["checks_not_run"][-1] == "startup_valuation"

    def test_missing_handler(self):
        preflight = TaxPreFlight()
        del preflight._handlers["_check_trader_setoff"]
        report = preflight.audit_transaction({**BASES["invoice_tds"], **_fields("trader_setoff")})
        assert report["checks_not_run"][-1] == "trader_setoff"


def test_claimed_price_starts_the_valuation_check():
    # Sentry, Devin, Sourcery and cubic on #109.
    report = _audit({**BASES["corporate_loans"], "claimed_price": "4"})
    assert report["allowed"] is False
    assert "convertible_note" in report["blocks"][0]


# --- Round 2 of the #109 review ---------------------------------------------


class _Hidden(str):
    """A text key whose own __hash__ is not its text's, so a lookup by the
    plain name misses it, while JSON writes it as that name."""

    def __hash__(self):
        return 0

    def __eq__(self, other):
        return str.__eq__(self, other)


class TestClaimedChecksOnEarlyExits:
    """Sourcery, cubic and CodeRabbit on #109: the exit for an intent with
    none of the action's checks, and the one before claim selection, list
    the claimed checks of other actions in checks_not_run too."""

    def test_no_check_of_the_action(self):
        report = _audit({"action": "trade_tax", **_fields("invoice_tds")})
        assert report["allowed"] is False
        assert report["checks_run"] == []
        assert report["checks_not_run"] == TaxPreFlight._compute_checks_not_run("trade_tax", []) + ["invoice_tds"]

    def test_no_handler_for_a_check_of_the_action(self):
        preflight = TaxPreFlight()
        del preflight._handlers["_check_economic_nexus"]
        report = preflight.audit_transaction({**BASES["economic_nexus"], **_fields("worker_classification")})
        assert report["allowed"] is False
        assert report["checks_not_run"] == (
            TaxPreFlight._compute_checks_not_run("economic_nexus", []) + ["worker_classification"]
        )

    def test_without_a_claim_the_list_is_the_actions(self):
        report = _audit({"action": "trade_tax", "amount": "5"})
        assert report["allowed"] is False
        assert report["checks_not_run"] == TaxPreFlight._compute_checks_not_run("trade_tax", [])


# Values the snapshot reads that are not text. bytes is refused by the
# snapshot itself (see TestOnlyTypesTheAuditReads).
NOT_TEXT = [False, True, 0, 1.5, {}, [], ["f&o"], ("f&o",)]


class TestSetoffSourcesThatAreNotText:
    """CodeRabbit on #109: loss_head=False passed every gate and raised in
    SpeculationGuard (False.lower()), on any action once a set-off claim
    starts the check. A source that is not text is refused."""

    @pytest.mark.parametrize("key", ["loss_head", "offset_head"])
    @pytest.mark.parametrize("value", NOT_TEXT, ids=repr)
    @pytest.mark.parametrize("host", list(BASES))
    def test_it_blocks_on_every_intent(self, host, key, value):
        intent = {**BASES[host], **_fields("trader_setoff"), key: value}
        report = _audit(intent)
        assert report["allowed"] is False
        assert "trader_setoff" in report["checks_run"]
        label = "Loss source" if key == "loss_head" else "Profit source"
        assert f"{label} must be text, not {type(value).__name__}." in " ".join(report["blocks"])
        assert _diagnose(intent).status is TaxDiagnosticStatus.BLOCKED

    def test_bytes_are_refused_by_the_guard_too(self):
        res = SpeculationGuard().verify_setoff(b"f&o", "5000", "capital_gains")
        assert res["error"] == "Loss source must be text, not bytes."
        report = _audit({**BASES["invoice_tds"], **_fields("trader_setoff"), "loss_head": b"f&o"})
        assert report["blocks"] == _refusal("a value is of type bytes, which the audit does not read")

    def test_the_guard_refuses_and_records_the_input(self):
        res = SpeculationGuard().verify_setoff(False, "5000", "f&o")
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "INVALID_INPUT"
        assert res["audit_trace"]["inputs"] == {"loss_source": "False", "profit_source": "f&o"}
        assert SpeculationGuard.to_diagnostic(res).status is TaxDiagnosticStatus.BLOCKED

    def test_a_text_subclass_is_read_as_its_plain_text(self):
        class Says(str):
            def lower(self):
                return "intraday"

        report = TaxPreFlight().audit_transaction({**BASES["trader_setoff"], "loss_head": Says("f&o")})
        assert report["allowed"] is True, report["blocks"]


def _nested(kind, levels):
    value = "x"
    for _ in range(levels):
        value = {"k": value} if kind is dict else kind([value])
    return value


def _refusal(reason):
    return [f"TaxPreFlight could not read the intent: {reason}."]


class TestTheSnapshotIsDeep:
    """cubic on #109: nested dicts, lists and tuples are rebuilt from their
    stored entries too, and text keys become plain text."""

    def test_nested_sales_data_is_read_from_storage(self):
        class Says(dict):
            def __getitem__(self, key):
                return "100" if key == "amount" else dict.__getitem__(self, key)

            def get(self, key, default=None):
                return "100" if key == "amount" else dict.get(self, key, default)

        intent = {
            **BASES["economic_nexus"], "sales_data": Says(amount="600000", transactions=0),
            "claimed_collects_tax": False,
        }
        assert json.loads(json.dumps(intent))["sales_data"]["amount"] == "600000"
        report = TaxPreFlight().audit_transaction(intent)
        assert report["allowed"] is False

    def test_a_change_to_a_nested_value_during_the_audit_is_not_seen(self):
        preflight = TaxPreFlight()
        facts = dict(EMPLOYEE_FACTS)
        intent = {**BASES["invoice_tds"], "worker_type": "W2", "worker_facts": facts}
        original = preflight._handlers["_check_invoice_tds"]

        def mutate(snapshot, report):
            facts.update(provides_tools=False, reimburses_expenses=False, indefinite_relationship=False)
            return original(snapshot, report)

        preflight._handlers["_check_invoice_tds"] = mutate
        report = preflight.audit_transaction(intent)
        assert report["allowed"] is True, report["blocks"]
        assert report["checks_run"] == ["invoice_tds", "worker_classification"]

    def test_a_key_that_hides_from_lookup_is_still_a_claim(self):
        intent = {**BASES["economic_nexus"], _Hidden("worker_type"): "1099", _Hidden("worker_facts"): EMPLOYEE_FACTS}
        assert "worker_type" in json.loads(json.dumps(intent))
        assert not dict.__contains__(intent, "worker_type")
        report = TaxPreFlight().audit_transaction(intent)
        assert report["allowed"] is False
        assert report["checks_run"] == ["economic_nexus", "worker_classification"]

    def test_a_nested_key_that_hides_from_lookup_is_read(self):
        facts = {_Hidden(key): value for key, value in EMPLOYEE_FACTS.items()}
        report = TaxPreFlight().audit_transaction({**BASES["invoice_tds"], "worker_type": "W2", "worker_facts": facts})
        assert report["allowed"] is True, report["blocks"]
        report = TaxPreFlight().audit_transaction({**BASES["invoice_tds"], "worker_type": "1099", "worker_facts": facts})
        assert report["allowed"] is False

    def test_two_keys_with_the_same_text_are_refused(self):
        intent = {**BASES["invoice_tds"], "worker_type": "W2", _Hidden("worker_type"): "1099", "worker_facts": EMPLOYEE_FACTS}
        report = TaxPreFlight().audit_transaction(intent)
        assert report["allowed"] is False
        assert report["blocks"] == _refusal("two of its keys are the same text")

    def test_two_nested_keys_with_the_same_text_are_refused(self):
        facts = {**EMPLOYEE_FACTS, _Hidden("provides_tools"): False}
        report = TaxPreFlight().audit_transaction({**BASES["worker_classification"], "worker_facts": facts})
        assert report["blocks"] == _refusal("two of its keys are the same text")

    @pytest.mark.parametrize("kind", [list, tuple, dict], ids=lambda kind: kind.__name__)
    def test_nesting_to_the_bound_is_read_and_one_level_more_is_refused(self, kind):
        report = TaxPreFlight().audit_transaction({**BASES["invoice_tds"], "memo": _nested(kind, MAX_DEPTH - 1)})
        assert report["allowed"] is True, report["blocks"]
        report = TaxPreFlight().audit_transaction({**BASES["invoice_tds"], "memo": _nested(kind, MAX_DEPTH)})
        assert report["allowed"] is False
        assert report["blocks"] == _refusal(f"it is nested more than {MAX_DEPTH} levels deep, or is cyclic")

    def test_a_cyclic_value_is_refused(self):
        loop = []
        loop.append(loop)
        report = TaxPreFlight().audit_transaction({**BASES["invoice_tds"], "memo": loop})
        assert report["blocks"] == _refusal(f"it is nested more than {MAX_DEPTH} levels deep, or is cyclic")

    def test_a_shared_container_at_every_level_is_refused(self):
        value = ["x"]
        for _ in range(40):
            value = [value, value]
        report = TaxPreFlight().audit_transaction({**BASES["invoice_tds"], "memo": value})
        assert report["blocks"] == _refusal(f"it holds more than {MAX_VALUES} values")

    def test_values_to_the_bound_are_read_and_one_more_is_refused(self):
        # The intent, the list and each item are one value each.
        assert len(TaxPreFlight._snapshot({"memo": ["x"] * (MAX_VALUES - 2)})["memo"]) == MAX_VALUES - 2
        with pytest.raises(ValueError, match=f"more than {MAX_VALUES} values"):
            TaxPreFlight._snapshot({"memo": ["x"] * (MAX_VALUES - 1)})

    def test_the_copy_is_plain(self):
        class Facts(dict):
            pass

        class Dates(list):
            pass

        snapshot = TaxPreFlight._snapshot({_Hidden("a"): Facts(b=Dates([("c",)]))})
        assert type(next(iter(snapshot))) is str
        assert type(snapshot["a"]) is dict
        assert type(snapshot["a"]["b"]) is list
        assert type(snapshot["a"]["b"][0]) is tuple


# --- Review round 3: plain scalars, text keys, presence, safe text ---------


def _raise(*_args, **_kwargs):
    raise RuntimeError("hostile")


_HOSTILE_DUNDERS = (
    "__str__", "__repr__", "__format__", "__eq__", "__ne__", "__lt__", "__gt__", "__le__", "__ge__",
    "__bool__", "__len__", "__iter__", "__contains__", "__getitem__", "__float__", "__int__", "__index__",
    "__abs__", "__neg__", "__add__", "__sub__", "__mul__", "__truediv__", "__round__",
)
_HOSTILE_TEXT_METHODS = (
    "lower", "upper", "strip", "casefold", "isascii", "isdigit", "encode", "replace", "split",
    "startswith", "endswith", "bit_length", "as_tuple", "is_finite",
)


def _hostile(base):
    """A subclass of base (or a plain object) whose own methods all raise."""
    namespace = {name: _raise for name in _HOSTILE_DUNDERS + _HOSTILE_TEXT_METHODS}
    namespace["__hash__"] = base.__hash__
    return type(f"Hostile{base.__name__.title()}", (base,), namespace)


_HostileStr = _hostile(str)
_HostileInt = _hostile(int)
_HostileFloat = _hostile(float)
_HostileDecimal = _hostile(Decimal)
_HostileObject = _hostile(object)


def _type_name(value):
    """A test id that reads nothing but the value's type."""
    return type(value).__name__


def _scalar_paths(intent):
    """The path of every scalar field (not the action), nested ones included."""
    for key, value in intent.items():
        if key == "action":
            continue
        if isinstance(value, dict):
            for name, item in value.items():
                if not isinstance(item, (dict, list)):
                    yield (key, name), item
        elif not isinstance(value, (list, tuple)):
            yield (key,), value


def _replaced(intent, path, value):
    """intent with the value at path replaced, every container a fresh copy."""
    changed = copy.deepcopy(intent)
    target = changed
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return changed


def _subclass_pairs(value):
    """(hostile subclass, the plain value it stores) for one base value."""
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, str):
        pairs = [(_HostileStr(value), value)]
        if re.fullmatch(r"\d+(\.\d+)?", value):
            pairs.append((_HostileDecimal(value), Decimal(value)))
        return pairs
    if isinstance(value, int):
        return [(_HostileInt(value), value), (_HostileFloat(value), float(value)), (_HostileDecimal(value), Decimal(value))]
    return []


def _hosted(check, host_check):
    """The check's base on its own action, or its fields carried by another action's base."""
    if host_check == check:
        return BASES[check]
    return {**BASES[host_check], **_fields(check)}


def _hosts(check):
    """The check itself, then one base of every other action."""
    others = {base["action"]: name for name, base in BASES.items() if base["action"] != BASES[check]["action"]}
    return [check] + sorted(others.values())


_SUBCLASS_CASES = [
    (check, host, path, index)
    for check in BASES
    for host in _hosts(check)
    for path, value in _scalar_paths(BASES[check])
    for index in range(len(_subclass_pairs(value)))
]


def _same_outcome(hostile_intent, plain_intent):
    """Both entry points give the hostile intent what they give the plain one."""
    preflight = TaxPreFlight()
    assert preflight.audit_transaction(hostile_intent) == preflight.audit_transaction(plain_intent)
    assert (
        preflight.audit_transaction_diagnostic(hostile_intent).to_dict()
        == preflight.audit_transaction_diagnostic(plain_intent).to_dict()
    )


class TestScalarSubclassesAreReadAsStored:
    """CodeAnt on #109: a str, int, float or Decimal subclass is read as the
    plain value it stores, as proof_ref hashing reads it, so its own methods
    (strip, upper, __eq__, __str__, comparisons) cannot change any check."""

    @pytest.mark.parametrize("check, host, path, index", _SUBCLASS_CASES, ids=repr)
    def test_a_subclass_whose_methods_raise_gives_the_plain_outcome(self, check, host, path, index):
        intent = _hosted(check, host)
        hostile, plain = _subclass_pairs(dict(_scalar_paths(BASES[check]))[path])[index]
        _same_outcome(_replaced(intent, path, hostile), _replaced(intent, path, plain))

    @pytest.mark.parametrize("check", list(BASES))
    def test_a_subclass_key_whose_methods_raise_gives_the_plain_outcome(self, check):
        def hostile_keys(value):
            if isinstance(value, dict):
                return {_HostileStr(key): hostile_keys(item) for key, item in value.items()}
            return value

        _same_outcome(hostile_keys(copy.deepcopy(BASES[check])), copy.deepcopy(BASES[check]))

    def test_a_category_that_shows_another_category_is_read_as_stored(self):
        # CodeAnt's case: stored PERSONAL_CONSUMPTION, shown as OFFICE_SUPPLIES.
        class ShowsOffice(str):
            def strip(self, *_args):
                return "OFFICE_SUPPLIES"

            def upper(self):
                return "OFFICE_SUPPLIES"

            def __str__(self):
                return "OFFICE_SUPPLIES"

            def __contains__(self, item):
                return False

        # On the invoice, the TDS claim matches the expense amount (10% of
        # 1000), so only the ITC check can block (CodeRabbit on #109).
        hosted = {**BASES["invoice_tds"], **_fields("expense_itc"), "claimed_deduction": "100"}
        assert TaxPreFlight().audit_transaction({**hosted, "expense_category": "office_supplies"})["allowed"] is True
        for intent in (BASES["expense_itc"], hosted):
            lying = {**intent, "expense_category": ShowsOffice("PERSONAL_CONSUMPTION")}
            plain = {**intent, "expense_category": "PERSONAL_CONSUMPTION"}
            report = TaxPreFlight().audit_transaction(lying)
            assert "expense_itc" in report["checks_run"]
            assert report["blocks"] == ["ITC is blocked for personal consumption."]
            assert report == TaxPreFlight().audit_transaction(plain)

    @pytest.mark.parametrize("kind", [int, float, Decimal], ids=lambda kind: kind.__name__)
    def test_an_amount_that_shows_a_smaller_amount_is_read_as_stored(self, kind):
        # Stored 600000 (over the CA threshold), shown as 100 everywhere.
        class ShowsSmall(kind):
            def __str__(self):
                return "100"

            __repr__ = __str__

            def __format__(self, spec):
                return "100"

            def __lt__(self, other):
                return True

            def __le__(self, other):
                return True

            def __gt__(self, other):
                return False

            def __ge__(self, other):
                return False

            def __int__(self):
                return 100

            def __float__(self):
                return 100.0

            def bit_length(self):
                return 7

        lying = {**NEXUS_BELOW, "sales_data": {"amount": ShowsSmall(600000), "transactions": 0}}
        plain = {**NEXUS_BELOW, "sales_data": {"amount": kind(600000), "transactions": 0}}
        report = TaxPreFlight().audit_transaction(lying)
        assert report["allowed"] is False
        assert report == TaxPreFlight().audit_transaction(plain)

    def test_a_round_or_tax_decision_that_says_it_is_accepted_is_read_as_stored(self):
        class SaysYes(str):
            def __eq__(self, other):
                return True

            __hash__ = str.__hash__

        round_report = TaxPreFlight().audit_transaction({**BASES["startup_valuation"], "investment_round": SaysYes("series_a")})
        assert round_report["allowed"] is False
        assert 'exactly "convertible_note"' in round_report["blocks"][0]
        decision = TaxPreFlight().audit_transaction({**NEXUS_BELOW, "tax_decision": SaysYes("collect")})
        assert decision["blocks"] == ['tax_decision accepts only "no_tax"; pass claimed_collects_tax as a boolean instead.']

    def test_a_subclass_holding_the_accepted_text_is_that_text(self):
        # A str subclass is read as its stored text everywhere, as the guards
        # have read text since #103; its own __eq__ is never asked.
        class SaysNo(str):
            def __eq__(self, other):
                return False

            __hash__ = str.__hash__

        assert TaxPreFlight().audit_transaction({**NEXUS_BELOW, "tax_decision": SaysNo("no_tax")})["allowed"] is True
        contradicted = TaxPreFlight().audit_transaction({**BASES["economic_nexus"], "tax_decision": _NoTax("no_tax")})
        assert contradicted["blocks"] == ['tax_decision "no_tax" contradicts claimed_collects_tax: True.']
        note = TaxPreFlight().audit_transaction({**BASES["startup_valuation"], "investment_round": SaysNo("convertible_note")})
        assert note["allowed"] is True, note["blocks"]
        assert note["checks_run"] == ["startup_valuation"]

    def test_the_snapshot_holds_plain_values(self):
        snapshot = TaxPreFlight._snapshot({
            "a": _HostileStr("x"), "b": _HostileInt(5), "c": _HostileFloat(1.5), "d": _HostileDecimal("2.5"),
            "e": True, "f": None, "g": [_HostileStr("y")], "h": (_HostileInt(7),),
        })
        assert [type(snapshot[key]) for key in "abcdef"] == [str, int, float, Decimal, bool, type(None)]
        assert snapshot == {"a": "x", "b": 5, "c": 1.5, "d": Decimal("2.5"), "e": True, "f": None, "g": ["y"], "h": (7,)}
        assert type(snapshot["g"][0]) is str
        assert type(snapshot["h"][0]) is int


class _Shadow:
    """cubic on #109: a key that hashes as "worker_type" and, after its first
    two comparisons, says it is "worker_type", so a later lookup finds its
    value instead of the stored "worker_type" entry."""

    def __init__(self):
        self.compared = 0

    def __hash__(self):
        return hash("worker_type")

    def __eq__(self, other):
        self.compared += 1
        return self.compared > 2


NON_TEXT_KEYS = [0, 1, 1.5, True, False, None, ("worker_type",), b"worker_type", frozenset({"worker_type"})]


class TestKeysMustBeText:
    """cubic on #109: a key that is not text is refused, at any depth,
    before it is compared with any other key."""

    @pytest.mark.parametrize("key", NON_TEXT_KEYS, ids=repr)
    @pytest.mark.parametrize("where", ["top", "worker_facts", "sales_data", "list"])
    def test_a_key_that_is_not_text_is_refused(self, key, where):
        if where == "top":
            intent = {**BASES["worker_classification"], key: "x"}
        elif where == "worker_facts":
            intent = {**BASES["worker_classification"], "worker_facts": {**EMPLOYEE_FACTS, key: True}}
        elif where == "sales_data":
            intent = {**BASES["economic_nexus"], "sales_data": {"amount": "600000", "transactions": 0, key: 1}}
        else:
            intent = {**BASES["invoice_tds"], "memo": [{"note": "x"}, {key: "x"}]}
        expected = _refusal(f"a key is not text ({type(key).__name__})")
        assert TaxPreFlight().audit_transaction(intent)["blocks"] == expected
        result = TaxPreFlight().audit_transaction_diagnostic(intent)
        assert result.status is TaxDiagnosticStatus.BLOCKED
        assert TaxPreFlight.report_view(result)["blocks"] == expected

    def test_a_key_that_later_stands_for_a_text_key_is_refused(self):
        shadow = _Shadow()
        intent = {shadow: "W2", "action": "hire", "worker_type": "1099", "worker_facts": EMPLOYEE_FACTS}
        before = shadow.compared
        report = TaxPreFlight().audit_transaction(intent)
        assert report["allowed"] is False
        assert report["blocks"] == _refusal("a key is not text (_Shadow)")
        # Refused before it was compared with any key.
        assert shadow.compared == before

    def test_a_copy_that_raises_is_refused(self, monkeypatch):
        # Every read in the copy is a base type's own; anything else that
        # raises still refuses the intent instead of escaping.
        def broken(cls, value, depth, budget):
            raise RuntimeError("broken")

        monkeypatch.setattr(TaxPreFlight, "_copy_plain", classmethod(broken))
        report = TaxPreFlight().audit_transaction(BASES["invoice_tds"])
        assert report["blocks"] == _refusal("it raised RuntimeError while it was copied")


class _SaysEmpty:
    """An object whose own __eq__ / __ne__ say it is ""."""

    def __eq__(self, other):
        return other == ""

    def __ne__(self, other):
        return other != ""

    __hash__ = object.__hash__


class TestRequiredFieldsUseTheRealType:
    """CodeRabbit on #109: the field gate counts a value as _claims() does,
    so a value's own __ne__ is never called."""

    def test_a_source_whose_comparisons_raise_does_not_escape(self):
        class NeRaises(str):
            __eq__ = __ne__ = _raise
            __hash__ = str.__hash__

        invoice = {**BASES["invoice_tds"], "offset_head": "capital_gains", "loss_amount": "5000"}
        _same_outcome({**invoice, "loss_head": NeRaises("f&o")}, {**invoice, "loss_head": "f&o"})

    def test_an_object_that_says_it_is_empty_is_still_a_value(self):
        # The gate counts it as present; the snapshot refuses its type.
        assert TaxPreFlight()._has_field({"loss_head": _SaysEmpty()}, "loss_head") is True
        for intent in (BASES["trader_setoff"], {**BASES["invoice_tds"], **_fields("trader_setoff")}):
            report = TaxPreFlight().audit_transaction({**intent, "loss_head": _SaysEmpty()})
            assert report["blocks"] == _refusal("a value is of type _SaysEmpty, which the audit does not read")

    @pytest.mark.parametrize("value", [False, 0, 0.0, {}, [], (), _SaysEmpty(), _HostileObject()], ids=_type_name)
    def test_values_that_are_not_none_or_empty_text_are_present(self, value):
        preflight = TaxPreFlight()
        assert preflight._has_field({"a": value}, "a") is True
        assert preflight._has_field({"a": {"b": value}}, "a.b") is True

    @pytest.mark.parametrize("value", [None, "", _HostileStr("")], ids=_type_name)
    def test_none_and_empty_text_are_absent(self, value):
        assert TaxPreFlight()._has_field({"a": value}, "a") is False


_OBJECT_CASES = [
    (check, host, path)
    for check in BASES
    for host in _hosts(check)
    for path, _ in _scalar_paths(BASES[check])
]


class _ClaimsText:
    """An object that only claims str through __class__ (#105)."""

    @property
    def __class__(self):
        return str


class _ClassRaises:
    """An object whose __class__ raises, so isinstance raises too."""

    @property
    def __class__(self):
        raise RuntimeError("no class")


class _Flips:
    """An amount whose str() gives 50000 first and 100000 after."""

    def __init__(self):
        self.calls = 0

    def __str__(self):
        self.calls += 1
        return "50000" if self.calls == 1 else "100000"


OTHER_TYPES = [
    ("object", _HostileObject), ("bytes", lambda: b"x"), ("date", lambda: date(2024, 1, 1)),
    ("claims_text", _ClaimsText), ("class_raises", _ClassRaises), ("flips", _Flips),
    ("mock", lambda: MagicMock(spec=str)),
]


def _other_type_refusal(value):
    return _refusal(f"a value is of type {type(value).__name__}, which the audit does not read")


class TestOnlyTypesTheAuditReads:
    """CodeRabbit on #109: a value of any type other than text, a number, a
    Decimal, bool, None, a list, a tuple or a dict is refused before any
    check runs, in any field of any check, alone or carried by another
    action, through both entry points. Such an object would be read through
    its own methods: it could raise, only claim str through __class__, or
    give each check a different value."""

    @pytest.mark.parametrize("name, make", OTHER_TYPES, ids=[name for name, _ in OTHER_TYPES])
    @pytest.mark.parametrize("check, host, path", _OBJECT_CASES, ids=repr)
    def test_it_is_refused(self, check, host, path, name, make):
        value = make()
        intent = _replaced(_hosted(check, host), path, value)
        expected = _other_type_refusal(value)
        assert TaxPreFlight().audit_transaction(intent)["blocks"] == expected
        result = TaxPreFlight().audit_transaction_diagnostic(intent)
        assert result.status is TaxDiagnosticStatus.BLOCKED
        assert TaxPreFlight.report_view(result)["blocks"] == expected

    def test_an_amount_that_reads_differently_is_refused_before_any_check(self):
        # CodeRabbit's case: TDS would read 50000 and ITC 100000.
        amount = _Flips()
        intent = {**BASES["invoice_tds"], **_fields("expense_itc"), "amount": amount, "tax_paid": "30000"}
        assert TaxPreFlight().audit_transaction(intent)["blocks"] == _other_type_refusal(amount)
        assert amount.calls == 0

    def test_text_fields_that_only_claim_text_are_refused(self):
        # CodeRabbit's cases: service_type reached isascii() in TDSGuard,
        # asset_type reached strip() in CapitalGainsGuard, and an
        # expense_category whose __class__ raises reached isinstance().
        invoice = {**BASES["worker_classification"], **_fields("invoice_tds"), "service_type": _ClaimsText()}
        gains = {**BASES["worker_classification"], **_fields("capital_gains"), "asset_type": _ClaimsText()}
        category = {**BASES["invoice_tds"], **_fields("expense_itc"), "expense_category": _ClassRaises()}
        for intent, kind in ((invoice, "_ClaimsText"), (gains, "_ClaimsText"), (category, "_ClassRaises")):
            expected = _refusal(f"a value is of type {kind}, which the audit does not read")
            assert TaxPreFlight().audit_transaction(intent)["blocks"] == expected
            assert TaxPreFlight().audit_transaction_diagnostic(intent).status is TaxDiagnosticStatus.BLOCKED

    def test_the_types_it_reads_are_kept(self):
        snapshot = TaxPreFlight._snapshot({
            "a": "x", "b": 1, "c": 1.5, "d": Decimal("2"), "e": True, "f": None, "g": [1], "h": (1,), "i": {"j": "k"},
        })
        assert snapshot == {"a": "x", "b": 1, "c": 1.5, "d": Decimal("2"), "e": True, "f": None, "g": [1], "h": (1,), "i": {"j": "k"}}


class TestSafeText:
    """cubic, CodeRabbit on #109: safe_text never raises."""

    @pytest.mark.parametrize("error", [RuntimeError, TypeError, ValueError, KeyError, AttributeError])
    def test_an_object_whose_str_raises_is_not_shown(self, error):
        class Raises:
            def __str__(self):
                raise error("no")

        assert safe_text(Raises()) == "<value that cannot be shown>"

    def test_a_text_or_number_subclass_is_shown_as_its_stored_value(self):
        assert safe_text(_HostileStr("f&o")) == "f&o"
        assert type(safe_text(_HostileStr("f&o"))) is str
        assert safe_text(_HostileStr("x" * 150)) == "x" * 100 + "..."

    def test_a_str_that_returns_a_hostile_str_is_shown_as_plain_text(self):
        class Wraps:
            def __str__(self):
                return _HostileStr("y" * 150)

        assert safe_text(Wraps()) == "y" * 100 + "..."

    @pytest.mark.parametrize("value, text", [
        (False, "False"), (True, "True"), (None, "None"), (0, "0"), (1.5, "1.5"), (Decimal("2.50"), "2.50"),
        (10 ** 5000, "<int too large to display>"), (_HostileInt(10 ** 5000), "<int too large to display>"),
        (_HostileInt(5), "5"), (_HostileFloat(1.5), "1.5"), (_HostileDecimal("2.50"), "2.50"),
    ], ids=_type_name)
    def test_other_values_keep_their_text(self, value, text):
        assert safe_text(value) == text

    def test_a_source_that_lowers_to_a_name_but_cannot_be_shown_is_refused(self):
        # CodeRabbit's case: lower() gives "f&o", __str__ raises.
        class Source:
            def lower(self):
                return "f&o"

            def __str__(self):
                raise RuntimeError("no")

        result = SpeculationGuard().verify_setoff(Source(), "5000", "capital_gains")
        assert result["verified"] is False
        assert result["error"] == "Loss source must be text, not Source."
        assert result["audit_trace"]["inputs"]["loss_source"] == "<value that cannot be shown>"
        report = TaxPreFlight().audit_transaction({**BASES["invoice_tds"], **_fields("trader_setoff"), "loss_head": Source()})
        assert report["allowed"] is False

    def test_numbers_and_guard_messages_do_not_raise(self):
        assert parse_decimal_field(_HostileObject(), "amount") == (None, "amount must be a numeric value.")
        guard, hostile = CapitalGainsGuard(), _HostileObject()
        with pytest.raises(ValueError, match="<value that cannot be shown>"):
            guard.determine_term(hostile, "2025-01-15", "equity")
        with pytest.raises(ValueError, match="<value that cannot be shown>"):
            guard.determine_term("2023-01-01", "2025-01-15", hostile)
        result = TDSGuard().calculate_deduction(_HostileObject(), "50000", "60000", claimed_deduction="5000")
        assert result["verified"] is False
        assert "<value that cannot be shown>" in result["error"]


# --- Review round 5: a refused type's name runs no caller code -------------

_NAME_CALLS: list = []


def _named(name, effect):
    """A class named `name` whose metaclass defines __name__ as effect()."""

    class Meta(type):
        @property
        def __name__(cls):
            _NAME_CALLS.append(name)
            return effect()

    return Meta(name, (), {})


def _exits():
    raise SystemExit("from __name__")


def _interrupts():
    raise KeyboardInterrupt


def _generator_exit():
    raise GeneratorExit


def _runtime_error():
    raise RuntimeError("from __name__")


def _lies():
    return "str"


NAME_EFFECTS = [
    ("system_exit", _exits), ("keyboard_interrupt", _interrupts), ("generator_exit", _generator_exit),
    ("runtime_error", _runtime_error), ("lies", _lies),
]


def _value_at(where, value):
    if where == "top":
        return {**BASES["worker_classification"], "worker_type": value}
    if where == "nested":
        return {**BASES["worker_classification"], "worker_facts": {**EMPLOYEE_FACTS, "provides_tools": value}}
    if where == "hosted":
        return {**BASES["invoice_tds"], **_fields("expense_itc"), "expense_category": value}
    return {**BASES["invoice_tds"], "memo": ["x", value]}


def _key_at(where, key):
    if where == "top":
        return {**BASES["worker_classification"], key: "x"}
    return {**BASES["worker_classification"], "worker_facts": {**EMPLOYEE_FACTS, key: True}}


def _both_refuse(intent, expected):
    assert TaxPreFlight().audit_transaction(intent)["blocks"] == expected
    result = TaxPreFlight().audit_transaction_diagnostic(intent)
    assert result.status is TaxDiagnosticStatus.BLOCKED
    assert TaxPreFlight.report_view(result)["blocks"] == expected


class _LoudName(str):
    """A name whose own text methods exit the interpreter."""

    def __str__(self):
        raise SystemExit("str")

    def __format__(self, spec):
        raise SystemExit("format")

    def __repr__(self):
        raise SystemExit("repr")


class _HidesBase(type):
    """A metaclass whose mro() leaves out the class's real base."""

    def mro(cls):
        return [cls, object]


class TestTypeNamesRunNoCallerCode:
    """cubic on #109: the refusal read a refused type's name through its
    metaclass, so a metaclass that defines __name__ could run code there or
    raise SystemExit out of the audit; 0.3.0 blocked such intents. The name
    is now read from the type itself."""

    @pytest.mark.parametrize("effect_name, effect", NAME_EFFECTS, ids=[name for name, _ in NAME_EFFECTS])
    @pytest.mark.parametrize("where", ["top", "nested", "hosted", "list"])
    def test_a_value_is_refused_without_running_its_metaclass(self, where, effect_name, effect):
        _NAME_CALLS.clear()
        value = _named("Odd", effect)()
        _both_refuse(_value_at(where, value), _refusal("a value is of type Odd, which the audit does not read"))
        assert _NAME_CALLS == []

    @pytest.mark.parametrize("effect_name, effect", NAME_EFFECTS, ids=[name for name, _ in NAME_EFFECTS])
    @pytest.mark.parametrize("where", ["top", "worker_facts"])
    def test_a_key_is_refused_without_running_its_metaclass(self, where, effect_name, effect):
        _NAME_CALLS.clear()
        key = _named("OddKey", effect)()
        _both_refuse(_key_at(where, key), _refusal("a key is not text (OddKey)"))
        assert _NAME_CALLS == []

    def test_a_name_stored_as_a_str_subclass_is_shown_as_its_text(self):
        kind = type("Plain", (), {})
        kind.__name__ = _LoudName("Shown")
        _both_refuse(_value_at("top", kind()), _refusal("a value is of type Shown, which the audit does not read"))
        _both_refuse(_key_at("top", kind()), _refusal("a key is not text (Shown)"))

    @pytest.mark.parametrize("length", [0, 1, 99, 100, 101, 10_000])
    def test_a_long_name_is_cut_at_100_characters(self, length):
        name = "N" * length
        shown = name if length <= 100 else name[:100] + "..."
        value = type(name, (), {})()
        _both_refuse(_value_at("top", value), _refusal(f"a value is of type {shown}, which the audit does not read"))

    def test_a_str_subclass_whose_mro_leaves_out_str_is_refused(self):
        # Its mro() hides str, so it is not read as text: it is refused,
        # even holding exactly the accepted round.
        hidden = _HidesBase("Hidden", (str,), {})("convertible_note")
        intent = {**BASES["startup_valuation"], "investment_round": hidden}
        _both_refuse(intent, _refusal("a value is of type Hidden, which the audit does not read"))

    def test_an_intent_whose_mro_leaves_out_dict_is_refused(self):
        hidden = _HidesBase("HiddenDict", (dict,), {})(BASES["worker_classification"])
        report = TaxPreFlight().audit_transaction(hidden)
        assert report["allowed"] is False
        assert report["blocks"] == ["TaxPreFlight requires a non-empty intent payload with an explicit action."]


# --- Review round 6: a stored name whose class hides str -------------------

_TEXT_METHODS = [
    "__str__", "__repr__", "__format__", "__len__", "__iter__", "__getitem__", "__hash__",
    "__eq__", "__add__", "__mod__", "__contains__", "__bool__",
]


def _hidden_name(text, effect):
    """A str subclass holding `text` whose mro() leaves out str and whose
    text methods record the call and then run effect()."""

    def method(label):
        def run(self, *args, **kwargs):
            _NAME_CALLS.append(label)
            return effect()
        return run

    kind = _HidesBase("HiddenName", (str,), {label: method(label) for label in _TEXT_METHODS})
    return kind(text)


def _kind_named(name):
    kind = type("Plain", (), {})
    kind.__name__ = name
    return kind


class TestHiddenTextNamesRunNoCallerCode:
    """Devin on #109: a name stored as a str subclass whose metaclass leaves
    str out of its mro() was not seen as text, so safe_text() called its own
    __str__, and a SystemExit from it escaped both audit APIs. The name's
    characters are now copied into a plain str without calling its methods."""

    @pytest.mark.parametrize("effect_name, effect", NAME_EFFECTS, ids=[name for name, _ in NAME_EFFECTS])
    @pytest.mark.parametrize("where", ["top", "nested", "hosted", "list"])
    def test_a_value_is_refused_without_running_its_name_methods(self, where, effect_name, effect):
        _NAME_CALLS.clear()
        value = _kind_named(_hidden_name("Shown", effect))()
        _both_refuse(_value_at(where, value), _refusal("a value is of type Shown, which the audit does not read"))
        assert _NAME_CALLS == []

    @pytest.mark.parametrize("effect_name, effect", NAME_EFFECTS, ids=[name for name, _ in NAME_EFFECTS])
    @pytest.mark.parametrize("where", ["top", "worker_facts"])
    def test_a_key_is_refused_without_running_its_name_methods(self, where, effect_name, effect):
        _NAME_CALLS.clear()
        key = _kind_named(_hidden_name("ShownKey", effect))()
        _both_refuse(_key_at(where, key), _refusal("a key is not text (ShownKey)"))
        assert _NAME_CALLS == []

    @pytest.mark.parametrize("length", [0, 1, 99, 100, 101, 10_000])
    def test_a_long_hidden_name_is_cut_at_100_characters(self, length):
        _NAME_CALLS.clear()
        name = "N" * length
        shown = name if length <= 100 else name[:100] + "..."
        value = _kind_named(_hidden_name(name, _exits))()
        _both_refuse(_value_at("top", value), _refusal(f"a value is of type {shown}, which the audit does not read"))
        assert _NAME_CALLS == []

    def test_a_name_that_only_claims_str_cannot_be_stored(self):
        # What the copy relies on: the interpreter stores only real text as
        # a type's name, so an object that claims str through __class__ is
        # refused when it is set, before any audit reads it.
        class ClaimsText:
            __class__ = property(lambda self: str)

        kind = type("Plain", (), {})
        with pytest.raises(TypeError):
            kind.__name__ = ClaimsText()
        assert type.__dict__["__name__"].__get__(kind) == "Plain"
