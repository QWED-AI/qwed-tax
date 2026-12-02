"""RemittanceGuard purpose screen: whole-word prohibited match, closed
purpose vocabulary (#66 item 4)."""

import pytest

from qwed_tax import TaxPreFlight
from qwed_tax.diagnostics import TaxDiagnosticStatus
from qwed_tax.guards.remittance_guard import RemittanceGuard


CYRILLIC_E = chr(0x435)
CYRILLIC_A = chr(0x430)
FULL_WIDTH_E = chr(0xFF45)
FULL_WIDTH_G = chr(0xFF47)
ZERO_WIDTH_SPACE = chr(0x200B)


def _check(purpose, amount="1000", usage="0"):
    res = RemittanceGuard().verify_lrs_limit(amount, purpose, usage)
    return res, RemittanceGuard.to_diagnostic(res)


@pytest.mark.parametrize(
    "purpose",
    ["gambling", "online gambling", "Online-Gambling", "ONLINEGAMBLING", "betting", "sports betting",
     "SPORTSBETTING", "casino", "Casinos", "lottery tickets", "lotteries", "horse racing", "horse race",
     "sweepstakes", "margin trading", "MARGIN_TRADING", "margin-trading", "MARGINTRADING", "margin calls",
     "football pools", "banned magazines", "forex trading", "online gaming", "poker", "wager",
     # glued forms inside longer text (CodeRabbit)
     "payment for ONLINEGAMBLING", "SPORTSBETTING fees", "fees: margintrading",
     # inflections (cubic)
     "gambled", "gambler", "Gamblers", "wagered", "bettor", "BETTORS", "jackpots",
     # format and compatibility characters cannot hide a prohibited word
     "gamb" + ZERO_WIDTH_SPACE + "ling", FULL_WIDTH_G + "ambling", "online" + chr(0x2060) + "betting",
     # a format character between words reads as a separator (Devin)
     "lottery" + ZERO_WIDTH_SPACE + "tickets", "margin" + ZERO_WIDTH_SPACE + "trading",
     # betting forms of gaming
     "online gaming", "real money gaming", "gaming winnings",
     # a superscript or subscript marker next to the word separates it
     # before NFKC, which would otherwise fold it into a letter ("CASINOA")
     "casino\u00aa", "lottery\u00ba tickets", "gambling\u1d43",
     # one format character inside a word and one between words (CodeRabbit)
     "gamb" + ZERO_WIDTH_SPACE + "ling" + ZERO_WIDTH_SPACE + "tickets",
     "lot" + ZERO_WIDTH_SPACE + "tery" + chr(0x2060) + "tickets",
     "margin" + ZERO_WIDTH_SPACE + "tra" + ZERO_WIDTH_SPACE + "ding",
     "for " + ZERO_WIDTH_SPACE + "ca" + ZERO_WIDTH_SPACE + "sino" + ZERO_WIDTH_SPACE + " fees"],
    ids=lambda v: repr(v)[:24],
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
     "BRACING", "racingcar", "betterment course", "better education", "alphabet",
     # "gaming" alone is not a betting purpose (Devin)
     "business travel for a video gaming conference", "gaming", "real money transfer"],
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
     ("mutual_funds", "INVESTMENT"), ("property purchase", "PROPERTY_PURCHASE"),
     # aliases added after review (Sentry)
     ("study", "EDUCATION"), ("Studies abroad", "EDUCATION"), ("Purchase of property", "PROPERTY_PURCHASE"),
     ("medical expenses", "MEDICAL_TREATMENT")],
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
        CYRILLIC_E + "ducation",
        FULL_WIDTH_E + "ducation",
        "edu" + ZERO_WIDTH_SPACE + "cation",
        "g" + CYRILLIC_A + "mbling",       # Cyrillic look-alike: no ASCII word to match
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


@pytest.mark.parametrize(
    "amount, usage, field",
    [("1E-999999999", "0", "amount_usd"), ("1000", "1E-999999999", "financial_year_usage"),
     ("1E+1000", "0", "amount_usd"), ("0." + "0" * 1000 + "1", "0", "amount_usd")],
    ids=lambda v: v[:16],
)
def test_out_of_range_amounts_fail_closed_with_compact_evidence(amount, usage, field):
    # On main, an amount of "1E-99999999" verified with a 100 MB trace.
    res, diag = _check("education", amount=amount, usage=usage)
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "OUT_OF_RANGE"
    assert res["audit_trace"]["inputs"]["field"] == field
    assert len(str(res)) < 1000
    assert diag.status is TaxDiagnosticStatus.BLOCKED


@pytest.mark.parametrize(
    "amount, usage, field, raw",
    [("0E-1001", "0", "amount_usd", "0E-1001"), ("1000", "0E-1001", "financial_year_usage", "0E-1001"),
     ("1." + "0" * 1001, "0", "amount_usd", "1." + "0" * 1001), ("1E+1000", "0", "amount_usd", "1E+1000")],
    ids=lambda v: v[:16],
)
def test_out_of_range_evidence_reproduces_the_rejection(amount, usage, field, raw):
    # decimal_evidence recorded "0E-1001" as "0", which is in range, so the
    # trace could not reproduce the rejection (Devin, on the ITC sibling in #100).
    from decimal import Decimal

    from qwed_tax.numeric import within_exact_range

    res, _ = _check("education", amount=amount, usage=usage)
    trace = res["audit_trace"]
    assert (trace["outcome"], trace["inputs"]["field"]) == ("OUT_OF_RANGE", field)
    recorded = Decimal(trace["inputs"]["value"])
    assert recorded.as_tuple() == Decimal(raw).as_tuple()
    assert not within_exact_range(recorded)


@pytest.mark.parametrize(
    "amount, usage, outcome",
    [("-1E-999999999", "0", "NEGATIVE_AMOUNT"), ("1000", "-1E-999999999", "NEGATIVE_USAGE")],
    ids=lambda v: v[:16],
)
def test_negative_extremes_are_traced_compactly(amount, usage, outcome):
    res, diag = _check("education", amount=amount, usage=usage)
    assert res["audit_trace"]["outcome"] == outcome
    assert len(str(res)) < 1000
    assert diag.status is TaxDiagnosticStatus.BLOCKED


@pytest.mark.parametrize(
    "amount, outcome",
    # Just inside each side of the exact range (cubic): adjusted exponent 999,
    # and exactly 1000 decimal places.
    [("0." + "0" * 999 + "1", "WITHIN_LIMIT"), ("1E+999", "LIMIT_EXCEEDED")],
    ids=["1000 decimal places", "1E+999"],
)
def test_amounts_at_the_range_bound_are_still_checked(amount, outcome):
    res, _ = _check("education", amount=amount)
    assert res["audit_trace"]["outcome"] == outcome


@pytest.mark.parametrize("purpose, outcome", [("casino", "PROHIBITED"), ("holiday fun", "UNKNOWN_PURPOSE")])
def test_purpose_outcome_takes_precedence_over_out_of_range_amount(purpose, outcome):
    # cubic: a prohibited purpose keeps its FEMA Schedule I trace.
    res, _ = _check(purpose, amount="1E-999999999")
    assert res["audit_trace"]["outcome"] == outcome


@pytest.mark.parametrize(
    "amount, usage, outcome",
    [
        # In the default 28-digit context these sums rounded back to 250000
        # and passed (Sentry, cubic).
        ("1E-30", "250000", "LIMIT_EXCEEDED"),
        ("0." + "0" * 33 + "2", "249999." + "9" * 35, "LIMIT_EXCEEDED"),
        # Exactly at the limit still passes.
        ("0." + "0" * 34 + "1", "249999." + "9" * 35, "WITHIN_LIMIT"),
        ("0", "250000", "WITHIN_LIMIT"),
        # The headroom (250000 - usage) would need 1006 digits; the sum does not.
        ("0", "0." + "0" * 999 + "1", "WITHIN_LIMIT"),
        ("1E+6", "1E+3", "LIMIT_EXCEEDED"),
        # Here the sum itself needs 1006 digits, so it fails closed.
        ("250000", "0." + "0" * 999 + "1", "INEXACT"),
        # Padding zeros do not make an exact sum inexact (CodeRabbit).
        ("1000", "0E-1000", "WITHIN_LIMIT"),
        ("0E-1000", "250000", "WITHIN_LIMIT"),
        ("1000." + "0" * 999, "0E-1000", "WITHIN_LIMIT"),
        ("1000." + "0" * 999, "250000", "LIMIT_EXCEEDED"),
        # A carry that only adds zeros past the precision is exact (Devin).
        ("1E-1000", "0." + "9" * 1000, "WITHIN_LIMIT"),
        ("2E-1000", "0." + "9" * 1000, "INEXACT"),
        # A sum that needs more than 1000 digits cannot be computed exactly.
        ("9E+999", "1E-1000", "INEXACT"),
    ],
    ids=lambda v: v[:16],
)
def test_limit_sum_is_exact(amount, usage, outcome):
    res, diag = _check("education", amount=amount, usage=usage)
    assert res["audit_trace"]["outcome"] == outcome
    assert res["verified"] is (outcome == "WITHIN_LIMIT")
    if outcome == "INEXACT":
        assert diag.status is TaxDiagnosticStatus.BLOCKED


@pytest.mark.parametrize(
    "purpose",
    ["\uff34\uff25\uff32RACING WORK FOR FAMILY HOME", "EMB\uff32ACING", "\u0416RACING",
     "\u0436racing tickets", "casino\u00e9", "\uff42etterment",
     # a combining mark belongs to the letter before it (cubic)
     "casino\u0338", "lot\u0301tery tickets", "gam\u0336bling"],
    ids=lambda v: v.encode("unicode_escape").decode()[:20],
)
def test_letters_outside_a_z_stay_inside_their_word(purpose):
    # Devin: the raw pass split full-width "TER" from "RACING" and reported a
    # Schedule I ban for TERRACING. Letters of any script now stay in their
    # word, so these are free text, not prohibited purposes.
    res, _ = _check(purpose)
    assert res["audit_trace"]["outcome"] == "UNKNOWN_PURPOSE"


def test_format_characters_do_not_make_partial_words_prohibited():
    # Whole-word matching survives the soft breaks: no reading of these
    # spells a prohibited word on its own.
    for purpose in ["EMBRAC" + ZERO_WIDTH_SPACE + "ING", "better" + ZERO_WIDTH_SPACE + "ment",
                    "terra" + ZERO_WIDTH_SPACE + "cing work"]:
        res, _ = _check(purpose)
        assert res["audit_trace"]["outcome"] == "UNKNOWN_PURPOSE", purpose


@pytest.mark.parametrize(
    "text",
    [("a" + ZERO_WIDTH_SPACE) * 50000 + "casino", ("g" + ZERO_WIDTH_SPACE) * 50000,
     ("ga" + ZERO_WIDTH_SPACE + "m" + ZERO_WIDTH_SPACE) * 30000],
    ids=["single letters then casino", "repeated g", "repeated ga-m"],
)
def test_format_character_heavy_text_is_screened_cheaply(text):
    # Devin, cubic: the screen used to keep every candidate word, about
    # 173 MiB for a 200 KB input. Candidates are now generated on demand.
    import time
    import tracemalloc

    from qwed_tax.guards.remittance_guard import _is_prohibited

    tracemalloc.start()
    started = time.perf_counter()
    result = _is_prohibited(text)
    elapsed = time.perf_counter() - started
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert elapsed < 5
    assert peak < 32 * 1024 * 1024
    assert result is text.endswith("casino")


@pytest.mark.parametrize("purpose", ["GAM\x00BLING", "gamb\x00ling"])
def test_literal_nul_is_a_hard_separator(purpose):
    # cubic: a NUL in the input was read as a format-character soft break.
    res, _ = _check(purpose)
    assert res["audit_trace"]["outcome"] == "UNKNOWN_PURPOSE"


@pytest.mark.parametrize("purpose", ["lottery\x00tickets", "EMB\x00RACING"])
def test_literal_nul_still_separates_whole_words(purpose):
    # Like a space: "EMB RACING" contains the whole word RACING.
    res, _ = _check(purpose)
    assert res["audit_trace"]["outcome"] == "PROHIBITED"


def test_headroom_ignores_padding_zeros():
    # CodeRabbit: the strict subtraction raised on dropped zeros only, so the
    # message said "not computable exactly" instead of $249000.
    res, _ = _check("education", amount="250000", usage="1000." + "0" * 999)
    assert res["audit_trace"]["outcome"] == "LIMIT_EXCEEDED"
    assert res["error"].endswith("Remaining: $249000")


def test_prohibited_word_inside_a_recognised_looking_text_still_blocks():
    res, _ = _check("education and lottery")
    assert res["audit_trace"]["outcome"] == "PROHIBITED"


def test_limit_check_still_applies_to_recognised_purposes():
    res, _ = _check("investment", amount="200000", usage="100000")
    assert res["verified"] is False
    assert res["audit_trace"]["outcome"] == "LIMIT_EXCEEDED"
    # cubic: the canonical purpose is recorded on limit-exceeded results too.
    assert res["purpose"] == "INVESTMENT"
    assert res["audit_trace"]["inputs"]["purpose"] == "INVESTMENT"


@pytest.mark.parametrize("purpose, allowed", [("margin trading", False), ("holiday fun", False), ("education", True)])
def test_preflight_remit_money(purpose, allowed):
    report = TaxPreFlight().audit_transaction(
        {"action": "remit_money", "remittance_amount_usd": "1000", "purpose": purpose, "fy_usage": "0"}
    )
    assert report["allowed"] is allowed
