"""
QWED-Tax Structured Verification Diagnostics.

Implements the 3-layer TaxDiagnosticResult model (Issue #39):

    Layer 1 — Agent-Safe Diagnostics
        agent_message: str
        Agent/model-facing summary. No statute sections, no rule IDs,
        no detection logic leaked. Allows agents to correct failures
        without exposing verification internals.

    Layer 2 — Developer Diagnostics
        developer_fields: dict
        Structured developer evidence with tax-specific fields:
        constraint_id, statute, jurisdiction, expected/actual,
        advisory_checks, deduction, allowable_credit, safe_harbour_range,
        residency, net_payable, audit_trace.

    Layer 3 — Proof Diagnostics
        proof_ref: Optional[str]
        sha256 over the RFC 8785 canonical JSON of the retained proof
        artifact, developer_fields["audit_trace"] (#58). Present only when
        status == VERIFIED and proof was established, and it must resolve
        against that audit_trace. None for UNVERIFIABLE / BLOCKED — this is
        the authority bit.

Constraints (non-negotiable, per #39):
- Diagnostics are NOT explainability — no confidence scores, no chain-of-thought.
- All diagnostic fields must originate from verification results, constraints,
  rule evaluation, or proof systems.
- Agent-safe diagnostics must never expose detection logic, rule IDs, statute
  sections, or security bypass guidance.
- VERIFIED requires proof_ref is not None — structurally enforced.
- VERIFIED requires a non-empty developer_fields["audit_trace"] that its
  proof_ref resolves against — structurally enforced, so a proof_ref moved
  onto another audit_trace is refused (#58).
- Non-VERIFIED rejects proof_ref — structurally enforced.
- Frozen dataclass — prevents post-construction mutation.
- Advisory checks (advisory_only=True) never set status or proof_ref.

This module does NOT depend on qwed-verification — QWED-Tax is a separate
package. The model follows the same 3-layer pattern but uses tax-specific
developer_fields and leverages the existing audit.py RuleRef + build_trace()
foundation.

What proof_ref covers (#58):
- It covers developer_fields["audit_trace"]: the rule, the outcome and the
  canonical inputs the verdict rests on. The other developer_fields (for
  example deduction or eligible_itc) are convenience copies that can echo
  how the caller spelled a number, so they are not covered, and the same
  decision gets the same proof_ref however its inputs were spelled. Read
  proven values from the audit_trace.
- It is an unkeyed hash: it shows that the audit_trace has not changed
  since the proof_ref was computed, and anyone holding the result can
  recompute it (resolve_proof_ref). It does not show who computed it, so
  code that can build a TaxDiagnosticResult can build a VERIFIED one.
  Authenticating the issuer needs a key, and QWED-Tax holds none, so do
  not admit a VERIFIED result read from storage or another service on its
  proof_ref alone. The core server's signed attestations
  (qwed-verification #319) do not cover these results; issuer
  authentication here is tracked in #104.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from .canonical import canonical_json


class TaxDiagnosticStatus(str, Enum):
    """Tax verification diagnostic status.

    Three states only — no HEURISTIC, AMBIGUOUS, or CORRECTION_NEEDED.
    Richer distinctions live in developer_fields.constraint_id, not status.

    VERIFIED:
        The tax decision was deterministically proven. proof_ref MUST be present.
        Downstream gates MAY admit for control flow.

    UNVERIFIABLE:
        The tax decision could not be proven. proof_ref MUST be None.
        Reasons: insufficient evidence, ambiguous input, no claim to compare,
                 computation-only mode, unknown rule.
        Downstream gates MUST NOT admit for control flow.

    BLOCKED:
        Verification could not even be attempted. proof_ref MUST be None.
        Reasons: missing declarations, parse error, schema validation failure,
                 unsupported service/entity type, invalid input format.
        Downstream gates MUST NOT admit for control flow.
    """
    VERIFIED = "VERIFIED"
    UNVERIFIABLE = "UNVERIFIABLE"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class TaxAdvisoryCheck:
    """A non-proof-bearing analysis result attached as advisory metadata.

    Advisory checks may carry useful information for developers or auditors,
    but they MUST NOT influence the verification verdict. The constraint:

        advisory_only = True

    is structurally enforced: advisory checks populate
    developer_fields.advisory_checks, never status or proof_ref.
    """
    name: str
    advisory_only: bool = True
    constraint_id: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.advisory_only is not True:
            raise ValueError(
                "TaxAdvisoryCheck.advisory_only must be True — "
                "advisory checks must never influence the verification verdict."
            )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "advisory_only": self.advisory_only,
            "constraint_id": self.constraint_id,
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TaxAdvisoryCheck":
        raw_advisory_only = data.get("advisory_only", True)
        if isinstance(raw_advisory_only, bool):
            advisory_only = raw_advisory_only
        elif isinstance(raw_advisory_only, int) and raw_advisory_only in (0, 1):
            advisory_only = bool(raw_advisory_only)
        else:
            raise ValueError(
                "TaxAdvisoryCheck.advisory_only must be a bool or integer 0/1"
            )

        return cls(
            name=data.get("name", ""),
            advisory_only=advisory_only,
            constraint_id=data.get("constraint_id"),
            details=data.get("details", {}),
        )


def compute_proof_ref(evidence: Any) -> str:
    """Compute a deterministic proof reference hash from retained evidence.

    The proof_ref binds the verdict (status=VERIFIED) to the specific evidence
    that justified it. If the evidence changes, the hash changes — making
    verdict/evidence drift structurally detectable.

    The hash is sha256 over the RFC 8785 canonical JSON of evidence
    (qwed_tax.canonical), the one hasher every proof_ref in the package
    uses (#58): key order does not matter, and 1 and 1.0 hash the same.
    Guards pass their build_trace() output, which they also retain as
    developer_fields["audit_trace"].

    Args:
        evidence: The proof artifact (JSON values: dict, list, str, int,
            float, bool, None).

    Returns:
        sha256-prefixed hex digest string, e.g. "sha256:abcdef...".

    Raises:
        ValueError: If evidence has no canonical JSON form (fail-closed):
            NaN or Infinity, an integer a double cannot hold exactly, a
            non-string key, an unpaired surrogate, another type, or a
            cycle or nesting deeper than canonical.MAX_DEPTH.
    """
    return _proof_ref_of(_canonical_payload(evidence))


def _canonical_payload(evidence: Any) -> str:
    """The canonical JSON compute_proof_ref hashes, or ValueError."""
    try:
        return canonical_json(evidence)
    except ValueError as exc:
        raise ValueError(
            f"Proof evidence must be JSON-serializable for proof_ref hashing: {exc}"
        ) from exc


def _parse_canonical(payload: str) -> Any:
    """payload parsed into new plain JSON values (see
    TaxDiagnosticResult._checked_evidence), or ValueError unless they
    serialize back to exactly payload."""
    parsed = json.loads(payload, parse_int=_canonical_int_value)
    if canonical_json(parsed) != payload:
        raise ValueError("Proof evidence does not survive a canonical JSON round trip.")
    return parsed


def _canonical_int_value(text: str) -> int:
    """The exact integer an RFC 8785 integer literal spells (see _checked_evidence)."""
    return int(float(text))


def _proof_ref_of(payload: str) -> str:
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _is_dict(value: Any) -> bool:
    """True when value's type is dict or a subclass of it. The type itself
    is read, never the object's own __class__, which isinstance falls back
    to: that attribute can raise, or claim a type the object does not have
    (a Mock does). CodeRabbit on #103."""
    return issubclass(type(value), dict)


def _detached_trace(trace: Dict[str, Any]) -> Any:
    """A copy of a VERIFIED result's audit_trace for to_dict(), parsed from
    its canonical JSON, so no copy hook runs. A trace edited after
    construction into one with no canonical form is returned as it is; the
    result then no longer resolves."""
    try:
        return _parse_canonical(_canonical_payload(trace))
    except ValueError:
        return trace


def _retained_evidence(developer_fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """developer_fields["audit_trace"] when it is a non-empty dict, else None."""
    trace = developer_fields.get("audit_trace")
    # dict's own length, so a subclass's __bool__ or __len__ cannot raise
    # here (CodeRabbit on #103).
    if _is_dict(trace) and dict.__len__(trace):
        return trace
    return None


@dataclass(frozen=True)
class TaxDiagnosticResult:
    """Unified 3-layer tax verification diagnostic result (Issue #39).

    Replaces the ad-hoc Dict[str, Any] returns and the multiple incompatible
    result models (TaxResult, VerificationResult) across QWED-Tax guards.

    Three layers:
        1. agent_message    — Layer 1 (agent-safe, no internals)
        2. developer_fields  — Layer 2 (structured developer evidence)
        3. proof_ref         — Layer 3 (cryptographic proof artifact hash)

    Authority contract:
        proof_ref resolves     → authoritative, admissible for control flow
        proof_ref is None      → non-authoritative, NOT admissible for control flow

    Constraints enforced in __post_init__:
        - status == VERIFIED  requires proof_ref is not None
        - status == VERIFIED  requires a non-empty developer_fields["audit_trace"]
          and proof_ref == compute_proof_ref(that audit_trace); the result
          keeps that audit_trace as plain JSON parsed from the canonical
          text that was hashed (see _checked_evidence)
        - status == UNVERIFIABLE or BLOCKED  requires proof_ref is None
        - agent_message must be non-empty
    """

    status: TaxDiagnosticStatus
    agent_message: str
    developer_fields: Dict[str, Any] = field(default_factory=dict)
    proof_ref: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, TaxDiagnosticStatus):
            valid = ", ".join(s.value for s in TaxDiagnosticStatus)
            raise ValueError(f"status must be a TaxDiagnosticStatus ({valid})")

        if not isinstance(self.agent_message, str) or not self.agent_message.strip():
            raise ValueError(
                "agent_message must be a non-empty string — "
                "Layer 1 diagnostics are mandatory"
            )

        if not isinstance(self.developer_fields, dict):
            raise ValueError("developer_fields must be a dict")

        if self.status is TaxDiagnosticStatus.VERIFIED and not self.proof_ref:
            raise ValueError(
                "VERIFIED status requires proof_ref is not None and non-empty — "
                "a tax claim cannot be marked proven without a proof artifact hash. "
                "Use UNVERIFIABLE if no proof was established."
            )

        if self.status is not TaxDiagnosticStatus.VERIFIED and self.proof_ref is not None:
            raise ValueError(
                f"{self.status.value} status requires proof_ref is None — "
                "non-VERIFIED states are non-authoritative by construction."
            )

        if self.status is TaxDiagnosticStatus.VERIFIED:
            object.__setattr__(
                self,
                "developer_fields",
                {**self.developer_fields, "audit_trace": self._checked_evidence()},
            )

    def _checked_evidence(self) -> Dict[str, Any]:
        """The audit_trace a VERIFIED result keeps, or ValueError.

        The caller's audit_trace is serialized to canonical JSON once; the
        proof_ref must be the hash of that text, and the result keeps the
        text parsed back. So the kept trace is exactly what was hashed, in
        new plain JSON values (dict, list, str, int, float, bool, None) that
        share nothing with the caller's dict, and no copy hook of the
        caller's objects runs (Sentry, cubic on #103). Parsing canonical
        JSON and serializing it again gives the same text, and that is
        checked, so the kept trace resolves. It equals the caller's trace,
        with keys in canonical order; tuples come back as lists and 1.0 as
        1, which hash the same.

        Every number in canonical JSON is the shortest spelling of a
        double, so an integer above 2**53 is written rounded (2**68 as
        295147905179352830000). Integers are therefore read through float,
        which gives back the exact value that was hashed.
        """
        evidence = _retained_evidence(self.developer_fields)
        if evidence is None:
            raise ValueError(
                "VERIFIED status requires the evidence it rests on, retained as a "
                "non-empty developer_fields['audit_trace']."
            )
        # The type is checked before comparing, so an object with its own
        # __eq__ cannot pass as a matching proof_ref.
        if type(self.proof_ref) is not str:
            raise ValueError(
                "VERIFIED proof_ref does not resolve against developer_fields['audit_trace']."
            )
        payload = _canonical_payload(evidence)
        if self.proof_ref != _proof_ref_of(payload):
            raise ValueError(
                "VERIFIED proof_ref does not resolve against developer_fields['audit_trace']."
            )
        kept = _parse_canonical(payload)
        # A dict subclass can be non-empty and still read as {} (CodeRabbit).
        if not kept:
            raise ValueError(
                "VERIFIED status requires the evidence it rests on, retained as a "
                "non-empty developer_fields['audit_trace']."
            )
        return kept

    def resolves(self) -> bool:
        """True when the result is VERIFIED and its proof_ref still resolves
        against developer_fields["audit_trace"].

        Recomputed on every call, so an audit_trace changed after
        construction is caught. Never raises.
        """
        if self.status is not TaxDiagnosticStatus.VERIFIED:
            return False
        evidence = _retained_evidence(self.developer_fields)
        if evidence is None:
            return False
        if type(self.proof_ref) is not str:
            return False
        try:
            return self.proof_ref == compute_proof_ref(evidence)
        except ValueError:
            return False

    @property
    def is_verified(self) -> bool:
        """True only when status is VERIFIED (which implies proof_ref is not None)."""
        return self.status is TaxDiagnosticStatus.VERIFIED

    @property
    def is_authoritative(self) -> bool:
        """Authority bit — True only when proof_ref resolves against the retained
        audit_trace (admissible for control flow). See resolves()."""
        return self.resolves()

    @property
    def is_fail_closed(self) -> bool:
        """True when status is UNVERIFIABLE or BLOCKED (non-pass, fail-closed)."""
        return self.status in (TaxDiagnosticStatus.UNVERIFIABLE, TaxDiagnosticStatus.BLOCKED)

    @property
    def constraint_id(self) -> Optional[str]:
        """The primary constraint identifier from developer_fields, if present."""
        return self.developer_fields.get("constraint_id")

    @property
    def audit_trace(self) -> Optional[Dict[str, Any]]:
        """The audit_trace from developer_fields, if present."""
        return self.developer_fields.get("audit_trace")

    @property
    def advisory_checks(self) -> List[TaxAdvisoryCheck]:
        """Advisory checks from developer_fields, deserialized to TaxAdvisoryCheck."""
        raw = self.developer_fields.get("advisory_checks", [])
        if not isinstance(raw, list):
            return []
        result = []
        for item in raw:
            if isinstance(item, dict):
                try:
                    result.append(TaxAdvisoryCheck.from_dict(item))
                except ValueError:
                    continue
            elif isinstance(item, TaxAdvisoryCheck):
                result.append(item)
        return result

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to dict for API/SDK responses.

        A VERIFIED result's audit_trace is returned as a new copy, so
        editing the dict leaves the result and its proof unchanged. Other
        developer_fields values are returned as they are.
        """
        fields = dict(self.developer_fields)
        trace = fields.get("audit_trace")
        if self.status is TaxDiagnosticStatus.VERIFIED and _is_dict(trace):
            fields["audit_trace"] = _detached_trace(trace)
        checks = fields.get("advisory_checks")
        if isinstance(checks, list):
            fields["advisory_checks"] = [
                item.to_dict() if isinstance(item, TaxAdvisoryCheck) else item
                for item in checks
            ]
        return {
            "status": self.status.value,
            "agent_message": self.agent_message,
            "developer_fields": fields,
            "proof_ref": self.proof_ref,
            "is_authoritative": self.is_authoritative,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TaxDiagnosticResult":
        """Deserialize from dict.

        A VERIFIED dict whose proof_ref does not resolve against its own
        developer_fields["audit_trace"] raises ValueError. The dict's
        is_authoritative key is ignored; it is derived.
        """
        status = data.get("status", "UNVERIFIABLE")
        if isinstance(status, str):
            try:
                status = TaxDiagnosticStatus(status)
            except ValueError:
                valid = ", ".join(s.value for s in TaxDiagnosticStatus)
                raise ValueError(
                    f"from_dict: invalid status {status!r} — "
                    f"must be one of: {valid}."
                ) from None
        elif not isinstance(status, TaxDiagnosticStatus):
            valid = ", ".join(s.value for s in TaxDiagnosticStatus)
            raise ValueError(
                f"from_dict: invalid status type {type(status).__name__} — "
                f"must be one of: {valid}."
            )

        agent_message = data.get("agent_message")
        if not isinstance(agent_message, str) or not agent_message.strip():
            raise ValueError(
                "from_dict: 'agent_message' is missing or empty — "
                "Layer 1 diagnostics are mandatory."
            )

        developer_fields = data.get("developer_fields", {})
        if not isinstance(developer_fields, dict):
            raise ValueError("from_dict: 'developer_fields' must be a dict.")

        return cls(
            status=status,
            agent_message=agent_message,
            developer_fields=developer_fields,
            proof_ref=data.get("proof_ref"),
        )

    @classmethod
    def verified(
        cls,
        agent_message: str,
        developer_fields: Dict[str, Any],
        evidence: Dict[str, Any],
    ) -> "TaxDiagnosticResult":
        """Construct a VERIFIED result with proof_ref computed from evidence.

        evidence is retained as developer_fields["audit_trace"] (added to a
        copy of developer_fields when absent; kept as plain JSON, see
        _checked_evidence), so the proof can be resolved from the result
        alone. It must be a non-empty dict, and when
        developer_fields already has an audit_trace the two must be equal
        in canonical JSON. Raises ValueError otherwise.
        """
        if not _is_dict(evidence) or not dict.__len__(evidence):
            raise ValueError("VERIFIED evidence must be a non-empty dict.")
        proof_ref = compute_proof_ref(evidence)
        fields = dict(developer_fields)
        retained = fields.setdefault("audit_trace", evidence)
        if retained is not evidence and (
            not _is_dict(retained) or compute_proof_ref(retained) != proof_ref
        ):
            raise ValueError(
                "VERIFIED evidence must be the result's developer_fields['audit_trace']."
            )
        return cls(
            status=TaxDiagnosticStatus.VERIFIED,
            agent_message=agent_message,
            developer_fields=fields,
            proof_ref=proof_ref,
        )

    @classmethod
    def unverifiable(
        cls,
        agent_message: str,
        developer_fields: Optional[Dict[str, Any]] = None,
    ) -> "TaxDiagnosticResult":
        """Construct an UNVERIFIABLE result (non-pass, non-authoritative)."""
        return cls(
            status=TaxDiagnosticStatus.UNVERIFIABLE,
            agent_message=agent_message,
            developer_fields=developer_fields or {},
            proof_ref=None,
        )

    @classmethod
    def blocked(
        cls,
        agent_message: str,
        developer_fields: Optional[Dict[str, Any]] = None,
    ) -> "TaxDiagnosticResult":
        """Construct a BLOCKED result (verification could not be attempted)."""
        return cls(
            status=TaxDiagnosticStatus.BLOCKED,
            agent_message=agent_message,
            developer_fields=developer_fields or {},
            proof_ref=None,
        )


def resolve_proof_ref(result: Any) -> bool:
    """True only when result is VERIFIED and its proof_ref resolves (#58).

    result may be a TaxDiagnosticResult or the dict to_dict() produced (for
    example one read back from storage or another service). The proof_ref is
    recomputed from the result's developer_fields["audit_trace"] and
    compared, so a proof_ref moved onto another audit_trace, or an
    audit_trace changed after hashing, returns False. Never raises.

    This checks integrity, not origin: proof_ref is an unkeyed hash, so a
    result built with TaxDiagnosticResult.verified() by any code resolves
    (issuer authentication: #104). Only the audit_trace is covered; see the
    module docstring.

    Transport: a result serialized with json.dumps and read back with
    json.loads resolves. A consumer that parses JSON numbers some other
    way must read them as binary64 doubles or keep integer digits exactly;
    an integer above 2**53 in the audit_trace otherwise stops resolving
    (see qwed_tax.canonical). The guards' traces hold no such integers.
    """
    try:
        if _is_dict(result):
            result = TaxDiagnosticResult.from_dict(result)
    except Exception:
        # A caller's dict subclass, or a value in it, can raise anything
        # while it is read (CodeRabbit on #103); that does not resolve.
        return False
    # The type itself, so an object that only claims to be a result
    # through its __class__ (a Mock does) is not taken for one.
    if not issubclass(type(result), TaxDiagnosticResult):
        return False
    return result.resolves()


def trace_constraint_id(audit_trace: Any, fallback: str) -> str:
    """The audit trace's rule_id, or fallback when the trace is missing,
    malformed or has no rule_id. Never raises (hand-built results)."""
    if isinstance(audit_trace, dict):
        rule_id = audit_trace.get("rule_id")
        if isinstance(rule_id, str) and rule_id:
            return rule_id
    return fallback


def trace_inputs(audit_trace: Any) -> Dict[str, Any]:
    """The audit trace's inputs dict, or {} when missing or malformed."""
    if isinstance(audit_trace, dict) and isinstance(audit_trace.get("inputs"), dict):
        return audit_trace["inputs"]
    return {}


__all__ = [
    "TaxDiagnosticStatus",
    "TaxDiagnosticResult",
    "TaxAdvisoryCheck",
    "compute_proof_ref",
    "resolve_proof_ref",
]
