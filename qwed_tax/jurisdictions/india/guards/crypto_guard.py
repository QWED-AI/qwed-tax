import unicodedata
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from enum import Enum
from typing import Any, Dict, Optional
from pydantic import BaseModel

from qwed_tax.audit import VDA_115BBH, VDA_SETOFF_PROHIBITION, build_trace
from qwed_tax.canonical import has_unpaired_surrogate
from qwed_tax.diagnostics import TaxDiagnosticResult
from qwed_tax.numeric import (
    INEXACT_ARITHMETIC_MESSAGE,
    decimal_evidence,
    exact_arithmetic,
    parse_bounded_decimal_field,
    quantize_decimal,
)

_PAISA = Decimal("0.01")

# Income head names are short; a longer key is refused before it is folded
# or echoed in a trace.
_MAX_HEAD_LENGTH = 256


class AssetClass(str, Enum):
    VDA = "VDA" # Virtual Digital Asset (Crypto/NFT)
    EQUITY = "EQUITY"
    BUSINESS = "BUSINESS"

class TaxResult(BaseModel):
    verified: bool
    message: str
    allowed_set_off: Decimal
    audit_trace: Optional[Dict[str, Any]] = None

class CryptoTaxGuard:
    """
    Verifies Section 115BBH compliance for Indian Taxation.
    Key Rule: Loss from transfer of VDA cannot be set off against any other income.
    """

    def verify_set_off(self, losses: Dict[str, Decimal], gains: Optional[Dict[str, Decimal]] = None) -> TaxResult:
        """
        Verifies if the proposed set-off of losses is legal.
        losses: Dict like {"VDA": -5000, "EQUITY": -200}
        gains: Optional Dict like {"BUSINESS": 10000} — reserved for future
               inter-head adjustment verification.
        """

        # Fail closed: gain-side verification is not implemented yet.
        if gains:
            return TaxResult(
                verified=False,
                message="Gain-side set-off verification is not implemented in CryptoTaxGuard. Provide losses-only payload or route to inter-head set-off guard.",
                allowed_set_off=Decimal(0),
                audit_trace=build_trace(VDA_115BBH, "GAIN_SIDE_NOT_IMPLEMENTED", {"has_gains": True}),
            )

        parsed_losses, invalid = self._parse_losses(losses)
        if invalid is not None:
            return invalid

        # Rule 1: Check for VDA Losses being used. Keys are matched without
        # regard to case or padding, and every value is a finite, in-range
        # number, so a lower-case "vda" key or a float NaN loss cannot skip
        # the prohibition (#69).
        vda_losses = [value for key, value in parsed_losses if key == "VDA"]
        if any(value < 0 for value in vda_losses):
            return TaxResult(
                verified=False,
                message="⚠️ Section 115BBH Alert: Loss from VDA (Crypto/NFT) cannot be set off against any other income. It must lapse.",
                allowed_set_off=Decimal(0),
                audit_trace=build_trace(
                    VDA_SETOFF_PROHIBITION, "VDA_LOSS_SETOFF_BLOCKED", {"vda_loss": str(min(vda_losses))}
                ),
            )

        return TaxResult(
            verified=True,
            message="✅ No restricted VDA loss set-off detected.",
            allowed_set_off=Decimal(0),
            audit_trace=build_trace(
                VDA_115BBH, "NO_VDA_LOSS_SETOFF",
                # Sorted, so the same losses in another order give the same proof.
                {"losses": sorted([key, str(value)] for key, value in parsed_losses)},
            ),
        )

    @staticmethod
    def _parse_losses(losses: Any):
        """([(KEY, value)], None), or (None, a fail-closed TaxResult)."""
        def invalid(reason: str) -> TaxResult:
            return TaxResult(
                verified=False,
                message=reason,
                allowed_set_off=Decimal(0),
                audit_trace=build_trace(VDA_SETOFF_PROHIBITION, "INVALID_INPUT", {"reason": reason}),
            )

        if not isinstance(losses, dict):
            return None, invalid("losses must be a mapping of income head to amount.")
        parsed = []
        for key, value in losses.items():
            head = CryptoTaxGuard._income_head(key)
            if head is None:
                return None, invalid(
                    f"Each losses key must be a non-empty income head name of at most {_MAX_HEAD_LENGTH} characters, "
                    "without unpaired surrogates."
                )
            amount, reason = parse_bounded_decimal_field(value, f"losses[{head!r}]")
            if reason is not None:
                return None, invalid(reason)
            parsed.append((head, amount))
        return parsed, None

    @staticmethod
    def _income_head(key: Any):
        """The canonical income head for a losses key, or None.

        Format characters (zero-width space, joiners) are dropped and
        compatibility forms folded (full-width VDA), so neither can make a
        VDA loss look like another head.
        """
        if not issubclass(type(key), str):
            return None
        # Plain text, so a str subclass's own len() or iterator cannot hide
        # a VDA key from this check (#103 review).
        key = str.__str__(key)
        if len(key) > _MAX_HEAD_LENGTH:
            return None
        if has_unpaired_surrogate(key):
            # No canonical form, so the proof could not record it (#58).
            return None
        visible = "".join(ch for ch in key if unicodedata.category(ch) != "Cf")
        head = unicodedata.normalize("NFKC", visible).strip().upper()
        return head or None

    def verify_flat_tax_rate(self, vda_income: Decimal, claimed_tax: Decimal) -> TaxResult:
        """
        Verifies strict 30% tax on positive VDA income (plus cess usually, simplified here).
        """
        EXPECTED_RATE = Decimal("0.30")

        # Finite, in-range inputs only: NaN or an extreme value used to raise
        # InvalidOperation out of the comparisons or the rounding below (#69).
        for name, value in (("vda_income", vda_income), ("claimed_tax", claimed_tax)):
            parsed, reason = parse_bounded_decimal_field(value, name)
            if reason is not None:
                return TaxResult(
                    verified=False,
                    message=reason,
                    allowed_set_off=Decimal(0),
                    audit_trace=build_trace(VDA_115BBH, "INVALID_INPUT", {"field": name}),
                )
            if name == "vda_income":
                vda_income = parsed
            else:
                claimed_tax = parsed

        if vda_income == 0:
            if claimed_tax == 0:
                return TaxResult(
                    verified=True,
                    message="No VDA Income — zero tax confirmed.",
                    allowed_set_off=Decimal(0),
                    audit_trace=build_trace(VDA_115BBH, "ZERO_INCOME_ZERO_TAX", {"vda_income": "0", "claimed_tax": "0"}),
                )
            return TaxResult(
                verified=False,
                message=f"VDA income is zero but claimed tax is {claimed_tax}. Expected 0.",
                allowed_set_off=Decimal(0),
                audit_trace=build_trace(VDA_115BBH, "ZERO_INCOME_NONZERO_TAX", {"vda_income": "0", "claimed_tax": str(claimed_tax)}),
            )

        if vda_income < 0:
            return TaxResult(
                verified=False,
                message=f"VDA income is negative ({vda_income}) — this is a loss, not income. Use verify_set_off for loss treatment.",
                allowed_set_off=Decimal(0),
                audit_trace=build_trace(VDA_115BBH, "NEGATIVE_INCOME", {"vda_income": str(vda_income)}),
            )

        try:
            with exact_arithmetic(allow_dropped_zeros=True):
                expected_exact = vda_income * EXPECTED_RATE
            expected_tax = quantize_decimal(expected_exact, _PAISA, ROUND_HALF_UP)
            # A claim is never rounded (#76): rounding it half up let 300.004
            # verify against 300.00. Trailing zeros keep the value (300.000
            # is 300.00); a nonzero digit below one paisa does not.
            claim_in_paise = quantize_decimal(claimed_tax, _PAISA, ROUND_DOWN) == claimed_tax
        except ValueError:
            return TaxResult(
                verified=False,
                message=INEXACT_ARITHMETIC_MESSAGE,
                allowed_set_off=Decimal(0),
                audit_trace=build_trace(VDA_115BBH, "INEXACT", {"vda_income": str(vda_income)}),
            )

        # Canonical evidence, so "300", "300.00" and "3E+2" give the same proof_ref.
        flat_tax_evidence = {
            "vda_income": decimal_evidence(vda_income),
            "expected_tax": decimal_evidence(expected_tax),
            "claimed_tax": decimal_evidence(claimed_tax),
        }
        if claimed_tax == expected_tax:
             return TaxResult(
                verified=True,
                message=f"✅ VDA Tax correct (30% of {vda_income})",
                allowed_set_off=Decimal(0),
                audit_trace=build_trace(VDA_115BBH, "FLAT_TAX_VERIFIED", flat_tax_evidence),
            )
        else:
             precision_note = "" if claim_in_paise else (
                " The claim has digits below one paisa; claims are compared exactly at paise, not rounded."
             )
             return TaxResult(
                verified=False,
                message=f"❌ Section 115BBH Violation: VDA Income taxed at 30% flat. Expected {expected_tax}, Claimed {claimed_tax}.{precision_note}",
                allowed_set_off=Decimal(0),
                audit_trace=build_trace(VDA_115BBH, "FLAT_TAX_MISMATCH", flat_tax_evidence),
            )

    _UNVERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"GAIN_SIDE_NOT_IMPLEMENTED"})

    @staticmethod
    def to_diagnostic(result: TaxResult) -> TaxDiagnosticResult:
        """Convert a TaxResult to TaxDiagnosticResult."""
        verified = result.verified
        audit_trace = result.audit_trace

        if not verified:
            outcome = audit_trace.get("outcome") if audit_trace else None
            if outcome in CryptoTaxGuard._UNVERIFIABLE_OUTCOMES:
                return TaxDiagnosticResult.unverifiable(
                    agent_message="Crypto tax could not be verified — gain-side verification not implemented.",
                    developer_fields={
                        "constraint_id": audit_trace["rule_id"] if audit_trace else "VDA_UNKNOWN",
                        "audit_trace": audit_trace,
                        "error": result.message,
                        "allowed_set_off": str(result.allowed_set_off),
                    },
                )
            return TaxDiagnosticResult.blocked(
                agent_message="Crypto tax verification could not be completed.",
                developer_fields={
                    "constraint_id": audit_trace["rule_id"] if audit_trace else "VDA_UNKNOWN",
                    "audit_trace": audit_trace,
                    "error": result.message,
                    "allowed_set_off": str(result.allowed_set_off),
                },
            )

        if audit_trace is None:
            raise ValueError(
                "VERIFIED result requires audit_trace — "
                "use UNVERIFIABLE if no evidence was established."
            )

        return TaxDiagnosticResult.verified(
            agent_message="Crypto tax verified.",
            developer_fields={
                "constraint_id": audit_trace["rule_id"],
                "statute": audit_trace.get("statute"),
                "jurisdiction": audit_trace.get("jurisdiction"),
                "audit_trace": audit_trace,
                "allowed_set_off": str(result.allowed_set_off),
            },
            evidence=audit_trace,
        )
