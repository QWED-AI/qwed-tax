from decimal import Decimal
from typing import Any, Dict, Optional

from qwed_tax.audit import TDS_194C, TDS_194H, TDS_194I, TDS_194J, build_trace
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
    parse_decimal_input,
    same_decimal_values,
    within_exact_range,
)

class TDSGuard:
    """
    Guard for Tax Deducted at Source (TDS) / Withholding Tax.
    Enforces deduction rates based on service type and thresholds.
    """
    def __init__(self):
        # 2025 TDS Thresholds & Rates (Simplified based on India Income Tax Act)
        # Rates are strict Decimal to avoid float errors
        self.tds_rules = {
            "PROFESSIONAL_FEES": {"threshold": Decimal("30000"), "rate": Decimal("0.10"), "rule": TDS_194J},
            "CONTRACTOR_INDIVIDUAL": {"threshold": Decimal("30000"), "rate": Decimal("0.01"), "rule": TDS_194C},
            "CONTRACTOR_FIRM": {"threshold": Decimal("30000"), "rate": Decimal("0.02"), "rule": TDS_194C},
            "COMMISSION": {"threshold": Decimal("15000"), "rate": Decimal("0.05"), "rule": TDS_194H},
            "RENT_LAND": {"threshold": Decimal("240000"), "rate": Decimal("0.10"), "rule": TDS_194I},
        }

    @staticmethod
    def _rule_key(service_type: Any) -> Optional[str]:
        # ASCII only: "ſ".upper() == "S", so "COMMIſſION" would otherwise map
        # to COMMISSION.
        if not isinstance(service_type, str) or not service_type.isascii():
            return None
        return service_type.upper().replace(" ", "_")

    @staticmethod
    def _amount_error(inv_amt: Decimal, ytd_amt: Decimal) -> Optional[str]:
        """A fixed reason the parsed amounts cannot be used, or None."""
        for name, value in (("invoice_amount", inv_amt), ("ytd_payment", ytd_amt)):
            if value < 0:
                return f"{name} must be a non-negative numeric value."
        # Outputs are fixed-point, so "1E+999999" would expand to a
        # million-character result and trace.
        for name, value in (("invoice_amount", inv_amt), ("ytd_payment", ytd_amt)):
            if not within_exact_range(value):
                return f"{name} is out of the supported range."
        return None

    def calculate_deduction(
        self,
        service_type: str,
        invoice_amount: Any,
        ytd_payment: Any,
        claimed_deduction: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Compute the TDS deduction for an invoice and verify a claimed deduction.

        Returns verified=True only when ``claimed_deduction`` equals the
        computed deduction exactly (no rounding or tolerance). Without a claim
        the result carries the computed deduction with computed_only=True and
        verified=False: a value the guard computed itself is not a verified
        claim (#18, #75).
        """
        rule_key = self._rule_key(service_type)
        rule = self.tds_rules.get(rule_key) if rule_key else None
        if not rule:
            return {
                "verified": False,
                "error": f"No TDS rule configured for service type '{service_type}'. Cannot verify — block pending rule configuration.",
            }

        try:
            inv_amt = parse_decimal_input(invoice_amount, "invoice_amount")
            ytd_amt = parse_decimal_input(ytd_payment, "ytd_payment")
        except ValueError as exc:
            return {
                "verified": False,
                "error": str(exc),
            }
        amount_error = self._amount_error(inv_amt, ytd_amt)
        if amount_error is not None:
            return {"verified": False, "error": amount_error}

        threshold = rule["threshold"]
        # Logic: If total YTD exposure (including current invoice) crosses threshold, deduct TDS.
        # Usually TDS is on the entire amount once threshold is crossed, but for simplicity here
        # we apply to current invoice. In rigorous systems, we'd catch up previous undeducted too.
        try:
            with exact_arithmetic():
                total_exposure = inv_amt + ytd_amt
                deduction_required = total_exposure > threshold
                if deduction_required:
                    deduction = inv_amt * rule["rate"]
                    net_payable = inv_amt - deduction
        except ValueError:
            return {"verified": False, "error": INEXACT_ARITHMETIC_MESSAGE}

        trace_inputs: Dict[str, Any] = {
            "service_type": rule_key,
            "total_exposure": decimal_text(total_exposure),
            "threshold": decimal_text(threshold),
        }
        if deduction_required:
            outcome = "DEDUCTION_REQUIRED"
            result: Dict[str, Any] = {
                "deduction": decimal_text(deduction),
                "net_payable": decimal_text(net_payable),
                # Kept for backward compatibility; audit_trace carries the
                # canonical statutory reference.
                "section": service_type,
            }
        else:
            outcome = "BELOW_THRESHOLD"
            deduction = Decimal("0")
            result = {
                "deduction": "0",
                "net_payable": decimal_text(inv_amt),
            }
        trace_inputs["deduction"] = decimal_evidence(deduction)

        if claimed_deduction is None:
            result.update(
                verified=False,
                computed_only=True,
                error="Computed TDS deduction only. Provide claimed_deduction for deterministic verification.",
                audit_trace=build_trace(rule["rule"], outcome, trace_inputs),
            )
            return result

        try:
            claimed = parse_claimed_amount(claimed_deduction, "claimed_deduction")
        except ValueError:
            result.update(
                verified=False,
                error=invalid_amount_claim_message("claimed_deduction"),
                audit_trace=build_trace(rule["rule"], "INVALID_CLAIM", trace_inputs),
            )
            return result

        verified = claimed == deduction
        trace_inputs["claimed_deduction"] = decimal_evidence(claimed)
        result.update(
            verified=verified,
            claimed_deduction=decimal_text(claimed),
            error=None if verified else (
                f"TDS mismatch: computed deduction is {result['deduction']}, "
                f"claimed deduction is {decimal_text(claimed)}."
            ),
            audit_trace=build_trace(rule["rule"], outcome, trace_inputs),
        )
        return result

    @staticmethod
    def _claim_failure(result: Dict[str, Any], audit_trace: Any) -> Optional[str]:
        """Why a verified=True result does not hold up, or None."""
        if not trace_constraint_id(audit_trace, ""):
            return "Audit trace is missing or names no rule."
        inputs = trace_inputs(audit_trace)
        if not (
            is_valid_claimed_amount(result.get("claimed_deduction"))
            and is_valid_claimed_amount(inputs.get("claimed_deduction"))
        ):
            return "Claimed deduction is not a valid claim."
        if not same_decimal_values((
            result.get("claimed_deduction"),
            result.get("deduction"),
            inputs.get("claimed_deduction"),
            inputs.get("deduction"),
        )):
            return "Claimed deduction does not match the computed deduction."
        return None

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy calculate_deduction() dict to TaxDiagnosticResult.

        VERIFIED (with proof_ref) only for a matched claimed_deduction. A
        computed-only result, or one that carries no claim, is UNVERIFIABLE.
        """
        audit_trace = result.get("audit_trace")

        if result.get("computed_only"):
            return TaxDiagnosticResult.unverifiable(
                agent_message="Tax deduction was computed but not verified against a claim.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "TDS_COMPUTED_ONLY"),
                    "audit_trace": audit_trace,
                    "deduction": result.get("deduction"),
                    "net_payable": result.get("net_payable"),
                },
            )

        if result.get("verified") is not True:
            return TaxDiagnosticResult.blocked(
                agent_message="Tax deduction verification could not be completed.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "TDS_UNKNOWN"),
                    "audit_trace": audit_trace,
                    "error": result.get("error"),
                    "deduction": result.get("deduction"),
                    "net_payable": result.get("net_payable"),
                    "claimed_deduction": result.get("claimed_deduction"),
                },
            )

        if audit_trace is None:
            raise ValueError(
                "VERIFIED result requires audit_trace — "
                "use UNVERIFIABLE if no evidence was established."
            )

        if result.get("claimed_deduction") is None:
            return TaxDiagnosticResult.unverifiable(
                agent_message="Tax deduction was not verified against a claim.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "TDS_UNKNOWN"),
                    "audit_trace": audit_trace,
                    "deduction": result.get("deduction"),
                    "net_payable": result.get("net_payable"),
                },
            )

        # A hand-edited dict must not pass: the trace must name its rule, and
        # the claim must be a valid claim (as calculate_deduction() parses it)
        # equal to the computed deduction in the result and the hashed trace.
        failure = TDSGuard._claim_failure(result, audit_trace)
        if failure is not None:
            return TaxDiagnosticResult.blocked(
                agent_message="Tax deduction verification could not be completed.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "TDS_UNKNOWN"),
                    "audit_trace": audit_trace,
                    "error": failure,
                },
            )

        return TaxDiagnosticResult.verified(
            agent_message="Tax deduction verified.",
            developer_fields={
                "constraint_id": trace_constraint_id(audit_trace, "TDS_UNKNOWN"),
                "statute": audit_trace.get("statute"),
                "jurisdiction": audit_trace.get("jurisdiction"),
                "audit_trace": audit_trace,
                "deduction": result.get("deduction"),
                "net_payable": result.get("net_payable"),
                "claimed_deduction": result.get("claimed_deduction"),
            },
            evidence=audit_trace,
        )
