from typing import Any, Callable, ClassVar, Dict, Optional
from decimal import Decimal
from .diagnostics import TaxDiagnosticStatus
from .guards.speculation_guard import SpeculationGuard
from .guards.capital_gains_guard import CapitalGainsGuard
from .guards.related_party_guard import RelatedPartyGuard
from .guards.valuation_guard import ValuationGuard
from .guards.remittance_guard import RemittanceGuard
from .guards.indirect_tax_guard import InputCreditGuard
from .guards.tds_guard import TDSGuard
from .guards.classification_guard import ClassificationGuard
from .guards.nexus_guard import NexusGuard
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
        self._handlers: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], None]] = {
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
        """
        if not isinstance(intent, dict) or not intent:
            return self._blocked_report(
                "TaxPreFlight requires a non-empty intent payload with an explicit action.",
                action=None,
            )

        requested_action = intent.get("action")
        canonical_action = self._normalize_action(intent.get("action"))
        if canonical_action is None:
            supported_actions = ", ".join(sorted(self._ACTION_CHECKS))
            return self._blocked_report(
                f"TaxPreFlight requires a supported action. Supported actions: {supported_actions}.",
                action=requested_action,
            )

        dispatch_error = self._dispatch_error(canonical_action)
        if dispatch_error is not None:
            blocked = self._blocked_report(dispatch_error, action=canonical_action)
            blocked["checks_not_run"] = self._compute_checks_not_run(canonical_action, [])
            return blocked

        report = {
            "allowed": True,
            "action": canonical_action,
            "blocks": [],
            "checks_run": [],
            "checks_not_run": [],
        }

        selected_checks = self._select_checks(canonical_action, intent)
        if not selected_checks:
            report["allowed"] = False
            report["blocks"].append(self._format_missing_claim_message(canonical_action))
            report["checks_not_run"] = self._compute_checks_not_run(
                canonical_action, []
            )
            return report

        unsupported = self._unsupported_reason(selected_checks, intent)
        if unsupported is not None:
            report["allowed"] = False
            report["blocks"].append(unsupported)
            report["checks_not_run"] = self._compute_checks_not_run(canonical_action, [])
            return report

        for check in selected_checks:
            missing_fields = self._missing_fields(intent, check["required"])
            if missing_fields:
                report["allowed"] = False
                report["blocks"].append(
                    f"Action '{canonical_action}' is missing required fields for "
                    f"{check['name']}: {', '.join(missing_fields)}."
                )
                report["checks_not_run"] = self._compute_checks_not_run(
                    canonical_action, report["checks_run"]
                )
                return report

        for check in selected_checks:
            report["checks_run"].append(check["name"])
            self._handlers[check["handler"]](intent, report)

        report["checks_not_run"] = self._compute_checks_not_run(
            canonical_action, report["checks_run"]
        )
        return report

    # ---- extracted checks (each keeps complexity flat) ----

    def _dispatch_error(self, action: str) -> str | None:
        """A fixed reason the action's checks cannot be dispatched, or None.

        Every handler and predicate named in _ACTION_CHECKS must be in the
        explicit tables; otherwise the action blocks before any check runs,
        so a check is never silently skipped.
        """
        for check in self._ACTION_CHECKS[action]:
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
        if not isinstance(action, str) or not action.strip():
            return None
        normalized = action.strip().lower().replace(" ", "_")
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

    def _compute_checks_not_run(self, action: str, run_names: list[str]) -> list[str]:
        all_names = [c["name"] for c in self._ACTION_CHECKS[action]]
        not_run = [name for name in all_names if name not in run_names]
        not_run.extend(self._KNOWN_GAPS.get(action, []))
        return list(dict.fromkeys(not_run))

    def _missing_fields(self, payload: Dict[str, Any], fields: tuple[str, ...]) -> list[str]:
        return [field for field in fields if not self._has_field(payload, field)]

    def _has_field(self, payload: Dict[str, Any], field_path: str) -> bool:
        current: Any = payload
        for part in field_path.split("."):
            if not isinstance(current, dict) or part not in current:
                return False
            current = current[part]
        return current is not None and current != ""

    def _blocked_report(self, message: str, action: Any = None) -> Dict[str, Any]:
        return {"allowed": False, "action": action, "blocks": [message], "checks_run": [], "checks_not_run": []}

    @staticmethod
    def _round_kind(intent: Dict[str, Any]) -> Optional[str]:
        """Classify investment_round for the convertible-note check.

        None when no round is given. "convertible_note" only for that exact
        plain string. Every other value is "unsupported": another round
        ("series_a"), another spelling ("Convertible Note", "C0NVERTIBLE_NOTE",
        "convertable_note"), or a non-string. The valuation check is then
        selected and blocks, so no spelling can skip it. The type is checked
        before any comparison, so an object with its own __eq__ cannot pass.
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

    def _check_worker_classification(self, intent: Dict[str, Any], report: Dict[str, Any]) -> None:
        class_check = self.classifier.verify_classification_claim(
            intent["worker_type"], intent["worker_facts"]
        )
        if not class_check["verified"]:
            report["allowed"] = False
            report["blocks"].append(class_check["error"])

    def _check_economic_nexus(self, intent: Dict[str, Any], report: Dict[str, Any]) -> None:
        nexus_check = self.nexus.check_nexus_liability(
            intent["state"],
            intent["sales_data"]["amount"],
            intent["sales_data"]["transactions"],
            claimed_collects_tax=intent["claimed_collects_tax"],
        )
        if not nexus_check["verified"]:
            report["allowed"] = False
            report["blocks"].append(nexus_check["error"])

    def _check_trader_setoff(self, intent: Dict[str, Any], report: Dict[str, Any]) -> None:
        setoff = self.speculation.verify_setoff(
            intent["loss_head"],
            intent["loss_amount"],
            intent["offset_head"]
        )
        if not setoff["verified"]:
            report["allowed"] = False
            report["blocks"].append(setoff["error"] + " " + setoff.get("fix", ""))

    def _check_capital_gains(self, intent: Dict[str, Any], report: Dict[str, Any]) -> None:
        dates = intent["dates"]
        try:
            term = self.cg.determine_term(dates["buy"], dates["sell"], intent["asset_type"])
        except ValueError as exc:
            report["allowed"] = False
            report["blocks"].append(f"Capital gains classification failed: {exc}")
            return
        rate_check = self.cg.verify_tax_rate(intent["asset_type"], term, intent["claimed_rate"])
        if not rate_check["verified"]:
            report["allowed"] = False
            report["blocks"].append(rate_check.get("error", "Capital gains verification failed."))

    def _check_corporate_loans(self, intent: Dict[str, Any], report: Dict[str, Any]) -> None:
        loan_check = self.related_party.verify_loan_compliance(
            intent["lender_type"],
            intent["borrower_role"],
            intent["interest_rate"],
            intent["market_rate"]
        )
        if not loan_check["verified"]:
            report["allowed"] = False
            report["blocks"].append(loan_check["message"])

    def _check_startup_valuation(self, intent: Dict[str, Any], report: Dict[str, Any]) -> None:
        if not self._supports_startup_valuation(intent):
            report["allowed"] = False
            report["blocks"].append(
                'investment_round must be exactly "convertible_note": startup valuation is only '
                "verified for convertible notes, so other rounds and spellings are blocked."
            )
            return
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
        refusal = self._admission_refusal(val_check, ValuationGuard.to_diagnostic, "Conversion")
        if refusal is not None:
            report["allowed"] = False
            report["blocks"].append(refusal)

    def _check_international_remittance(self, intent: Dict[str, Any], report: Dict[str, Any]) -> None:
        remit_check = self.remittance.verify_lrs_limit(
            intent["remittance_amount_usd"],
            intent["purpose"],
            intent["fy_usage"]
        )
        if not remit_check["verified"]:
            report["allowed"] = False
            report["blocks"].append(remit_check["error"])

    def _check_expense_itc(self, intent: Dict[str, Any], report: Dict[str, Any]) -> None:
        itc_check = self.indirect_tax.verify_itc_eligibility(
            intent["expense_category"],
            intent["amount"],
            intent["tax_paid"]
        )
        if not itc_check["verified"]:
            report["allowed"] = False
            report["blocks"].append(itc_check["reason"])

    @staticmethod
    def _admission_refusal(
        result: Dict[str, Any],
        to_diagnostic: Callable[[Dict[str, Any]], Any],
        label: str,
    ) -> Optional[str]:
        """Why a guard result cannot admit the action, or None if it can.

        Follows qwed-verification's admission rule (core/attestation.py,
        _admission_refusal): only a result that is VERIFIED, verified=True and
        has a proof bound to it is admitted. Computed-only, UNVERIFIABLE,
        mismatched and proof-less results all block.
        """
        if result.get("verified") is not True:
            return result.get("error") or f"{label} was not verified."
        try:
            diagnostic = to_diagnostic(result)
        except (ValueError, TypeError, KeyError, AttributeError):
            # A malformed result cannot carry a proof: refuse, never raise.
            return f"{label} was not verified: no proof could be bound to the result."
        if diagnostic.status is not TaxDiagnosticStatus.VERIFIED or not diagnostic.is_authoritative:
            return f"{label} was not verified against a claim with a proof."
        return None

    @classmethod
    def _tds_admission_refusal(cls, tds_check: Dict[str, Any]) -> Optional[str]:
        """The admission rule applied to a TDS result."""
        return cls._admission_refusal(tds_check, TDSGuard.to_diagnostic, "TDS deduction")

    def _check_invoice_tds(self, intent: Dict[str, Any], report: Dict[str, Any]) -> None:
        tds_check = self.withholding.calculate_deduction(
            intent["service_type"],
            intent["amount"],
            intent["ytd_payment"],
            claimed_deduction=intent["claimed_deduction"],
        )
        refusal = self._tds_admission_refusal(tds_check)
        if refusal is not None:
            report["allowed"] = False
            report["blocks"].append(refusal)
            return

        # The claimed deduction matched the computed one exactly and carries
        # a proof, so the payment is allowed; the required deduction is
        # surfaced as advisory.
        deduction = tds_check["deduction"]
        if Decimal(deduction) > 0:
            report["advisories"] = report.get("advisories", [])
            report["advisories"].append(f"TDS Required: Deduct {deduction} from payment.")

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
