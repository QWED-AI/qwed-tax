import itertools
import re
import unicodedata
from decimal import Decimal
from typing import Any, Dict, Iterator, List, Optional, Tuple

from qwed_tax.audit import FEMA_SCHEDULE_I, LRS_LIMIT, build_trace
from qwed_tax.diagnostics import TaxDiagnosticResult
from qwed_tax.numeric import (
    INEXACT_ARITHMETIC_MESSAGE,
    decimal_evidence,
    decimal_text,
    exact_arithmetic,
    minimal_decimal,
    parse_bounded_decimal,
    parse_decimal_input,
    safe_text,
    within_exact_range,
)

# Prohibited purposes (FEMA Schedule I and LRS restrictions), matched as
# whole words or phrases in the purpose text, so a word that merely contains
# one ("EMBRACING", "TERRACING") is not read as "RACING" (#66). Inflections
# are listed explicitly; "BETTER" is deliberately absent.
_PROHIBITED_WORDS = frozenset({
    "GAMBLING", "GAMBLE", "GAMBLES", "GAMBLED", "GAMBLER", "GAMBLERS",
    "BET", "BETS", "BETTING", "BETTED", "BETTOR", "BETTORS",
    "WAGER", "WAGERS", "WAGERING", "WAGERED",
    "CASINO", "CASINOS", "LOTTERY", "LOTTERIES", "LOTTO", "LOTTOS", "RACING", "SWEEPSTAKE", "SWEEPSTAKES",
    "POKER", "ROULETTE", "JACKPOT", "JACKPOTS",
})
_PROHIBITED_PHRASES = frozenset({
    ("MARGIN", "TRADING"), ("MARGIN", "CALL"), ("MARGIN", "CALLS"),
    ("FOOTBALL", "POOL"), ("FOOTBALL", "POOLS"),
    ("BANNED", "MAGAZINE"), ("BANNED", "MAGAZINES"), ("PROSCRIBED", "MAGAZINE"), ("PROSCRIBED", "MAGAZINES"),
    ("FOREX", "TRADING"), ("HORSE", "RACE"), ("HORSE", "RACES"),
    # "Gaming" alone also covers video games, so only betting forms of it.
    ("ONLINE", "GAMING"), ("MONEY", "GAMING"), ("GAMING", "WINNINGS"),
})
# The same phrases glued into one word ("MARGINTRADING"). Other glued text
# is not a recognised purpose either, so it fails closed as unknown.
_PROHIBITED_GLUED = frozenset("".join(phrase) for phrase in _PROHIBITED_PHRASES) | frozenset(
    {"ONLINEGAMBLING", "ONLINEGAMING", "ONLINEBETTING", "SPORTSBETTING"}
)
# Second words of each phrase, keyed by first word.
_PHRASE_SECONDS: Dict[str, frozenset] = {}
for _first, _second in _PROHIBITED_PHRASES:
    _PHRASE_SECONDS[_first] = _PHRASE_SECONDS.get(_first, frozenset()) | {_second}
del _first, _second
# Every prefix of every term the screen can match. A candidate word that is
# not one of these cannot grow into a match, so the screen stops extending it.
_TERM_PREFIXES = frozenset(
    term[:length]
    for term in _PROHIBITED_WORDS | _PROHIBITED_GLUED | set(_PHRASE_SECONDS) | {
        second for seconds in _PHRASE_SECONDS.values() for second in seconds
    }
    for length in range(1, len(term) + 1)
)
# Marks a format character between letters. Any NUL already in the input is
# turned into a space first, so it stays a hard separator.
_SOFT_BREAK = "\x00"
# Superscript and subscript forms ("ordinal a" U+00AA, "modifier a" U+1D43)
# are annotations next to a word, not part of it: NFKC would fold them into
# letters ("casino" + U+00AA becomes "CASINOA"), so they separate words.
_MARKER_TAGS = ("<super>", "<sub>")

# Recognised LRS purposes (closed vocabulary): the whole normalised purpose
# must be one of these. Free text is not classified, so anything else is
# UNKNOWN_PURPOSE and fails closed (#66, #87).
_PURPOSES: Dict[str, str] = {
    "EDUCATION": "EDUCATION", "STUDY": "EDUCATION", "STUDIES": "EDUCATION", "STUDY_ABROAD": "EDUCATION",
    "STUDIES_ABROAD": "EDUCATION", "TUITION": "EDUCATION",
    "MEDICAL": "MEDICAL_TREATMENT", "MEDICAL_TREATMENT": "MEDICAL_TREATMENT", "MEDICAL_EXPENSES": "MEDICAL_TREATMENT",
    "TRAVEL": "TRAVEL", "PRIVATE_VISIT": "TRAVEL", "TOURISM": "TRAVEL",
    "BUSINESS_TRAVEL": "BUSINESS_TRAVEL", "BUSINESS_TRIP": "BUSINESS_TRAVEL",
    "TOUR_PACKAGE": "TOUR_PACKAGE", "OVERSEAS_TOUR_PACKAGE": "TOUR_PACKAGE",
    "GIFT": "GIFT", "DONATION": "DONATION",
    "MAINTENANCE_OF_RELATIVES": "MAINTENANCE_OF_RELATIVES", "FAMILY_MAINTENANCE": "MAINTENANCE_OF_RELATIVES",
    "EMIGRATION": "EMIGRATION", "EMPLOYMENT": "EMPLOYMENT",
    "INVESTMENT": "INVESTMENT", "OVERSEAS_INVESTMENT": "INVESTMENT", "EQUITY_INVESTMENT": "INVESTMENT",
    "DEBT_INVESTMENT": "INVESTMENT", "MUTUAL_FUNDS": "INVESTMENT",
    "PROPERTY_PURCHASE": "PROPERTY_PURCHASE", "PURCHASE_OF_PROPERTY": "PROPERTY_PURCHASE",
    "IMMOVABLE_PROPERTY": "PROPERTY_PURCHASE",
}
_SEPARATORS = re.compile(r"[\s_-]+")
_PURPOSE_CHARS = re.compile(r"[A-Z0-9_]+")


def _screen_char(ch: str) -> str:
    """How one character reads for the prohibited screen, before NFKC."""
    if ch == _SOFT_BREAK:
        return " "
    if unicodedata.category(ch) == "Cf":
        return _SOFT_BREAK
    if unicodedata.decomposition(ch).startswith(_MARKER_TAGS):
        return " "
    return ch


def _is_word_char(ch: str) -> bool:
    """Letters of any script, combining marks (which belong to the letter
    before them), and soft breaks. Everything else separates words."""
    return ch == _SOFT_BREAK or ch.isalpha() or unicodedata.category(ch).startswith("M")


def _purpose_tokens(purpose: str) -> List[List[str]]:
    """Word tokens of the purpose, each split into segments at format characters.

    The text is NFKC-folded (full-width letters become ASCII) and
    upper-cased. A word is a run of letters of any script with their
    combining marks ("casino" + U+0338 is one word, not CASINO); digits,
    punctuation, spaces, a literal NUL and superscript or subscript markers
    separate words. A letter outside A-Z stays inside its word, so
    full-width "TER" + "RACING" is the word TERRACING, and a word with a
    letter from another script matches nothing. A format character
    (zero-width space, word joiner) is a soft break inside a word: it may
    join the letters around it or split them.
    """
    marked = "".join(_screen_char(ch) for ch in purpose)
    folded = unicodedata.normalize("NFKC", marked).upper()
    tokens = []
    for is_word, chars in itertools.groupby(folded, key=_is_word_char):
        if not is_word:
            continue
        segments = [segment for segment in "".join(chars).split(_SOFT_BREAK) if segment]
        if segments:
            tokens.append(segments)
    return tokens


def _words_from(segments: List[str], start: int) -> Iterator[Tuple[int, str]]:
    """(end, word) for each run of segments from `start` read as one word,
    stopping once the word is not a prefix of any prohibited term."""
    word = ""
    for end in range(start, len(segments)):
        word += segments[end]
        if word not in _TERM_PREFIXES:
            return
        yield end + 1, word


def _next_words(tokens: List[List[str]], index: int, end: int) -> Iterator[Tuple[int, str]]:
    """Words that can follow one ending at segment `end` of token `index`:
    after a split at that format character, or at the start of the next token."""
    if end < len(tokens[index]):
        return _words_from(tokens[index], end)
    if index + 1 < len(tokens):
        return _words_from(tokens[index + 1], 0)
    return iter(())


def _word_is_prohibited(tokens: List[List[str]], index: int, end: int, word: str) -> bool:
    if word in _PROHIBITED_WORDS or word in _PROHIBITED_GLUED:
        return True
    seconds = _PHRASE_SECONDS.get(word)
    return bool(seconds) and any(second in seconds for _, second in _next_words(tokens, index, end))


def _is_prohibited(purpose: str) -> bool:
    """True when some reading of the purpose names a prohibited purpose.

    Each format character is read independently as either joining or
    splitting the letters around it, so neither "gamb<ZWSP>ling" nor
    "lottery<ZWSP>tickets" nor a mix of both can hide a prohibited word or
    phrase. Words are still matched whole, so "EMBRACING" is not "RACING".
    Candidate words are generated on demand and pruned to prefixes of
    prohibited terms, so long or format-heavy text costs little time or
    memory. Full-width letters are folded into their words, and a
    superscript or subscript marker next to a word separates it (see
    _purpose_tokens). This only widens the prohibited screen; recognising a
    purpose still needs plain ASCII.
    """
    return _tokens_name_prohibited(_purpose_tokens(purpose))


def _tokens_name_prohibited(tokens: List[List[str]]) -> bool:
    if "".join("".join(segments) for segments in tokens) in _PROHIBITED_GLUED:
        return True
    return any(
        _word_is_prohibited(tokens, index, end, word)
        for index, segments in enumerate(tokens)
        for start in range(len(segments))
        for end, word in _words_from(segments, start)
    )


def _canonical_purpose(purpose: str) -> Optional[str]:
    if not purpose.isascii():
        return None
    normalized = _SEPARATORS.sub("_", purpose.strip().upper()).strip("_")
    if not _PURPOSE_CHARS.fullmatch(normalized):
        return None
    return _PURPOSES.get(normalized)


def _classify_purpose(purpose: Any) -> Tuple[bool, Optional[str]]:
    """(prohibited, canonical purpose or None)."""
    if not isinstance(purpose, str):
        return False, None
    return _is_prohibited(purpose), _canonical_purpose(purpose)


class RemittanceGuard:
    """
    Deterministic Guard for Cross-Border Transactions (FEMA/RBI/LRS).
    Enforces Liberalised Remittance Scheme (LRS) limits and Tax Collected at Source (TCS).
    """

    def verify_lrs_limit(self, amount_usd: Any, purpose: str, financial_year_usage: Any) -> Dict[str, Any]:
        """
        Verifies Liberalised Remittance Scheme (LRS) limits.
        Returns a verification report dict and fails closed on invalid numeric inputs.
        Source: Audit Trace 3253e38e9d60
        """
        limit = Decimal("250000") # $250k annual limit
        try:
            current_txn = parse_decimal_input(amount_usd, "amount_usd")
            usage = parse_decimal_input(financial_year_usage, "financial_year_usage")
        except ValueError as exc:
            return {
                "verified": False,
                "error": f"BLOCKED: {exc}",
                "audit_trace": build_trace(LRS_LIMIT, "INVALID_INPUT", {"amount_usd": safe_text(amount_usd), "financial_year_usage": safe_text(financial_year_usage)}),
            }

        if current_txn < 0:
            return {
                "verified": False,
                "error": "BLOCKED: Remittance amount must be non-negative.",
                "audit_trace": build_trace(LRS_LIMIT, "NEGATIVE_AMOUNT", {"amount_usd": decimal_evidence(current_txn)}),
            }
        if usage < 0:
            return {
                "verified": False,
                "error": "BLOCKED: Financial year usage must be non-negative.",
                "audit_trace": build_trace(LRS_LIMIT, "NEGATIVE_USAGE", {"financial_year_usage": decimal_evidence(usage)}),
            }

        # 1. Prohibited Transactions Check (Schedule I), on whole words
        prohibited, canonical_purpose = _classify_purpose(purpose)
        purpose_text = purpose if isinstance(purpose, str) else None
        if prohibited:
            return {
                "verified": False,
                "error": f"BLOCKED: Remittance for '{purpose_text}' is strictly prohibited under FEMA Schedule I.",
                "audit_trace": build_trace(FEMA_SCHEDULE_I, "PROHIBITED", {"purpose": purpose_text}),
            }

        # 2. The purpose must be a recognised LRS purpose; free text is not
        # classified, so an unrecognised purpose fails closed.
        if canonical_purpose is None:
            return {
                "verified": False,
                "error": (
                    "BLOCKED: Remittance purpose is not a recognised LRS purpose, so it cannot be "
                    "verified. Use a purpose code such as education, medical_treatment, travel, "
                    "business_travel, gift or investment."
                ),
                "audit_trace": build_trace(LRS_LIMIT, "UNKNOWN_PURPOSE", {"purpose": purpose_text}),
            }

        # Values outside the exact range are refused before the limit path
        # formats them in fixed-point, where "1E-999999999" would expand to gigabytes.
        # The value is recorded exactly (str), so the trace reproduces the
        # rejection: decimal_evidence would record "0E-1001" as "0", which is
        # in range. str() never expands beyond the value's own digits.
        for name, value in (("amount_usd", current_txn), ("financial_year_usage", usage)):
            if not within_exact_range(value):
                return {
                    "verified": False,
                    "error": f"BLOCKED: {name} is outside the supported numeric range.",
                    "audit_trace": build_trace(LRS_LIMIT, "OUT_OF_RANGE", {"field": name, "value": str(value)}),
                }

        # 3. Limit Check, in exact arithmetic: in the default 28-digit context
        # usage 250000 plus an amount of 1E-30 rounds back to 250000 and passes.
        try:
            # Only a lost nonzero digit makes the sum inexact. Padding zeros
            # ("0E-1000") are stripped first, and zeros a carry adds past the
            # precision (1E-1000 + 0.999...9 = 1) may be dropped.
            with exact_arithmetic(allow_dropped_zeros=True):
                total = minimal_decimal(usage) + minimal_decimal(current_txn)
        except ValueError:
            return {
                "verified": False,
                "error": f"BLOCKED: {INEXACT_ARITHMETIC_MESSAGE}",
                "audit_trace": build_trace(LRS_LIMIT, "INEXACT", {"amount_usd": decimal_evidence(current_txn), "usage": decimal_evidence(usage)}),
            }
        if total > limit:
            # Only the message needs the remaining headroom; if it cannot be
            # computed exactly the result is still LIMIT_EXCEEDED.
            try:
                with exact_arithmetic(allow_dropped_zeros=True):
                    remaining_text = "$" + decimal_text(minimal_decimal(limit) - minimal_decimal(usage))
            except ValueError:
                remaining_text = "not computable exactly"
            return {
                "verified": False,
                 "error": (
                     "BLOCKED: Transaction exceeds LRS limit ($250,000). "
                     f"Remaining: {remaining_text}"
                 ),
                 "purpose": canonical_purpose,
                 "audit_trace": build_trace(LRS_LIMIT, "LIMIT_EXCEEDED", {"amount_usd": decimal_text(current_txn), "usage": decimal_text(usage), "limit": decimal_text(limit), "purpose": canonical_purpose}),
             }

        return {
            "verified": True,
            "purpose": canonical_purpose,
            "audit_trace": build_trace(LRS_LIMIT, "WITHIN_LIMIT", {"amount_usd": decimal_text(current_txn), "usage": decimal_text(usage), "limit": decimal_text(limit), "purpose": canonical_purpose}),
        }

    # The purpose is outside the closed vocabulary: neither prohibited nor
    # permitted can be established (#66).
    _UNVERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"UNKNOWN_PURPOSE"})

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy verify_lrs_limit() dict to TaxDiagnosticResult."""
        verified = result.get("verified", False)
        audit_trace = result.get("audit_trace")
        outcome = audit_trace.get("outcome") if isinstance(audit_trace, dict) else None

        if outcome in RemittanceGuard._UNVERIFIABLE_OUTCOMES:
            return TaxDiagnosticResult.unverifiable(
                agent_message="Remittance purpose is not recognised, so the remittance cannot be verified.",
                developer_fields={
                    "constraint_id": audit_trace.get("rule_id") or "LRS_UNKNOWN",
                    "audit_trace": audit_trace,
                    "error": result.get("error"),
                },
            )

        if verified is not True:
            return TaxDiagnosticResult.blocked(
                agent_message="Remittance verification could not be completed.",
                developer_fields={
                    "constraint_id": audit_trace["rule_id"] if audit_trace else "LRS_UNKNOWN",
                    "audit_trace": audit_trace,
                    "error": result.get("error"),
                },
            )

        if audit_trace is None:
            raise ValueError(
                "VERIFIED result requires audit_trace — "
                "use UNVERIFIABLE if no evidence was established."
            )

        return TaxDiagnosticResult.verified(
            agent_message="Remittance verified.",
            developer_fields={
                "constraint_id": audit_trace["rule_id"],
                "statute": audit_trace.get("statute"),
                "jurisdiction": audit_trace.get("jurisdiction"),
                "audit_trace": audit_trace,
            },
            evidence=audit_trace,
        )

    def calculate_tcs(self, amount_inr: Any, purpose: str, is_loan_funded: bool = False) -> Decimal:
        """
        Deterministically calculates Tax Collected at Source (TCS).
        Rule: Education (Loan) = 0.5%, Education (Self) = 5%, Other = 20%
        Returns a Decimal and raises ValueError on invalid numeric input,
        including an amount outside the exact range: an exponent past the
        decimal limit (1E+1000000) raised decimal.Overflow (#69).
        """
        amt = parse_bounded_decimal(amount_inr, "amount_inr")
        threshold = Decimal("700000") # 7 Lakhs exemption

        if amt <= threshold:
            return Decimal("0")


        p = purpose.upper()
        if "EDUCATION" in p:
            rate = Decimal("0.005") if is_loan_funded else Decimal("0.05")
        elif "MEDICAL" in p:
            rate = Decimal("0.05")
        else:
            rate = Decimal("0.20") # New 20% rule for tours/investments (Oct 1 2023)

        # Both steps exact, whatever precision the caller's context has.
        with exact_arithmetic(allow_dropped_zeros=True):
            taxable_amount = amt - threshold
            return taxable_amount * rate
