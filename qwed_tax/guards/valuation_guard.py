from decimal import Decimal
from typing import Any, Dict, Optional, Tuple

from qwed_tax.audit import SAFE_CONVERSION, build_trace
from qwed_tax.claims import (
    invalid_amount_claim_message,
    is_valid_claimed_amount,
    parse_claimed_amount,
)
from qwed_tax.diagnostics import TaxDiagnosticResult, trace_constraint_id, trace_inputs
from qwed_tax.numeric import (
    INEXACT_ARITHMETIC_MESSAGE,
    decimal_evidence,
    decimal_text,
    exact_arithmetic,
    exact_quotient,
    parse_decimal_field,
    same_decimal_values,
    within_exact_range,
)

class ValuationGuard:
    """
    Deterministic Guard for Startup Conversions (Convertible Notes/SAFEs).
    Verifies Pre-Money vs Post-Money share price math.
    """

    # Outcomes where the claim cannot be proven either way (not a wrong claim).
    _UNVERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"SHARES_NOT_EXACT"})

    _SHARES_NOT_EXACT_MESSAGES: Dict[str, str] = {
        "non_terminating": (
            "Investment / price is not a terminating decimal, and the guard does not "
            "model share rounding, so claimed_shares cannot be verified."
        ),
        "out_of_range": (
            "Investment / price is outside the exact range the guard supports, "
            "so claimed_shares cannot be verified."
        ),
    }

    def verify_conversion(
        self,
        investment: Any,
        cap: Any,
        discount: Any,
        next_round_price: Any,
        claimed_price: Optional[Any] = None,
        claimed_shares: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Verify a claimed conversion price and/or share count for a convertible
        note or SAFE.
        Math: Price = min(Cap_Price, Next_Round_Price * (1 - Discount))
              Shares = Investment / Price

        Returns verified=True only when at least one of ``claimed_price`` and
        ``claimed_shares`` is given and every given claim equals the computed
        value exactly. Without a claim the result carries the computed values
        with computed_only=True and verified=False (#18, #75).

        The guard does not model share rounding: when Investment / Price is
        not a terminating decimal, a claimed share count cannot be verified.
        A wrong claimed price is still reported as a mismatch in that case.
        """
        values, error = self._parse_inputs(investment, cap, discount, next_round_price)
        if error is not None:
            return error
        computed, error = self._compute(values)
        if error is not None:
            return error
        result, trace_inputs = self._computed_result(values, computed)

        if claimed_price is None and claimed_shares is None:
            result.update(
                verified=False,
                computed_only=True,
                error="Computed conversion only. Provide claimed_price and/or claimed_shares for deterministic verification.",
                audit_trace=build_trace(SAFE_CONVERSION, "CONVERSION_COMPUTED", trace_inputs),
            )
            return result

        return self._apply_claims(result, trace_inputs, computed, claimed_price, claimed_shares)

    @staticmethod
    def _evidence(values: Dict[str, Decimal], *names: str) -> Dict[str, str]:
        return {name: decimal_evidence(values[name]) for name in names}

    def _parse_inputs(
        self,
        investment: Any,
        cap: Any,
        discount: Any,
        next_round_price: Any,
    ) -> Tuple[Optional[Dict[str, Decimal]], Optional[Dict[str, Any]]]:
        values: Dict[str, Decimal] = {}
        for name, raw in (
            ("investment", investment),
            ("cap", cap),
            ("discount", discount),
            ("next_round_price", next_round_price),
        ):
            parsed, reason = parse_decimal_field(raw, name)
            if reason is None and not within_exact_range(parsed):
                reason = f"{name} is out of the supported range."
            if reason is not None:
                # The rejected value is not formatted again: str() of a huge
                # int raises, which would escape instead of failing closed.
                return None, {
                    "verified": False,
                    "error": "Invalid numerical input for valuation.",
                    "audit_trace": build_trace(SAFE_CONVERSION, "INVALID_INPUT", {"invalid_field": name}),
                }
            values[name] = parsed

        if not (Decimal("0") <= values["discount"] < Decimal("1")):
            return None, {
                "verified": False,
                "error": "Discount must be between 0 and 1.",
                "audit_trace": build_trace(SAFE_CONVERSION, "INVALID_DISCOUNT", self._evidence(values, "discount")),
            }
        if values["cap"] <= 0 or values["next_round_price"] <= 0 or values["investment"] <= 0:
            return None, {
                "verified": False,
                "error": "Cap, next round price, and investment must be positive.",
                "audit_trace": build_trace(SAFE_CONVERSION, "NON_POSITIVE_INPUT", self._evidence(values, "cap", "next_round_price", "investment")),
            }
        return values, None

    def _compute(
        self, values: Dict[str, Decimal]
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        try:
            with exact_arithmetic():
                discounted_price = values["next_round_price"] * (1 - values["discount"])
            final_price = min(values["cap"], discounted_price)
            if final_price <= 0:
                return None, {
                    "verified": False,
                    "error": "Final price resolved to zero — cannot compute shares.",
                    "audit_trace": build_trace(SAFE_CONVERSION, "ZERO_PRICE", {"final_price": decimal_evidence(final_price)}),
                }
        except ValueError:
            return None, {
                "verified": False,
                "error": INEXACT_ARITHMETIC_MESSAGE,
                "audit_trace": build_trace(
                    SAFE_CONVERSION,
                    "INEXACT_INPUT",
                    self._evidence(values, "investment", "cap", "discount", "next_round_price"),
                ),
            }
        method = "CAP" if final_price == values["cap"] else "DISCOUNT"
        shares, shares_issue = self._exact_shares(values["investment"], final_price)
        return {
            "final_price": final_price,
            "shares": shares,
            "shares_issue": shares_issue,
            "method": method,
        }, None

    @staticmethod
    def _exact_shares(investment: Decimal, final_price: Decimal) -> Tuple[Optional[Decimal], Optional[str]]:
        """Return (shares, None), or (None, why the share count is not exact).

        A share count that cannot be represented exactly makes a claimed
        share count unverifiable, but does not stop a claimed price from
        being checked.
        """
        try:
            shares = exact_quotient(investment, final_price)
        except ValueError:
            return None, "out_of_range"
        if shares is None:
            return None, "non_terminating"
        if not within_exact_range(shares):
            return None, "out_of_range"
        return shares, None

    @staticmethod
    def _computed_result(
        values: Dict[str, Decimal], computed: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        shares = computed["shares"]
        result: Dict[str, Any] = {
            "deterministic_price": decimal_text(computed["final_price"]),
            "shares_issued": decimal_text(shares) if shares is not None else None,
            "shares_exact": shares is not None,
            "method": computed["method"],
        }
        trace_inputs: Dict[str, Any] = {
            **ValuationGuard._evidence(values, "investment", "cap", "discount", "next_round_price"),
            "final_price": decimal_evidence(computed["final_price"]),
            "shares_issued": decimal_evidence(shares) if shares is not None else None,
            "method": computed["method"],
        }
        return result, trace_inputs

    @staticmethod
    def _parse_claims(
        claimed_price: Optional[Any], claimed_shares: Optional[Any]
    ) -> Tuple[Dict[str, Decimal], Optional[str]]:
        """Return (claims, None), or ({}, name of the claim that failed to parse)."""
        claims: Dict[str, Decimal] = {}
        for name, value in (("claimed_price", claimed_price), ("claimed_shares", claimed_shares)):
            if value is None:
                continue
            try:
                claims[name] = parse_claimed_amount(value, name)
            except ValueError:
                return {}, name
        return claims, None

    @staticmethod
    def _mismatches(result: Dict[str, Any], claims: Dict[str, Decimal], computed: Dict[str, Any]) -> list:
        mismatches = []
        if "claimed_price" in claims and claims["claimed_price"] != computed["final_price"]:
            mismatches.append(
                f"computed price is {result['deterministic_price']}, claimed price is {result['claimed_price']}"
            )
        shares = computed["shares"]
        if "claimed_shares" in claims and shares is not None and claims["claimed_shares"] != shares:
            mismatches.append(
                f"computed shares are {result['shares_issued']}, claimed shares are {result['claimed_shares']}"
            )
        return mismatches

    def _apply_claims(
        self,
        result: Dict[str, Any],
        trace_inputs: Dict[str, Any],
        computed: Dict[str, Any],
        claimed_price: Optional[Any],
        claimed_shares: Optional[Any],
    ) -> Dict[str, Any]:
        claims, invalid_name = self._parse_claims(claimed_price, claimed_shares)
        if invalid_name is not None:
            result.update(
                verified=False,
                error=invalid_amount_claim_message(invalid_name),
                audit_trace=build_trace(SAFE_CONVERSION, "INVALID_CLAIM", trace_inputs),
            )
            return result

        for name, value in claims.items():
            result[name] = decimal_text(value)
            trace_inputs[name] = decimal_evidence(value)

        # A proven mismatch (for example a wrong price) is reported before the
        # share count is classed as unverifiable.
        mismatches = self._mismatches(result, claims, computed)
        if mismatches:
            outcome = "CONVERSION_MISMATCH"
            result.update(verified=False, error="Conversion mismatch: " + "; ".join(mismatches) + ".")
        elif "claimed_shares" in claims and computed["shares"] is None:
            outcome = "SHARES_NOT_EXACT"
            result.update(verified=False, error=self._SHARES_NOT_EXACT_MESSAGES[computed["shares_issue"]])
        else:
            outcome = "CONVERSION_VERIFIED"
            result.update(verified=True, error=None)
        result["audit_trace"] = build_trace(SAFE_CONVERSION, outcome, trace_inputs)
        return result

    @staticmethod
    def _claims_match(result: Dict[str, Any], audit_trace: Dict[str, Any]) -> bool:
        """True when every claim equals the computed value, in the result and
        in the hashed audit trace (a hand-edited dict must not pass).

        A claim present in either place is checked, so deleting a failed
        claim from the result does not hide it, and the trace must record a
        verified conversion.
        """
        if not isinstance(audit_trace, dict) or audit_trace.get("outcome") != "CONVERSION_VERIFIED":
            return False
        if not trace_constraint_id(audit_trace, ""):
            return False
        inputs = trace_inputs(audit_trace)
        pairs = (
            ("claimed_price", "deterministic_price", "final_price"),
            ("claimed_shares", "shares_issued", "shares_issued"),
        )
        checked = False
        for claim_key, result_key, trace_key in pairs:
            if result.get(claim_key) is None and inputs.get(claim_key) is None:
                continue
            # The claim must be a valid claim, as verify_conversion() parses
            # it, both in the result and in the hashed trace.
            if not (is_valid_claimed_amount(result.get(claim_key)) and is_valid_claimed_amount(inputs.get(claim_key))):
                return False
            values = (result.get(claim_key), result.get(result_key), inputs.get(claim_key), inputs.get(trace_key))
            if not same_decimal_values(values):
                return False
            checked = True
        return checked

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy verify_conversion() dict to TaxDiagnosticResult.

        VERIFIED (with proof_ref) only when a claimed price or share count was
        matched. A computed-only result, or one that carries no claim, is
        UNVERIFIABLE.
        """
        audit_trace = result.get("audit_trace")
        outcome = audit_trace.get("outcome") if isinstance(audit_trace, dict) else None

        if result.get("computed_only") or (
            result.get("verified") is not True
            and outcome in ValuationGuard._UNVERIFIABLE_OUTCOMES
        ):
            return TaxDiagnosticResult.unverifiable(
                agent_message="Valuation was computed but not verified against a claim.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "SAFE_CONVERSION_COMPUTED_ONLY"),
                    "audit_trace": audit_trace,
                    "error": result.get("error"),
                    "deterministic_price": result.get("deterministic_price"),
                    "shares_issued": result.get("shares_issued"),
                    "method": result.get("method"),
                },
            )

        if result.get("verified") is not True:
            return TaxDiagnosticResult.blocked(
                agent_message="Valuation verification could not be completed.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "SAFE_CONVERSION_UNKNOWN"),
                    "audit_trace": audit_trace,
                    "error": result.get("error"),
                },
            )

        if audit_trace is None:
            raise ValueError(
                "VERIFIED result requires audit_trace — "
                "use UNVERIFIABLE if no evidence was established."
            )

        if result.get("claimed_price") is None and result.get("claimed_shares") is None:
            return TaxDiagnosticResult.unverifiable(
                agent_message="Valuation was not verified against a claim.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "SAFE_CONVERSION_UNKNOWN"),
                    "audit_trace": audit_trace,
                    "deterministic_price": result.get("deterministic_price"),
                    "shares_issued": result.get("shares_issued"),
                    "method": result.get("method"),
                },
            )

        if not ValuationGuard._claims_match(result, audit_trace):
            return TaxDiagnosticResult.blocked(
                agent_message="Valuation verification could not be completed.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "SAFE_CONVERSION_UNKNOWN"),
                    "audit_trace": audit_trace,
                    "error": "Claimed values do not match the computed conversion.",
                },
            )

        return TaxDiagnosticResult.verified(
            agent_message="Valuation verified.",
            developer_fields={
                "constraint_id": trace_constraint_id(audit_trace, "SAFE_CONVERSION_UNKNOWN"),
                "statute": audit_trace.get("statute"),
                "jurisdiction": audit_trace.get("jurisdiction"),
                "audit_trace": audit_trace,
                "deterministic_price": result.get("deterministic_price"),
                "shares_issued": result.get("shares_issued"),
                "method": result.get("method"),
                "claimed_price": result.get("claimed_price"),
                "claimed_shares": result.get("claimed_shares"),
            },
            evidence=audit_trace,
        )
