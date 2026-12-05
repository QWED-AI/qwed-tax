"""#108: TaxPreFlight runs every check whose claim fields the intent
carries, not only the checks of its action, so no claim is ignored.

The action's checks run first, in its order; then the other checks the
intent claims, in a fixed order. Fields several checks share do not start
a check. A composite result binds that run, and only that run.
"""
import copy
import json

import pytest

from qwed_tax.canonical import MAX_DEPTH, MAX_VALUES
from qwed_tax.diagnostics import TaxDiagnosticResult, TaxDiagnosticStatus
from qwed_tax.guards.speculation_guard import SpeculationGuard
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
        False, True, 0, {}, [], ["no_tax"], _NoTax("no_tax"),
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
        assert result.status is not TaxDiagnosticStatus.VERIFIED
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


NOT_TEXT = [False, True, 0, 1.5, {}, [], ["f&o"], ("f&o",), b"f&o"]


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

    def test_a_key_that_raises_while_it_is_copied_is_refused(self):
        class Flaky:
            def __init__(self):
                self.calls = 0

            def __hash__(self):
                self.calls += 1
                if self.calls > 1:
                    raise RuntimeError("no hash")
                return 1

        intent = dict(BASES["invoice_tds"])
        intent[Flaky()] = "x"
        report = TaxPreFlight().audit_transaction(intent)
        assert report["blocks"] == _refusal("it raised RuntimeError while it was copied")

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
