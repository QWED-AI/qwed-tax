"""RemittanceGuard purpose screen: whole-word prohibited match, closed
purpose vocabulary (#66 item 4)."""

import pytest

from qwed_tax import TaxPreFlight
from qwed_tax.diagnostics import TaxDiagnosticStatus
from qwed_tax.guards.remittance_guard import RemittanceGuard


def _check(purpose, amount="1000", usage="0"):
    res = RemittanceGuard().verify_lrs_limit(amount, purpose, usage)
    return res, RemittanceGuard.to_diagnostic(res)


@pytest.mark.parametrize(
    "purpose",
    ["gambling", "online gambling", "Online-Gambling", "ONLINEGAMBLING", "betting", "sports betting",
     "SPORTSBETTING", "casino", "Casinos", "lottery tickets", "lotteries", "horse racing", "horse race",
     "sweepstakes", "margin trading", "MARGIN_TRADING", "margin-trading", "MARGINTRADING", "margin calls",
     "football pools", "banned magazines", "forex trading", "online gaming", "poker", "wager"],
)
def test_prohibited_purposes_are_blocked(purpose):
    # On main, "margin trading", "betting", "casino" and "online gaming"
    # matched nothing and verified.
    res, diag = _check(purpose)
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "PROHIBITED"
    assert diag.status is TaxDiagnosticStatus.BLOCKED


@pytest.mark.parametrize(
    "purpose",
    ["EMBRACING NEW MARKETS - BUSINESS TRAVEL", "TERRACING WORK FOR FAMILY HOME", "embracing", "terracing",
     "BRACING", "racingcar", "betterment course"],
)
def test_words_that_merely_contain_a_prohibited_word_are_not_prohibited(purpose):
    # On main, "EMBRACING" and "TERRACING" contained "RACING" and were
    # classed PROHIBITED. They are not recognised purpose codes either, so
    # they fail closed as UNKNOWN_PURPOSE rather than being labelled
    # prohibited.
    res, diag = _check(purpose)
    assert res["audit_trace"]["outcome"] == "UNKNOWN_PURPOSE"
    assert diag.status is TaxDiagnosticStatus.UNVERIFIABLE


@pytest.mark.parametrize(
    "purpose, canonical",
    [("education", "EDUCATION"), ("EDUCATION", "EDUCATION"), ("study abroad", "EDUCATION"),
     ("Medical Treatment", "MEDICAL_TREATMENT"), ("medical", "MEDICAL_TREATMENT"), ("business-travel", "BUSINESS_TRAVEL"),
     ("travel", "TRAVEL"), ("overseas tour package", "TOUR_PACKAGE"), ("gift", "GIFT"),
     ("family maintenance", "MAINTENANCE_OF_RELATIVES"), ("investment", "INVESTMENT"), ("  INVESTMENT  ", "INVESTMENT"),
     ("mutual_funds", "INVESTMENT"), ("property purchase", "PROPERTY_PURCHASE")],
)
def test_recognised_purposes_reach_the_limit_check(purpose, canonical):
    res, diag = _check(purpose)
    assert res["verified"] is True
    assert res["purpose"] == canonical
    assert diag.status is TaxDiagnosticStatus.VERIFIED


@pytest.mark.parametrize(
    "purpose",
    [
        "holiday fun", "misc", "education and fun", "investing",
        "educatoin", "EDUCATION!", "education/medical", "",
        "еducation",            # Cyrillic e
        "ｅducation",            # full-width e
        "edu​cation",           # zero-width space
        "x" * 10000,
        None, 123, ["education"],
    ],
    ids=lambda v: repr(v)[:24],
)
def test_unrecognised_purposes_fail_closed(purpose):
    res, diag = _check(purpose)
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "UNKNOWN_PURPOSE"
    assert diag.status is TaxDiagnosticStatus.UNVERIFIABLE
    assert diag.proof_ref is None


def test_prohibited_word_inside_a_recognised_looking_text_still_blocks():
    res, _ = _check("education and lottery")
    assert res["audit_trace"]["outcome"] == "PROHIBITED"


def test_limit_check_still_applies_to_recognised_purposes():
    res, _ = _check("investment", amount="200000", usage="100000")
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "LIMIT_EXCEEDED"


@pytest.mark.parametrize("purpose, allowed", [("margin trading", False), ("holiday fun", False), ("education", True)])
def test_preflight_remit_money(purpose, allowed):
    report = TaxPreFlight().audit_transaction(
        {"action": "remit_money", "remittance_amount_usd": "1000", "purpose": purpose, "fy_usage": "0"}
    )
    assert report["allowed"] is allowed
