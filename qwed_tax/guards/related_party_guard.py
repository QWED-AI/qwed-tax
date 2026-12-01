import re
from typing import Dict, Any, Optional

from qwed_tax.numeric import decimal_text, parse_decimal_input

# Section 185 covers loans to directors and to persons a director is
# interested in. A borrower_role that mentions any of these is blocked; the
# match is a substring on purpose, so glued or extended forms
# ("BOARDMEMBER", "DIRECTORS_RELATIVE") are caught.
_PROHIBITED_MARKERS = ("DIRECTOR", "PARTNER", "BOARD", "RELATIVE")

# Borrowers the guard can treat as outside Section 185 (closed vocabulary,
# #66). Any other role is UNKNOWN_BORROWER_ROLE and fails closed: it is never
# verified by default.
_PERMITTED_ROLES: Dict[str, str] = {
    "EMPLOYEE": "EMPLOYEE",
    "EMPLOYEES": "EMPLOYEE",
    "SUBSIDIARY": "SUBSIDIARY",
    "SUBSIDIARY_COMPANY": "SUBSIDIARY",
    "WHOLLY_OWNED_SUBSIDIARY": "WHOLLY_OWNED_SUBSIDIARY",
    "THIRD_PARTY": "THIRD_PARTY",
    "UNRELATED_COMPANY": "UNRELATED_COMPANY",
    "UNRELATED_PARTY": "THIRD_PARTY",
}
_SEPARATORS = re.compile(r"[\s_-]+")
_ROLE_CHARS = re.compile(r"[A-Z0-9_]+")


def _normalized_role(borrower_role: Any) -> Optional[str]:
    """Upper-case, separator-folded ASCII text, or None if unusable."""
    if not isinstance(borrower_role, str) or not borrower_role.isascii():
        return None
    normalized = _SEPARATORS.sub("_", borrower_role.strip().upper()).strip("_")
    return normalized if _ROLE_CHARS.fullmatch(normalized) else None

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
        try:
            parsed_interest_rate = parse_decimal_input(interest_rate, "interest_rate")
            parsed_market_rate = parse_decimal_input(market_rate, "market_rate")
        except ValueError as exc:
            return {"verified": False, "risk": "INVALID_RATE_INPUT", "message": str(exc)}
        
        # Rule 1: Absolute Prohibition (unless exempted)
        if borrower_clean is not None and any(marker in borrower_clean for marker in _PROHIBITED_MARKERS):
            # Check Exemptions would go here (e.g. is_managing_director & employee_scheme)
            # For now, default to BLOCK high risk.
            return {
                "verified": False,
                "risk": "SECTION_185_VIOLATION",
                "message": (
                    f"{lender_clean} loans to {borrower_role} are prohibited under Section 185 "
                    "unless specific exemptions apply (MD/WTD + Employee Scheme)."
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
                    "ruled out. Use a recognised role (employee, subsidiary, wholly owned "
                    "subsidiary, third party, unrelated company)."
                ),
            }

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
