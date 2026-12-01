import re
import unicodedata
from typing import Dict, Any, Optional

from qwed_tax.numeric import decimal_text, parse_decimal_field, within_exact_range

# Section 185 covers loans to directors and to persons a director is
# interested in. A borrower_role that mentions any of these is blocked; the
# match is a substring on purpose, so glued or extended forms
# ("BOARDMEMBER", "DIRECTORS_RELATIVE") are caught. It runs on the raw text
# (NFKC-folded, upper-cased) before any vocabulary check, so punctuation such
# as "director's son" or "Director/Partner" cannot turn a Section 185 role
# into a merely unknown one.
_PROHIBITED_MARKERS = ("DIRECTOR", "PARTNER", "BOARD", "RELATIVE")

# Borrowers the guard can treat as outside Section 185 (closed vocabulary,
# #66). Any other role is UNKNOWN_BORROWER_ROLE and fails closed: it is never
# verified by default. A plain "subsidiary" is deliberately absent: Section
# 185(3)(c) exempts only a holding company's loan to its wholly owned
# subsidiary, and a director may be interested in any other subsidiary.
_PERMITTED_ROLES: Dict[str, str] = {
    "EMPLOYEE": "EMPLOYEE",
    "EMPLOYEES": "EMPLOYEE",
    "WHOLLY_OWNED_SUBSIDIARY": "WHOLLY_OWNED_SUBSIDIARY",
    "WHOLLY_OWNED_SUBSIDIARIES": "WHOLLY_OWNED_SUBSIDIARY",
    "WHOLLY_OWNED_SUBSIDIARY_COMPANY": "WHOLLY_OWNED_SUBSIDIARY",
    "THIRD_PARTY": "THIRD_PARTY",
    "THIRD_PARTIES": "THIRD_PARTY",
    "UNRELATED_COMPANY": "UNRELATED_COMPANY",
    "UNRELATED_COMPANIES": "UNRELATED_COMPANY",
    "UNRELATED_PARTY": "THIRD_PARTY",
    "UNRELATED_PARTIES": "THIRD_PARTY",
}
_SEPARATORS = re.compile(r"[\s_-]+")
_ROLE_CHARS = re.compile(r"[A-Z0-9_]+")


def _normalized_role(borrower_role: Any) -> Optional[str]:
    """Upper-case, separator-folded ASCII text, or None if unusable."""
    if not isinstance(borrower_role, str) or not borrower_role.isascii():
        return None
    normalized = _SEPARATORS.sub("_", borrower_role.strip().upper()).strip("_")
    return normalized if _ROLE_CHARS.fullmatch(normalized) else None


def _prohibited_marker(borrower_role: Any) -> Optional[str]:
    """The Section 185 marker the role names, checked before any rejection."""
    if not isinstance(borrower_role, str):
        return None
    # Drop format characters (zero-width space, joiners) so they cannot split
    # a marker; NFKC folds full-width and other compatibility forms.
    visible = "".join(ch for ch in borrower_role if unicodedata.category(ch) != "Cf")
    folded = unicodedata.normalize("NFKC", visible).upper()
    for marker in _PROHIBITED_MARKERS:
        if marker in folded:
            return marker
    return None


class RelatedPartyGuard:
    """
    Deterministic Guard for Related Party Transactions (Corporate Compliance).
    Enforces Companies Act (e.g., India Sec 185, US SOX) restrictions on loans to directors.
    """

    def verify_loan_compliance(self, lender_type: str, borrower_role: str, interest_rate: Any, market_rate: Any) -> Dict[str, Any]:
        """
        Deterministic verification of Loans to Directors (Section 185).
        """
        lender_clean = lender_type.upper().replace(" ", "_") if isinstance(lender_type, str) else "LENDER"
        borrower_clean = _normalized_role(borrower_role)

        # The role is classified before the rates are parsed, so a Section 185
        # or unknown role is reported as such even when a rate is malformed.
        # Rule 1: Absolute Prohibition (unless exempted)
        marker = _prohibited_marker(borrower_role)
        if marker is not None:
            # Check Exemptions would go here (e.g. is_managing_director & employee_scheme)
            # For now, default to BLOCK high risk.
            return {
                "verified": False,
                "risk": "SECTION_185_VIOLATION",
                "message": (
                    f"{lender_clean} loans to a borrower whose role names a {marker.lower()} are "
                    "prohibited under Section 185 unless specific exemptions apply "
                    "(MD/WTD + Employee Scheme)."
                ),
            }

        # A role outside the closed vocabulary cannot be shown to be outside
        # Section 185, so it fails closed instead of passing by default.
        if borrower_clean is None or borrower_clean not in _PERMITTED_ROLES:
            return {
                "verified": False,
                "risk": "UNKNOWN_BORROWER_ROLE",
                "message": (
                    "Borrower role is not in the guard's vocabulary, so Section 185 cannot be "
                    "ruled out. Use a recognised role (employee, wholly owned subsidiary, "
                    "third party, unrelated company). A subsidiary that is not wholly owned "
                    "is not exempt."
                ),
            }

        # parse_decimal_field returns a fixed, caller-safe reason. A rate
        # outside the exact range is refused too: the Section 186 message
        # formats both rates in fixed-point, where "1E-999999999" would expand
        # to gigabytes.
        parsed_rates = []
        for field, raw in (("interest_rate", interest_rate), ("market_rate", market_rate)):
            parsed, reason = parse_decimal_field(raw, field)
            if reason is None and not within_exact_range(parsed):
                reason = f"{field} is outside the supported numeric range."
            if reason is not None:
                return {"verified": False, "risk": "INVALID_RATE_INPUT", "message": reason}
            parsed_rates.append(parsed)
        parsed_interest_rate, parsed_market_rate = parsed_rates

        # Rule 2: Interest Rate Benchmarking (Section 186)
        # Corporate loans must yield at least Gov Security / Market Rate
        if parsed_interest_rate < parsed_market_rate:
             return {
                "verified": False,
                "risk": "SECTION_186_VIOLATION",
                "message": (
                    f"Interest rate {decimal_text(parsed_interest_rate)}% is below market yield "
                    f"{decimal_text(parsed_market_rate)}%. Must charge commercial rate."
                ),
            }

        return {"verified": True, "note": "Loan compliance verified.", "borrower_role": _PERMITTED_ROLES[borrower_clean]}
