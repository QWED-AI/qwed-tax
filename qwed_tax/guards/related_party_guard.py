import re
import unicodedata
from typing import Dict, Any, Optional

from qwed_tax.audit import LOAN_COMPLIANT, LOAN_SECTION_185, LOAN_SECTION_186, RuleRef, build_trace
from qwed_tax.diagnostics import TaxDiagnosticResult, trace_constraint_id, trace_inputs
from qwed_tax.numeric import decimal_text, parse_decimal_field, safe_text, within_exact_range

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


def _result(verified: bool, rule: RuleRef, outcome: str, inputs: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    """A verify_loan_compliance() result with its audit trace (#60)."""
    return {"verified": verified, **fields, "audit_trace": build_trace(rule, outcome, inputs)}


class RelatedPartyGuard:
    """
    Deterministic Guard for Related Party Transactions (Corporate Compliance).
    Enforces Companies Act (e.g., India Sec 185, US SOX) restrictions on loans to directors.
    """

    def verify_loan_compliance(self, lender_type: str, borrower_role: str, interest_rate: Any, market_rate: Any) -> Dict[str, Any]:
        """
        Deterministic verification of Loans to Directors (Section 185).

        Every result carries an ``audit_trace`` (#60); ``to_diagnostic()``
        turns the result into a TaxDiagnosticResult.
        """
        # The real type and the plain text, so a str subclass's own methods
        # (its iterator, strip, upper) cannot hide a Section 185 role or
        # change which role is checked. Anything else is no role at all.
        role_text = str.__str__(borrower_role) if issubclass(type(borrower_role), str) else None
        lender_clean = (
            str.__str__(lender_type).upper().replace(" ", "_")
            if issubclass(type(lender_type), str) else "LENDER"
        )
        borrower_clean = _normalized_role(role_text)

        # The role is classified before the rates are parsed, so a Section 185
        # or unknown role is reported as such even when a rate is malformed.
        # Rule 1: Absolute Prohibition (unless exempted)
        marker = _prohibited_marker(role_text)
        if marker is not None:
            # Check Exemptions would go here (e.g. is_managing_director & employee_scheme)
            # For now, default to BLOCK high risk.
            return _result(
                False, LOAN_SECTION_185, "SECTION_185_VIOLATION",
                {"borrower_role": safe_text(role_text), "marker": marker},
                risk="SECTION_185_VIOLATION",
                message=(
                    f"{lender_clean} loans to a borrower whose role names a {marker.lower()} are "
                    "prohibited under Section 185 unless specific exemptions apply "
                    "(MD/WTD + Employee Scheme)."
                ),
            )

        # A role outside the closed vocabulary cannot be shown to be outside
        # Section 185, so it fails closed instead of passing by default.
        if borrower_clean is None or borrower_clean not in _PERMITTED_ROLES:
            return _result(
                False, LOAN_SECTION_185, "UNKNOWN_BORROWER_ROLE",
                {"borrower_role": safe_text(role_text) if role_text is not None else None},
                risk="UNKNOWN_BORROWER_ROLE",
                message=(
                    "Borrower role is not in the guard's vocabulary, so Section 185 cannot be "
                    "ruled out. Use a recognised role (employee, wholly owned subsidiary, "
                    "third party, unrelated company). A subsidiary that is not wholly owned "
                    "is not exempt."
                ),
            )
        role = _PERMITTED_ROLES[borrower_clean]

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
                return _result(
                    False, LOAN_SECTION_186, "INVALID_RATE_INPUT",
                    {"borrower_role": role, "invalid_field": field},
                    risk="INVALID_RATE_INPUT", message=reason,
                )
            parsed_rates.append(parsed)
        parsed_interest_rate, parsed_market_rate = parsed_rates
        facts = {
            "borrower_role": role,
            "interest_rate": decimal_text(parsed_interest_rate),
            "market_rate": decimal_text(parsed_market_rate),
        }

        # Rule 2: Interest Rate Benchmarking (Section 186)
        # Corporate loans must yield at least Gov Security / Market Rate
        if parsed_interest_rate < parsed_market_rate:
            return _result(
                False, LOAN_SECTION_186, "SECTION_186_VIOLATION", facts,
                risk="SECTION_186_VIOLATION",
                message=(
                    f"Interest rate {decimal_text(parsed_interest_rate)}% is below market yield "
                    f"{decimal_text(parsed_market_rate)}%. Must charge commercial rate."
                ),
            )

        return _result(
            True, LOAN_COMPLIANT, "LOAN_COMPLIANT", facts,
            note="Loan compliance verified.", borrower_role=role,
        )

    _UNVERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"UNKNOWN_BORROWER_ROLE"})

    @staticmethod
    def _compliance_failure(result: Dict[str, Any], audit_trace: Any) -> Optional[str]:
        """Why a verified=True result cannot be VERIFIED, or None.

        A hand-edited dict must not pass: the trace must name the compliant
        outcome, a role from the closed vocabulary that the result repeats,
        and an interest rate no lower than the market rate.
        """
        if trace_constraint_id(audit_trace, "") != LOAN_COMPLIANT.rule_id:
            return "Audit trace is missing or names another rule."
        if audit_trace.get("outcome") != "LOAN_COMPLIANT":
            return "Audit trace outcome is not one a compliant loan can have."
        inputs = trace_inputs(audit_trace)
        role = inputs.get("borrower_role")
        if type(role) is not str or role not in _PERMITTED_ROLES.values() or result.get("borrower_role") != role:
            return "Borrower role is not one the guard can treat as outside Section 185."
        rates = []
        for field in ("interest_rate", "market_rate"):
            text = inputs.get(field)
            parsed, reason = parse_decimal_field(text, field) if type(text) is str else (None, "not text")
            if reason is not None:
                return "Audit trace rates are not valid rates."
            rates.append(parsed)
        if rates[0] < rates[1]:
            return "Interest rate is below the market rate."
        return None

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy verify_loan_compliance() dict to TaxDiagnosticResult (#60).

        VERIFIED (with proof_ref) only for a loan to a recognised borrower
        role at no less than the market rate. A role outside the vocabulary
        is UNVERIFIABLE (Section 185 cannot be ruled out). A Section 185 or
        186 violation and an invalid rate are BLOCKED.
        """
        audit_trace = result.get("audit_trace")
        outcome = audit_trace.get("outcome") if issubclass(type(audit_trace), dict) else None
        fields = {
            "constraint_id": trace_constraint_id(audit_trace, LOAN_SECTION_185.rule_id),
            "audit_trace": audit_trace,
            "risk": result.get("risk"),
            "error": result.get("message"),
        }

        if outcome in RelatedPartyGuard._UNVERIFIABLE_OUTCOMES:
            return TaxDiagnosticResult.unverifiable(
                agent_message="Related-party loan could not be verified for the borrower given.",
                developer_fields=fields,
            )

        if result.get("verified") is not True:
            return TaxDiagnosticResult.blocked(
                agent_message="Related-party loan verification could not be completed.",
                developer_fields=fields,
            )

        failure = RelatedPartyGuard._compliance_failure(result, audit_trace)
        if failure is not None:
            return TaxDiagnosticResult.blocked(
                agent_message="Related-party loan verification could not be completed.",
                developer_fields={**fields, "error": failure},
            )

        return TaxDiagnosticResult.verified(
            agent_message="Related-party loan verified.",
            developer_fields={
                "constraint_id": LOAN_COMPLIANT.rule_id,
                "statute": audit_trace.get("statute"),
                "jurisdiction": audit_trace.get("jurisdiction"),
                "audit_trace": audit_trace,
                "borrower_role": result.get("borrower_role"),
            },
            evidence=audit_trace,
        )
