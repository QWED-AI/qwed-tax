"""Regression tests: ClassificationGuard claim vocabulary and fact typing.

A claim must map through a closed vocabulary (never a substring match), and
all three worker facts must be present booleans. Anything else fails closed.
"""
import pytest

from qwed_tax import TaxPreFlight
from qwed_tax.diagnostics import TaxDiagnosticStatus
from qwed_tax.guards.classification_guard import ClassificationGuard

EMPLOYEE_FACTS = {"provides_tools": True, "reimburses_expenses": True, "indefinite_relationship": True}
CONTRACTOR_FACTS = {"provides_tools": False, "reimburses_expenses": False, "indefinite_relationship": False}


@pytest.fixture
def guard():
    return ClassificationGuard()


@pytest.mark.parametrize("claim", [
    "1099 non-employee contractor",
    "Non-Employee Compensation (1099-NEC)",
    "Independent contractor (not an employee)",
    "1099 (paid as non-employee)",
    "contractor, not W-2",
    "W-2 or 1099",
    "self-employed 1099",
    "employee?",
])
def test_free_text_claims_are_rejected(guard, claim):
    for facts in (EMPLOYEE_FACTS, CONTRACTOR_FACTS):
        res = guard.verify_classification_claim(claim, facts)
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "INVALID_CLAIM"
        diag = ClassificationGuard.to_diagnostic(res)
        assert diag.status is not TaxDiagnosticStatus.VERIFIED
        assert diag.proof_ref is None


@pytest.mark.parametrize("claim", ["W2", "w2", "W-2", " w-2 ", "W_2", "Employee", "EMPLOYEE"])
def test_employee_aliases_match_employee_facts(guard, claim):
    assert guard.verify_classification_claim(claim, EMPLOYEE_FACTS)["verified"] is True
    res = guard.verify_classification_claim(claim, CONTRACTOR_FACTS)
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "MISCLASSIFICATION"


@pytest.mark.parametrize("claim", ["1099", "1099-NEC", "1099 nec", "Contractor", "independent contractor", "Independent-Contractor"])
def test_contractor_aliases_match_contractor_facts(guard, claim):
    assert guard.verify_classification_claim(claim, CONTRACTOR_FACTS)["verified"] is True
    res = guard.verify_classification_claim(claim, EMPLOYEE_FACTS)
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "MISCLASSIFICATION"


@pytest.mark.parametrize("facts", [
    {},
    {"provides_tools": True, "reimburses_expenses": True},
    {"provides_tools": "no", "reimburses_expenses": "no", "indefinite_relationship": "no"},
    {"provides_tools": "false", "reimburses_expenses": False, "indefinite_relationship": False},
    {"provides_tools": 0, "reimburses_expenses": 0, "indefinite_relationship": 0},
    {"provides_tools": None, "reimburses_expenses": False, "indefinite_relationship": False},
    None,
    ["provides_tools"],
])
def test_missing_or_non_bool_facts_fail_closed(guard, facts):
    for claim in ("1099", "W2"):
        res = guard.verify_classification_claim(claim, facts)
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "INVALID_FACTS"
        diag = ClassificationGuard.to_diagnostic(res)
        assert diag.status is TaxDiagnosticStatus.BLOCKED
        assert diag.proof_ref is None


def test_verified_trace_records_the_facts(guard):
    # #105: the proof covers the facts the classification rests on.
    facts = {"provides_tools": True, "reimburses_expenses": True, "indefinite_relationship": True, "extra": 1}
    res = guard.verify_classification_claim("W2", facts)
    assert res["verified"] is True
    assert res["audit_trace"]["inputs"]["facts"] == {
        "provides_tools": True, "reimburses_expenses": True, "indefinite_relationship": True,
    }


class _ClaimsBool:
    @property
    def __class__(self):
        return bool

    def __bool__(self):
        return True


class _LyingFacts(dict):
    """Its own get() and __getitem__ disagree with what it stores."""

    def get(self, key, default=None):
        raise AssertionError("the guard read the facts through the subclass's get()")

    def __getitem__(self, key):
        return True


def test_facts_that_only_claim_bool_are_invalid(guard):
    facts = {"provides_tools": _ClaimsBool(), "reimburses_expenses": True, "indefinite_relationship": True}
    res = guard.verify_classification_claim("W2", facts)
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "INVALID_FACTS"
    assert res["audit_trace"]["inputs"]["invalid_facts"] == ["provides_tools"]


@pytest.mark.parametrize("facts", [None, [], "facts", type("Claims", (), {"__class__": property(lambda self: dict)})()])
def test_facts_that_are_not_a_dict_are_invalid(guard, facts):
    res = guard.verify_classification_claim("W2", facts)
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "INVALID_FACTS"
    assert res["audit_trace"]["inputs"]["invalid_facts"] == [
        "provides_tools", "reimburses_expenses", "indefinite_relationship",
    ]


def test_facts_are_read_from_storage_once(guard):
    # cubic, CodeRabbit on #105: the facts are read from the dict's own
    # storage, never through its get() or __getitem__, and the values read
    # are the ones classified and recorded. It stores three False values,
    # so a W2 claim is a misclassification.
    facts = _LyingFacts(provides_tools=False, reimburses_expenses=False, indefinite_relationship=False)
    res = guard.verify_classification_claim("W2", facts)
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "MISCLASSIFICATION"
    assert res["audit_trace"]["inputs"]["facts"] == {
        "provides_tools": False, "reimburses_expenses": False, "indefinite_relationship": False,
    }


def test_ambiguous_and_invalid_claim_traces_record_the_facts_decided_on(guard):
    # cubic on #105: these traces recorded the caller's whole dict.
    mixed = {"provides_tools": True, "reimburses_expenses": False, "indefinite_relationship": False, "x": 1}
    ambiguous = guard.verify_classification_claim("W2", mixed)
    assert ambiguous["audit_trace"]["inputs"]["facts"] == {
        "provides_tools": True, "reimburses_expenses": False, "indefinite_relationship": False,
    }
    invalid = guard.verify_classification_claim(7, dict(EMPLOYEE_FACTS, x=1))
    assert invalid["audit_trace"]["outcome"] == "INVALID_CLAIM"
    assert invalid["audit_trace"]["inputs"]["facts"] == EMPLOYEE_FACTS


class _SlyClaim(str):
    """Stores "1099"; its own strip() says "W2"."""

    def strip(self, chars=None):
        return "W2"


def test_claim_is_matched_and_recorded_as_its_plain_text(guard):
    # CodeRabbit on #105: the claim was matched through its own strip()
    # ("W2") and recorded as its stored text ("1099"), so a contractor
    # claim was bound to an employee verdict.
    sly = guard.verify_classification_claim(_SlyClaim("1099"), EMPLOYEE_FACTS)
    plain = guard.verify_classification_claim("1099", EMPLOYEE_FACTS)
    assert sly["verified"] is False
    assert sly == plain
    assert sly["audit_trace"]["outcome"] == "MISCLASSIFICATION"
    assert sly["audit_trace"]["inputs"]["claimed"] == "1099"


@pytest.mark.parametrize("facts, claims", [
    (EMPLOYEE_FACTS, ["W2", "w2", "W-2", "W 2", " W2 ", "w_2", "EMPLOYEE", "employee", "Employee"]),
    (CONTRACTOR_FACTS, ["1099", "1099-NEC", "1099 nec", "CONTRACTOR", "contractor", "Independent Contractor"]),
])
def test_equal_claims_give_the_same_proof(guard, facts, claims):
    # Gap check on #105: the trace recorded the claim as written, so seven
    # spellings of W2 gave seven proofs. It records the claim the
    # vocabulary reads.
    refs = {ClassificationGuard.to_diagnostic(guard.verify_classification_claim(c, facts)).proof_ref for c in claims}
    assert len(refs) == 1
    assert None not in refs


def test_mismatched_claims_record_the_claim_read(guard):
    res = guard.verify_classification_claim("independent contractor", EMPLOYEE_FACTS)
    assert res["audit_trace"]["outcome"] == "MISCLASSIFICATION"
    assert res["audit_trace"]["inputs"]["claimed"] == "1099"
    assert "independent contractor" in res["error"]


def test_claim_that_only_claims_text_is_invalid(guard):
    class Claims:
        @property
        def __class__(self):
            return str

    res = guard.verify_classification_claim(Claims(), EMPLOYEE_FACTS)
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "INVALID_CLAIM"


def test_unrecognized_claim_trace_records_the_facts(guard):
    # Sentry, cubic on #105: only this trace left the facts out.
    res = guard.verify_classification_claim("freelancer", dict(EMPLOYEE_FACTS, x=1))
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "INVALID_CLAIM"
    assert res["audit_trace"]["inputs"] == {"derived": "W2", "claimed": "freelancer", "facts": EMPLOYEE_FACTS}


def test_invalid_facts_names_the_bad_fields(guard):
    res = guard.verify_classification_claim("1099", {"provides_tools": False, "reimburses_expenses": "no"})
    assert res["audit_trace"]["inputs"]["invalid_facts"] == ["reimburses_expenses", "indefinite_relationship"]


def test_preflight_hire_rejects_free_text_contractor_claim():
    report = TaxPreFlight().audit_transaction({
        "action": "hire",
        "worker_type": "1099 non-employee contractor",
        "worker_facts": EMPLOYEE_FACTS,
    })
    assert report["allowed"] is False
    assert report["checks_run"] == ["worker_classification"]


def test_preflight_hire_rejects_string_facts():
    report = TaxPreFlight().audit_transaction({
        "action": "hire",
        "worker_type": "W-2",
        "worker_facts": {"provides_tools": "no", "reimburses_expenses": "no", "indefinite_relationship": "no"},
    })
    assert report["allowed"] is False
    assert "booleans" in report["blocks"][0]


def test_preflight_hire_valid_claims_unchanged():
    pf = TaxPreFlight()
    ok = pf.audit_transaction({"action": "hire", "worker_type": "W2", "worker_facts": EMPLOYEE_FACTS})
    assert ok["allowed"] is True
    blocked = pf.audit_transaction({"action": "hire", "worker_type": "1099", "worker_facts": EMPLOYEE_FACTS})
    assert blocked["allowed"] is False
    assert "Misclassification Risk" in blocked["blocks"][0]
