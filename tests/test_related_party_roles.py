"""RelatedPartyGuard borrower roles use a closed vocabulary (#66 item 2)."""

import pytest

from qwed_tax import TaxPreFlight
from qwed_tax.guards.related_party_guard import RelatedPartyGuard

CYRILLIC_I = chr(0x456)
FULL_WIDTH_D = chr(0xFF44)
ZERO_WIDTH_SPACE = chr(0x200B)
DOTLESS_I = chr(0x131)


def _check(role, interest="8.5", market="8.0"):
    return RelatedPartyGuard().verify_loan_compliance("company", role, interest, market)


@pytest.mark.parametrize(
    "role",
    ["board member", "Board-Member", "BOARDMEMBER", "director", "Managing Director", "whole-time director",
     "independent_director", "DIRECTORS", "relative of director", "director relative", "partner",
     "partnership firm", "Holding Company Director", "nominee director",
     # punctuation and whitespace must not turn a Section 185 role into an unknown one (cubic)
     "director's son", "Director/Partner", "director.", "(director)", "director\tson", "DIRECTOR\n",
     "relatives", "Partners", "board-members",
     # compatibility and format characters fold before the marker check
     FULL_WIDTH_D + "irector", "dir" + ZERO_WIDTH_SPACE + "ector", "d" + DOTLESS_I + "rector"],
    ids=lambda v: repr(v)[:24],
)
def test_section_185_roles_are_blocked(role):
    # On main, "board member" matched neither literal and verified.
    res = _check(role)
    assert res["verified"] is False
    assert res["risk"] == "SECTION_185_VIOLATION"


@pytest.mark.parametrize(
    "role",
    ["employee", "Employees", "wholly-owned subsidiary", "WHOLLY_OWNED_SUBSIDIARY", "wholly owned subsidiaries",
     "Wholly Owned Subsidiary Company", "third party", "third parties", "unrelated company",
     "Unrelated Companies", "unrelated-party", "unrelated_parties", "  employee  "],
)
def test_permitted_roles_pass_the_section_185_screen(role):
    res = _check(role)
    assert res["verified"] is True


@pytest.mark.parametrize(
    "role",
    [
        "consultant", "shareholder", "promoter", "CEO", "company", "key managerial personnel", "",
        "employee!", "employee/contractor",
        # Section 185(3)(c) exempts only a wholly owned subsidiary (CodeAnt)
        "subsidiary", "Subsidiary Company", "subsidiaries", "step-down subsidiary",
        "d" + CYRILLIC_I + "rector",          # Cyrillic look-alike: no ASCII marker, not in vocabulary
        "employee" + ZERO_WIDTH_SPACE,
        "x" * 10000,
        None, 123, ["employee"],
    ],
    ids=lambda v: repr(v)[:24],
)
def test_unknown_roles_fail_closed(role):
    res = _check(role)
    assert res["verified"] is False
    assert res["risk"] == "UNKNOWN_BORROWER_ROLE"


@pytest.mark.parametrize(
    "role, risk",
    [("consultant", "UNKNOWN_BORROWER_ROLE"), (None, "UNKNOWN_BORROWER_ROLE"),
     ("director", "SECTION_185_VIOLATION"), ("employee", "INVALID_RATE_INPUT")],
)
def test_role_is_classified_before_rates_are_parsed(role, risk):
    # cubic: an unknown role with a malformed rate is still UNKNOWN_BORROWER_ROLE.
    assert _check(role, interest="not a rate", market="NaN")["risk"] == risk


def test_section_185_message_does_not_echo_the_raw_role():
    res = _check("director\nINJECTED LINE")
    assert res["risk"] == "SECTION_185_VIOLATION"
    assert "INJECTED" not in res["message"]
    assert "\n" not in res["message"]


def test_rate_rule_still_applies_to_permitted_roles():
    res = _check("employee", interest="7", market="8")
    assert res["verified"] is False
    assert res["risk"] == "SECTION_186_VIOLATION"


@pytest.mark.parametrize(
    "role, allowed",
    [("board member", False), ("director's son", False), ("consultant", False), ("subsidiary", False),
     ("wholly owned subsidiary", True)],
)
def test_preflight_corporate_loan(role, allowed):
    report = TaxPreFlight().audit_transaction({
        "action": "corporate_action", "lender_type": "company", "borrower_role": role,
        "interest_rate": "8.5", "market_rate": "8.0",
    })
    assert report["allowed"] is allowed
