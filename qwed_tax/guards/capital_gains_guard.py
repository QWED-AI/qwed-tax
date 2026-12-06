from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Optional, Tuple

from qwed_tax.audit import (
    CG_DEBT_FUND_50AA,
    CG_EQUITY_LTCG_112A,
    CG_EQUITY_STCG_111A,
    CG_NO_RATE_CONFIGURED,
    build_trace,
)
from qwed_tax.diagnostics import TaxDiagnosticResult
from qwed_tax.numeric import decimal_evidence, parse_bounded_decimal_field, safe_text

class CapitalGainsGuard:
    """
    Deterministic Guard for Capital Gains Classification (STCG vs LTCG).
    Uses strict calendar logic to determine holding period.
    """
    
    def determine_term(self, purchase_date: str, sale_date: str, asset_type: str) -> str:
        """
        Calculates Holding Period in days and returns 'LTCG' or 'STCG'.
        Raises ValueError on unparseable dates, a sale before the purchase,
        or unknown asset types.
        """
        try:
            d1 = datetime.strptime(purchase_date, "%Y-%m-%d")
            d2 = datetime.strptime(sale_date, "%Y-%m-%d")
            days = (d2 - d1).days
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Invalid date format. Expected YYYY-MM-DD, got '{safe_text(purchase_date)}' and '{safe_text(sale_date)}'."
            ) from exc
        # A negative holding period is no holding period: it was read as
        # STCG and could be verified (#105).
        if days < 0:
            raise ValueError(
                f"Sale date {d2.date().isoformat()} is before purchase date {d1.date().isoformat()}."
            )

        # Deterministic Thresholds (India FY 2024-25)
        # Source: Income Tax Act
        thresholds = {
            "equity": 365,       # > 1 year
            "real_estate": 730,  # > 2 years
            "debt": 1095
        }

        if not isinstance(asset_type, str) or not asset_type.strip():
            raise ValueError(f"Unknown asset type '{safe_text(asset_type)}'. Known types: equity, real_estate, debt, debt_fund.")

        asset_key = asset_type.strip().lower()

        # Debt funds purchased after Apr 2023 are ALWAYS STCG (slab rate)
        # regardless of holding period — special-case before threshold lookup
        if asset_key == "debt_fund":
            return "STCG"

        if asset_key not in thresholds:
            raise ValueError(f"Unknown asset type '{safe_text(asset_type)}'. Known types: equity, real_estate, debt, debt_fund.")

        limit = thresholds[asset_key]
        return "LTCG" if days > limit else "STCG"

    @staticmethod
    def _parse_rate(claimed_rate: Any) -> Tuple[Optional[Decimal], Optional[str]]:
        """A claimed rate in percent as a Decimal, or (None, reason).

        Text may end in one "%". Rates are compared as numbers, so "12.50" is
        the same rate as "12.5" (#76): comparing text rejected it. Before, every
        "%" anywhere was removed, so "%12.5" and "12.5%%" verified too.
        """
        value = claimed_rate
        if isinstance(value, str):
            value = value.strip()
            if value.endswith("%"):
                value = value[:-1].rstrip()
        return parse_bounded_decimal_field(value, "claimed_rate")

    def verify_tax_rate(self, asset_type: str, term: str, claimed_rate: Any) -> Dict[str, Any]:
        """
        Verifies if the LLM hallucinated the tax rate.
        hard-coded statutory rates (FY 2024-25).
        """
        rates = {
            "equity_LTCG": ("12.5", CG_EQUITY_LTCG_112A),
            "equity_STCG": ("20", CG_EQUITY_STCG_111A),
            "debt_LTCG": ("SLAB", CG_DEBT_FUND_50AA),
            "debt_STCG": ("SLAB", CG_DEBT_FUND_50AA),
        }
        
        # A non-text asset type or term has no configured rate. A non-text
        # asset type used to raise AttributeError here, and only text goes
        # into the trace, which a verified result hashes.
        if not isinstance(asset_type, str):
            asset_type = None
        if not isinstance(term, str):
            term = None
        key = f"{asset_type.lower() if asset_type is not None else None}_{term}"
        entry = rates.get(key)

        if not entry:
             return {
                 "verified": False,
                 "error": f"No statutory rate configured for {safe_text(key)}. Cannot verify claimed rate.",
                 "audit_trace": build_trace(
                     CG_NO_RATE_CONFIGURED,
                     "NO_RATE",
                     # Bounded: this text matched no configured rate.
                     {
                         "asset_type": safe_text(asset_type) if asset_type is not None else None,
                         "term": safe_text(term) if term is not None else None,
                     },
                 ),
             }

        expected, rule_ref = entry

        if expected == "SLAB":
            return {
                "verified": False,
                "error": (
                    f"Rate for {key} is subject to slab rates — cannot deterministically "
                    f"verify claimed rate of {safe_text(claimed_rate)}. Taxpayer's slab band is required for verification."
                ),
                "audit_trace": build_trace(
                    rule_ref, "SLAB_RATE", {"asset_type": asset_type, "term": term, "claimed_rate": safe_text(claimed_rate)}
                ),
            }
            
        claimed, rate_reason = self._parse_rate(claimed_rate)
        if rate_reason is not None:
            return {
                "verified": False,
                "error": f"Invalid claimed rate for {key}: {rate_reason}",
                "audit_trace": build_trace(
                    rule_ref, "INVALID_RATE", {"asset_type": asset_type, "term": term}
                ),
            }

        if claimed != Decimal(expected):
            return {
                "verified": False,
                "error": f"Rate Mismatch for {key}: Statutory Rate is {expected}%, LLM claimed {safe_text(claimed_rate)}.",
                "audit_trace": build_trace(
                    rule_ref, "RATE_MISMATCH",
                    {"asset_type": asset_type, "term": term, "expected": expected, "claimed": decimal_evidence(claimed)},
                ),
            }

        return {
            "verified": True,
            "audit_trace": build_trace(
                # Canonical, so "12.5%" and "12.50" give the same proof_ref.
                rule_ref, "RATE_VERIFIED",
                {"asset_type": asset_type, "term": term, "expected": expected, "claimed": decimal_evidence(claimed)},
            ),
        }

    _UNVERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"NO_RATE", "SLAB_RATE"})

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy verify_tax_rate() dict to TaxDiagnosticResult."""
        verified = result.get("verified", False)
        audit_trace = result.get("audit_trace")

        if not verified:
            outcome = audit_trace.get("outcome") if audit_trace else None
            if outcome in CapitalGainsGuard._UNVERIFIABLE_OUTCOMES:
                return TaxDiagnosticResult.unverifiable(
                    agent_message="Capital gains tax rate could not be verified — insufficient evidence or unknown rule.",
                    developer_fields={
                        "constraint_id": audit_trace["rule_id"] if audit_trace else "CG_UNKNOWN",
                        "audit_trace": audit_trace,
                        "error": result.get("error"),
                    },
                )
            return TaxDiagnosticResult.blocked(
                agent_message="Capital gains tax rate verification could not be completed.",
                developer_fields={
                    "constraint_id": audit_trace["rule_id"] if audit_trace else "CG_UNKNOWN",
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
            agent_message="Capital gains tax rate verified.",
            developer_fields={
                "constraint_id": audit_trace["rule_id"],
                "statute": audit_trace.get("statute"),
                "jurisdiction": audit_trace.get("jurisdiction"),
                "audit_trace": audit_trace,
            },
            evidence=audit_trace,
        )
