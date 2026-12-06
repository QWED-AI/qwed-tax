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
    safe_text,
    same_decimal_values,
    within_exact_range,
)

# TDS rules for FY 2025-26: Finance Act 2025 thresholds, in force from
# 1 April 2025. Section 194H's 2% rate applies from 1 October 2024 (Finance
# (No. 2) Act 2024). Thresholds are "exceeds" (>), as the Act words them.
TDS_TABLE = "FY 2025-26"
TDS_TABLE_EFFECTIVE_FROM = "2025-04-01"

class TDSGuard:
    """
    Guard for Tax Deducted at Source (TDS) / Withholding Tax.
    Enforces deduction rates based on service type and thresholds.
    """

    # Outcomes where the inputs cannot establish the deduction (#73): neither
    # verified nor a wrong claim.
    _UNVERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"CATCH_UP_REQUIRED", "MONTHLY_TEST_UNSUPPORTED"})
    # The only outcomes a VERIFIED deduction can carry.
    _VERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"DEDUCTION_REQUIRED", "BELOW_THRESHOLD"})

    def __init__(self):
        # Rates are strict Decimal to avoid float errors.
        self.tds_rules = {
            # 194J: aggregate in the financial year above 50,000.
            "PROFESSIONAL_FEES": {"rule": TDS_194J, "rate": Decimal("0.10"), "aggregate_threshold": Decimal("50000")},
            # 194C: a single payment above 30,000, or an aggregate in the
            # financial year above 1,00,000.
            "CONTRACTOR_INDIVIDUAL": {
                "rule": TDS_194C, "rate": Decimal("0.01"),
                "single_threshold": Decimal("30000"), "aggregate_threshold": Decimal("100000"),
            },
            "CONTRACTOR_FIRM": {
                "rule": TDS_194C, "rate": Decimal("0.02"),
                "single_threshold": Decimal("30000"), "aggregate_threshold": Decimal("100000"),
            },
            # 194H: aggregate in the financial year above 20,000, at 2%.
            "COMMISSION": {"rule": TDS_194H, "rate": Decimal("0.02"), "aggregate_threshold": Decimal("20000")},
            # 194I: above 50,000 per month or part of a month. Invoice and
            # year-to-date amounts cannot express a monthly test, so rent is
            # UNVERIFIABLE until the input model supports it.
            "RENT_LAND": {"rule": TDS_194I, "rate": Decimal("0.10"), "monthly_threshold": Decimal("50000")},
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

    @staticmethod
    def _outcome(rule: Dict[str, Any], inv_amt: Decimal, ytd_amt: Decimal, aggregate: Decimal) -> str:
        """Which deduction applies to this invoice under the rule (#73)."""
        if "monthly_threshold" in rule:
            return "MONTHLY_TEST_UNSUPPORTED"
        aggregate_threshold = rule["aggregate_threshold"]
        if aggregate > aggregate_threshold:
            if ytd_amt > aggregate_threshold or ytd_amt == 0:
                # Crossed earlier in the year, or this invoice is the whole
                # aggregate: TDS is due on this invoice.
                return "DEDUCTION_REQUIRED"
            # First crossing with earlier payments: TDS is also due on those,
            # and what was deducted from them is not known.
            return "CATCH_UP_REQUIRED"
        single_threshold = rule.get("single_threshold")
        if single_threshold is not None and inv_amt > single_threshold:
            return "DEDUCTION_REQUIRED"
        return "BELOW_THRESHOLD"

    @staticmethod
    def _trace_inputs(rule_key: str, rule: Dict[str, Any], inv_amt: Decimal, ytd_amt: Decimal, aggregate: Decimal) -> Dict[str, Any]:
        """Decision inputs for the audit trace, including the applied
        thresholds, rate, table year and effective date (#73)."""
        inputs: Dict[str, Any] = {
            "service_type": rule_key,
            "invoice_amount": decimal_evidence(inv_amt),
            "ytd_payment": decimal_evidence(ytd_amt),
            # Canonical, like the amounts it sums (Devin, cubic on #105).
            "total_exposure": decimal_evidence(aggregate),
            "rate": decimal_evidence(rule["rate"]),
            "table": TDS_TABLE,
            "effective_from": TDS_TABLE_EFFECTIVE_FROM,
        }
        for key, label in (
            ("aggregate_threshold", "aggregate_threshold"),
            ("single_threshold", "single_payment_threshold"),
            ("monthly_threshold", "monthly_threshold"),
        ):
            if key in rule:
                inputs[label] = decimal_evidence(rule[key])
        return inputs

    @staticmethod
    def _unverifiable_message(outcome: str, rule: Dict[str, Any], ytd_amt: Decimal) -> str:
        if outcome == "CATCH_UP_REQUIRED":
            return (
                f"The financial-year aggregate first exceeds {decimal_text(rule['aggregate_threshold'])} "
                f"with this invoice, so TDS is also due on the earlier payments of {decimal_text(ytd_amt)}. "
                "What was already deducted from them is not known, so the deduction cannot be verified."
            )
        return (
            f"Section 194I applies a threshold of {decimal_text(rule['monthly_threshold'])} per month or "
            f"part of a month ({TDS_TABLE}). Invoice and year-to-date amounts cannot apply a monthly test, "
            "so the rent deduction cannot be verified."
        )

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

        Rules are the FY 2025-26 ones (#73). When the year's aggregate is
        first crossed with earlier payments (a catch-up deduction is due on
        them), and for 194I rent (a monthly test), the result is
        UNVERIFIABLE: the guard never verifies a partial deduction.
        """
        rule_key = self._rule_key(service_type)
        rule = self.tds_rules.get(rule_key) if rule_key else None
        if not rule:
            return {
                "verified": False,
                "error": f"No TDS rule configured for service type '{safe_text(service_type)}'. Cannot verify — block pending rule configuration.",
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

        try:
            with exact_arithmetic():
                total_exposure = inv_amt + ytd_amt
            outcome = self._outcome(rule, inv_amt, ytd_amt, total_exposure)
            if outcome == "DEDUCTION_REQUIRED":
                with exact_arithmetic():
                    deduction = inv_amt * rule["rate"]
                    net_payable = inv_amt - deduction
        except ValueError:
            return {"verified": False, "error": INEXACT_ARITHMETIC_MESSAGE}

        trace_inputs = self._trace_inputs(rule_key, rule, inv_amt, ytd_amt, total_exposure)
        if outcome in self._UNVERIFIABLE_OUTCOMES:
            return {
                "verified": False,
                "error": self._unverifiable_message(outcome, rule, ytd_amt),
                "audit_trace": build_trace(rule["rule"], outcome, trace_inputs),
            }

        if outcome == "DEDUCTION_REQUIRED":
            result: Dict[str, Any] = {
                "deduction": decimal_text(deduction),
                "net_payable": decimal_text(net_payable),
                # Kept for backward compatibility; audit_trace carries the
                # canonical statutory reference.
                "section": service_type,
            }
        else:
            deduction = Decimal("0")
            result = {
                "deduction": "0",
                "net_payable": decimal_text(inv_amt),
            }
        trace_inputs["deduction"] = decimal_evidence(deduction)
        return self._apply_claim(result, rule, outcome, trace_inputs, deduction, claimed_deduction)

    @staticmethod
    def _apply_claim(
        result: Dict[str, Any],
        rule: Dict[str, Any],
        outcome: str,
        trace_inputs: Dict[str, Any],
        deduction: Decimal,
        claimed_deduction: Optional[Any],
    ) -> Dict[str, Any]:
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
        if audit_trace.get("outcome") not in TDSGuard._VERIFIABLE_OUTCOMES:
            return "Audit trace outcome is not one a verified deduction can have."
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

        outcome = audit_trace.get("outcome") if isinstance(audit_trace, dict) else None
        if outcome in TDSGuard._UNVERIFIABLE_OUTCOMES:
            return TaxDiagnosticResult.unverifiable(
                agent_message="Tax deduction cannot be verified from the inputs given.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "TDS_UNKNOWN"),
                    "audit_trace": audit_trace,
                    "error": result.get("error"),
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
