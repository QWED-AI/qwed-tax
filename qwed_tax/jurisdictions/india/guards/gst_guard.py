from enum import Enum
from typing import Any, Callable, Dict, NamedTuple, Optional, Tuple
from decimal import Decimal, ROUND_HALF_UP

from qwed_tax.audit import (
    GST_SPLIT,
    RCM_DIRECTOR,
    RCM_GTA,
    RCM_IMPORT_SERVICE,
    RCM_LEGAL,
    RCM_NOT_APPLICABLE,
    RCM_RENTING_VEHICLE,
    RCM_SECURITY,
    RCM_SPONSORSHIP,
    RuleRef,
    build_trace,
)
from qwed_tax.canonical import has_unpaired_surrogate
from qwed_tax.diagnostics import TaxDiagnosticResult
from qwed_tax.jurisdictions.india.gst_limits import MAX_GST_RATE_PERCENT
from qwed_tax.numeric import (
    INEXACT_ARITHMETIC_MESSAGE,
    decimal_evidence,
    decimal_text,
    exact_arithmetic,
    parse_bounded_decimal_field,
    quantize_decimal,
)

class EntityType(str, Enum):
    INDIVIDUAL = "INDIVIDUAL"
    BODY_CORPORATE = "BODY_CORPORATE" # Company/LLP
    PARTNERSHIP = "PARTNERSHIP"
    GOVERNMENT = "GOVERNMENT"

class ServiceType(str, Enum):
    GTA = "GTA" # Goods Transport Agency
    LEGAL = "LEGAL" # Advocates
    SECURITY = "SECURITY"
    RENTING_VEHICLE = "RENTING_VEHICLE"
    DIRECTOR = "DIRECTOR"  # Services by a director to the company
    SPONSORSHIP = "SPONSORSHIP"
    IMPORT_SERVICE = "IMPORT_SERVICE"  # Service imported from outside India
    OTHER = "OTHER"


class RCMRule(NamedTuple):
    """A declarative reverse-charge rule for one notified service."""

    # Predicate over (provider, recipient) deciding if RCM applies.
    applies: Callable[["EntityType", "EntityType"], bool]
    reason: str
    rule_ref: RuleRef

class GSTGuard:
    """
    Verifies GST Liability: Forward Charge (FCM) vs Reverse Charge (RCM).

    RCM applicability is expressed as a declarative table of notified
    services, each with its predicate and statutory reference. This keeps
    coverage auditable and easy to extend.
    """

    # Declarative RCM rule table. Models CGST Act, Section 9(3) notified
    # services (Notification 13/2017-CT(R) etc.). Section 9(4) (unregistered
    # supplier) is intentionally out of scope; IMPORT_SERVICE here is the
    # IGST-notification reverse charge (Notification 10/2017-IT(R)), not a 9(4)
    # path.
    _RCM_RULES: Dict["ServiceType", RCMRule] = {
        ServiceType.GTA: RCMRule(
            applies=lambda provider, recipient: recipient
            in (EntityType.BODY_CORPORATE, EntityType.PARTNERSHIP),
            reason="GTA service received by Body Corporate/Partnership attracts RCM.",
            rule_ref=RCM_GTA,
        ),
        ServiceType.LEGAL: RCMRule(
            applies=lambda provider, recipient: recipient
            in (EntityType.BODY_CORPORATE, EntityType.PARTNERSHIP),
            reason="Legal service to a Business Entity (Body Corporate/Partnership) attracts RCM.",
            rule_ref=RCM_LEGAL,
        ),
        ServiceType.SECURITY: RCMRule(
            applies=lambda provider, recipient: provider != EntityType.BODY_CORPORATE
            and recipient == EntityType.BODY_CORPORATE,
            reason="Security service by a Non-Body-Corporate to a registered person attracts RCM.",
            rule_ref=RCM_SECURITY,
        ),
        ServiceType.DIRECTOR: RCMRule(
            applies=lambda provider, recipient: recipient == EntityType.BODY_CORPORATE,
            reason="Services supplied by a director to the company attract RCM.",
            rule_ref=RCM_DIRECTOR,
        ),
        ServiceType.SPONSORSHIP: RCMRule(
            applies=lambda provider, recipient: recipient
            in (EntityType.BODY_CORPORATE, EntityType.PARTNERSHIP),
            reason="Sponsorship service to a Body Corporate/Partnership attracts RCM.",
            rule_ref=RCM_SPONSORSHIP,
        ),
        ServiceType.RENTING_VEHICLE: RCMRule(
            applies=lambda provider, recipient: provider != EntityType.BODY_CORPORATE
            and recipient == EntityType.BODY_CORPORATE,
            reason="Renting of a motor vehicle by a Non-Body-Corporate to a Body Corporate attracts RCM.",
            rule_ref=RCM_RENTING_VEHICLE,
        ),
        ServiceType.IMPORT_SERVICE: RCMRule(
            applies=lambda provider, recipient: True,
            reason="Import of service: the recipient in India is liable under RCM.",
            rule_ref=RCM_IMPORT_SERVICE,
        ),
    }

    def verify_rcm_applicability(
        self,
        service: ServiceType,
        provider: EntityType,
        recipient: EntityType,
        claimed_is_rcm: Optional[bool] = None,
    ) -> dict:
        """
        Determine who is liable to pay tax (forward charge vs reverse charge).

        Accepts either enum members or their raw string values (e.g. "GTA",
        "BODY_CORPORATE"), so JSON-sourced payloads work without pre-conversion.

        When claimed_is_rcm is provided, the function compares the computed RCM
        liability against the claim and returns verified=True only on exact match
        (verification mode). When omitted, returns a computed result with
        computed_only=True (calculation mode — backward compatible).
        """
        # Fail-closed on unknown service/entity — no silent coercion to defaults
        service_coerced = self._try_coerce(ServiceType, service)
        if service_coerced is None:
            return {
                "verified": False,
                "error": f"Unknown service type '{service}'. Cannot determine RCM applicability.",
                "is_rcm": None,
            }
        provider_coerced = self._try_coerce(EntityType, provider)
        if provider_coerced is None:
            return {
                "verified": False,
                "error": f"Unknown provider entity type '{provider}'. Cannot determine RCM applicability.",
                "is_rcm": None,
            }
        recipient_coerced = self._try_coerce(EntityType, recipient)
        if recipient_coerced is None:
            return {
                "verified": False,
                "error": f"Unknown recipient entity type '{recipient}'. Cannot determine RCM applicability.",
                "is_rcm": None,
            }

        service = service_coerced
        provider = provider_coerced
        recipient = recipient_coerced

        rule = self._RCM_RULES.get(service)
        is_rcm = bool(rule and rule.applies(provider, recipient))

        if is_rcm:
            reason = rule.reason
            rule_ref = rule.rule_ref
        else:
            reason = "Forward Charge (Provider pays)"
            rule_ref = RCM_NOT_APPLICABLE

        # Verification mode: compare computed RCM against claimed RCM
        if claimed_is_rcm is not None:
            return self._build_verification_response(is_rcm, claimed_is_rcm, reason, rule_ref, service, provider, recipient)

        # Calculation mode (backward compatible) — computed, not verified against a claim
        return self._build_calculation_response(is_rcm, reason, rule_ref, service, provider, recipient)

    def _build_verification_response(
        self,
        is_rcm: bool,
        claimed_is_rcm: bool,
        reason: str,
        rule_ref: RuleRef,
        service: ServiceType,
        provider: EntityType,
        recipient: EntityType,
    ) -> dict:
        if not isinstance(claimed_is_rcm, bool):
            return {
                "verified": False,
                "error": (
                    "Invalid claimed_is_rcm. Expected a boolean true/false "
                    "for deterministic verification."
                ),
                "is_rcm": is_rcm,
            }
        verified = (claimed_is_rcm is is_rcm)
        return {
            "verified": verified,
            "liability": "RECIPIENT (RCM)" if is_rcm else "PROVIDER (FCM)",
            "is_rcm": is_rcm,
            "claimed_is_rcm": claimed_is_rcm,
            "reason": reason,
            "error": None if verified else (
                f"RCM mismatch: computed is_rcm={is_rcm}, claimed is_rcm={claimed_is_rcm}. {reason}"
            ),
            "audit_trace": build_trace(
                rule_ref,
                "REVERSE_CHARGE" if is_rcm else "FORWARD_CHARGE",
                {
                    "service": service.value,
                    "provider": provider.value,
                    "recipient": recipient.value,
                    "claimed_is_rcm": claimed_is_rcm,
                },
            ),
        }

    def _build_calculation_response(
        self,
        is_rcm: bool,
        reason: str,
        rule_ref: RuleRef,
        service: ServiceType,
        provider: EntityType,
        recipient: EntityType,
    ) -> dict:
        return {
            "verified": False,
            "computed_only": True,
            "error": "Computed RCM only. Provide claimed_is_rcm for deterministic verification.",
            "liability": "RECIPIENT (RCM)" if is_rcm else "PROVIDER (FCM)",
            "is_rcm": is_rcm,
            "reason": reason,
            "audit_trace": build_trace(
                rule_ref,
                "REVERSE_CHARGE" if is_rcm else "FORWARD_CHARGE",
                {
                    "service": service.value,
                    "provider": provider.value,
                    "recipient": recipient.value,
                },
            ),
        }

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy verify_rcm_applicability() dict to TaxDiagnosticResult."""
        verified = result.get("verified", False)
        audit_trace = result.get("audit_trace")
        computed_only = result.get("computed_only", False)

        if not verified:
            if computed_only:
                return TaxDiagnosticResult.unverifiable(
                    agent_message="RCM liability was computed but not verified against a claim.",
                    developer_fields={
                        "constraint_id": audit_trace["rule_id"] if audit_trace else "RCM_COMPUTED_ONLY",
                        "audit_trace": audit_trace,
                        "is_rcm": result.get("is_rcm"),
                        "liability": result.get("liability"),
                    },
                )
            return TaxDiagnosticResult.blocked(
                agent_message="RCM applicability could not be verified.",
                developer_fields={
                    "constraint_id": audit_trace["rule_id"] if audit_trace else "RCM_BLOCKED",
                    "audit_trace": audit_trace,
                    "error": result.get("error"),
                    "is_rcm": result.get("is_rcm"),
                },
            )

        if audit_trace is None:
            raise ValueError(
                "VERIFIED result requires audit_trace — "
                "use UNVERIFIABLE if no evidence was established."
            )

        return TaxDiagnosticResult.verified(
            agent_message="RCM applicability verified.",
            developer_fields={
                "constraint_id": audit_trace["rule_id"],
                "statute": audit_trace.get("statute"),
                "jurisdiction": audit_trace.get("jurisdiction"),
                "audit_trace": audit_trace,
                "is_rcm": result.get("is_rcm"),
                "liability": result.get("liability"),
            },
            evidence=audit_trace,
        )

    @staticmethod
    def _try_coerce(enum_cls, value):
        """Return an enum member or None if the value doesn't match any member."""
        if isinstance(value, enum_cls):
            return value
        try:
            return enum_cls(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _coerce(enum_cls, value, default):
        """Return an enum member for either an enum or its raw string value. (Legacy)"""
        if isinstance(value, enum_cls):
            return value
        try:
            return enum_cls(value)
        except ValueError:
            return default

    # Split rounding policy (#76). CGST and SGST are each levied at half the
    # rate on the same taxable value, so each leg is computed on its own and
    # rounded to the nearest paisa, half up; IGST is rounded the same way. A
    # claim must equal that amount exactly: there is no tolerance, and a claim
    # is never rounded. The two-paise tolerance per leg this replaces let the
    # total be off by four paise.
    _PAISA = Decimal("0.01")
    _MAX_LOCATION_LENGTH = 64
    # gst_rate is in percent. No GST rate can exceed MAX_GST_RATE_PERCENT
    # (40, gst_limits), the bound InputCreditGuard also caps tax paid at.
    # str() of a Decimal does not depend on the Decimal context, unlike
    # normalize(), so this is safe to build at import time (Devin on #102).
    MAX_GST_RATE_MESSAGE = (
        f"gst_rate must not exceed {MAX_GST_RATE_PERCENT} (percent), the statutory maximum GST rate."
    )
    SPLIT_ROUNDING_POLICY = (
        "Each leg is rounded to the nearest paisa, half up; claims must match exactly, no tolerance."
    )

    _NUMERIC_FIELDS = (
        "taxable_value",
        "gst_rate",
        "claimed_cgst",
        "claimed_sgst",
        "claimed_igst",
    )

    @staticmethod
    def _parse_split_inputs(values: Dict[str, Any]) -> Tuple[Dict[str, Decimal], Optional[str]]:
        """Parse all numeric inputs to Decimal, rejecting negatives, values
        outside the exact range (#68, #69) and a gst_rate above the statutory
        maximum (#76): (parsed, None) or ({}, reason), where reason is a
        fixed message that never echoes the value."""
        parsed: Dict[str, Decimal] = {}
        for field in GSTGuard._NUMERIC_FIELDS:
            amount, reason = parse_bounded_decimal_field(values[field], field)
            if reason is not None:
                return {}, reason
            if amount < 0:
                return {}, f"{field} must be non-negative."
            parsed[field] = amount
        # Before this check a split at 500% or 1E+6% verified: the arithmetic
        # was right for the rate given, but no supply can carry that rate.
        if parsed["gst_rate"] > MAX_GST_RATE_PERCENT:
            return {}, GSTGuard.MAX_GST_RATE_MESSAGE
        return parsed, None

    @staticmethod
    def _expected_split(total_tax: Decimal, is_interstate: bool) -> Dict[str, Decimal]:
        if is_interstate:
            return {"cgst": Decimal("0"), "sgst": Decimal("0"), "igst": total_tax}
        half = total_tax / Decimal("2")
        return {"cgst": half, "sgst": half, "igst": Decimal("0")}

    @staticmethod
    def _wrong_type_note(is_interstate: bool, claimed: Dict[str, Decimal]) -> str:
        if is_interstate and (claimed["cgst"] or claimed["sgst"]):
            return "CGST/SGST claimed on an inter-state supply"
        if not is_interstate and claimed["igst"]:
            return "IGST claimed on an intra-state supply"
        return ""

    @classmethod
    def _location_reason(cls, supplier_state: Any, place_of_supply: Any) -> Optional[str]:
        """Why supplier_state or place_of_supply is refused, or None."""
        locations = (("supplier_state", supplier_state), ("place_of_supply", place_of_supply))
        for name, location in locations:
            # The real type, not __class__: an object that only claims to be
            # text (a Mock(spec=str) does) is not one (CodeRabbit on #103).
            # Read as plain text, so a str subclass's own strip() cannot
            # change what is checked (cubic on #103).
            if not issubclass(type(location), str) or not str.__str__(location).strip():
                return f"{name} is required."
        # The compared locations go into the trace in full, so they are
        # bounded rather than truncated there (cubic on #102). The longest
        # state or union territory name is 40 characters.
        for name, location in locations:
            stripped = str.__str__(location).strip()
            if len(stripped) > cls._MAX_LOCATION_LENGTH:
                return f"{name} must be a state code or name of at most {cls._MAX_LOCATION_LENGTH} characters."
            # The stripped text, within the bound, is what the trace keeps.
            # Surrogates are not whitespace, so padding hides none of them.
            if has_unpaired_surrogate(stripped):
                return f"{name} must be text without unpaired surrogates."
        return None

    def verify_gst_split(
        self,
        supplier_state: str,
        place_of_supply: str,
        taxable_value: Any,
        gst_rate: Any,
        claimed_cgst: Any,
        claimed_sgst: Any,
        claimed_igst: Any,
    ) -> Dict[str, Any]:
        """
        Verify that a claimed CGST/SGST/IGST breakup matches the supply type.

        Place-of-supply rule:
          - Intra-state (supplier_state == place_of_supply):
                CGST = SGST = taxable_value * rate / 2, and IGST must be 0.
          - Inter-state (supplier_state != place_of_supply):
                IGST = taxable_value * rate, and CGST/SGST must be 0.

        This verifies the *split*, not the rate itself: the rate is an input,
        and is only checked against the statutory maximum of 40%, not against
        the rate notified for the goods or services.
        Each leg is rounded to the nearest paisa, half up, and the claim must
        match it exactly (SPLIT_ROUNDING_POLICY, recorded in audit_trace).
        Fails closed on missing states, a state with an unpaired surrogate
        (it has no canonical form for the trace's proof_ref, #58),
        non-finite/negative numeric inputs, and a gst_rate above 40.
        """
        location_reason = self._location_reason(supplier_state, place_of_supply)
        if location_reason is not None:
            return {"verified": False, "error": location_reason}

        parsed, input_reason = self._parse_split_inputs(
            {
                "taxable_value": taxable_value,
                "gst_rate": gst_rate,
                "claimed_cgst": claimed_cgst,
                "claimed_sgst": claimed_sgst,
                "claimed_igst": claimed_igst,
            }
        )
        if input_reason is not None:
            return {"verified": False, "error": input_reason}

        # The plain text decides, the same text the trace records: a str
        # subclass's own strip() or upper() cannot pick the split (#103).
        supplier_code = str.__str__(supplier_state).strip().upper()
        supply_code = str.__str__(place_of_supply).strip().upper()
        is_interstate = supplier_code != supply_code
        claimed = {
            "cgst": parsed["claimed_cgst"],
            "sgst": parsed["claimed_sgst"],
            "igst": parsed["claimed_igst"],
        }
        # Exact arithmetic: in the default 28-digit context a large value
        # rounds silently, and an extreme one raised decimal.Overflow out of
        # this method (#69). A result that cannot be exact fails closed.
        try:
            with exact_arithmetic(allow_dropped_zeros=True):
                total_tax = parsed["taxable_value"] * parsed["gst_rate"] / Decimal("100")
                exact = self._expected_split(total_tax, is_interstate)
            expected = {
                leg: quantize_decimal(amount, self._PAISA, ROUND_HALF_UP)
                for leg, amount in exact.items()
            }
        except ValueError:
            return {"verified": False, "error": INEXACT_ARITHMETIC_MESSAGE}
        # Decimal comparison is exact in any context: 90.000 equals 90.00,
        # and 90.004 does not.
        mismatches = [leg for leg in ("cgst", "sgst", "igst") if claimed[leg] != expected[leg]]

        supply_type = "INTER_STATE" if is_interstate else "INTRA_STATE"
        result = {
            "supply_type": supply_type,
            "expected": {leg: decimal_text(amount) for leg, amount in expected.items()},
            "claimed": {leg: decimal_text(amount) for leg, amount in claimed.items()},
            "audit_trace": build_trace(
                GST_SPLIT,
                "SPLIT_MISMATCH" if mismatches else "SPLIT_VERIFIED",
                # Canonical values, so the trace does not depend on how a
                # number was spelled; the compared locations are recorded so
                # the supply type can be checked.
                {
                    "supplier_state": supplier_code,
                    "place_of_supply": supply_code,
                    "supply_type": supply_type,
                    "taxable_value": decimal_evidence(parsed["taxable_value"]),
                    "gst_rate": decimal_evidence(parsed["gst_rate"]),
                    "exact": {leg: decimal_evidence(amount) for leg, amount in exact.items()},
                    "expected": {leg: decimal_evidence(amount) for leg, amount in expected.items()},
                    "claimed": {leg: decimal_evidence(amount) for leg, amount in claimed.items()},
                    "rounding": self.SPLIT_ROUNDING_POLICY,
                },
            ),
        }

        if mismatches:
            reason = (
                f"GST split mismatch on {result['supply_type']} supply "
                f"({', '.join(mismatches)})."
            )
            note = self._wrong_type_note(is_interstate, claimed)
            if note:
                reason = f"{reason} {note}."
            result["verified"] = False
            result["error"] = reason
            return result

        result["verified"] = True
        return result


