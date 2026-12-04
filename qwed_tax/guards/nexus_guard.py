from decimal import Decimal
import json
import math
import re
from typing import Any, Dict, Optional, Union

from qwed_tax.audit import ECONOMIC_NEXUS, build_trace
from qwed_tax.canonical import canonical_json
from qwed_tax.diagnostics import TaxDiagnosticResult, trace_constraint_id
from qwed_tax.numeric import (
    EXACT_DIGITS,
    decimal_evidence,
    decimal_text,
    parse_bounded_decimal_field,
    safe_text,
)

# A count as the trace records it: plain decimal digits.
_COUNT_TEXT = re.compile(r"0|[1-9]\d*", re.ASCII)


def _count_text(count: int) -> str:
    """The count as decimal text, without str(int): that raises past the
    interpreter's integer digit limit (CodeRabbit on #105)."""
    return format(Decimal(count), "f")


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


def _refusal(outcome: str, error: str, inputs: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    """A failed check_nexus_liability() result with its audit trace."""
    return {
        "verified": False,
        **extra,
        "error": error,
        "audit_trace": build_trace(ECONOMIC_NEXUS, outcome, inputs),
    }


class NexusGuard:
    """
    Deterministic Guard for Economic Nexus (Sales Tax) thresholds.
    Acts as a pre-filter for Avalara/Stripe Tax.
    """
    def __init__(self):
        # 2025 Economic Nexus Thresholds (Simplified High-Risk States)
        # Source: Streamlined Sales Tax Governing Board
        self.state_thresholds = {
            "CA": {"amount": Decimal("500000"), "transactions": 0},
            "NY": {"amount": Decimal("500000"), "transactions": 100},
            "TX": {"amount": Decimal("500000"), "transactions": 0},
            "FL": {"amount": Decimal("100000"), "transactions": 0},
            "IL": {"amount": Decimal("100000"), "transactions": 200},
            "PA": {"amount": Decimal("100000"), "transactions": 0},
            "OH": {"amount": Decimal("100000"), "transactions": 200},
            "GA": {"amount": Decimal("100000"), "transactions": 200},
        }

    def check_nexus_liability(
        self,
        state: str,
        ytd_sales: Any,
        transaction_count: Union[int, float],
        llm_decision: Optional[str] = None,
        *,
        claimed_collects_tax: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Verify an explicit tax-collection claim against the computed nexus.

        ``llm_decision`` is retained for positional compatibility but is no
        longer interpreted: free-form model output cannot be a verification
        substrate. Callers must provide ``claimed_collects_tax`` to obtain a
        verified result; otherwise this method returns a computed-only result.

        Every result carries an ``audit_trace`` (#60); ``to_diagnostic()``
        turns the result into a TaxDiagnosticResult.
        """
        # The real type and the plain text, so a str subclass's own upper()
        # cannot change which state is checked. Only ASCII is upper-cased:
        # upper() folds look-alikes such as the fl ligature (U+FB02) into
        # "FL" and a dotless i (U+0131) into "I" (#105), so other text
        # matches no state, as the borrower-role vocabulary already requires.
        if not issubclass(type(state), str):
            return _refusal("INVALID_INPUT", "state must be a string.", {"invalid_field": "state"})
        state_text = str.__str__(state)
        state_code = state_text.upper() if state_text.isascii() else state_text
        if state_code not in self.state_thresholds:
            return _refusal(
                "UNKNOWN_STATE",
                f"State {state_code} not in configured nexus threshold table. Cannot verify nexus liability — block pending rule configuration.",
                {"state": safe_text(state_code)},
            )

        parsed_sales, sales_reason = parse_bounded_decimal_field(ytd_sales, "ytd_sales")
        if sales_reason is not None:
            return _refusal("INVALID_INPUT", sales_reason, {"invalid_field": "ytd_sales"})
        if parsed_sales < 0:
            return _refusal(
                "INVALID_INPUT",
                "ytd_sales must be a non-negative numeric value.",
                {"invalid_field": "ytd_sales"},
            )
        count, count_reason = self._transaction_count(transaction_count)
        if count_reason is not None:
            return _refusal("INVALID_INPUT", count_reason, {"invalid_field": "transaction_count"})
        threshold = self.state_thresholds[state_code]

        # Check if threshold crossed
        amount_crossed = parsed_sales >= threshold["amount"]
        tx_crossed = count >= threshold["transactions"] if threshold["transactions"] > 0 else False

        has_nexus = amount_crossed or tx_crossed

        reason = []
        if amount_crossed:
            reason.append(
                f"YTD Sales ${decimal_text(parsed_sales)} >= ${decimal_text(threshold['amount'])}"
            )
        if tx_crossed:
            reason.append(f"Transactions {_count_text(count)} >= {threshold['transactions']}")

        # The decision's inputs, normalised: amounts in their canonical text,
        # so "600000" and "600000.00" give the same proof (Devin on #105).
        # The count is recorded as text, since it can be larger than a JSON
        # number holds exactly.
        facts = {
            "state": state_code,
            "ytd_sales": decimal_evidence(parsed_sales),
            "transaction_count": _count_text(count),
            "amount_threshold": decimal_evidence(threshold["amount"]),
            "transaction_threshold": threshold["transactions"],
            "has_nexus": has_nexus,
        }

        if claimed_collects_tax is None:
            return _refusal(
                "COMPUTED_ONLY",
                "Computed nexus liability only. Provide claimed_collects_tax as a boolean for deterministic verification.",
                facts,
                computed_only=True,
                has_nexus=has_nexus,
            )

        if type(claimed_collects_tax) is not bool:
            return _refusal(
                "INVALID_CLAIM",
                "Invalid claimed_collects_tax. Expected a boolean true/false for deterministic verification.",
                facts,
                has_nexus=has_nexus,
            )

        verified = claimed_collects_tax is has_nexus
        if verified:
            outcome = "NEXUS_COLLECTS" if has_nexus else "NO_NEXUS"
        else:
            outcome = "NEXUS_NOT_COLLECTED" if has_nexus else "COLLECTS_WITHOUT_NEXUS"
        return {
            "verified": verified,
            "has_nexus": has_nexus,
            "claimed_collects_tax": claimed_collects_tax,
            "error": None if verified else (
                f"Nexus Violation: {state_code} threshold exceeded ({', '.join(reason)}). Tax collection is mandatory."
                if has_nexus
                else f"Nexus claim mismatch: {state_code} is below its configured threshold, but tax collection was claimed."
            ),
            "audit_trace": build_trace(
                ECONOMIC_NEXUS, outcome, {**facts, "claimed_collects_tax": claimed_collects_tax}
            ),
        }

    @staticmethod
    def _transaction_count(value: Any) -> tuple[Optional[int], Optional[str]]:
        """The count as a plain int, or (None, reason).

        The count must be a finite, non-negative whole number: a negative
        count is a malformed fact, not "below threshold" (Sentry review on
        #65), and 2.5 is not a count (#76); an integral float such as 200.0
        is still one. The real type is checked and its plain value read, so
        an int or float subclass's own methods decide nothing.
        """
        kind = type(value)
        if kind is bool or not issubclass(kind, (int, float)):
            return None, "transaction_count must be a numeric value."
        if issubclass(kind, int):
            count = int.__int__(value)
            # A huge int cannot be echoed as text (#69), so ints are bounded.
            if abs(count) >= 10 ** EXACT_DIGITS:
                return None, "transaction_count is outside the supported numeric range."
        else:
            number = float.__float__(value)
            if not math.isfinite(number):
                return None, "transaction_count must be a finite numeric value."
            if number < 0:
                return None, "transaction_count must be a non-negative numeric value."
            if not number.is_integer():
                return None, "transaction_count must be a whole number."
            count = int(number)
        if count < 0:
            return None, "transaction_count must be a non-negative numeric value."
        return count, None

    _UNVERIFIABLE_OUTCOMES: frozenset[str] = frozenset({"UNKNOWN_STATE", "COMPUTED_ONLY"})

    @staticmethod
    def _verified_trace(result: Dict[str, Any], trace: Any) -> "tuple[Optional[Dict[str, Any]], Optional[str]]":
        """The trace a verified=True result can be VERIFIED on, or (None, reason).

        trace is the converter's snapshot (_snapshot), so a hand-edited or
        self-editing dict decides nothing (cubic, CodeRabbit on #105).
        check_nexus_liability() is run again on the state, sales, count and
        claim it records: it must verify and give exactly this trace,
        thresholds and nexus included (CodeRabbit, cubic, CodeAnt on #105).
        The result must repeat the trace's nexus and claim.
        """
        if trace is _UNREADABLE:
            return None, "Audit trace has no canonical form."
        inputs = trace.get("inputs") if type(trace) is dict else None
        if trace_constraint_id(trace, "") != ECONOMIC_NEXUS.rule_id or type(inputs) is not dict:
            return None, "Audit trace is missing or names another rule."
        count = inputs.get("transaction_count")
        if type(count) is not str or not _COUNT_TEXT.fullmatch(count) or len(count) > EXACT_DIGITS:
            return None, "Audit trace does not record a transaction count."
        redone = NexusGuard().check_nexus_liability(
            inputs.get("state"),
            inputs.get("ytd_sales"),
            int(Decimal(count)),
            claimed_collects_tax=inputs.get("claimed_collects_tax"),
        )
        if redone["verified"] is not True or canonical_json(redone["audit_trace"]) != canonical_json(trace):
            return None, "Audit trace is not the one its inputs give."
        if (
            result.get("has_nexus") is not redone["has_nexus"]
            or result.get("claimed_collects_tax") is not redone["claimed_collects_tax"]
        ):
            return None, "Result does not match its audit trace."
        return trace, None

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy check_nexus_liability() dict to TaxDiagnosticResult (#60).

        VERIFIED (with proof_ref) only for a boolean claimed_collects_tax
        that matches the computed nexus. A computed-only result, or a state
        with no configured threshold, is UNVERIFIABLE. Invalid input, an
        invalid claim and a claim the computed nexus refutes are BLOCKED.
        """
        audit_trace = result.get("audit_trace")
        trace = _snapshot(audit_trace)
        outcome = _outcome(trace, audit_trace)
        fields = {
            "constraint_id": trace_constraint_id(trace, ECONOMIC_NEXUS.rule_id),
            "audit_trace": audit_trace,
            "error": result.get("error"),
            "has_nexus": result.get("has_nexus"),
        }

        if result.get("computed_only") or outcome in NexusGuard._UNVERIFIABLE_OUTCOMES:
            return TaxDiagnosticResult.unverifiable(
                agent_message="Sales tax nexus could not be verified from the inputs given.",
                developer_fields=fields,
            )

        if result.get("verified") is not True:
            return TaxDiagnosticResult.blocked(
                agent_message="Sales tax nexus verification could not be completed.",
                developer_fields=fields,
            )

        trace, failure = NexusGuard._verified_trace(result, trace)
        if failure is not None:
            return TaxDiagnosticResult.blocked(
                agent_message="Sales tax nexus verification could not be completed.",
                developer_fields={**fields, "error": failure},
            )

        inputs = trace["inputs"]
        return TaxDiagnosticResult.verified(
            agent_message="Sales tax nexus claim verified.",
            developer_fields={
                "constraint_id": ECONOMIC_NEXUS.rule_id,
                "statute": trace["statute"],
                "jurisdiction": trace["jurisdiction"],
                "audit_trace": trace,
                "has_nexus": inputs["has_nexus"],
                "claimed_collects_tax": inputs["claimed_collects_tax"],
            },
            evidence=trace,
        )
