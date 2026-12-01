import re
import unicodedata
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from qwed_tax.audit import FEMA_SCHEDULE_I, LRS_LIMIT, build_trace
from qwed_tax.diagnostics import TaxDiagnosticResult
from qwed_tax.numeric import (
    INEXACT_ARITHMETIC_MESSAGE,
    decimal_evidence,
    decimal_text,
    exact_arithmetic,
    minimal_decimal,
    parse_decimal_input,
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
# Second words of each phrase, keyed by first word, and the longest term, so
# the screen never builds a candidate word longer than any it could match.
_PHRASE_SECONDS: Dict[str, frozenset] = {}
for _first, _second in _PROHIBITED_PHRASES:
    _PHRASE_SECONDS[_first] = _PHRASE_SECONDS.get(_first, frozenset()) | {_second}
_LONGEST_TERM = max(len(term) for term in _PROHIBITED_WORDS | _PROHIBITED_GLUED | set(_PHRASE_SECONDS))
_SOFT_BREAK = "\x00"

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


def _purpose_tokens(purpose: str) -> List[List[str]]:
    """Letter tokens of the purpose, each split into segments at format characters.

    Anything other than A-Z (after NFKC folding and upper-casing) separates
    tokens. A format character (zero-width space, word joiner) is a soft
    break inside a token: it may join the letters around it or split them.
    """
    marked = "".join(_SOFT_BREAK if unicodedata.category(ch) == "Cf" else ch for ch in purpose)
    folded = unicodedata.normalize("NFKC", marked).upper()
    tokens = []
    for run in re.findall("[A-Z" + _SOFT_BREAK + "]+", folded):
        segments = [segment for segment in run.split(_SOFT_BREAK) if segment]
        if segments:
            tokens.append(segments)
    return tokens


def _candidate_words(segments: List[str]) -> Dict[int, List[Tuple[int, str]]]:
    """start -> [(end, word)]: each run of consecutive segments read as one word."""
    by_start: Dict[int, List[Tuple[int, str]]] = {}
    for start in range(len(segments)):
        word = ""
        for end in range(start, len(segments)):
            word += segments[end]
            if len(word) > _LONGEST_TERM:
                break
            by_start.setdefault(start, []).append((end + 1, word))
    return by_start


def _is_prohibited(purpose: str) -> bool:
    """True when some reading of the purpose names a prohibited purpose.

    Each format character is read independently as either joining or
    splitting the letters around it, so neither "gamb<ZWSP>ling" nor
    "lottery<ZWSP>tickets" nor a mix of both can hide a prohibited word or
    phrase. Words are still matched whole, so "EMBRACING" is not "RACING".
    This only widens the prohibited screen; recognising a purpose still
    needs plain ASCII.
    """
    tokens = _purpose_tokens(purpose)
    if "".join("".join(segments) for segments in tokens) in _PROHIBITED_GLUED:
        return True
    candidates = [_candidate_words(segments) for segments in tokens]
    for index, by_start in enumerate(candidates):
        last = len(tokens[index])
        for words in by_start.values():
            for end, word in words:
                if word in _PROHIBITED_WORDS or word in _PROHIBITED_GLUED:
                    return True
                seconds = _PHRASE_SECONDS.get(word)
                if not seconds:
                    continue
                # The next word starts after a split at `end`, or at the
                # start of the next token.
                following = by_start.get(end, [])
                if end == last and index + 1 < len(tokens):
                    following = following + candidates[index + 1].get(0, [])
                if any(next_word in seconds for _, next_word in following):
                    return True
    return False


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
                "audit_trace": build_trace(LRS_LIMIT, "INVALID_INPUT", {"amount_usd": str(amount_usd), "financial_year_usage": str(financial_year_usage)}),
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
        Returns a Decimal and raises ValueError on invalid numeric input.
        """
        amt = parse_decimal_input(amount_inr, "amount_inr")
        threshold = Decimal("700000") # 7 Lakhs exemption

        if amt <= threshold:
            return Decimal("0")

        taxable_amount = amt - threshold

        p = purpose.upper()
        if "EDUCATION" in p:
            rate = Decimal("0.005") if is_loan_funded else Decimal("0.05")
        elif "MEDICAL" in p:
            rate = Decimal("0.05")
        else:
            rate = Decimal("0.20") # New 20% rule for tours/investments (Oct 1 2023)

        return taxable_amount * rate
