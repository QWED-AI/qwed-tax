from typing import Dict, Any

from qwed_tax.audit import SPECULATIVE_43_5, SPECULATIVE_SETOFF_73, build_trace
from qwed_tax.diagnostics import TaxDiagnosticResult
from qwed_tax.numeric import decimal_text, parse_bounded_decimal_field, safe_text

class SpeculationGuard:
    """
    Deterministic Guard for Trading set-offs (Intraday vs F&O).
    Prevents 'Trapped Loss' errors where Speculative losses reduce Non-Speculative income.
    """

    _KNOWN_SPECULATIVE = {"intraday"}
    _KNOWN_NON_SPECULATIVE = {"f&o", "f_o", "futures", "options", "delivery", "business", "capital_gains", "capital gains"}
    _KNOWN_SOURCES = _KNOWN_SPECULATIVE | _KNOWN_NON_SPECULATIVE

    def verify_setoff(self, loss_source: str, loss_amount: Any, profit_source: str) -> Dict[str, Any]:
        """
        Deterministic Rule: Speculative losses (Intraday) cannot be set off against
        Non-Speculative income (F&O, Delivery).
        Intraday == Speculative.
        F&O == Non-Speculative (Business).
        Delivery == Capital Gains.
        """
        # The real type and the plain text, as the other guards read text
        # (#103). A source that is not text is refused instead of raising
        # (CodeRabbit on #109).
        for label, source in (("Loss source", loss_source), ("Profit source", profit_source)):
            if not issubclass(type(source), str):
                return {
                    "verified": False,
                    "error": f"{label} must be text, not {type(source).__name__}.",
                    "fix": 'Pass each trading source as a name, such as "intraday" or "f&o".',
                    "audit_trace": build_trace(
                        SPECULATIVE_43_5, "INVALID_INPUT",
                        {"loss_source": safe_text(loss_source), "profit_source": safe_text(profit_source)},
                    ),
                }
        # Normalize inputs
        loss_source = str.__str__(loss_source).lower()
        profit_source = str.__str__(profit_source).lower()
        # Bounded, so the loss amount echoed in the result cannot expand into
        # megabytes of text (#68). The reason is a fixed message.
        parsed_loss_amount, loss_reason = parse_bounded_decimal_field(loss_amount, "loss_amount")
        if loss_reason is not None:
            return {
                "verified": False,
                "error": loss_reason,
                "fix": "Provide a finite numeric loss amount within the supported range.",
                "audit_trace": build_trace(
                    SPECULATIVE_43_5, "INVALID_INPUT",
                    {"loss_source": loss_source, "loss_amount": safe_text(loss_amount)},
                ),
            }

        # Classify sources against known vocabulary — reject unrecognized strings
        loss_class = self._classify_source(loss_source)
        profit_class = self._classify_source(profit_source)

        if loss_class == "unknown":
            return {
                "verified": False,
                "error": f"Unrecognized loss source '{loss_source}'. Known sources: {', '.join(sorted(self._KNOWN_SOURCES))}.",
                "fix": "Use one of the recognized trading source names.",
                "audit_trace": build_trace(
                    SPECULATIVE_43_5, "UNKNOWN_LOSS_SOURCE", {"loss_source": loss_source}
                ),
            }
        if profit_class == "unknown":
            return {
                "verified": False,
                "error": f"Unrecognized profit source '{profit_source}'. Known sources: {', '.join(sorted(self._KNOWN_SOURCES))}.",
                "fix": "Use one of the recognized trading source names.",
                "audit_trace": build_trace(
                    SPECULATIVE_43_5, "UNKNOWN_PROFIT_SOURCE", {"profit_source": profit_source}
                ),
            }

        is_speculative_loss = loss_class == "speculative"
        is_speculative_profit = profit_class == "speculative"

        # STRICT RULE: Intraday Loss can ONLY be set off against Intraday Profit.
        if is_speculative_loss and not is_speculative_profit:
            return {
                "verified": False,
                "error": (
                    "Illegal Set-Off: Intraday (Speculative) loss of "
                    f"{decimal_text(parsed_loss_amount)} cannot reduce {profit_source}."
                ),
                "fix": (
                    f"Loss of {decimal_text(parsed_loss_amount)} must be CARRIED FORWARD "
                    "(4 years). It cannot be consumed now."
                ),
                "audit_trace": build_trace(
                    SPECULATIVE_SETOFF_73,
                    "ILLEGAL_SETOFF",
                    {"loss_source": loss_source, "loss_amount": decimal_text(parsed_loss_amount), "profit_source": profit_source},
                ),
            }

        return {
            "verified": True,
            "note": "Set-off allowed.",
            "audit_trace": build_trace(
                SPECULATIVE_43_5,
                "SETOFF_ALLOWED",
                {"loss_source": loss_source, "loss_amount": decimal_text(parsed_loss_amount), "profit_source": profit_source},
            ),
        }

    _UNVERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"UNKNOWN_LOSS_SOURCE", "UNKNOWN_PROFIT_SOURCE"})

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy verify_setoff() dict to TaxDiagnosticResult."""
        verified = result.get("verified", False)
        audit_trace = result.get("audit_trace")

        if not verified:
            outcome = audit_trace.get("outcome") if audit_trace else None
            if outcome in SpeculationGuard._UNVERIFIABLE_OUTCOMES:
                return TaxDiagnosticResult.unverifiable(
                    agent_message="Speculative loss set-off could not be verified — unrecognized source.",
                    developer_fields={
                        "constraint_id": audit_trace["rule_id"] if audit_trace else "SPECULATIVE_UNKNOWN",
                        "audit_trace": audit_trace,
                        "error": result.get("error"),
                        "fix": result.get("fix"),
                    },
                )
            return TaxDiagnosticResult.blocked(
                agent_message="Speculative loss set-off verification could not be completed.",
                developer_fields={
                    "constraint_id": audit_trace["rule_id"] if audit_trace else "SPECULATIVE_UNKNOWN",
                    "audit_trace": audit_trace,
                    "error": result.get("error"),
                    "fix": result.get("fix"),
                },
            )

        if audit_trace is None:
            raise ValueError(
                "VERIFIED result requires audit_trace — "
                "use UNVERIFIABLE if no evidence was established."
            )

        return TaxDiagnosticResult.verified(
            agent_message="Speculative loss set-off verified.",
            developer_fields={
                "constraint_id": audit_trace["rule_id"],
                "statute": audit_trace.get("statute"),
                "jurisdiction": audit_trace.get("jurisdiction"),
                "audit_trace": audit_trace,
                "note": result.get("note"),
            },
            evidence=audit_trace,
        )

    @classmethod
    def _classify_source(cls, source: str) -> str:
        """Classify a trading source string. Returns 'speculative', 'non_speculative', or 'unknown'."""
        normalized = source.strip().lower().replace("-", "_").replace(" ", "_")
        if normalized in cls._KNOWN_SPECULATIVE:
            return "speculative"
        if normalized in cls._KNOWN_NON_SPECULATIVE:
            return "non_speculative"
        return "unknown"
