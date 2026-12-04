"""
Structured statutory audit trace for guard verdicts.

Guards historically return free-text ``reason`` / ``error`` strings. That is
fine for humans but not machine-readable: an auditor cannot reliably answer
"which statute drove this block?" by parsing prose.

This module provides a small, shared, additive structure that guards can attach
to their results under the ``audit_trace`` key. Existing keys are never changed,
so callers that ignore ``audit_trace`` keep working unchanged.

Rule identifiers and statute strings live here as constants so that multiple
guards (and future ones) reference the same canonical values instead of
duplicating inline literals.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Optional

from .canonical import MAX_DEPTH
from .diagnostics import compute_proof_ref

JURISDICTION_INDIA = "INDIA"
JURISDICTION_US = "US"


@dataclass(frozen=True)
class RuleRef:
    """A canonical, immutable (rule_id, statute, jurisdiction) reference."""

    rule_id: str
    statute: str
    jurisdiction: str = JURISDICTION_INDIA


# --- Centralised rule references -------------------------------------------
# Input Tax Credit (GST)
ITC_BLOCKED_17_5 = RuleRef("ITC_BLOCKED_17_5", "CGST Act, Section 17(5)")
ITC_PERSONAL_CONSUMPTION = RuleRef(
    "ITC_PERSONAL_CONSUMPTION", "CGST Act, Section 17(5)(g)"
)
ITC_ELIGIBLE = RuleRef("ITC_ELIGIBLE", "CGST Act, Section 16")
ITC_GIFT_THRESHOLD = RuleRef("ITC_GIFT_THRESHOLD", "CGST Act, Section 17(5)(h)")
ITC_UNKNOWN_CATEGORY = RuleRef(
    "ITC_UNKNOWN_CATEGORY", "CGST Act, Sections 16-17 (expense category not classified)"
)
ITC_INVALID_AMOUNT = RuleRef(
    "ITC_INVALID_AMOUNT", "CGST Act, Section 16 (amount or tax paid not a valid value)"
)
ITC_TAX_ABOVE_MAXIMUM_RATE = RuleRef(
    "ITC_TAX_ABOVE_MAXIMUM_RATE",
    "IGST Act, Section 5(1) (GST capped at 40%); CGST Act, Section 9(1) and SGST Acts (20% each)",
)


# GST split between CGST/SGST and IGST by place of supply
GST_SPLIT = RuleRef(
    "GST_SPLIT", "IGST Act, Sections 7-8 (inter-/intra-state supply); CGST Act, Section 9(1)"
)


# Tax Deducted at Source (Income Tax Act)
TDS_194J = RuleRef("TDS_194J", "Income Tax Act, Section 194J")
TDS_194C = RuleRef("TDS_194C", "Income Tax Act, Section 194C")
TDS_194H = RuleRef("TDS_194H", "Income Tax Act, Section 194H")
TDS_194I = RuleRef("TDS_194I", "Income Tax Act, Section 194I")


# GST Reverse Charge Mechanism (CGST Act, Section 9(3) notified categories)
RCM_GTA = RuleRef("RCM_GTA", "Notification 13/2017-CT(R), Sl. 1 (GTA)")
RCM_LEGAL = RuleRef("RCM_LEGAL", "Notification 13/2017-CT(R), Sl. 2 (Legal)")
RCM_SECURITY = RuleRef("RCM_SECURITY", "Notification 29/2018-CT(R) (Security)")
RCM_DIRECTOR = RuleRef("RCM_DIRECTOR", "Notification 13/2017-CT(R), Sl. 6 (Director)")
RCM_SPONSORSHIP = RuleRef(
    "RCM_SPONSORSHIP", "Notification 13/2017-CT(R), Sl. 4 (Sponsorship)"
)
RCM_RENTING_VEHICLE = RuleRef(
    "RCM_RENTING_VEHICLE", "Notification 13/2017-CT(R), Sl. 15 (Renting of motor vehicle)"
)
RCM_IMPORT_SERVICE = RuleRef(
    "RCM_IMPORT_SERVICE", "Notification 10/2017-IT(R), Sl. 1 (Import of service)"
)
RCM_NOT_APPLICABLE = RuleRef(
    "RCM_NOT_APPLICABLE", "CGST Act, Section 9(1) (Forward charge)"
)


# Capital Gains (Income Tax Act)
CG_EQUITY_LTCG_112A = RuleRef(
    "CG_EQUITY_LTCG_112A", "Income Tax Act, Section 112A (Equity LTCG 12.5%)"
)
CG_EQUITY_STCG_111A = RuleRef(
    "CG_EQUITY_STCG_111A", "Income Tax Act, Section 111A (Equity STCG 20%)"
)
CG_DEBT_FUND_50AA = RuleRef(
    "CG_DEBT_FUND_50AA", "Income Tax Act, Section 50AA (Debt Funds STCG)"
)
CG_NO_RATE_CONFIGURED = RuleRef(
    "CG_NO_RATE_CONFIGURED", "Income Tax Act (No rate configured for asset/term pair)"
)


# Speculation & Inter-head Set-off (Income Tax Act)
SPECULATIVE_43_5 = RuleRef(
    "SPECULATIVE_43_5", "Income Tax Act, Section 43(5) (Speculative Business)"
)
SPECULATIVE_SETOFF_73 = RuleRef(
    "SPECULATIVE_SETOFF_73", "Income Tax Act, Section 73 (Speculative Loss Set-off)"
)
INTERHEAD_SETOFF_71 = RuleRef(
    "INTERHEAD_SETOFF_71", "Income Tax Act, Section 71 (Inter-head Set-off)"
)
CAPITAL_GAINS_SETOFF_74 = RuleRef(
    "CAPITAL_GAINS_SETOFF_74", "Income Tax Act, Section 74 (Capital Gains Loss Set-off)"
)


# Crypto / VDA (Income Tax Act)
VDA_115BBH = RuleRef(
    "VDA_115BBH", "Income Tax Act, Section 115BBH (VDA Tax 30%)"
)
VDA_SETOFF_PROHIBITION = RuleRef(
    "VDA_SETOFF_PROHIBITION",
    "Income Tax Act, Section 115BBH(2) (VDA Loss Set-off Prohibition)",
)


# PoEM (Income Tax Act / CBDT)
POEM_SECTION_6_3 = RuleRef(
    "POEM_SECTION_6_3", "Income Tax Act, Section 6(3) (PoEM)"
)
POEM_CBDT_6_2017 = RuleRef(
    "POEM_CBDT_6_2017", "CBDT Circular 6 of 2017 (PoEM Guidelines)"
)


# FEMA / LRS / TCS
LRS_LIMIT = RuleRef(
    "LRS_LIMIT", "FEMA, Liberalised Remittance Scheme (RBI)"
)
FEMA_SCHEDULE_I = RuleRef(
    "FEMA_SCHEDULE_I", "FEMA Schedule I (Prohibited Remittances)"
)
TCS_LRS_206CR = RuleRef(
    "TCS_LRS_206CR", "Income Tax Act, Section 206CR (TCS on LRS)"
)


# IRS (US)
IRS_COMMON_LAW = RuleRef(
    "IRS_COMMON_LAW",
    "IRS Common Law Rules (Worker Classification)",
    JURISDICTION_US,
)
W4_EXEMPT_PUB505 = RuleRef(
    "W4_EXEMPT_PUB505",
    "IRS Publication 505 (W-4 Exempt Status)",
    JURISDICTION_US,
)


# Sales tax (US)
ECONOMIC_NEXUS = RuleRef(
    "ECONOMIC_NEXUS",
    "State economic nexus thresholds (South Dakota v. Wayfair, 2018)",
    JURISDICTION_US,
)


# Related-party loans (Companies Act 2013)
LOAN_SECTION_185 = RuleRef(
    "LOAN_SECTION_185", "Companies Act 2013, Section 185 (Loans to directors)"
)
LOAN_SECTION_186 = RuleRef(
    "LOAN_SECTION_186", "Companies Act 2013, Section 186(7) (Rate of interest on loans)"
)
LOAN_COMPLIANT = RuleRef(
    "LOAN_COMPLIANT", "Companies Act 2013, Sections 185 and 186(7)"
)


# Valuation (no statute — convertible note/SAFE math)
SAFE_CONVERSION = RuleRef(
    "SAFE_CONVERSION", "Convertible Note/SAFE Valuation", "GENERIC"
)


# TaxPreFlight's composite result (#60): no statute of its own, it binds
# the proofs of the checks it ran.
PREFLIGHT_COMPOSITE = RuleRef(
    "PREFLIGHT_COMPOSITE", "QWED-Tax pre-flight (every check run is verified)", "GENERIC"
)


def build_trace(
    rule: RuleRef,
    outcome: str,
    inputs: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Build a structured audit-trace entry for a guard verdict.

    Args:
        rule: the canonical rule reference that drove the verdict.
        outcome: short machine-readable outcome, e.g. "BLOCKED", "ALLOWED",
            "DEDUCTION_REQUIRED".
        inputs: the decision-relevant inputs (already normalised), so the
            verdict can be reproduced/audited.

    Returns:
        A plain dict suitable for embedding under a result's ``audit_trace`` key.
    """
    return {
        "rule_id": rule.rule_id,
        "statute": rule.statute,
        "jurisdiction": rule.jurisdiction,
        "outcome": outcome,
        # Tested against None, not for truth: a dict subclass's own
        # __bool__ or __len__ decides nothing here (cubic on #103).
        "inputs": _plain_copy(inputs, 0, _CopyMemo()) if inputs is not None else {},
    }


class _CopyMemo:
    """Copies made while building one trace: plain copies of dicts, lists
    and tuples, and the deep copies of other values. The two are kept apart,
    so a copy whose hooks ran never stands in for a plain one (cubic on
    #103)."""

    __slots__ = ("deep", "plain")

    def __init__(self) -> None:
        self.plain: Dict[int, Any] = {}
        self.deep: Dict[int, Any] = {}


def _plain_copy(value: Any, depth: int, memo: _CopyMemo) -> Any:
    """A copy of trace inputs that records what the guard read.

    A str, int or float subclass becomes its plain value, and dicts, lists
    and tuples are rebuilt from their own storage, so no copy hook of a
    caller's object runs: a str subclass whose __deepcopy__ returned other
    text put that text in the trace (CodeRabbit on #103). Other values (a
    Decimal, a set) are deep-copied as before, and the hasher refuses their
    types.
    """
    kind = type(value)
    if value is None or kind is bool or issubclass(kind, Enum) or depth > MAX_DEPTH:
        # Kept as they are: an Enum member is a singleton, and copying it
        # would run its own __deepcopy__. Anything nested deeper than the
        # hasher accepts is kept too: the copied containers above it make
        # the hasher refuse the trace already, and copying it would recurse
        # without bound.
        return value
    if issubclass(kind, str):
        return str.__str__(value)
    if issubclass(kind, int):
        return int.__int__(value)
    if issubclass(kind, float):
        return float.__float__(value)
    if issubclass(kind, (dict, list, tuple)):
        return _plain_container(value, depth, memo)
    return copy.deepcopy(value, memo.deep)


def _plain_container(value: Any, depth: int, memo: _CopyMemo) -> Any:
    """_plain_copy of a dict, list or tuple, copied once however often it
    is referenced: without the memo, a list holding itself twice was
    expanded as a binary tree down to the depth bound (Devin, cubic on
    #103). A dict or list is registered before its items are copied, so one
    that contains itself gives a copy that does too, which the hasher
    refuses."""
    key = id(value)
    if key in memo.plain:
        return memo.plain[key]
    # The real type, as in _plain_copy: isinstance reads __class__, so a
    # list subclass claiming to be a dict took the dict branch and raised
    # (CodeRabbit on #103).
    kind = type(value)
    if issubclass(kind, dict):
        copied_dict: Dict[Any, Any] = {}
        memo.plain[key] = copied_dict
        entries = [(name, _plain_copy(item, depth + 1, memo)) for name, item in dict.items(value)]
        # A text key is written as its plain text. Any other key is kept as
        # it is: the hasher refuses it whatever a copy of it would be.
        names = [str.__str__(name) if issubclass(type(name), str) else name for name, _ in entries]
        if len(set(names)) == len(names):
            copied_dict.update(zip(names, (item for _, item in entries)))
        else:
            # Two keys with the same plain text (str subclasses whose
            # equality is by identity): plain names would keep one entry
            # and lose the other. The keys are kept as they are, which
            # cannot change their text, so both entries stay and the hasher
            # refuses the duplicate names (CodeRabbit on #103).
            copied_dict.update(entries)
        return copied_dict
    if issubclass(kind, list):
        copied_list: list = []
        memo.plain[key] = copied_list
        copied_list.extend(_plain_copy(item, depth + 1, memo) for item in list.__iter__(value))
        return copied_list
    copied_tuple = tuple(_plain_copy(item, depth + 1, memo) for item in tuple.__iter__(value))
    # A tuple can only reach itself through a dict or list, which is
    # registered already; keep the first copy if that happened.
    return memo.plain.setdefault(key, copied_tuple)


def trace_proof_ref(trace: Dict[str, Any]) -> str:
    """Compute a deterministic proof reference hash from an audit trace.

    The same hash as diagnostics.compute_proof_ref(trace): there is one
    hasher in the package (#58). If the trace changes (different rule,
    different inputs, different outcome), the hash changes.

    Args:
        trace: The dict returned by build_trace().

    Returns:
        sha256-prefixed hex digest string, e.g. "sha256:abcdef...".

    Raises:
        ValueError: If the trace has no canonical JSON form.
    """
    return compute_proof_ref(trace)
