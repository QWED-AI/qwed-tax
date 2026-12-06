from typing import Any, Callable, ClassVar, Dict, Optional
import time
from datetime import date
from decimal import Decimal
from .audit import PREFLIGHT_COMPOSITE, build_trace
from .canonical import MAX_DEPTH, MAX_VALUES
from .diagnostics import TaxDiagnosticResult, TaxDiagnosticStatus, trace_inputs
from .guards.speculation_guard import SpeculationGuard
from .guards.capital_gains_guard import CapitalGainsGuard
from .guards.related_party_guard import RelatedPartyGuard
from .guards.valuation_guard import ValuationGuard
from .guards.remittance_guard import RemittanceGuard
from .guards.indirect_tax_guard import InputCreditGuard
from .guards.tds_guard import TDSGuard
from .guards.classification_guard import ClassificationGuard
from .guards.nexus_guard import NexusGuard
from .numeric import decimal_evidence, safe_text
from .jurisdictions.us.payroll_guard import PayrollGuard
from .jurisdictions.india.guards.crypto_guard import CryptoTaxGuard
from .jurisdictions.india.guards.investment_guard import InvestmentGuard
from .jurisdictions.india.guards.gst_guard import GSTGuard
from .jurisdictions.india.guards.deposit_guard import DepositRateGuard

class TaxPreFlight:
    """
    The 'Swiss Cheese' Defense Layer for Agentic Finance.
    Runs generic deterministic checks (Classification, Nexus) BEFORE
    heavy payroll or logic execution.
    """
    _ACTION_ALIASES: ClassVar[dict[str, str]] = {
        "hire_worker": "hire",
        "worker_classification": "hire",
        "sales_tax_check": "economic_nexus",
        "sales_tax_assessment": "economic_nexus",
    }

    _KNOWN_GAPS: ClassVar[dict[str, list[str]]] = {
        "hire": [
            "payroll_arithmetic",
            "withholding_legality",
            "reciprocity",
            "filing_obligations",
        ],
        "pay_invoice": [
            "itc_eligibility",
            "gst_split",
            "rcm_applicability",
        ],
    }

    _ACTION_CHECKS: ClassVar[dict[str, list[dict[str, Any]]]] = {
        "hire": [
            {
                "name": "worker_classification",
                "required": (
                    "worker_type",
                    "worker_facts.provides_tools",
                    "worker_facts.reimburses_expenses",
                    "worker_facts.indefinite_relationship",
                ),
                "handler": "_check_worker_classification",
            }
        ],
        "economic_nexus": [
            {
                "name": "economic_nexus",
                "required": (
                    "state",
                    "sales_data.amount",
                    "sales_data.transactions",
                    "claimed_collects_tax",
                ),
                "handler": "_check_economic_nexus",
            }
        ],
        "trade_tax": [
            {
                "name": "trader_setoff",
                "trigger": ("loss_head", "offset_head", "loss_amount"),
                "required": ("loss_head", "offset_head", "loss_amount"),
                "handler": "_check_trader_setoff",
            },
            {
                "name": "capital_gains",
                "trigger": ("asset_type", "dates", "claimed_rate"),
                "required": ("asset_type", "dates.buy", "dates.sell", "claimed_rate"),
                "handler": "_check_capital_gains",
            },
        ],
        "corporate_action": [
            {
                "name": "corporate_loans",
                "trigger": ("lender_type", "borrower_role", "interest_rate", "market_rate"),
                "required": ("lender_type", "borrower_role", "interest_rate", "market_rate"),
                "handler": "_check_corporate_loans",
            },
            {
                "name": "startup_valuation",
                "trigger": (
                    "investment_round",
                    "investment_amount",
                    "cap_price",
                    "discount",
                    "next_round_price",
                ),
                "required": (
                    "investment_round",
                    "investment_amount",
                    "cap_price",
                    "discount",
                    "next_round_price",
                    "claimed_shares",
                ),
                "select_if": "_names_convertible_note",
                "supported_if": "_supports_startup_valuation",
                "unsupported_message": (
                    'investment_round must be exactly "convertible_note": startup valuation is only '
                    "verified for convertible notes, so other rounds and spellings are blocked."
                ),
                "handler": "_check_startup_valuation",
            },
        ],
        "remit_money": [
            {
                "name": "international_remittance",
                "required": ("remittance_amount_usd", "purpose", "fy_usage"),
                "handler": "_check_international_remittance",
            }
        ],
        "expense_claim": [
            {
                "name": "expense_itc",
                "required": ("expense_category", "amount", "tax_paid"),
                "handler": "_check_expense_itc",
            }
        ],
        "pay_invoice": [
            {
                "name": "invoice_tds",
                "required": ("service_type", "amount", "ytd_payment", "claimed_deduction"),
                "handler": "_check_invoice_tds",
            }
        ],
    }

    # The fields that make a check run whatever the action (#108), so a
    # claim the intent carries is never ignored. Each is a field only that
    # check reads; fields several checks share (amount, state, dates,
    # purpose, discount, interest_rate, market_rate, investment_amount) do
    # not start a check on their own.
    _CLAIM_KEYS: ClassVar[dict[str, tuple[str, ...]]] = {
        "worker_classification": ("worker_type", "worker_facts"),
        "economic_nexus": ("sales_data", "claimed_collects_tax", "tax_decision"),
        "trader_setoff": ("loss_head", "offset_head", "loss_amount"),
        "capital_gains": ("asset_type", "claimed_rate"),
        "corporate_loans": ("lender_type", "borrower_role"),
        "startup_valuation": ("investment_round", "cap_price", "next_round_price", "claimed_shares", "claimed_price"),
        "international_remittance": ("remittance_amount_usd", "fy_usage"),
        "expense_itc": ("expense_category", "tax_paid"),
        "invoice_tds": ("service_type", "ytd_payment", "claimed_deduction"),
    }

    # Every check by name, in a fixed order: the order other actions'
    # checks run in after the action's own.
    _CHECKS_BY_NAME: ClassVar[dict[str, dict[str, Any]]] = {
        check["name"]: check for checks in _ACTION_CHECKS.values() for check in checks
    }

    def __init__(self):
        self.classifier = ClassificationGuard()
        self.nexus = NexusGuard()
        self.speculation = SpeculationGuard()
        self.cg = CapitalGainsGuard()
        self.related_party = RelatedPartyGuard()
        self.valuation = ValuationGuard()
        self.remittance = RemittanceGuard()
        self.indirect_tax = InputCreditGuard()
        self.withholding = TDSGuard()

        # Explicit dispatch tables for _ACTION_CHECKS, instead of getattr on
        # a name: only these methods can run. A handler or predicate name in
        # _ACTION_CHECKS that is missing here blocks the action.
        # Each handler records its refusal in the report and returns its
        # check's diagnostic.
        self._handlers: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], TaxDiagnosticResult]] = {
            "_check_worker_classification": self._check_worker_classification,
            "_check_economic_nexus": self._check_economic_nexus,
            "_check_trader_setoff": self._check_trader_setoff,
            "_check_capital_gains": self._check_capital_gains,
            "_check_corporate_loans": self._check_corporate_loans,
            "_check_startup_valuation": self._check_startup_valuation,
            "_check_international_remittance": self._check_international_remittance,
            "_check_expense_itc": self._check_expense_itc,
            "_check_invoice_tds": self._check_invoice_tds,
        }
        self._predicates: Dict[str, Callable[[Dict[str, Any]], bool]] = {
            "_supports_startup_valuation": self._supports_startup_valuation,
            "_names_convertible_note": self._names_convertible_note,
        }

    def audit_transaction(self, intent: Dict[str, Any]) -> Dict[str, Any]:
        """
        The 'Pre-Flight' Check for Agentic Finance.
        intent = {
            "action": "hire" | "economic_nexus" | "trade_tax" | "corporate_action" |
                      "remit_money" | "expense_claim" | "pay_invoice",
            ...
        }

        The action's checks run first. Every other check whose claim fields
        the intent carries (_CLAIM_KEYS) runs too and must pass, so a claim
        is never ignored (#108).

        Returns the report dict: allowed, action, blocks, checks_run,
        checks_not_run and, when there are any, advisories; plus status,
        proof_ref and is_authoritative. It is a view of
        audit_transaction_diagnostic()'s result (#60), so allowed is True
        exactly when that result is VERIFIED and its proof_ref resolves.
        """
        return self.report_view(self.audit_transaction_diagnostic(intent))

    def audit_transaction_diagnostic(self, intent: Dict[str, Any]) -> TaxDiagnosticResult:
        """The pre-flight verdict as one composite TaxDiagnosticResult (#60).

        Each guard result is converted with its guard's to_diagnostic(); a
        check that fails before its guard returns a result gets a BLOCKED
        diagnostic. The status is the worst of theirs (BLOCKED, then
        UNVERIFIABLE, then VERIFIED); an intent that runs no check is
        BLOCKED. Only when every check that ran is VERIFIED with a resolving
        proof_ref is the result VERIFIED: its audit_trace records the
        action, each check's proof_ref and audit_trace (and, for capital
        gains, the asset type and dates read and the term derived from
        them), checks_not_run, and the advisories (the TDS deduction to
        make), and its proof_ref is the hash of that trace. So the proof
        covers what was checked and what was not; it does not cover the
        checks in checks_not_run.

        developer_fields carries the report fields (action, checks_run,
        checks_not_run, blocks, advisories) and each check's diagnostic, as
        to_dict(), under "checks".
        """
        report, diagnostics = self._run(intent)
        return self._composite(report, diagnostics)

    def _run(self, intent: Dict[str, Any]) -> tuple[Dict[str, Any], list[tuple[str, TaxDiagnosticResult]]]:
        """The report fields and the (check name, diagnostic) of each check run."""
        # The real type, so an object that only claims to be a dict
        # through __class__ is refused instead of raising.
        if not issubclass(type(intent), dict) or not dict.__len__(intent):
            return self._blocked_report(
                "TaxPreFlight requires a non-empty intent payload with an explicit action.",
                action=None,
            ), []
        # One plain copy of the intent, nested values included, taken once
        # (Sourcery and cubic on #109). Claim selection, the field gates and
        # the handlers all read it; see _snapshot().
        try:
            intent = self._snapshot(intent)
        except ValueError as exc:
            return self._blocked_report(f"TaxPreFlight could not read the intent: {exc}.", action=None), []

        requested_action = intent.get("action")
        canonical_action = self._normalize_action(intent.get("action"))
        if canonical_action is None:
            supported_actions = ", ".join(sorted(self._ACTION_CHECKS))
            return self._blocked_report(
                f"TaxPreFlight requires a supported action. Supported actions: {supported_actions}.",
                action=requested_action,
            ), []

        dispatch_error = self._dispatch_error(canonical_action)
        if dispatch_error is not None:
            blocked = self._blocked_report(dispatch_error, action=canonical_action)
            # The claimed checks of other actions are listed too (Sourcery on
            # #109). They are found from their claim fields alone, so none of
            # the action's predicates, one of which may be missing, is called.
            blocked["checks_not_run"] = self._not_run_with_claimed(
                canonical_action, self._with_claimed_checks(canonical_action, intent, [])
            )
            return blocked, []

        report = {
            "allowed": True,
            "action": canonical_action,
            "blocks": [],
            "checks_run": [],
            "checks_not_run": [],
        }

        selected_checks = self._with_claimed_checks(
            canonical_action, intent, self._select_checks(canonical_action, intent)
        )
        if not self._names_own_check(canonical_action, [check["name"] for check in selected_checks]):
            report["allowed"] = False
            report["blocks"].append(self._format_missing_claim_message(canonical_action))
            # The claimed checks of other actions are listed too (Sourcery,
            # cubic and CodeRabbit on #109).
            report["checks_not_run"] = self._not_run_with_claimed(canonical_action, selected_checks)
            return report, []

        # A block before the handlers runs no check, so every selected check
        # is listed as not run, the claimed ones of other actions included.
        not_run = self._not_run_with_claimed(canonical_action, selected_checks)

        for check in selected_checks:
            dispatch_error = self._check_dispatch_error(canonical_action, check)
            if dispatch_error is not None:
                blocked = self._blocked_report(dispatch_error, action=canonical_action)
                blocked["checks_not_run"] = not_run
                return blocked, []

        unsupported = self._unsupported_reason(selected_checks, intent)
        if unsupported is not None:
            report["allowed"] = False
            report["blocks"].append(unsupported)
            report["checks_not_run"] = not_run
            return report, []

        for check in selected_checks:
            missing_fields = self._missing_fields(intent, check["required"])
            if missing_fields:
                report["allowed"] = False
                report["blocks"].append(
                    f"Action '{canonical_action}' is missing required fields for "
                    f"{check['name']}: {', '.join(missing_fields)}."
                )
                report["checks_not_run"] = not_run
                return report, []

        diagnostics = []
        for check in selected_checks:
            report["checks_run"].append(check["name"])
            diagnostics.append((check["name"], self._handlers[check["handler"]](intent, report)))

        report["checks_not_run"] = self._compute_checks_not_run(
            canonical_action, report["checks_run"]
        )
        return report, diagnostics

    # ---- composite result (#60) ----

    _SEVERITY: ClassVar[dict[TaxDiagnosticStatus, int]] = {
        TaxDiagnosticStatus.VERIFIED: 0,
        TaxDiagnosticStatus.UNVERIFIABLE: 1,
        TaxDiagnosticStatus.BLOCKED: 2,
    }

    def _composite(
        self,
        report: Dict[str, Any],
        diagnostics: list[tuple[str, TaxDiagnosticResult]],
    ) -> TaxDiagnosticResult:
        """One TaxDiagnosticResult for the report and its checks' diagnostics."""
        admitted = bool(diagnostics) and report["allowed"] is True and not report["blocks"] and all(
            diagnostic.status is TaxDiagnosticStatus.VERIFIED and diagnostic.is_authoritative
            for _, diagnostic in diagnostics
        )
        fields = {
            "constraint_id": PREFLIGHT_COMPOSITE.rule_id,
            "action": report["action"],
            "checks_run": list(report["checks_run"]),
            "checks_not_run": list(report["checks_not_run"]),
            "blocks": list(report["blocks"]),
            # An advisory (the TDS deduction to make) is an instruction for
            # an allowed payment only: a check of the run that passed must
            # not give one when another check blocks (Devin, cubic on #109).
            "advisories": list(report.get("advisories", [])) if admitted else [],
            "checks": {name: diagnostic.to_dict() for name, diagnostic in diagnostics},
        }
        if not diagnostics:
            return TaxDiagnosticResult.blocked(
                agent_message="Transaction blocked: the request is incomplete or unsupported.",
                developer_fields=fields,
            )
        if admitted:
            bound_facts = report.get("bound_facts", {})
            checks = []
            for name, diagnostic in diagnostics:
                check = {"name": name, "proof_ref": diagnostic.proof_ref, "audit_trace": diagnostic.audit_trace}
                if name in bound_facts:
                    # Facts the pre-flight read itself before calling the guard.
                    check["facts"] = bound_facts[name]
                checks.append(check)
            trace = build_trace(PREFLIGHT_COMPOSITE, "ALLOWED", {
                "action": report["action"],
                "checks": checks,
                "checks_not_run": list(report["checks_not_run"]),
                # Bound too, so a stored result cannot change the deduction
                # it tells the caller to make (CodeRabbit on #105).
                "advisories": list(report.get("advisories", [])),
            })
            return TaxDiagnosticResult.verified(
                agent_message="Transaction pre-flight checks verified.",
                developer_fields={**fields, "audit_trace": trace},
                evidence=trace,
            )
        worst = max((diagnostic.status for _, diagnostic in diagnostics), key=self._SEVERITY.__getitem__)
        if worst is TaxDiagnosticStatus.UNVERIFIABLE:
            return TaxDiagnosticResult.unverifiable(
                agent_message="Transaction blocked: a pre-flight check could not be verified.",
                developer_fields=fields,
            )
        # BLOCKED, or (never expected) every check VERIFIED while a block
        # was recorded: either way the transaction is refused.
        return TaxDiagnosticResult.blocked(
            agent_message="Transaction blocked: a pre-flight check failed.",
            developer_fields=fields,
        )

    @classmethod
    def _bound_scope(cls, result: TaxDiagnosticResult) -> Optional[Dict[str, Any]]:
        """The action, checks_run, checks_not_run and advisories a composite
        result's proof covers, or None unless it is an authoritative
        composite whose bound checks' own proofs resolve and whose checks
        are a run audit_transaction_diagnostic() can give: the action's
        checks, then the other checks the intent claimed (#108).

        These are read from the hashed audit_trace, not from the other
        developer_fields, which the proof does not cover (CodeRabbit on
        #105). The trace must be a PREFLIGHT_COMPOSITE that ALLOWED the
        action.
        """
        trace = cls._proven_trace(result)
        inputs = trace.get("inputs") if trace is not None else None
        if (
            type(inputs) is not dict
            or trace.get("rule_id") != PREFLIGHT_COMPOSITE.rule_id
            or trace.get("outcome") != "ALLOWED"
        ):
            return None
        names = cls._bound_check_names(inputs.get("checks"))
        action, not_run, advisories = (inputs.get(key) for key in ("action", "checks_not_run", "advisories"))
        if names is None or type(not_run) is not list:
            return None
        if type(advisories) is not list or not all(type(item) is str for item in advisories):
            return None
        # The checks must be a run audit_transaction_diagnostic() can give:
        # at least one of the action's own checks, each check once, the
        # action's in its order and then the other checks the intent
        # claimed (#108) in a fixed order; and checks_not_run what it lists
        # for them. So a composite with none of the action's checks, or
        # with checks out of order, is refused (CodeRabbit on #105).
        if type(action) is not str or action not in cls._ACTION_CHECKS:
            return None
        if (
            not cls._names_own_check(action, names)
            or cls._run_order(action, set(names)) != names
            or not_run != cls._compute_checks_not_run(action, names)
        ):
            return None
        return {"action": action, "checks_run": names, "checks_not_run": not_run, "advisories": advisories}

    @staticmethod
    def _proven_trace(result: TaxDiagnosticResult) -> Optional[Dict[str, Any]]:
        """One copy of a VERIFIED result's audit_trace, checked against its
        proof_ref, or None.

        Constructing a VERIFIED result serializes the trace once, checks
        proof_ref against that text and keeps the text parsed back, in
        plain values nobody else holds. Everything the report reads comes
        from this copy, so a trace changed after the check cannot change
        what is read (CodeRabbit on #105).
        """
        if result.status is not TaxDiagnosticStatus.VERIFIED:
            return None
        try:
            proven = TaxDiagnosticResult(
                TaxDiagnosticStatus.VERIFIED, "bound composite",
                {"audit_trace": result.audit_trace}, result.proof_ref,
            )
        except ValueError:
            return None
        return proven.audit_trace

    @staticmethod
    def _bound_check_names(checks: Any) -> Optional[list[str]]:
        """The names of a composite's bound checks, or None unless there is
        at least one and each check's proof_ref resolves against its own
        trace. checks comes from a proven copy, so it holds plain values."""
        if type(checks) is not list or not checks:
            return None
        names = []
        for check in checks:
            if type(check) is not dict or type(check.get("name")) is not str:
                return None
            try:
                # Construction refuses a proof_ref that does not resolve
                # against the check's own trace.
                TaxDiagnosticResult(
                    TaxDiagnosticStatus.VERIFIED, "bound check",
                    {"audit_trace": check.get("audit_trace")}, check.get("proof_ref"),
                )
            except ValueError:
                return None
            names.append(check["name"])
        return names

    @classmethod
    def report_view(cls, result: TaxDiagnosticResult) -> Dict[str, Any]:
        """The audit_transaction() report dict for a composite result.

        allowed is True only for an authoritative composite (VERIFIED, its
        proof_ref resolves, so does each bound check's, and its checks are
        a run audit_transaction_diagnostic() can give); its action, checks_run,
        checks_not_run and advisories are then read from the hashed trace,
        and it has no blocks. Otherwise these fields are read from
        developer_fields (a field that is not a list reads as []).
        advisories is present only when there are any.
        """
        fields = result.developer_fields

        def listed(name: str) -> list:
            value = fields.get(name)
            return list(value) if issubclass(type(value), list) else []

        scope = cls._bound_scope(result)
        if scope is not None:
            report = {"allowed": True, "action": scope["action"], "blocks": [],
                      "checks_run": scope["checks_run"], "checks_not_run": scope["checks_not_run"]}
            advisories = scope["advisories"]
        else:
            report = {
                "allowed": False,
                "action": fields.get("action"),
                "blocks": listed("blocks"),
                "checks_run": listed("checks_run"),
                "checks_not_run": listed("checks_not_run"),
            }
            # Advisories are read only from an allowed composite's hashed
            # trace, never from a refused result's developer_fields.
            advisories = []
        if advisories:
            report["advisories"] = advisories
        report["status"] = result.status.value
        report["proof_ref"] = result.proof_ref
        report["is_authoritative"] = report["allowed"]
        return report

    # ---- extracted checks (each keeps complexity flat) ----

    def _dispatch_error(self, action: str) -> str | None:
        """A fixed reason the action's checks cannot be dispatched, or None.

        Every handler and predicate named in _ACTION_CHECKS must be in the
        explicit tables; otherwise the action blocks before any check runs,
        so a check is never silently skipped.
        """
        for check in self._ACTION_CHECKS[action]:
            error = self._check_dispatch_error(action, check)
            if error is not None:
                return error
        return None

    def _check_dispatch_error(self, action: str, check: Dict[str, Any]) -> str | None:
        """A fixed reason one check cannot be dispatched, or None."""
        name = check.get("name")
        handler = check.get("handler")
        if not isinstance(handler, str) or handler not in self._handlers:
            return f"Action '{action}' check '{name}' has no registered handler; blocked."
        for key in ("supported_if", "select_if"):
            predicate = check.get(key)
            if predicate is not None and (not isinstance(predicate, str) or predicate not in self._predicates):
                return f"Action '{action}' check '{name}' has no registered predicate; blocked."
        return None

    def _normalize_action(self, action: Any) -> str | None:
        # The real type and the plain text, as the guards read text (#103).
        if not issubclass(type(action), str):
            return None
        text = str.__str__(action).strip()
        if not text:
            return None
        normalized = text.lower().replace(" ", "_")
        normalized = self._ACTION_ALIASES.get(normalized, normalized)
        return normalized if normalized in self._ACTION_CHECKS else None

    def _select_checks(self, action: str, intent: Dict[str, Any]) -> list[Dict[str, Any]]:
        checks = self._ACTION_CHECKS[action]
        if len(checks) == 1:
            return checks

        selected = []
        for check in checks:
            # A check named by the intent itself (e.g. a convertible note)
            # runs even when its trigger fields are incomplete, so missing
            # fields block instead of letting another check pass the action.
            if self._selected_by_intent(check, intent):
                selected.append(check)
                continue

            trigger_fields = check.get("trigger", check["required"])
            if not all(self._has_field(intent, field) for field in trigger_fields):
                continue

            predicate_name = check.get("supported_if")
            if predicate_name and not self._predicates[predicate_name](intent):
                continue

            selected.append(check)
        return selected

    def _with_claimed_checks(
        self, action: str, intent: Dict[str, Any], selected: list[Dict[str, Any]]
    ) -> list[Dict[str, Any]]:
        """The selected checks plus every check whose claim fields the
        intent carries (#108), in _run_order().

        A key counts as _has_field() counts a field: present, not None and
        not "". Any other value, {} and False included, runs the check,
        which then blocks unless the claim verifies. The real dict methods
        are used, so a subclass's own __contains__ or __getitem__ cannot
        hide a key.
        """
        names = {check["name"] for check in selected}
        for name, keys in self._CLAIM_KEYS.items():
            if any(self._claims(intent, key) for key in keys):
                names.add(name)
        return [self._CHECKS_BY_NAME[name] for name in self._run_order(action, names)]

    @classmethod
    def _snapshot(cls, intent: Dict[str, Any]) -> Dict[str, Any]:
        """One plain copy of the intent, or ValueError.

        Dicts, lists and tuples, nested ones and subclasses included, are
        rebuilt from their stored entries. A subclass of str, int or float
        becomes its plain value, as proof_ref hashing reads it (canonical.py),
        and so does a Decimal subclass; bool and None stay as they are. So a
        subclass cannot show the claim selection, the field gates and the
        handlers different values (its own strip(), upper(), __eq__ or
        __str__), a key cannot hide from a lookup through its own __hash__,
        and a change to the caller's objects after the copy is taken is not
        seen. The copy runs none of the caller's code, a refused type's name
        included (_type_name), so nothing on the same thread can change the
        intent while it is copied; a caller that shares the intent with
        other threads must not change it during the audit.

        The intent is refused when a value is of any other type (an object
        the checks would read through its own methods, which could give
        each check a different value, or only claim str through
        __class__), when a key is not text (an object key's own __eq__
        could later make it stand for a text key), when two keys of one
        dict are the same text, when it is nested more than MAX_DEPTH levels
        deep (a cyclic value included), when it holds more than MAX_VALUES
        values (so a shared container repeated at every level cannot make
        the copy exponential), or when it raises while it is copied.
        """
        budget = [MAX_VALUES]
        try:
            return cls._copy_plain(intent, 0, budget)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"it raised {cls._type_name(type(exc))} while it was copied") from exc

    @staticmethod
    def _type_name(kind: type) -> str:
        """kind's stored name, for a refusal: at most 100 characters.

        Read through type's own descriptor, so a metaclass that defines
        __name__ runs no code here and cannot raise out of the audit (cubic
        on #109). A stored name is always text to the interpreter, but it
        can be a str subclass whose metaclass leaves str out of its mro(),
        which issubclass() then misses; "".join() copies its characters
        into a plain str without calling any of its methods (Devin on
        #109).
        """
        return safe_text("".join((type.__dict__["__name__"].__get__(kind),)))

    @staticmethod
    def _plain_scalar(value: Any, kind: type) -> Any:
        """An int, float, str or Decimal, or a subclass of one, as its plain
        value: the base type's own conversion, so no override of the
        subclass runs."""
        if issubclass(kind, int):
            return int.__int__(value)
        if issubclass(kind, float):
            return float.__float__(value)
        if issubclass(kind, str):
            return str.__str__(value)
        return Decimal(value)

    @classmethod
    def _copy_dict(cls, value: Dict[Any, Any], depth: int, budget: list[int]) -> Dict[str, Any]:
        """A plain copy of a dict, read from its stored entries: every key
        text, and no two keys the same text."""
        plain: Dict[str, Any] = {}
        for key, item in dict.items(value):
            if not issubclass(type(key), str):
                raise ValueError(f"a key is not text ({cls._type_name(type(key))})")
            key = str.__str__(key)
            if key in plain:
                raise ValueError("two of its keys are the same text")
            plain[key] = cls._copy_plain(item, depth + 1, budget)
        return plain

    @classmethod
    def _copy_plain(cls, value: Any, depth: int, budget: list[int]) -> Any:
        """A plain copy of one value, for _snapshot()."""
        budget[0] -= 1
        if budget[0] < 0:
            raise ValueError(f"it holds more than {MAX_VALUES} values")
        kind = type(value)
        if kind is bool or value is None:
            return value
        if issubclass(kind, (int, float, str, Decimal)):
            return cls._plain_scalar(value, kind)
        if not issubclass(kind, (dict, list, tuple)):
            raise ValueError(f"a value is of type {cls._type_name(kind)}, which the audit does not read")
        if depth >= MAX_DEPTH:
            raise ValueError(f"it is nested more than {MAX_DEPTH} levels deep, or is cyclic")
        if issubclass(kind, dict):
            return cls._copy_dict(value, depth, budget)
        items = list.__iter__(value) if issubclass(kind, list) else tuple.__iter__(value)
        copied = [cls._copy_plain(item, depth + 1, budget) for item in items]
        return copied if issubclass(kind, list) else tuple(copied)

    @staticmethod
    def _is_value(value: Any) -> bool:
        """Whether a stored value counts as given: not None and not "".

        Only the real type and length are read, never the value's own
        __eq__ or __ne__, so False, 0 and {} are values and no object can
        make itself absent (or raise) here.
        """
        return value is not None and not (issubclass(type(value), str) and str.__len__(value) == 0)

    @classmethod
    def _claims(cls, intent: Dict[str, Any], key: str) -> bool:
        """Whether the intent carries key with a value: not None, not ""."""
        return dict.__contains__(intent, key) and cls._is_value(dict.__getitem__(intent, key))

    @classmethod
    def _run_order(cls, action: str, names: Any) -> list[str]:
        """The known check names among names, in the order they run: the
        action's own checks in its order, then the other checks in
        _CHECKS_BY_NAME order. Unknown names and repeats are dropped."""
        own = [check["name"] for check in cls._ACTION_CHECKS[action]]
        return [name for name in own if name in names] + [
            name for name in cls._CHECKS_BY_NAME if name not in own and name in names
        ]

    @classmethod
    def _not_run_with_claimed(cls, action: str, checks: list[Dict[str, Any]]) -> list[str]:
        """checks_not_run for a run that stops before any handler: the
        action's list, then the selected checks of other actions."""
        not_run = cls._compute_checks_not_run(action, [])
        own = {check["name"] for check in cls._ACTION_CHECKS[action]}
        return not_run + [check["name"] for check in checks if check["name"] not in own]

    @classmethod
    def _names_own_check(cls, action: str, names: list[str]) -> bool:
        """Whether names include at least one of the action's own checks."""
        return any(check["name"] in names for check in cls._ACTION_CHECKS[action])

    def _unsupported_reason(self, checks: list[Dict[str, Any]], intent: Dict[str, Any]) -> str | None:
        """Why a check the intent selected cannot verify it, or None.

        A check selected by the intent itself (select_if) skips the trigger
        path, so its supported_if predicate is applied here: an unsupported
        intent blocks instead of running or being skipped.
        """
        for check in checks:
            predicate_name = check.get("supported_if")
            if predicate_name and not self._predicates[predicate_name](intent):
                return check.get("unsupported_message") or (
                    f"Check '{check.get('name')}' does not support this intent; blocked."
                )
        return None

    def _selected_by_intent(self, check: Dict[str, Any], intent: Dict[str, Any]) -> bool:
        name = check.get("select_if")
        return bool(name) and self._predicates[name](intent)

    def _format_missing_claim_message(self, action: str) -> str:
        options = []
        for check in self._ACTION_CHECKS[action]:
            options.append(f"{check['name']} ({', '.join(check['required'])})")
        return (
            f"Action '{action}' did not include a complete verifiable claim. "
            f"Supported claim shapes: {'; '.join(options)}."
        )

    @classmethod
    def _compute_checks_not_run(cls, action: str, run_names: list[str]) -> list[str]:
        all_names = [c["name"] for c in cls._ACTION_CHECKS[action]]
        not_run = [name for name in all_names if name not in run_names]
        not_run.extend(cls._KNOWN_GAPS.get(action, []))
        return list(dict.fromkeys(not_run))

    def _missing_fields(self, payload: Dict[str, Any], fields: tuple[str, ...]) -> list[str]:
        return [field for field in fields if not self._has_field(payload, field)]

    def _has_field(self, payload: Dict[str, Any], field_path: str) -> bool:
        """Whether payload has field_path with a value, as _claims() counts
        one (CodeRabbit on #109: a value's own __ne__ is never called)."""
        current: Any = payload
        for part in field_path.split("."):
            if not issubclass(type(current), dict) or not dict.__contains__(current, part):
                return False
            current = dict.__getitem__(current, part)
        return self._is_value(current)

    def _blocked_report(self, message: str, action: Any = None) -> Dict[str, Any]:
        return {"allowed": False, "action": action, "blocks": [message], "checks_run": [], "checks_not_run": []}

    @staticmethod
    def _round_kind(intent: Dict[str, Any]) -> Optional[str]:
        """Classify investment_round for the convertible-note check.

        None when no round is given. "convertible_note" only for that exact
        plain string. Every other value is "unsupported": another round
        ("series_a"), another spelling ("Convertible Note", "C0NVERTIBLE_NOTE",
        "convertable_note"), or a non-string. The valuation check is then
        selected and blocks, so no spelling can skip it. The snapshot gives a
        str subclass as its stored text (#109), and the type is checked
        before any comparison, so no object with its own __eq__ can pass.
        """
        value = intent.get("investment_round")
        if value is None:
            return None
        if type(value) is not str:
            return "unsupported"
        if value == "":
            return None
        if value == "convertible_note":
            return "convertible_note"
        return "unsupported"

    def _supports_startup_valuation(self, intent: Dict[str, Any]) -> bool:
        return self._round_kind(intent) == "convertible_note"

    def _names_convertible_note(self, intent: Dict[str, Any]) -> bool:
        # Any round selects the valuation check; an unsupported one then
        # blocks (see _unsupported_reason).
        return self._round_kind(intent) is not None

    def _admit(
        self,
        report: Dict[str, Any],
        result: Dict[str, Any],
        to_diagnostic: Callable[[Dict[str, Any]], Any],
        label: str,
        block: Optional[str] = None,
    ) -> TaxDiagnosticResult:
        """Apply the admission rule to a guard result: record a refusal in
        the report, and return the check's diagnostic."""
        diagnostic, refusal = self._admission(result, to_diagnostic, label, block)
        if refusal is not None:
            report["allowed"] = False
            report["blocks"].append(refusal)
        return diagnostic

    @staticmethod
    def _refused(label: str, reason: str) -> TaxDiagnosticResult:
        """A BLOCKED diagnostic for a check that gave no usable result."""
        return TaxDiagnosticResult.blocked(
            agent_message=f"{label} verification could not be completed.",
            developer_fields={"constraint_id": "PREFLIGHT_CHECK_REFUSED", "error": reason},
        )

    def _check_worker_classification(self, intent: Dict[str, Any], report: Dict[str, Any]) -> TaxDiagnosticResult:
        class_check = self.classifier.verify_classification_claim(
            intent["worker_type"], intent["worker_facts"]
        )
        return self._admit(report, class_check, ClassificationGuard.to_diagnostic, "Worker classification")

    def _check_economic_nexus(self, intent: Dict[str, Any], report: Dict[str, Any]) -> TaxDiagnosticResult:
        legacy = self._legacy_nexus_claim_error(intent)
        if legacy is not None:
            report["allowed"] = False
            report["blocks"].append(legacy)
            return self._refused("Economic nexus", legacy)
        nexus_check = self.nexus.check_nexus_liability(
            intent["state"],
            intent["sales_data"]["amount"],
            intent["sales_data"]["transactions"],
            claimed_collects_tax=intent["claimed_collects_tax"],
        )
        return self._admit(report, nexus_check, NexusGuard.to_diagnostic, "Economic nexus")

    def _legacy_nexus_claim_error(self, intent: Dict[str, Any]) -> Optional[str]:
        """Why a tax_decision the intent carries cannot stand, or None.

        tax_decision is the legacy claim of the TypeScript SDK; this SDK
        verifies claimed_collects_tax. When present (as _claims() counts
        it), it must be exactly "no_tax" and agree with
        claimed_collects_tax, so it cannot carry a claim the check does
        not verify (Devin, Sourcery, cubic on #109).
        """
        if not self._claims(intent, "tax_decision"):
            return None
        if type(intent["tax_decision"]) is not str or intent["tax_decision"] != "no_tax":
            return 'tax_decision accepts only "no_tax"; pass claimed_collects_tax as a boolean instead.'
        if intent.get("claimed_collects_tax") is True:
            return 'tax_decision "no_tax" contradicts claimed_collects_tax: True.'
        return None

    def _check_trader_setoff(self, intent: Dict[str, Any], report: Dict[str, Any]) -> TaxDiagnosticResult:
        setoff = self.speculation.verify_setoff(
            intent["loss_head"],
            intent["loss_amount"],
            intent["offset_head"]
        )
        block = None
        if setoff.get("verified") is not True:
            # The error and the fix, when the guard gives them; otherwise
            # the default refusal (CodeRabbit on #105).
            parts = [setoff.get(key) for key in ("error", "fix")]
            block = " ".join(part for part in parts if issubclass(type(part), str) and part) or None
        return self._admit(report, setoff, SpeculationGuard.to_diagnostic, "Trading set-off", block)

    @staticmethod
    def _iso_date(text: str) -> str:
        """A date determine_term() has read ("%Y-%m-%d"), as ISO text."""
        return date(*time.strptime(text, "%Y-%m-%d")[:3]).isoformat()

    @staticmethod
    def _plain(value: Any) -> Any:
        """Text as its plain value, by its real type, so a str subclass's
        own methods (strip, lower, len) cannot answer differently to the
        calls that read it. Anything else is passed on for the guard to
        refuse."""
        return str.__str__(value) if issubclass(type(value), str) else value

    def _check_capital_gains(self, intent: Dict[str, Any], report: Dict[str, Any]) -> TaxDiagnosticResult:
        dates = intent["dates"]
        try:
            # Read once, as plain text, inside the try (as on main, so a read
            # that raises ValueError is refused too). The dates bound below
            # are the ones the term came from (Devin, cubic, CodeRabbit on
            # #105), and the term and the rate check get one asset type,
            # folded as determine_term() folds it, so "Equity" and "equity"
            # give one proof (CodeRabbit on #105).
            buy, sell, asset_type = (self._plain(value) for value in (dates["buy"], dates["sell"], intent["asset_type"]))
            term = self.cg.determine_term(buy, sell, asset_type)
            asset_type = asset_type.strip().lower()
            facts = {
                "asset_type": asset_type,
                "purchase_date": self._iso_date(buy),
                "sale_date": self._iso_date(sell),
                "term": term,
            }
        except ValueError as exc:
            reason = f"Capital gains classification failed: {exc}"
            report["allowed"] = False
            report["blocks"].append(reason)
            return self._refused("Capital gains", reason)
        # verify_tax_rate() sees the term, not the dates it came from, so
        # the composite binds the asset type and dates read and the term
        # derived from them (Devin, CodeAnt on #105).
        report.setdefault("bound_facts", {})["capital_gains"] = facts
        rate_check = self.cg.verify_tax_rate(asset_type, term, intent["claimed_rate"])
        block = None
        if rate_check.get("verified") is not True:
            block = rate_check.get("error", "Capital gains verification failed.")
        return self._admit(report, rate_check, CapitalGainsGuard.to_diagnostic, "Capital gains", block)

    def _check_corporate_loans(self, intent: Dict[str, Any], report: Dict[str, Any]) -> TaxDiagnosticResult:
        loan_check = self.related_party.verify_loan_compliance(
            intent["lender_type"],
            intent["borrower_role"],
            intent["interest_rate"],
            intent["market_rate"]
        )
        return self._admit(
            report, loan_check, RelatedPartyGuard.to_diagnostic, "Related-party loan", loan_check.get("message")
        )

    def _check_startup_valuation(self, intent: Dict[str, Any], report: Dict[str, Any]) -> TaxDiagnosticResult:
        if not self._supports_startup_valuation(intent):
            reason = (
                'investment_round must be exactly "convertible_note": startup valuation is only '
                "verified for convertible notes, so other rounds and spellings are blocked."
            )
            report["allowed"] = False
            report["blocks"].append(reason)
            return self._refused("Conversion", reason)
        val_check = self.valuation.verify_conversion(
            intent["investment_amount"],
            intent["cap_price"],
            intent["discount"],
            intent["next_round_price"],
            # An explicitly given claimed_price is checked even when empty, so
            # "" fails closed as an invalid claim instead of being ignored.
            claimed_price=intent.get("claimed_price"),
            claimed_shares=intent["claimed_shares"],
        )
        return self._admit(report, val_check, ValuationGuard.to_diagnostic, "Conversion")

    def _check_international_remittance(self, intent: Dict[str, Any], report: Dict[str, Any]) -> TaxDiagnosticResult:
        remit_check = self.remittance.verify_lrs_limit(
            intent["remittance_amount_usd"],
            intent["purpose"],
            intent["fy_usage"]
        )
        return self._admit(report, remit_check, RemittanceGuard.to_diagnostic, "Remittance")

    def _check_expense_itc(self, intent: Dict[str, Any], report: Dict[str, Any]) -> TaxDiagnosticResult:
        itc_check = self.indirect_tax.verify_itc_eligibility(
            intent["expense_category"],
            intent["amount"],
            intent["tax_paid"]
        )
        return self._admit(
            report, itc_check, InputCreditGuard.to_diagnostic, "Input tax credit", itc_check.get("reason")
        )

    @classmethod
    def _admission(
        cls,
        result: Dict[str, Any],
        to_diagnostic: Callable[[Dict[str, Any]], Any],
        label: str,
        block: Optional[str] = None,
    ) -> tuple[TaxDiagnosticResult, Optional[str]]:
        """A guard result's diagnostic, and why it cannot admit the action
        (None if it can).

        Follows qwed-verification's admission rule (core/attestation.py,
        _admission_refusal): only a result that is VERIFIED, verified=True and
        has a proof bound to it is admitted. Computed-only, UNVERIFIABLE,
        mismatched and proof-less results all block. block is the refusal
        text for a result with verified other than True; by default its
        "error". The diagnostic is BLOCKED whenever the result is refused
        but to_diagnostic() gave VERIFIED, or raised.
        """
        try:
            diagnostic = to_diagnostic(result)
        except (ValueError, TypeError, KeyError, AttributeError):
            # A malformed result cannot carry a proof: refuse, never raise.
            diagnostic = None
        if result.get("verified") is not True:
            refusal = block or result.get("error") or f"{label} was not verified."
        elif diagnostic is None:
            refusal = f"{label} was not verified: no proof could be bound to the result."
        elif diagnostic.status is not TaxDiagnosticStatus.VERIFIED or not diagnostic.is_authoritative:
            refusal = f"{label} was not verified against a claim with a proof."
        else:
            refusal = None
        if diagnostic is None or (refusal is not None and diagnostic.status is TaxDiagnosticStatus.VERIFIED):
            diagnostic = cls._refused(label, refusal)
        return diagnostic, refusal

    @classmethod
    def _admission_refusal(
        cls,
        result: Dict[str, Any],
        to_diagnostic: Callable[[Dict[str, Any]], Any],
        label: str,
    ) -> Optional[str]:
        """Why a guard result cannot admit the action, or None if it can
        (see _admission)."""
        return cls._admission(result, to_diagnostic, label)[1]

    @classmethod
    def _tds_admission_refusal(cls, tds_check: Dict[str, Any]) -> Optional[str]:
        """The admission rule applied to a TDS result."""
        return cls._admission_refusal(tds_check, TDSGuard.to_diagnostic, "TDS deduction")

    def _check_invoice_tds(self, intent: Dict[str, Any], report: Dict[str, Any]) -> TaxDiagnosticResult:
        tds_check = self.withholding.calculate_deduction(
            intent["service_type"],
            intent["amount"],
            intent["ytd_payment"],
            claimed_deduction=intent["claimed_deduction"],
        )
        diagnostic, refusal = self._admission(tds_check, TDSGuard.to_diagnostic, "TDS deduction")
        if refusal is not None:
            report["allowed"] = False
            report["blocks"].append(refusal)
        else:
            # The claimed deduction matched the computed one exactly and
            # carries a proof, so the payment is allowed; the required
            # deduction is surfaced as advisory. It is written from the
            # proven trace in canonical form, so equal invoices ("50000",
            # "5E+4") give the same advisory and the same composite proof
            # (Devin, cubic on #105).
            deduction = Decimal(trace_inputs(diagnostic.audit_trace)["deduction"])
            if deduction > 0:
                report.setdefault("advisories", []).append(
                    f"TDS Required: Deduct {decimal_evidence(deduction)} from payment."
                )
        return diagnostic

class TaxVerifier:
    """
    The main entry point for QWED-Tax.
    Orchestrates guards based on jurisdiction.
    """
    
    def __init__(self, jurisdiction: str = "US"):
        self.jurisdiction = jurisdiction.upper()
        
        # Initialize Guards lazy-loaded or all-at-once
        if self.jurisdiction == "US":
            self.payroll = PayrollGuard()
            self.preflight = TaxPreFlight() # Include preflight for US
        elif self.jurisdiction == "INDIA":
            self.crypto = CryptoTaxGuard()
            self.investment = InvestmentGuard()
            self.gst = GSTGuard()
            self.deposit = DepositRateGuard()
        else:
            raise ValueError(f"Unsupported Jurisdiction: {jurisdiction}")

    def verify_us_payroll(self, **kwargs):
        if self.jurisdiction != "US": raise ValueError("Switch to US jurisdiction")
        return self.payroll.verify_gross_to_net(kwargs.get('entry'))

    def verify_india_crypto(self, losses, gains):
        if self.jurisdiction != "INDIA": raise ValueError("Switch to INDIA jurisdiction")
        return self.crypto.verify_set_off(losses, gains)

    def verify_india_deposit(self, **kwargs):
        if self.jurisdiction != "INDIA": raise ValueError("Switch to INDIA jurisdiction")
        return self.deposit.verify_fd_rate(**kwargs)
