"""RelatedPartyGuard borrower roles use a closed vocabulary (#66 item 2)."""

import pytest

from qwed_tax import TaxPreFlight
from qwed_tax.guards.related_party_guard import RelatedPartyGuard


def _check(role, interest="8.5", market="8.0"):
    return RelatedPartyGuard().verify_loan_compliance("company", role, interest, market)


@pytest.mark.parametrize(
    "role",
    ["board member", "Board-Member", "BOARDMEMBER", "director", "Managing Director", "whole-time director",
     "independent_director", "DIRECTORS", "relative of director", "director relative", "partner",
     "partnership firm", "Holding Company Director", "nominee director"],
)
def test_section_185_roles_are_blocked(role):
    # On main, "board member" matched neither literal and verified.
    res = _check(role)
    assert res["verified"] is False
    assert res["risk"] == "SECTION_185_VIOLATION"


@pytest.mark.parametrize(
    "role",
    ["employee", "Employees", "subsidiary", "Subsidiary Company", "wholly-owned subsidiary",
     "WHOLLY_OWNED_SUBSIDIARY", "third party", "unrelated company", "unrelated-party", "  employee  "],
)
def test_permitted_roles_pass_the_section_185_screen(role):
    res = _check(role)
    assert res["verified"] is True


@pytest.mark.parametrize(
    "role",
    [
        "consultant", "shareholder", "promoter", "CEO", "company", "key managerial personnel", "",
        "employee!", "employee/contractor", "director's son",
        "dіrector",            # Cyrillic i
        "ｄirector",            # full-width d
        "employee​",           # zero-width space
        "x" * 10000,
        None, 123, ["employee"],
    ],
    ids=lambda v: repr(v)[:24],
)
def test_unknown_roles_fail_closed(role):
    res = _check(role)
    assert res["verified"] is False
    assert res["risk"] in ("UNKNOWN_BORROWER_ROLE", "SECTION_185_VIOLATION")


@pytest.mark.parametrize("role", ["consultant", "company", "", None, "dіrector"])
def test_unknown_roles_are_reported_as_unknown(role):
    assert _check(role)["risk"] == "UNKNOWN_BORROWER_ROLE"


def test_rate_rule_still_applies_to_permitted_roles():
    res = _check("employee", interest="7", market="8")
    assert res["verified"] is False
    assert res["risk"] == "SECTION_186_VIOLATION"


@pytest.mark.parametrize("role, allowed", [("board member", False), ("consultant", False), ("subsidiary", True)])
def test_preflight_corporate_loan(role, allowed):
    report = TaxPreFlight().audit_transaction({
        "action": "corporate_action", "lender_type": "company", "borrower_role": role,
        "interest_rate": "8.5", "market_rate": "8.0",
    })
    assert report["allowed"] is allowed
