from decimal import Decimal
import json
import re
import unicodedata
from typing import Dict, Any, Optional

from qwed_tax.audit import LOAN_COMPLIANT, LOAN_SECTION_185, LOAN_SECTION_186, RuleRef, build_trace
from qwed_tax.canonical import canonical_json
from qwed_tax.diagnostics import TaxDiagnosticResult, trace_constraint_id
from qwed_tax.numeric import decimal_evidence, decimal_text, parse_decimal_field, safe_text, within_exact_range

# Section 185 covers loans to directors and to persons a director is
# interested in. A borrower_role that mentions any of these is blocked; the
# match is a substring on purpose, so glued or extended forms
# ("BOARDMEMBER", "DIRECTORS_RELATIVE") are caught. It runs on the raw text
# (NFKC-folded, upper-cased) before any vocabulary check, so punctuation such
# as "director's son" or "Director/Partner" cannot turn a Section 185 role
# into a merely unknown one.
_PROHIBITED_MARKERS = ("DIRECTOR", "PARTNER", "BOARD", "RELATIVE")


# A trace with no canonical form: it cannot be read, let alone verified.
_UNREADABLE = object()


def _snapshot(audit_trace: Any) -> Any:
    """audit_trace read back from its canonical JSON, or _UNREADABLE.

    The converter takes this once, before it reads anything: the status,
    the replay and the evidence all come from it, never from the caller's
    object, so a dict subclass's own get() decides nothing (CodeRabbit on
    #105).
    """
    try:
        return json.loads(canonical_json(audit_trace))
    except ValueError:
        return _UNREADABLE


def _outcome(trace: Any, audit_trace: Any) -> Optional[str]:
    """The outcome the status is decided on, or None.

    It is read from the snapshot. A trace with no canonical form cannot be
    verified, but its outcome still says whether the guard could decide at
    all, so it is read from the dict's own storage, never through a
    subclass's get(). Only text is an outcome: a list or dict cannot be
    tested against the outcome set (CodeRabbit on #105).
    """
    source = audit_trace if trace is _UNREADABLE else trace
    outcome = dict.get(source, "outcome") if issubclass(type(source), dict) else None
    return outcome if type(outcome) is str else None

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


def _parsed_rate(raw: Any, field: str) -> "tuple[Optional[Decimal], Optional[str]]":
    """A rate as a Decimal, or (None, reason).

    parse_decimal_field returns a fixed, caller-safe reason. A rate outside
    the exact range is refused too: the Section 186 message formats both
    rates in fixed-point, where "1E-999999999" would expand to gigabytes. A
    negative rate is not a rate a loan can be benchmarked on; -5% against
    -10% was verified as compliant (#105).
    """
    parsed, reason = parse_decimal_field(raw, field)
    if reason is None and not within_exact_range(parsed):
        reason = f"{field} is outside the supported numeric range."
    if reason is None and parsed < 0:
        reason = f"{field} must not be negative."
    return (None, reason) if reason is not None else (parsed, None)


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

        parsed_rates = []
        for field, raw in (("interest_rate", interest_rate), ("market_rate", market_rate)):
            parsed, reason = _parsed_rate(raw, field)
            if reason is not None:
                return _result(
                    False, LOAN_SECTION_186, "INVALID_RATE_INPUT",
                    {"borrower_role": role, "invalid_field": field},
                    risk="INVALID_RATE_INPUT", message=reason,
                )
            parsed_rates.append(parsed)
        parsed_interest_rate, parsed_market_rate = parsed_rates
        # Canonical text, so "10" and "10.00" give the same proof (Devin on #105).
        facts = {
            "borrower_role": role,
            "interest_rate": decimal_evidence(parsed_interest_rate),
            "market_rate": decimal_evidence(parsed_market_rate),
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
    def _verified_trace(result: Dict[str, Any], trace: Any) -> "tuple[Optional[Dict[str, Any]], Optional[str]]":
        """The trace a verified=True result can be VERIFIED on, or (None, reason).

        trace is the converter's snapshot (_snapshot), so a hand-edited or
        self-editing dict decides nothing (CodeRabbit on #105).
        verify_loan_compliance() is run again on the role and rates it
        records: it must verify and give exactly this trace, so a role
        outside the vocabulary, a rate outside the guard's range or below
        the market rate is refused (CodeRabbit, cubic, CodeAnt on #105). The
        result must repeat the trace's role.
        """
        if trace is _UNREADABLE:
            return None, "Audit trace has no canonical form."
        inputs = trace.get("inputs") if type(trace) is dict else None
        if trace_constraint_id(trace, "") != LOAN_COMPLIANT.rule_id or type(inputs) is not dict:
            return None, "Audit trace is missing or names another rule."
        role, interest_rate, market_rate = (inputs.get(name) for name in ("borrower_role", "interest_rate", "market_rate"))
        if not all(type(value) is str for value in (role, interest_rate, market_rate)):
            return None, "Audit trace does not record a role and two rates."
        # The lender only appears in the message; it decides nothing.
        redone = RelatedPartyGuard().verify_loan_compliance("LENDER", role, interest_rate, market_rate)
        if redone["verified"] is not True or canonical_json(redone["audit_trace"]) != canonical_json(trace):
            return None, "Audit trace is not the one its inputs give."
        if result.get("borrower_role") != redone["borrower_role"]:
            return None, "Result does not match its audit trace."
        return trace, None

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy verify_loan_compliance() dict to TaxDiagnosticResult (#60).

        VERIFIED (with proof_ref) only for a loan to a recognised borrower
        role at no less than the market rate. A role outside the vocabulary
        is UNVERIFIABLE (Section 185 cannot be ruled out). A Section 185 or
        186 violation and an invalid rate are BLOCKED.
        """
        audit_trace = result.get("audit_trace")
        trace = _snapshot(audit_trace)
        outcome = _outcome(trace, audit_trace)
        fields = {
            "constraint_id": trace_constraint_id(trace, LOAN_SECTION_185.rule_id),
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

        trace, failure = RelatedPartyGuard._verified_trace(result, trace)
        if failure is not None:
            return TaxDiagnosticResult.blocked(
                agent_message="Related-party loan verification could not be completed.",
                developer_fields={**fields, "error": failure},
            )

        return TaxDiagnosticResult.verified(
            agent_message="Related-party loan verified.",
            developer_fields={
                "constraint_id": LOAN_COMPLIANT.rule_id,
                "statute": trace["statute"],
                "jurisdiction": trace["jurisdiction"],
                "audit_trace": trace,
                "borrower_role": trace["inputs"]["borrower_role"],
            },
            evidence=trace,
        )
