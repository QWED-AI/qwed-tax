from decimal import Decimal
from typing import Any, Dict, Optional

from qwed_tax.audit import SAFE_CONVERSION, build_trace
from qwed_tax.claims import parse_claimed_amount
from qwed_tax.diagnostics import TaxDiagnosticResult
from qwed_tax.numeric import (
    decimal_text,
    exact_arithmetic,
    exact_quotient,
    parse_decimal_input,
)

class ValuationGuard:
    """
    Deterministic Guard for Startup Conversions (Convertible Notes/SAFEs).
    Verifies Pre-Money vs Post-Money share price math.
    """

    # Outcomes where the claim cannot be proven either way (not a wrong claim).
    _UNVERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"SHARES_NOT_EXACT"})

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
        """
        raw_inputs = {
            "investment": str(investment),
            "cap": str(cap),
            "discount": str(discount),
            "next_round_price": str(next_round_price),
        }
        try:
            d_inv = parse_decimal_input(investment, "investment")
            d_cap = parse_decimal_input(cap, "cap")
            d_disc = parse_decimal_input(discount, "discount")
            d_next = parse_decimal_input(next_round_price, "next_round_price")
        except ValueError:
            return {
                "verified": False,
                "error": "Invalid numerical input for valuation.",
                "audit_trace": build_trace(SAFE_CONVERSION, "INVALID_INPUT", raw_inputs),
            }

        if not (Decimal("0") <= d_disc < Decimal("1")):
            return {
                "verified": False,
                "error": "Discount must be between 0 and 1.",
                "audit_trace": build_trace(SAFE_CONVERSION, "INVALID_DISCOUNT", {"discount": raw_inputs["discount"]}),
            }
        if d_cap <= 0 or d_next <= 0 or d_inv <= 0:
            return {
                "verified": False,
                "error": "Cap, next round price, and investment must be positive.",
                "audit_trace": build_trace(SAFE_CONVERSION, "NON_POSITIVE_INPUT", {"cap": raw_inputs["cap"], "next_round_price": raw_inputs["next_round_price"], "investment": raw_inputs["investment"]}),
            }

        try:
            with exact_arithmetic():
                discounted_price = d_next * (1 - d_disc)
            final_price = min(d_cap, discounted_price)
            if final_price <= 0:
                return {
                    "verified": False,
                    "error": "Final price resolved to zero — cannot compute shares.",
                    "audit_trace": build_trace(SAFE_CONVERSION, "ZERO_PRICE", {"final_price": decimal_text(final_price)}),
                }
            shares = exact_quotient(d_inv, final_price)
        except ValueError as exc:
            return {
                "verified": False,
                "error": str(exc),
                "audit_trace": build_trace(SAFE_CONVERSION, "INEXACT_INPUT", raw_inputs),
            }
        method = "CAP" if final_price == d_cap else "DISCOUNT"

        result: Dict[str, Any] = {
            "deterministic_price": decimal_text(final_price),
            "shares_issued": decimal_text(shares) if shares is not None else None,
            "shares_exact": shares is not None,
            "method": method,
        }
        trace_inputs: Dict[str, Any] = {
            "investment": decimal_text(d_inv),
            "cap": decimal_text(d_cap),
            "discount": decimal_text(d_disc),
            "next_round_price": decimal_text(d_next),
            "final_price": result["deterministic_price"],
            "shares_issued": result["shares_issued"],
            "method": method,
        }

        if claimed_price is None and claimed_shares is None:
            result.update(
                verified=False,
                computed_only=True,
                error="Computed conversion only. Provide claimed_price and/or claimed_shares for deterministic verification.",
                audit_trace=build_trace(SAFE_CONVERSION, "CONVERSION_COMPUTED", trace_inputs),
            )
            return result

        claims: Dict[str, Decimal] = {}
        try:
            if claimed_price is not None:
                claims["claimed_price"] = parse_claimed_amount(claimed_price, "claimed_price")
            if claimed_shares is not None:
                claims["claimed_shares"] = parse_claimed_amount(claimed_shares, "claimed_shares")
        except ValueError as exc:
            result.update(
                verified=False,
                error=str(exc),
                audit_trace=build_trace(SAFE_CONVERSION, "INVALID_CLAIM", trace_inputs),
            )
            return result

        for name, value in claims.items():
            result[name] = decimal_text(value)
            trace_inputs[name] = decimal_text(value)

        if "claimed_shares" in claims and shares is None:
            result.update(
                verified=False,
                error=(
                    "Investment / price is not a terminating decimal, and the guard does not "
                    "model share rounding, so claimed_shares cannot be verified."
                ),
                audit_trace=build_trace(SAFE_CONVERSION, "SHARES_NOT_EXACT", trace_inputs),
            )
            return result

        mismatches = []
        if "claimed_price" in claims and claims["claimed_price"] != final_price:
            mismatches.append(
                f"computed price is {result['deterministic_price']}, claimed price is {result['claimed_price']}"
            )
        if "claimed_shares" in claims and claims["claimed_shares"] != shares:
            mismatches.append(
                f"computed shares are {result['shares_issued']}, claimed shares are {result['claimed_shares']}"
            )
        verified = not mismatches
        result.update(
            verified=verified,
            error=None if verified else "Conversion mismatch: " + "; ".join(mismatches) + ".",
            audit_trace=build_trace(
                SAFE_CONVERSION,
                "CONVERSION_VERIFIED" if verified else "CONVERSION_MISMATCH",
                trace_inputs,
            ),
        )
        return result

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy verify_conversion() dict to TaxDiagnosticResult.

        VERIFIED (with proof_ref) only when a claimed price or share count was
        matched. A computed-only result, or one that carries no claim, is
        UNVERIFIABLE.
        """
        audit_trace = result.get("audit_trace")
        outcome = audit_trace.get("outcome") if audit_trace else None

        if result.get("computed_only") or (
            result.get("verified") is not True
            and outcome in ValuationGuard._UNVERIFIABLE_OUTCOMES
        ):
            return TaxDiagnosticResult.unverifiable(
                agent_message="Valuation was computed but not verified against a claim.",
                developer_fields={
                    "constraint_id": audit_trace["rule_id"] if audit_trace else "SAFE_CONVERSION_COMPUTED_ONLY",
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
                    "constraint_id": audit_trace["rule_id"] if audit_trace else "SAFE_CONVERSION_UNKNOWN",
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
                    "constraint_id": audit_trace["rule_id"],
                    "audit_trace": audit_trace,
                    "deterministic_price": result.get("deterministic_price"),
                    "shares_issued": result.get("shares_issued"),
                    "method": result.get("method"),
                },
            )

        return TaxDiagnosticResult.verified(
            agent_message="Valuation verified.",
            developer_fields={
                "constraint_id": audit_trace["rule_id"],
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
