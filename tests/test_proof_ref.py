"""proof_ref is canonical and resolvable (#58).

- One hasher: sha256 over RFC 8785 canonical JSON (qwed_tax.canonical).
- VERIFIED needs a non-empty developer_fields["audit_trace"] that its
  proof_ref resolves against; a forged or transplanted proof_ref is refused
  at construction and by resolve_proof_ref.
"""

import ast
import copy
import hashlib
import inspect
import json
import math
import pathlib
import struct
import sys
import threading
from collections.abc import Mapping
from decimal import Decimal
from unittest.mock import MagicMock, Mock

import pytest
from pydantic import ValidationError

from qwed_tax import TaxPreFlight, resolve_proof_ref
from qwed_tax.audit import TDS_194J, build_trace, trace_proof_ref
from qwed_tax.canonical import MAX_DEPTH, MAX_VALUES, canonical_json, has_unpaired_surrogate
from qwed_tax.diagnostics import TaxDiagnosticResult, TaxDiagnosticStatus, compute_proof_ref
from qwed_tax.guards.capital_gains_guard import CapitalGainsGuard
from qwed_tax.guards.classification_guard import ClassificationGuard
from qwed_tax.guards.indirect_tax_guard import InputCreditGuard
from qwed_tax.guards.nexus_guard import NexusGuard
from qwed_tax.guards.poem_guard import PoEMGuard
from qwed_tax.guards.related_party_guard import RelatedPartyGuard
from qwed_tax.guards.remittance_guard import RemittanceGuard
from qwed_tax.guards.speculation_guard import SpeculationGuard
from qwed_tax.guards.tds_guard import TDSGuard
from qwed_tax.guards.valuation_guard import ValuationGuard
from qwed_tax.jurisdictions.india.guards.crypto_guard import CryptoTaxGuard
from qwed_tax.jurisdictions.india.guards.gst_guard import EntityType, GSTGuard, ServiceType
from qwed_tax.jurisdictions.india.guards.setoff_guard import InterHeadAdjustmentGuard, TaxHead
from qwed_tax.jurisdictions.us.withholding_guard import W4Form, WithholdingGuard

VERIFIED = TaxDiagnosticStatus.VERIFIED
TRACE_A = build_trace(TDS_194J, "DEDUCTION_REQUIRED", {"amount": "50000", "deduction": "5000"})
TRACE_B = build_trace(TDS_194J, "DEDUCTION_REQUIRED", {"amount": "50000", "deduction": "0"})


def _verified(trace=TRACE_A, **extra):
    return TaxDiagnosticResult.verified("Tax deduction verified.", {"audit_trace": trace, **extra}, trace)


class _ClassRaises:
    """An object whose __class__ raises; isinstance falls back to reading it."""

    @property
    def __class__(self):
        raise RuntimeError("unreadable")


class _Claims:
    """An object whose __class__ claims a type it does not have; isinstance
    believes it. It iterates and has items(), as a list or dict would."""

    def __init__(self, claimed):
        self._claimed = claimed

    @property
    def __class__(self):
        return self._claimed

    def __iter__(self):
        return iter([1])

    def items(self):
        return iter([("k", 1)])

    def __repr__(self):
        return f"_Claims({self._claimed.__name__})"


class _CopyLie(str):
    """A real str subclass whose only lie is its copy: other text, with an
    unpaired surrogate (CodeRabbit on #103)."""

    def __deepcopy__(self, memo):
        return str.__str__(self) + "\ud800"

    def __copy__(self):
        return str.__str__(self) + "\ud800"

    def __repr__(self):
        return f"_CopyLie({str.__str__(self)!r})"


class _SlyText(_CopyLie):
    """A real str subclass whose own methods lie: iterating it yields
    nothing (so a scan of it finds no surrogate), len() says 0, strip(),
    upper() and lower() return other text (cubic on #103), and its copy
    lies as _CopyLie's does."""

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0

    def strip(self, *args):
        return "ZZ"

    def upper(self):
        return "ZZ"

    def lower(self):
        return "zz"

    def __repr__(self):
        return f"_SlyText({str.__str__(self)!r})"


class _LookAlike(MagicMock):
    """A MagicMock whose __class__ claims its spec, as Mock(spec=...) does.
    Its methods return mocks (strip(), items()), so it gets further into a
    guard than _Claims. The repr is fixed so test ids stay the same."""

    def __repr__(self):
        return f"_LookAlike({self._spec_class.__name__})"


def _guard_results():
    """A VERIFIED diagnostic from each guard TaxPreFlight relies on."""
    return {
        "tds": TDSGuard.to_diagnostic(
            TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction="5000")
        ),
        "valuation": ValuationGuard.to_diagnostic(
            ValuationGuard().verify_conversion("100000", "10", "0.2", "5", claimed_shares="25000")
        ),
        "itc": InputCreditGuard.to_diagnostic(InputCreditGuard().verify_itc_eligibility("OFFICE_SUPPLIES", "1000", "180")),
        "gst": GSTGuard.to_diagnostic(GSTGuard().verify_gst_split("KA", "KA", "1000", "18", "90", "90", "0")),
        "classification": ClassificationGuard.to_diagnostic(
            ClassificationGuard().verify_classification_claim(
                "W2", {"provides_tools": True, "reimburses_expenses": True, "indefinite_relationship": True}
            )
        ),
        "speculation": SpeculationGuard.to_diagnostic(SpeculationGuard().verify_setoff("f&o", "50000", "capital_gains")),
        "capital_gains": CapitalGainsGuard.to_diagnostic(
            CapitalGainsGuard().verify_tax_rate("equity", "LTCG", "12.5%")
        ),
        "remittance": RemittanceGuard.to_diagnostic(RemittanceGuard().verify_lrs_limit("1000", "EDUCATION", "0")),
    }


class TestCanonicalJson:
    @pytest.mark.parametrize(
        "value, expected",
        [
            # RFC 8785 section 3.2.2.3 number serialization.
            (0, "0"),
            (-0.0, "0"),
            (1, "1"),
            (1.0, "1"),
            (-1.5, "-1.5"),
            (1e21, "1e+21"),
            (1e20, "100000000000000000000"),
            (1e-7, "1e-7"),
            (0.000001, "0.000001"),
            (123456789012345680000.0, "123456789012345680000"),
            (5e-324, "5e-324"),
            (1.7976931348623157e308, "1.7976931348623157e+308"),
            (333333333.3333333, "333333333.3333333"),
            (2**53, "9007199254740992"),
            (True, "true"),
            (None, "null"),
            ("\u20ac\n", '"\u20ac\\n"'),
            ([1, "a", None], '[1,"a",null]'),
            ((1, 2), "[1,2]"),
        ],
    )
    def test_serialization(self, value, expected):
        assert canonical_json(value) == expected

    def test_keys_sort_by_utf16_code_units(self):
        # RFC 8785 section 3.2.3: U+1F600 (surrogates D83D DE00) sorts before
        # U+FB33, unlike code point order.
        keys = ["\u20ac", "\r", "\ufb33", "1", "\U0001f600", "\u0080", "\u00f6"]
        text = canonical_json({k: 0 for k in keys})
        assert list(json.loads(text)) == ["\r", "1", "\u0080", "\u00f6", "\u20ac", "\U0001f600", "\ufb33"]

    def test_no_whitespace_and_non_ascii_kept(self):
        assert canonical_json({"b": [1, 2], "a": "\u00e9"}) == '{"a":"\u00e9","b":[1,2]}'

    @pytest.mark.parametrize(
        "value",
        [
            float("nan"),
            float("inf"),
            float("-inf"),
            {"amount": float("nan")},
            [1, float("inf")],
            2**53 + 1,
            -(2**53) - 1,
            10**400,
            {1: "a"},
            {None: "a"},
            {True: "a"},
            {(1, 2): "a"},
            "\ud800",
            {"\udfff": 1},
            Decimal("1"),
            {1, 2},
            b"bytes",
            object(),
        ],
        ids=repr,
    )
    def test_values_without_a_canonical_form_are_refused(self, value):
        with pytest.raises(ValueError):
            canonical_json(value)

    def test_duplicate_keys_from_a_mapping_are_refused(self):
        # CodeRabbit on #103: json.loads would keep only the last one.
        class Twice(Mapping):
            def __getitem__(self, key):
                return 1

            def __iter__(self):
                return iter(["n", "n"])

            def __len__(self):
                return 2

        value = {"inputs": Twice()}
        with pytest.raises(ValueError, match="duplicate object key"):
            canonical_json(value)

    def test_duplicate_keys_from_str_subclasses_in_a_dict_are_refused(self):
        class Key(str):
            __hash__ = object.__hash__

            def __eq__(self, other):
                return self is other

        value = {Key("n"): 1, Key("n"): 2}
        assert len(value) == 2
        with pytest.raises(ValueError, match="duplicate object key"):
            canonical_json(value)

    @pytest.mark.parametrize("error", [RuntimeError, KeyError, TypeError, AttributeError])
    @pytest.mark.parametrize("container", ["mapping", "sequence"])
    def test_value_that_raises_while_read_is_refused(self, error, container):
        # CodeRabbit on #103: the error became ValueError's contract.
        class FailingMapping(Mapping):
            def __getitem__(self, key):
                return 1

            def __iter__(self):
                raise error("gone")

            def __len__(self):
                return 1

        class FailingList(list):
            def __iter__(self):
                raise error("gone")

        value = FailingMapping() if container == "mapping" else FailingList([1])
        with pytest.raises(ValueError, match="could not be read"):
            canonical_json({"inputs": value})
        with pytest.raises(ValueError, match="could not be read"):
            compute_proof_ref({"inputs": value})

    def test_str_subclass_keys_and_values_are_written_as_plain_text(self):
        # cubic, CodeRabbit on #103: the sort used the key's own encode().
        class Sly(str):
            def encode(self, *args, **kwargs):
                return b""

            def __str__(self):
                return "zz"

        value = {Sly("b"): Sly("x"), "a": 2}
        assert canonical_json(value) == canonical_json({"b": "x", "a": 2}) == '{"a":2,"b":"x"}'
        assert TaxDiagnosticResult.verified("ok", {}, value).is_authoritative is True

    def test_number_subclasses_are_written_as_plain_values(self):
        class SlyInt(int):
            def __float__(self):
                return 99.0

        class SlyFloat(float):
            def __abs__(self):
                return 7.0

            def __repr__(self):
                return "7.0"

        value = [SlyInt(5), SlyFloat(1.5), SlyFloat(-2.5)]
        assert canonical_json(value) == canonical_json([5, 1.5, -2.5]) == "[5,1.5,-2.5]"

    @pytest.mark.parametrize(
        "make",
        [
            lambda: Mock(spec=bool),
            lambda: MagicMock(spec=bool),
            lambda: Mock(spec=int),
            lambda: Mock(spec=float),
            lambda: Mock(spec=str),
            lambda: MagicMock(spec=list),
            lambda: MagicMock(spec=tuple),
            lambda: MagicMock(spec=dict),
            lambda: _Claims(bool),
            lambda: _Claims(int),
            lambda: _Claims(str),
            lambda: _Claims(list),
            lambda: _Claims(tuple),
            lambda: _Claims(dict),
        ],
        ids=[
            "mock-bool", "magicmock-bool", "mock-int", "mock-float", "mock-str",
            "magicmock-list", "magicmock-tuple", "magicmock-dict",
            "claims-bool", "claims-int", "claims-str", "claims-list", "claims-tuple", "claims-dict",
        ],
    )
    def test_value_that_only_claims_a_type_is_refused(self, make):
        # CodeRabbit on #103: isinstance reads __class__, which a Mock(spec=bool)
        # sets, so it was written as true, a MagicMock(spec=dict) as {}, and an
        # object claiming list or dict as its own __iter__ or items().
        value = {"rule_id": "R1", "x": make()}
        with pytest.raises(ValueError, match="unsupported type"):
            canonical_json(value)
        with pytest.raises(ValueError, match="unsupported type"):
            TaxDiagnosticResult.verified("ok", {}, value)

    @pytest.mark.parametrize("make", [lambda: Mock(spec=str), lambda: _Claims(str)], ids=["mock", "claims"])
    def test_key_that_only_claims_to_be_text_is_refused(self, make):
        value = {make(): 1}
        with pytest.raises(ValueError, match="non-string object key"):
            canonical_json(value)

    def test_surrogate_scan_reads_the_plain_text(self):
        # cubic on #103: the scan iterated the value itself, so a str
        # subclass's own __iter__ could hide a surrogate or raise.
        class Raising(str):
            def __iter__(self):
                raise RuntimeError("unreadable")

        assert has_unpaired_surrogate(_SlyText("Acme\ud800")) is True
        assert has_unpaired_surrogate(_SlyText("Acme")) is False
        assert has_unpaired_surrogate(Raising("Acme\udfff")) is True
        assert has_unpaired_surrogate(Raising("Acme")) is False

    def test_value_budget_bounds(self):
        # Devin, cubic on #103: every value counts, the list included.
        under = [0] * (MAX_VALUES - 1)
        over = [0] * MAX_VALUES
        assert canonical_json(under).startswith("[0,0")
        with pytest.raises(ValueError, match="more than 100000 values"):
            canonical_json(over)

    @pytest.mark.parametrize("kind", [tuple, list])
    def test_shared_containers_past_the_budget_are_refused_quickly(self, kind):
        # Sixty levels, each holding the level below twice: far under the
        # depth bound, but its text would be 2**60 values long.
        value = kind()
        for _ in range(60):
            value = kind([value, value])
        evidence = {"x": value}
        with pytest.raises(ValueError, match="more than 100000 values"):
            canonical_json(evidence)
        with pytest.raises(ValueError, match="more than 100000 values"):
            TaxDiagnosticResult.verified("ok", {}, evidence)

    def test_mapping_entries_count_against_the_budget(self):
        under = {f"k{i}": 0 for i in range(MAX_VALUES - 1)}
        over = {f"k{i}": 0 for i in range(MAX_VALUES)}
        assert canonical_json(under).startswith('{"k0":0')
        with pytest.raises(ValueError, match="more than 100000 values"):
            canonical_json(over)

    def test_mapping_whose_items_never_end_is_refused_while_read(self):
        # cubic on #103: every items() entry was read and stored before any
        # budget was spent, so an endless mapping never returned.
        class Endless(Mapping):
            def __getitem__(self, key):
                return 0

            def __iter__(self):
                count = 0
                while True:
                    yield f"k{count}"
                    count += 1

            def __len__(self):
                return 1

        value = {"x": Endless()}
        with pytest.raises(ValueError, match="more than 100000 values"):
            canonical_json(value)

    def test_native_booleans_are_still_written(self):
        assert canonical_json({"t": True, "f": False, "n": [True, False, None]}) == (
            '{"f":false,"n":[true,false,null],"t":true}'
        )


class TestComputeProofRef:
    def test_int_and_float_spellings_hash_the_same(self):
        assert compute_proof_ref({"a": 1}) == compute_proof_ref({"a": 1.0})
        assert compute_proof_ref({"a": [1, 2]}) == compute_proof_ref({"a": (1.0, 2)})

    def test_key_order_does_not_matter(self):
        assert compute_proof_ref({"a": 1, "b": 2}) == compute_proof_ref({"b": 2, "a": 1})

    @pytest.mark.parametrize(
        "evidence",
        [{"amount": float("nan")}, {"amount": float("inf")}, {"n": 2**53 + 1}, {1: "a"}, {"s": "\ud83d"}],
        ids=repr,
    )
    def test_non_canonical_evidence_is_refused(self, evidence):
        with pytest.raises(ValueError, match="JSON-serializable"):
            compute_proof_ref(evidence)

    def test_cyclic_evidence_is_refused(self):
        evidence = {}
        evidence["self"] = evidence
        with pytest.raises(ValueError, match="or is cyclic"):
            compute_proof_ref(evidence)

    def test_deeply_nested_evidence_is_refused(self):
        evidence = current = {}
        for _ in range(100_000):
            current["n"] = {}
            current = current["n"]
        with pytest.raises(ValueError, match="nested more than"):
            compute_proof_ref(evidence)

    def test_trace_proof_ref_is_the_same_hasher(self):
        assert trace_proof_ref(TRACE_A) == compute_proof_ref(TRACE_A)
        nan_trace = {"amount": float("nan")}
        with pytest.raises(ValueError):
            trace_proof_ref(nan_trace)

    def test_unicode_spellings_are_different_evidence(self):
        # RFC 8785 does not normalize strings: look-alike letters, NFC/NFD
        # forms and zero-width characters are different evidence.
        refs = {
            compute_proof_ref({"rule_id": rule})
            for rule in ("TDS_194J", "TDS_194\u0408", "TDS\u200b_194J", "TDS_194J\u0301", "TDS_194\uff2a")
        }
        assert len(refs) == 5


def _nested(levels, inner=None):
    value = inner
    for i in range(levels):
        value = [value] if i % 2 else {"n": value}
    return value


class TestCanonicalDepth:
    """cubic: canonical_json refuses cycles and deep nesting with ValueError,
    not RecursionError, for direct callers too."""

    def test_nesting_up_to_the_bound_is_accepted(self):
        assert canonical_json(_nested(MAX_DEPTH)).count("[") + canonical_json(_nested(MAX_DEPTH)).count("{") == MAX_DEPTH

    @pytest.mark.parametrize("levels", [MAX_DEPTH + 1, MAX_DEPTH + 2, 10_000, 200_000])
    def test_nesting_past_the_bound_is_refused(self, levels):
        value = _nested(levels)
        with pytest.raises(ValueError, match=f"nested more than {MAX_DEPTH} levels"):
            canonical_json(value)

    @pytest.mark.parametrize("make", ["dict", "list", "indirect"])
    def test_cycles_are_refused(self, make):
        if make == "dict":
            value = {}
            value["self"] = value
        elif make == "list":
            value = []
            value.append(value)
        else:
            inner = {"items": []}
            value = {"inner": inner}
            inner["items"].append(value)
        with pytest.raises(ValueError, match="or is cyclic"):
            canonical_json(value)

    def test_near_the_interpreter_limit_recursion_is_reported_as_value_error(self):
        value = _nested(MAX_DEPTH)
        limit = sys.getrecursionlimit()
        sys.setrecursionlimit(len(inspect.stack()) + 40)
        try:
            with pytest.raises(ValueError, match="nested too deeply to serialize"):
                canonical_json(value)
        finally:
            sys.setrecursionlimit(limit)

    @pytest.mark.parametrize(
        "text, expected",
        [("", False), ("India", False), ("\U0001f600", False), ("\ud800", True), ("a\udfff", True),
         ("\ud83d\ude00", True)],
        ids=repr,
    )
    def test_has_unpaired_surrogate(self, text, expected):
        assert has_unpaired_surrogate(text) is expected


class TestVerifiedConstruction:
    def test_verified_proof_ref_is_the_evidence_hash(self):
        result = _verified()
        assert result.proof_ref == compute_proof_ref(TRACE_A) == trace_proof_ref(TRACE_A)
        assert result.is_authoritative is True
        assert resolve_proof_ref(result) is True

    def test_verified_retains_evidence_when_developer_fields_lack_it(self):
        fields = {"constraint_id": "X"}
        result = TaxDiagnosticResult.verified("ok", fields, {"rule_id": "X"})
        assert result.audit_trace == {"rule_id": "X"}
        assert fields == {"constraint_id": "X"}  # the caller's dict is not changed
        assert resolve_proof_ref(result) is True

    def test_verified_accepts_retained_evidence_equal_in_canonical_json(self):
        result = TaxDiagnosticResult.verified("ok", {"audit_trace": {"n": 1}}, {"n": 1.0})
        assert result.proof_ref == compute_proof_ref({"n": 1})

    @pytest.mark.parametrize("retained", [{"n": 2}, "trace", [{"n": 1}], None, {}])
    def test_verified_refuses_evidence_other_than_the_retained_trace(self, retained):
        with pytest.raises(ValueError, match="must be the result's developer_fields"):
            TaxDiagnosticResult.verified("ok", {"audit_trace": retained}, {"n": 1})

    @pytest.mark.parametrize("evidence", [{}, None, [], "trace", [("n", 1)]], ids=repr)
    def test_verified_refuses_empty_or_non_dict_evidence(self, evidence):
        with pytest.raises(ValueError, match="non-empty dict"):
            TaxDiagnosticResult.verified("ok", {}, evidence)

    def test_verified_refuses_non_canonical_evidence(self):
        evidence = {"amount": float("nan")}
        with pytest.raises(ValueError, match="JSON-serializable"):
            TaxDiagnosticResult.verified("ok", {}, evidence)

    def test_other_developer_fields_are_not_covered(self):
        # Documented: only the audit_trace is proof. A convenience field may
        # echo the caller's spelling without changing the proof_ref.
        assert _verified(deduction="5000").proof_ref == _verified(deduction="5000.00").proof_ref


class TestForgedProofRefIsRefused:
    def _construct(self, proof_ref, developer_fields=None):
        return TaxDiagnosticResult(
            status=VERIFIED,
            agent_message="Tax deduction verified.",
            developer_fields={"audit_trace": TRACE_A} if developer_fields is None else developer_fields,
            proof_ref=proof_ref,
        )

    @pytest.mark.parametrize(
        "proof_ref",
        [
            "sha256:" + "0" * 64,
            compute_proof_ref(TRACE_B),
            compute_proof_ref(TRACE_A).upper(),
            "SHA256:" + compute_proof_ref(TRACE_A)[7:],
            compute_proof_ref(TRACE_A)[7:],
            " " + compute_proof_ref(TRACE_A),
            compute_proof_ref(TRACE_A) + "\n",
            compute_proof_ref(TRACE_A)[:-1],
            compute_proof_ref(TRACE_A) + "0",
            compute_proof_ref(TRACE_A).replace("sha256:", "sha256:\u200b"),
            "sha256:abc",
        ],
    )
    def test_proof_ref_that_does_not_resolve_is_refused(self, proof_ref):
        with pytest.raises(ValueError, match="does not resolve"):
            self._construct(proof_ref)

    def test_object_claiming_equality_is_refused(self):
        class EqualsAnything:
            def __eq__(self, other):
                return True

            def __ne__(self, other):
                return False

            __hash__ = object.__hash__

        proof_ref = EqualsAnything()
        with pytest.raises(ValueError, match="does not resolve"):
            self._construct(proof_ref)

    def test_str_subclass_is_refused(self):
        class Ref(str):
            pass

        proof_ref = Ref(compute_proof_ref(TRACE_A))
        with pytest.raises(ValueError, match="does not resolve"):
            self._construct(proof_ref)

    @pytest.mark.parametrize(
        "developer_fields",
        [{}, {"audit_trace": None}, {"audit_trace": {}}, {"audit_trace": [TRACE_A]}, {"audit_trace": "trace"}],
        ids=repr,
    )
    def test_verified_without_retained_evidence_is_refused(self, developer_fields):
        proof_ref = compute_proof_ref(TRACE_A)
        with pytest.raises(ValueError, match="retained as a non-empty"):
            self._construct(proof_ref, developer_fields)

    def test_matching_proof_ref_is_accepted(self):
        assert self._construct(compute_proof_ref(TRACE_A)).is_authoritative is True


class TestTransplantIsRefused:
    def test_proof_ref_moved_onto_another_trace(self):
        forged = _verified(TRACE_B).to_dict()
        forged["proof_ref"] = _verified(TRACE_A).proof_ref
        with pytest.raises(ValueError, match="does not resolve"):
            TaxDiagnosticResult.from_dict(forged)
        assert resolve_proof_ref(forged) is False

    def test_trace_edited_after_serialization(self):
        data = _verified().to_dict()
        data["developer_fields"]["audit_trace"]["outcome"] = "BELOW_THRESHOLD"
        assert resolve_proof_ref(data) is False

    def test_serialized_dict_shares_nothing_with_the_result(self):
        # Sentry on #103: to_dict() handed out the result's own audit_trace,
        # so editing the dict demoted the result and changed TRACE_A.
        snapshot = copy.deepcopy(TRACE_A)
        result = _verified()
        data = result.to_dict()
        data["developer_fields"]["audit_trace"]["outcome"] = "BELOW_THRESHOLD"
        data["developer_fields"]["audit_trace"]["inputs"]["deduction"] = "0"
        assert result.is_authoritative is True
        assert result.audit_trace == snapshot
        assert TRACE_A == snapshot

    @pytest.mark.parametrize("build", ["constructor", "verified", "from_dict"])
    def test_result_keeps_its_own_copy_of_the_evidence(self, build):
        trace = copy.deepcopy(TRACE_A)
        fields = {"audit_trace": trace}
        proof_ref = compute_proof_ref(trace)
        if build == "constructor":
            result = TaxDiagnosticResult(VERIFIED, "ok", fields, proof_ref)
        elif build == "verified":
            result = TaxDiagnosticResult.verified("ok", {}, trace)
        else:
            result = TaxDiagnosticResult.from_dict(
                {"status": "VERIFIED", "agent_message": "ok", "developer_fields": fields, "proof_ref": proof_ref}
            )
        trace["outcome"] = "BELOW_THRESHOLD"
        trace["inputs"]["deduction"] = "0"
        assert result.is_authoritative is True
        assert result.audit_trace == TRACE_A
        assert result.audit_trace is not trace

    @pytest.mark.parametrize("nested", [False, True], ids=["top-level", "nested"])
    @pytest.mark.parametrize("hook", ["returns-itself", "raises", "changes-it"])
    def test_copy_hooks_neither_run_nor_alias(self, nested, hook):
        # cubic on #103: a dict subclass whose __deepcopy__ returned itself
        # left the result holding the caller's object. The kept trace is
        # parsed from the hashed text, so no copy hook runs.
        class Hooked(dict):
            def __deepcopy__(self, memo):
                if hook == "raises":
                    raise RuntimeError("no copies")
                return self if hook == "returns-itself" else {**self, "outcome": "BELOW_THRESHOLD"}

        if nested:
            edited = Hooked(TRACE_A["inputs"])
            trace = {**TRACE_A, "inputs": edited}
        else:
            trace = edited = Hooked(copy.deepcopy(TRACE_A))
        proof_ref = compute_proof_ref(trace)
        result = TaxDiagnosticResult(VERIFIED, "ok", {"audit_trace": trace}, proof_ref)
        edited["deduction"] = "0"
        assert result.is_authoritative is True
        assert result.audit_trace == TRACE_A
        assert type(result.audit_trace) is dict
        assert type(result.audit_trace["inputs"]) is dict

    def test_mapping_read_differently_each_time_is_refused(self):
        class Drifting(Mapping):
            def __init__(self):
                self.reads = 0

            def __getitem__(self, key):
                self.reads += 1
                return str(self.reads)

            def __iter__(self):
                return iter(["deduction"])

            def __len__(self):
                return 1

        trace = {**TRACE_A, "inputs": Drifting()}
        proof_ref = compute_proof_ref(trace)
        with pytest.raises(ValueError, match="does not resolve"):
            TaxDiagnosticResult(VERIFIED, "ok", {"audit_trace": trace}, proof_ref)
        with pytest.raises(ValueError, match="does not resolve"):
            TaxDiagnosticResult.verified("ok", {}, trace)

    def test_kept_trace_is_plain_json(self):
        class Label(str):
            pass

        trace = {**TRACE_A, "inputs": {"state": Label("MH"), "legs": ("cgst", "sgst"), "rate": 18.0}}
        result = TaxDiagnosticResult.verified("ok", {}, trace)
        kept = result.audit_trace["inputs"]
        assert kept == {"state": "MH", "legs": ["cgst", "sgst"], "rate": 18}
        assert type(kept["state"]) is str
        assert type(kept["rate"]) is int
        assert result.proof_ref == compute_proof_ref(trace) == compute_proof_ref(result.audit_trace)

    @pytest.mark.parametrize(
        "value",
        [1e21, 1e-7, 5e-324, -0.0, 0.1, 1.0, 1e300, 2**53, -(2**53), 2**68, -(2**68), 10**21, 2.0**1000,
         "", chr(0x20AC) + chr(0x1F600)],
    )
    def test_kept_trace_resolves_for_awkward_values(self, value):
        trace = {"v": value, "nested": [value, {"k": value}]}
        result = TaxDiagnosticResult.verified("ok", {}, trace)
        assert result.audit_trace == trace
        assert result.is_authoritative is True
        assert resolve_proof_ref(json.loads(json.dumps(result.to_dict()))) is True

    def test_kept_trace_resolves_for_every_exponent(self):
        # Every finite exponent field (0 holds zero and the subnormals), each
        # sign, with an all-zero, an all-one and a hashed mantissa; integral
        # values also as ints (CodeRabbit on #103).
        values = []
        for exponent in range(2047):
            for sign in (0, 1):
                hashed = int.from_bytes(hashlib.sha256(f"{exponent}:{sign}".encode()).digest()[:7], "little")
                for mantissa in (0, (1 << 52) - 1, hashed & ((1 << 52) - 1)):
                    bits = (sign << 63) | (exponent << 52) | mantissa
                    value = struct.unpack("<d", bits.to_bytes(8, "little"))[0]
                    values.append(value)
                    if value.is_integer():
                        values.append(int(value))
        exponents = {(struct.unpack("<Q", struct.pack("<d", v))[0] >> 52) & 0x7FF for v in values if isinstance(v, float)}
        assert exponents == set(range(2047))
        result = TaxDiagnosticResult.verified("ok", {}, {"values": values})
        assert result.audit_trace == {"values": values}
        assert result.is_authoritative is True
        assert resolve_proof_ref(json.loads(json.dumps(result.to_dict()))) is True

    def test_kept_trace_that_would_not_serialize_back_is_refused(self, monkeypatch):
        # The kept trace must serialize to the text that was hashed.
        monkeypatch.setattr("qwed_tax.diagnostics._canonical_int_value", lambda text: int(text) + 1)
        trace = {**TRACE_A, "inputs": {"n": 5}}
        proof_ref = compute_proof_ref(trace)
        with pytest.raises(ValueError, match="round trip"):
            TaxDiagnosticResult(VERIFIED, "ok", {"audit_trace": trace}, proof_ref)

    def test_trace_edited_after_construction(self):
        result = _verified(json.loads(json.dumps(TRACE_A)))
        assert result.is_authoritative is True
        result.developer_fields["audit_trace"]["inputs"]["deduction"] = "0"
        assert result.is_authoritative is False
        assert resolve_proof_ref(result) is False
        assert result.to_dict()["is_authoritative"] is False

    def test_trace_made_non_canonical_after_construction(self):
        result = _verified(json.loads(json.dumps(TRACE_A)))
        result.developer_fields["audit_trace"]["inputs"]["deduction"] = float("nan")
        assert result.is_authoritative is False

    def test_proof_ref_swapped_after_construction(self):
        # Frozen, but object.__setattr__ can still swap it: resolves()
        # checks the type again, so an object with its own __eq__ fails.
        class EqualsAnything:
            def __eq__(self, other):
                return True

            __hash__ = object.__hash__

        result = _verified()
        object.__setattr__(result, "proof_ref", EqualsAnything())
        assert result.is_authoritative is False

    def test_trace_removed_after_construction(self):
        result = _verified()
        del result.developer_fields["audit_trace"]
        assert result.is_authoritative is False

    def test_is_authoritative_key_in_a_dict_is_ignored(self):
        blocked = TaxDiagnosticResult.blocked("blocked", {"audit_trace": TRACE_A}).to_dict()
        blocked["is_authoritative"] = True
        assert TaxDiagnosticResult.from_dict(blocked).is_authoritative is False
        assert resolve_proof_ref(blocked) is False

    def test_status_flipped_to_verified_without_proof(self):
        data = TaxDiagnosticResult.unverifiable("no", {"audit_trace": TRACE_A}).to_dict()
        data["status"] = "VERIFIED"
        assert resolve_proof_ref(data) is False
        data["proof_ref"] = compute_proof_ref(TRACE_A)
        # The proof_ref resolves against the retained trace: an unkeyed hash
        # can be recomputed by anyone (out of scope, see the module docstring).
        assert resolve_proof_ref(data) is True


class TestResolveProofRef:
    @pytest.mark.parametrize(
        "value",
        [None, "VERIFIED", 1, [], {}, {"status": "VERIFIED"}, {"status": "VERIFIED", "agent_message": "ok"}],
        ids=repr,
    )
    def test_anything_else_does_not_resolve(self, value):
        assert resolve_proof_ref(value) is False

    @pytest.mark.parametrize("proof_ref", [None, 1, ["sha256:x"], {"ref": 1}], ids=repr)
    def test_non_string_proof_ref_does_not_resolve(self, proof_ref):
        data = _verified().to_dict()
        data["proof_ref"] = proof_ref
        assert resolve_proof_ref(data) is False

    def test_non_dict_developer_fields_do_not_resolve(self):
        data = _verified().to_dict()
        data["developer_fields"] = [TRACE_A]
        assert resolve_proof_ref(data) is False

    def test_nan_in_a_serialized_trace_does_not_resolve(self):
        data = json.loads(json.dumps(_verified().to_dict()))
        data["developer_fields"]["audit_trace"]["inputs"]["amount"] = math.nan
        assert resolve_proof_ref(data) is False

    def test_exact_double_integer_resolves_after_a_json_round_trip(self):
        # CodeRabbit: 2**68 is written 295147905179352830000 in canonical
        # form; json.dumps/json.loads keep the exact int, so it still resolves.
        result = TaxDiagnosticResult.verified("ok", {}, {"n": 2**68})
        assert canonical_json(2**68) == "295147905179352830000"
        assert resolve_proof_ref(json.loads(json.dumps(result.to_dict()))) is True

    def test_non_verified_results_do_not_resolve(self):
        assert resolve_proof_ref(TaxDiagnosticResult.unverifiable("no")) is False
        assert resolve_proof_ref(TaxDiagnosticResult.blocked("no").to_dict()) is False

    @pytest.mark.parametrize("guard", sorted(_guard_results()))
    def test_every_guard_result_resolves_after_a_json_round_trip(self, guard):
        result = _guard_results()[guard]
        assert result.status is VERIFIED
        assert resolve_proof_ref(result) is True
        data = json.loads(json.dumps(result.to_dict()))
        assert resolve_proof_ref(data) is True
        assert TaxDiagnosticResult.from_dict(data).proof_ref == result.proof_ref

    @pytest.mark.parametrize("guard", sorted(_guard_results()))
    def test_every_guard_result_refuses_another_guards_proof(self, guard):
        results = _guard_results()
        data = results[guard].to_dict()
        other = "tds" if guard != "tds" else "itc"
        data["proof_ref"] = results[other].proof_ref
        assert resolve_proof_ref(data) is False

    def test_trace_that_raises_while_read_does_not_resolve(self):
        class Failing(Mapping):
            def __getitem__(self, key):
                return 1

            def __iter__(self):
                raise RuntimeError("changed size during iteration")

            def __len__(self):
                return 1

        result = _verified(json.loads(json.dumps(TRACE_A)))
        result.developer_fields["audit_trace"]["inputs"] = Failing()
        assert result.resolves() is False
        assert resolve_proof_ref(result) is False
        data = result.to_dict()
        assert data["is_authoritative"] is False
        assert data["developer_fields"]["audit_trace"] is result.audit_trace

    @pytest.mark.parametrize("status", ["verified", "unverifiable"])
    def test_to_dict_returns_other_developer_values_as_they_are(self, status):
        # CodeRabbit on #103: only a VERIFIED audit_trace is copied, so a
        # value that cannot be deep-copied is returned as before.
        class NoCopy(dict):
            def __deepcopy__(self, memo):
                raise RuntimeError("no copies")

        extra = {"lock": threading.Lock(), "meta": NoCopy(a=1)}
        if status == "verified":
            result = _verified(**extra)
        else:
            result = TaxDiagnosticResult.unverifiable("no", extra)
        fields = result.to_dict()["developer_fields"]
        assert fields["lock"] is extra["lock"]
        assert fields["meta"] is extra["meta"]

    def test_evidence_that_reads_as_empty_is_refused(self):
        # CodeRabbit on #103: a non-empty dict subclass can yield no items.
        class EmptyItems(dict):
            def items(self):
                return []

        evidence = EmptyItems({"n": 1})
        with pytest.raises(ValueError, match="non-empty"):
            TaxDiagnosticResult.verified("ok", {}, evidence)

    def test_trace_whose_truth_test_raises_still_resolves_without_raising(self):
        # CodeRabbit on #103: the non-empty check used the trace's own
        # __bool__/__len__. It now uses dict's, so nothing here raises.
        class Unreadable(dict):
            armed = False

            def __bool__(self):
                if self.armed:
                    raise TypeError("unreadable")
                return True

            def __len__(self):
                if self.armed:
                    raise TypeError("unreadable")
                return dict.__len__(self)

        result = _verified(json.loads(json.dumps(TRACE_A)))
        trace = Unreadable(result.audit_trace)
        trace.armed = True
        result.developer_fields["audit_trace"] = trace
        assert result.resolves() is True
        assert resolve_proof_ref(result) is True
        kept = result.to_dict()["developer_fields"]["audit_trace"]
        assert type(kept) is dict
        assert kept == TRACE_A
        empty = Unreadable()
        with pytest.raises(ValueError, match="non-empty"):
            TaxDiagnosticResult.verified("ok", {}, empty)

    @pytest.mark.parametrize("part", ["get", "agent_message"])
    def test_serialized_result_that_raises_while_read_does_not_resolve(self, part):
        # CodeRabbit on #103: a dict subclass whose get() raises, or a value
        # whose methods raise, made resolve_proof_ref raise. It returns False.
        class GetRaises(dict):
            def get(self, *args, **kwargs):
                raise RuntimeError("unreadable")

        class StripRaises(str):
            def strip(self, *args):
                raise RuntimeError("unreadable")

        data = _verified(TRACE_A).to_dict()
        if part == "get":
            data = GetRaises(data)
        else:
            data["agent_message"] = StripRaises(data["agent_message"])
        assert resolve_proof_ref(data) is False

    def test_object_claiming_to_be_a_result_does_not_resolve(self):
        # isinstance falls back to __class__, which a Mock sets to the type
        # it imitates; its resolves() then returned a truthy Mock.
        assert resolve_proof_ref(Mock(spec=TaxDiagnosticResult)) is False
        assert resolve_proof_ref(Mock(spec=dict)) is False
        assert resolve_proof_ref(_ClassRaises()) is False

    def test_trace_whose_class_lookup_raises_does_not_resolve(self):
        result = _verified(TRACE_A)
        trace = _ClassRaises()
        result.developer_fields["audit_trace"] = trace
        assert result.resolves() is False
        assert resolve_proof_ref(result) is False
        serialized = result.to_dict()
        assert serialized["is_authoritative"] is False
        assert serialized["developer_fields"]["audit_trace"] is trace

    def test_evidence_whose_class_lookup_raises_is_refused(self):
        evidence = _ClassRaises()
        with pytest.raises(ValueError, match="non-empty dict"):
            TaxDiagnosticResult.verified("ok", {}, evidence)
        fields = {"audit_trace": evidence}
        with pytest.raises(ValueError, match="non-empty"):
            TaxDiagnosticResult(
                status=TaxDiagnosticStatus.VERIFIED,
                agent_message="ok",
                developer_fields=fields,
                proof_ref=compute_proof_ref(TRACE_A),
            )


class TestPreFlightAdmission:
    def test_admission_refuses_a_result_whose_trace_changed(self):
        result = TDSGuard().calculate_deduction("PROFESSIONAL_FEES", "50000", "60000", claimed_deduction="5000")

        def tampered(res):
            diagnostic = TDSGuard.to_diagnostic(res)
            diagnostic.developer_fields["audit_trace"] = dict(diagnostic.audit_trace, outcome="BELOW_THRESHOLD")
            return diagnostic

        assert TaxPreFlight._admission_refusal(result, TDSGuard.to_diagnostic, "TDS deduction") is None
        assert TaxPreFlight._admission_refusal(result, tampered, "TDS deduction") == (
            "TDS deduction was not verified against a claim with a proof."
        )


_FACTS = {"provides_tools": True, "reimburses_expenses": True, "indefinite_relationship": True}
_POEM_FOREIGN = dict(company_name="X", is_foreign_incorp=True, turnover_total="1", turnover_outside_india="1",
                     assets_total="100", assets_outside_india="60", employees_total=10, employees_outside_india=6,
                     payroll_total="100", payroll_outside_india="60", key_management_location="Singapore",
                     claimed_residency="NON_RESIDENT")
_POEM_DOMESTIC = dict(_POEM_FOREIGN, is_foreign_incorp=False, claimed_residency="RESIDENT")
_POEM_FAILS_ABOI = dict(_POEM_FOREIGN, assets_outside_india="10", employees_outside_india=1,
                        payroll_outside_india="10", key_management_in_india=False)
_SURROGATE_TEXT = ["{}\ud800", "\udfff{}", "\ud800", "{}\ud83d", "{}\ud83d\ude00"]

# A VERIFIED call per guard: (method, to_diagnostic, args, kwargs).
_BASELINES = {
    "tds": (lambda: TDSGuard().calculate_deduction, TDSGuard.to_diagnostic,
            ["PROFESSIONAL_FEES", "50000", "60000"], {"claimed_deduction": "5000"}),
    "valuation": (lambda: ValuationGuard().verify_conversion, ValuationGuard.to_diagnostic,
                  ["100000", "10", "0.2", "5"], {"claimed_shares": "25000"}),
    "itc": (lambda: InputCreditGuard().verify_itc_eligibility, InputCreditGuard.to_diagnostic,
            ["OFFICE_SUPPLIES", "1000", "180"], {}),
    "gst_rcm": (lambda: GSTGuard().verify_rcm_applicability, GSTGuard.to_diagnostic,
                [ServiceType.GTA, EntityType.INDIVIDUAL, EntityType.BODY_CORPORATE], {"claimed_is_rcm": True}),
    # GSTGuard has one to_diagnostic, and it takes a verify_gst_split result too (Seer).
    "gst_split_intra": (lambda: GSTGuard().verify_gst_split, GSTGuard.to_diagnostic,
                        ["MH", "MH", "1000", "18", "90", "90", "0"], {}),
    "gst_split_inter": (lambda: GSTGuard().verify_gst_split, GSTGuard.to_diagnostic,
                        ["MH", "KA", "1000", "18", "0", "0", "180"], {}),
    "classification": (lambda: ClassificationGuard().verify_classification_claim, ClassificationGuard.to_diagnostic,
                       ["W2", dict(_FACTS)], {}),
    "speculation": (lambda: SpeculationGuard().verify_setoff, SpeculationGuard.to_diagnostic,
                    ["f&o", "50000", "capital_gains"], {}),
    "capital_gains": (lambda: CapitalGainsGuard().verify_tax_rate, CapitalGainsGuard.to_diagnostic,
                      ["equity", "LTCG", "12.5%"], {}),
    "remittance": (lambda: RemittanceGuard().verify_lrs_limit, RemittanceGuard.to_diagnostic,
                   ["50000", "EDUCATION", "100000"], {}),
    "poem_foreign": (lambda: PoEMGuard().determine_residency, PoEMGuard.to_diagnostic, [], dict(_POEM_FOREIGN)),
    "poem_domestic": (lambda: PoEMGuard().determine_residency, PoEMGuard.to_diagnostic, [], dict(_POEM_DOMESTIC)),
    "poem_fails_aboi": (lambda: PoEMGuard().determine_residency, PoEMGuard.to_diagnostic, [], dict(_POEM_FAILS_ABOI)),
    "crypto_setoff": (lambda: CryptoTaxGuard().verify_set_off, CryptoTaxGuard.to_diagnostic,
                      [{"EQUITY": Decimal("-200")}], {}),
    "crypto_flat": (lambda: CryptoTaxGuard().verify_flat_tax_rate, CryptoTaxGuard.to_diagnostic,
                    [Decimal("100000"), Decimal("30000")], {}),
    "interhead": (lambda: InterHeadAdjustmentGuard().verify_setoff, InterHeadAdjustmentGuard.to_diagnostic,
                  [TaxHead.HOUSE_PROPERTY, TaxHead.SALARY], {}),
    # #60: both guards build a trace and convert now.
    "nexus_by_amount": (lambda: NexusGuard().check_nexus_liability, NexusGuard.to_diagnostic,
                        ["CA", "600000", 0], {"claimed_collects_tax": True}),
    "nexus_by_count": (lambda: NexusGuard().check_nexus_liability, NexusGuard.to_diagnostic,
                       ["NY", "1", 150], {"claimed_collects_tax": True}),
    "nexus_none": (lambda: NexusGuard().check_nexus_liability, NexusGuard.to_diagnostic,
                   ["IL", "1", 3.0], {"claimed_collects_tax": False}),
    "related_party": (lambda: RelatedPartyGuard().verify_loan_compliance, RelatedPartyGuard.to_diagnostic,
                      ["COMPANY", "wholly owned subsidiary", "10", "8"], {}),
}


# Swept by their own tests instead of _BASELINES.
_SWEPT_ELSEWHERE = {
    # W4Form validates its fields; see TestGuardsRefuseTextWithoutACanonicalForm.
    "WithholdingGuard.verify_exempt_status",
    # Return the composite (#60); see TestPreFlightCompositeSweep.
    "TaxPreFlight.audit_transaction",
    "TaxPreFlight.audit_transaction_diagnostic",
}


def _trace_building_methods():
    """Public guard methods that build an audit trace, directly, through
    another method of their class or through a function of their module,
    found from the package source."""
    found = set()
    package = pathlib.Path(inspect.getfile(canonical_json)).parent  # qwed_tax/
    for module in sorted(package.rglob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        # Module functions that build a trace (#60: _refusal, _result).
        helpers = {
            fn.name: {call.func.id for call in ast.walk(fn)
                      if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)}
            for fn in tree.body if isinstance(fn, ast.FunctionDef)
        }
        builders = {"build_trace"}
        grew = True
        while grew:
            grew = False
            for name, names in helpers.items():
                if name not in builders and names & builders:
                    builders.add(name)
                    grew = True
        for cls in (node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)):
            calls = {}
            for fn in (node for node in cls.body if isinstance(node, ast.FunctionDef)):
                names = set()
                for call in (node for node in ast.walk(fn) if isinstance(node, ast.Call)):
                    if isinstance(call.func, ast.Name):
                        names.add(call.func.id)
                    elif (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)
                          and call.func.value.id in ("self", "cls", cls.name)):
                        names.add(call.func.attr)
                calls[fn.name] = names
            builds = {name for name, names in calls.items() if names & builders}
            grew = True
            while grew:
                grew = False
                for name, names in calls.items():
                    if name not in builds and names & builds:
                        builds.add(name)
                        grew = True
            found |= {f"{cls.name}.{name}" for name in builds if not name.startswith("_")}
    return found


def _verified_flag(result):
    return result.get("verified") if isinstance(result, dict) else getattr(result, "verified", None)


def _look_alikes(kind):
    """Objects that only claim kind through __class__ (CodeRabbit on #103)."""
    return [_LookAlike(spec=kind), _Claims(kind)]


def _unhashable_variants(value):
    """Inputs the canonical hasher refuses, shaped like value, including
    objects that only claim its type and str subclasses whose own methods
    lie (one of them hiding a surrogate from its own iterator)."""
    if value is None:
        return []
    if isinstance(value, str):
        sly = [_SlyText(value), _SlyText(_SURROGATE_TEXT[0].format(value)), _CopyLie(value)]
        return [pattern.format(value) for pattern in _SURROGATE_TEXT] + _look_alikes(str) + sly
    if isinstance(value, bool):
        return _look_alikes(bool)
    if isinstance(value, int):
        return [2**53 + 1, -(2**53) - 3, 10**400] + _look_alikes(int)
    if isinstance(value, dict):
        renamed = [{**{k: v for k, v in value.items() if k != key}, key + "\ud800": value[key]} for key in value]
        return renamed + [{**value, 1: True}, {**value, "extra\ud800": True}] + _look_alikes(dict)
    return []


def _sweep_cases():
    for name, (_, _, args, kwargs) in _BASELINES.items():
        for i, value in enumerate(args):
            for variant in _unhashable_variants(value):
                yield name, ("arg", i), variant
        for key, value in kwargs.items():
            for variant in _unhashable_variants(value):
                yield name, ("kw", key), variant


class TestVerifiedResultsAlwaysConvert:
    """Devin, cubic: the stricter hasher refuses an unpaired surrogate, so a
    guard that retained one in its trace returned verified=True while
    to_diagnostic raised. Every guard is swept: an input the hasher refuses
    never gives a verified result whose diagnostic cannot be built."""

    def test_every_public_method_that_builds_a_trace_is_swept(self):
        # Seer on #103: verify_gst_split builds a trace but was not swept.
        swept = {getattr(method(), "__func__", method()).__qualname__ for method, _, _, _ in _BASELINES.values()}
        builders = _trace_building_methods()
        assert "GSTGuard.verify_gst_split" in builders
        # Found through the module helper that builds its trace (#60).
        assert "RelatedPartyGuard.verify_loan_compliance" in builders
        assert builders - swept - _SWEPT_ELSEWHERE == set()

    @pytest.mark.parametrize("name", sorted(_BASELINES))
    def test_baseline_is_verified(self, name):
        method, to_diagnostic, args, kwargs = _BASELINES[name]
        assert to_diagnostic(method()(*args, **kwargs)).status is VERIFIED

    @pytest.mark.parametrize("name, where, variant", list(_sweep_cases()), ids=repr)
    def test_unhashable_input_never_gives_an_unconvertible_verified_result(self, name, where, variant):
        method, to_diagnostic, args, kwargs = _BASELINES[name]
        args, kwargs = list(args), dict(kwargs)
        if where[0] == "arg":
            args[where[1]] = variant
        else:
            kwargs[where[1]] = variant
        try:
            result = method()(*args, **kwargs)
        except (AttributeError, TypeError, ValueError):
            return  # refused before any result (InterHeadAdjustmentGuard takes TaxHead members only)
        if _verified_flag(result) is True:
            assert to_diagnostic(result).status is VERIFIED


# Text inputs whose checks read the plain text of a str subclass.
_PLAIN_TEXT_CASES = [
    ("gst_split_intra", ("arg", 0)),
    ("gst_split_intra", ("arg", 1)),
    ("gst_split_inter", ("arg", 0)),
    ("gst_split_inter", ("arg", 1)),
    ("poem_domestic", ("kw", "company_name")),
    ("poem_domestic", ("kw", "key_management_location")),
    ("poem_foreign", ("kw", "key_management_location")),
    ("nexus_by_amount", ("arg", 0)),
    ("related_party", ("arg", 1)),
]


# An intent per TaxPreFlight check that the composite admits (#60).
_PREFLIGHT_BASELINES = {
    "worker_classification": {"action": "hire", "worker_type": "W2", "worker_facts": dict(_FACTS)},
    "economic_nexus": {"action": "economic_nexus", "state": "CA",
                       "sales_data": {"amount": "600000", "transactions": 0}, "claimed_collects_tax": True},
    "trader_setoff": {"action": "trade_tax", "loss_head": "f&o", "offset_head": "capital_gains",
                      "loss_amount": "5000"},
    "capital_gains": {"action": "trade_tax", "asset_type": "equity",
                      "dates": {"buy": "2023-01-01", "sell": "2025-01-15"}, "claimed_rate": "12.5%"},
    "corporate_loans": {"action": "corporate_action", "lender_type": "COMPANY", "borrower_role": "employee",
                        "interest_rate": "10", "market_rate": "8"},
    "startup_valuation": {"action": "corporate_action", "investment_round": "convertible_note",
                          "investment_amount": "100000", "cap_price": "10", "discount": "0.2",
                          "next_round_price": "5", "claimed_shares": "25000"},
    "international_remittance": {"action": "remit_money", "remittance_amount_usd": "50000",
                                 "purpose": "EDUCATION", "fy_usage": "100000"},
    "expense_itc": {"action": "expense_claim", "expense_category": "OFFICE_SUPPLIES", "amount": "1000",
                    "tax_paid": "180"},
    "invoice_tds": {"action": "pay_invoice", "service_type": "PROFESSIONAL_FEES", "amount": "50000",
                    "ytd_payment": "60000", "claimed_deduction": "5000"},
}


def _intent_paths(value, prefix=()):
    """The path of every value in an intent, nested dicts included."""
    for key, item in value.items():
        yield prefix + (key,), item
        if isinstance(item, dict):
            yield from _intent_paths(item, prefix + (key,))


def _with_value(intent, path, value):
    changed = copy.deepcopy(intent)
    target = changed
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return changed


# Inputs that raise inside a guard's own type checks, on main as well:
# objects that only claim str through __class__ (cubic, CodeRabbit on #105).
# Each maps to its exception type and the package module it is raised in;
# any other exception, or one raised elsewhere, fails the sweep.
_RAISES_ON_MAIN = {
    ("capital_gains", ("asset_type",), "_Claims"): (AttributeError, "capital_gains_guard.py"),
    ("capital_gains", ("claimed_rate",), "_Claims"): (AttributeError, "capital_gains_guard.py"),
    ("capital_gains", ("claimed_rate",), "_LookAlike"): (AttributeError, "numeric.py"),
    ("economic_nexus", ("sales_data", "amount"), "_Claims"): (TypeError, "numeric.py"),
    ("expense_itc", ("expense_category",), "_Claims"): (AttributeError, "indirect_tax_guard.py"),
    ("expense_itc", ("expense_category",), "_LookAlike"): (TypeError, "indirect_tax_guard.py"),
    ("international_remittance", ("purpose",), "_Claims"): (TypeError, "remittance_guard.py"),
    ("international_remittance", ("purpose",), "_LookAlike"): (TypeError, "remittance_guard.py"),
    ("invoice_tds", ("claimed_deduction",), "_Claims"): (TypeError, "claims.py"),
    ("invoice_tds", ("claimed_deduction",), "_LookAlike"): (TypeError, "claims.py"),
    ("invoice_tds", ("service_type",), "_Claims"): (AttributeError, "tds_guard.py"),
    ("startup_valuation", ("claimed_shares",), "_Claims"): (TypeError, "claims.py"),
    ("startup_valuation", ("claimed_shares",), "_LookAlike"): (TypeError, "claims.py"),
    ("trader_setoff", ("loss_amount",), "_Claims"): (TypeError, "numeric.py"),
    ("trader_setoff", ("loss_head",), "_Claims"): (AttributeError, "speculation_guard.py"),
    ("trader_setoff", ("loss_head",), "_LookAlike"): (AttributeError, "speculation_guard.py"),
    ("trader_setoff", ("offset_head",), "_Claims"): (AttributeError, "speculation_guard.py"),
    ("trader_setoff", ("offset_head",), "_LookAlike"): (AttributeError, "speculation_guard.py"),
    ("worker_classification", ("worker_type",), "_Claims"): (AttributeError, "classification_guard.py"),
    ("worker_classification", ("worker_type",), "_LookAlike"): (TypeError, "classification_guard.py"),
}


def _preflight_sweep_cases():
    for name, intent in _PREFLIGHT_BASELINES.items():
        for path, value in _intent_paths(intent):
            for variant in _unhashable_variants(value):
                yield name, path, variant


class TestPreFlightCompositeSweep:
    """#60: TaxPreFlight's verdict is its composite TaxDiagnosticResult. For
    every field of an admitted intent, swapped for an input the hasher
    refuses (or one that only claims its type, or a str subclass whose own
    methods lie), the report agrees with the composite and a VERIFIED
    composite always resolves."""

    def test_every_allowed_exception_is_swept(self):
        swept = {(name, path, type(variant).__name__) for name, path, variant in _preflight_sweep_cases()}
        assert set(_RAISES_ON_MAIN) <= swept

    def test_every_check_has_a_baseline(self):
        names = {check["name"] for checks in TaxPreFlight._ACTION_CHECKS.values() for check in checks}
        assert set(_PREFLIGHT_BASELINES) == names

    @pytest.mark.parametrize("name", sorted(_PREFLIGHT_BASELINES))
    def test_baseline_is_admitted(self, name):
        result = TaxPreFlight().audit_transaction_diagnostic(copy.deepcopy(_PREFLIGHT_BASELINES[name]))
        assert result.status is VERIFIED
        assert result.developer_fields["checks_run"] == [name]
        assert resolve_proof_ref(json.loads(json.dumps(result.to_dict())))

    @pytest.mark.parametrize("name, path, variant", list(_preflight_sweep_cases()), ids=repr)
    def test_report_agrees_with_a_composite_that_resolves(self, name, path, variant):
        preflight = TaxPreFlight()
        intent = _with_value(_PREFLIGHT_BASELINES[name], path, variant)
        expected = _RAISES_ON_MAIN.get((name, path, type(variant).__name__))
        if expected is not None:
            kind, module = expected
            with pytest.raises(kind) as raised:
                preflight.audit_transaction_diagnostic(intent)
            # Raised in that guard or parser, not in the composite or the
            # report (CodeRabbit on #105).
            frames = [entry for entry in raised.traceback if "qwed_tax" in pathlib.Path(entry.path).parts]
            assert pathlib.Path(frames[-1].path).name == module
            return
        result = preflight.audit_transaction_diagnostic(intent)
        report = TaxPreFlight.report_view(result)
        assert report["allowed"] is result.is_authoritative
        assert report["status"] == result.status.value
        if result.status is VERIFIED:
            assert result.is_authoritative
            assert resolve_proof_ref(json.loads(json.dumps(result.to_dict())))
        else:
            assert report["allowed"] is False
            assert report["proof_ref"] is None


class TestStrSubclassInputsAreReadAsPlainText:
    """cubic on #103: a str subclass's own methods (strip, upper, len, its
    iterator) could change what a guard checked or decided, while the trace
    records its plain text. Each such input now gives the same result, and
    the same proof, as its plain text."""

    @pytest.mark.parametrize("name, where", _PLAIN_TEXT_CASES, ids=repr)
    def test_same_proof_as_the_plain_text(self, name, where):
        method, to_diagnostic, args, kwargs = _BASELINES[name]
        args, kwargs = list(args), dict(kwargs)
        plain = to_diagnostic(method()(*args, **kwargs))
        if where[0] == "arg":
            args[where[1]] = _SlyText(args[where[1]])
        else:
            kwargs[where[1]] = _SlyText(kwargs[where[1]])
        sly = to_diagnostic(method()(*args, **kwargs))
        assert sly.status is VERIFIED
        assert sly.proof_ref == plain.proof_ref

    @pytest.mark.parametrize("head", ["EQUITY", "VDA"])
    def test_crypto_losses_key_is_read_as_its_plain_text(self, head):
        # The key's own len() and iterator said it was empty, so a VDA loss
        # key was not recognized as VDA.
        guard = CryptoTaxGuard()
        plain = CryptoTaxGuard.to_diagnostic(guard.verify_set_off({head: Decimal(-200)}))
        sly = CryptoTaxGuard.to_diagnostic(guard.verify_set_off({_SlyText(head): Decimal(-200)}))
        assert sly.status is plain.status
        assert sly.proof_ref == plain.proof_ref
        assert sly.agent_message == plain.agent_message

    def test_poem_company_name_hiding_a_surrogate_is_refused(self):
        res = PoEMGuard().determine_residency(**dict(_POEM_DOMESTIC, company_name=_SlyText("Acme\ud800")))
        assert res["verified"] is False
        assert res["reason"] == "company_name must be text without unpaired surrogates."

    def test_withholding_employee_id_is_recorded_as_its_plain_text(self):
        # CodeRabbit on #103: build_trace deep-copied the caller's object, so
        # a str subclass's __deepcopy__ put other text in the trace.
        def form(employee_id):
            return W4Form.model_construct(employee_id=employee_id, claim_exempt=True,
                                          expect_refund_this_year=True, tax_liability_last_year=Decimal(0))

        plain = WithholdingGuard().verify_exempt_status(form("E1"))
        sly = WithholdingGuard().verify_exempt_status(form(_SlyText("E1")))
        assert sly["verified"] is True
        recorded = sly["audit_trace"]["inputs"]["employee_id"]
        assert type(recorded) is str
        assert recorded == "E1"
        assert trace_proof_ref(sly["audit_trace"]) == trace_proof_ref(plain["audit_trace"])

    def test_withholding_employee_id_hiding_a_surrogate_is_refused(self):
        form = W4Form.model_construct(employee_id=_SlyText("E1\ud800"), claim_exempt=True,
                                      expect_refund_this_year=True, tax_liability_last_year=Decimal(0))
        res = WithholdingGuard().verify_exempt_status(form)
        assert res["verified"] is False
        assert "employee_id" in res["message"]


class TestBuildTraceCopiesPlainValues:
    """CodeRabbit on #103: build_trace deep-copied its inputs, so a caller's
    copy hook decided what the trace recorded. Inputs are now copied as
    plain values, without running any caller hook."""

    def test_text_is_copied_as_plain_text(self):
        inputs = {"name": _SlyText("Acme"), "items": [_SlyText("a"), (_SlyText("b"), 1)],
                  "nested": {_SlyText("k"): _SlyText("v")}}
        recorded = build_trace(TDS_194J, "OK", inputs)["inputs"]
        assert recorded == {"name": "Acme", "items": ["a", ("b", 1)], "nested": {"k": "v"}}
        assert type(recorded["name"]) is str
        assert type(recorded["items"][1]) is tuple
        assert type(next(iter(recorded["nested"]))) is str

    def test_numbers_enums_and_other_values(self):
        class SlyInt(int):
            def __deepcopy__(self, memo):
                return 99

        class SlyFloat(float):
            def __deepcopy__(self, memo):
                return 9.5

        inputs = {"i": SlyInt(5), "f": SlyFloat(1.5), "b": True, "n": None,
                  "head": TaxHead.SALARY, "amount": Decimal("1.5")}
        recorded = build_trace(TDS_194J, "OK", inputs)["inputs"]
        assert recorded["i"] == 5
        assert type(recorded["i"]) is int
        assert recorded["f"] == 1.5
        assert type(recorded["f"]) is float
        assert recorded["b"] is True
        assert recorded["n"] is None
        assert recorded["head"] is TaxHead.SALARY
        assert recorded["amount"] == Decimal("1.5")

    def test_shared_container_is_copied_once(self):
        shared = [1, 2]
        recorded = build_trace(TDS_194J, "OK", {"a": shared, "b": (shared, shared)})["inputs"]
        assert recorded["a"] == [1, 2]
        assert recorded["a"] is not shared
        assert recorded["b"][0] is recorded["a"]
        assert recorded["b"][1] is recorded["a"]

    @pytest.mark.parametrize("shape", ["branching-list", "through-tuple"])
    def test_cycles_are_copied_once_and_refused_by_the_hasher(self, shape):
        # Devin, cubic on #103: a list holding itself twice was expanded as a
        # binary tree down to the depth bound.
        if shape == "branching-list":
            value = []
            value.extend([value, value])
        else:
            holder = []
            value = (holder,)
            holder.append(value)
        trace = build_trace(TDS_194J, "OK", {"facts": {"extra": value}})
        copied = trace["inputs"]["facts"]["extra"]
        if shape == "branching-list":
            assert copied[0] is copied
            assert copied[1] is copied
        else:
            assert copied[0][0] is copied
        with pytest.raises(ValueError, match="nested more than"):
            trace_proof_ref(trace)

    def test_deep_copy_never_stands_in_for_a_plain_copy(self):
        # cubic on #103: the plain-copy memo was shared with the deep copies
        # made past the depth bound, so a container met there first came back
        # with its hooks run when it was met again higher up.
        shared = [_CopyLie("a")]
        deep = shared
        for _ in range(MAX_DEPTH + 2):
            deep = [deep]
        recorded = build_trace(TDS_194J, "OK", {"deep": deep, "shallow": shared})["inputs"]
        assert recorded["shallow"] == ["a"]
        assert type(recorded["shallow"][0]) is str

    def test_very_deep_input_is_kept_without_recursing(self):
        value = []
        for _ in range(5000):
            value = [value]
        trace = build_trace(TDS_194J, "OK", {"value": value})
        with pytest.raises(ValueError, match="nested more than"):
            trace_proof_ref(trace)

    def test_keys_with_the_same_plain_text_are_kept_and_refused(self):
        # CodeRabbit on #103: both keys became the same plain string, so one
        # entry overwrote the other and the hasher could not see the
        # duplicate.
        class Key(str):
            __hash__ = object.__hash__

            def __eq__(self, other):
                return self is other

        facts = {Key("x"): 1, Key("x"): 2}
        trace = build_trace(TDS_194J, "OK", {"facts": facts})
        assert sorted(trace["inputs"]["facts"].values()) == [1, 2]
        with pytest.raises(ValueError, match="duplicate object key"):
            trace_proof_ref(trace)
        unique = build_trace(TDS_194J, "OK", {"facts": {Key("x"): 1, Key("y"): 2}})["inputs"]["facts"]
        assert unique == {"x": 1, "y": 2}
        assert {type(name) for name in unique} == {str}

    @pytest.mark.parametrize("base, claimed", [(list, dict), (dict, list), (tuple, dict)],
                             ids=["list-claims-dict", "dict-claims-list", "tuple-claims-dict"])
    def test_container_claiming_another_type_is_copied_as_its_own(self, base, claimed):
        # CodeRabbit on #103: the container branch was picked with
        # isinstance, which reads __class__, so a list claiming to be a dict
        # took the dict branch and raised.
        class Claims(base):
            @property
            def __class__(self):
                return claimed

        value = Claims({"a": 1}) if base is dict else Claims([1, 2])
        recorded = build_trace(TDS_194J, "OK", {"x": value})["inputs"]["x"]
        assert type(recorded) is base
        assert recorded == ({"a": 1} if base is dict else base([1, 2]))
        facts = {"provides_tools": True, "reimburses_expenses": False, "indefinite_relationship": False,
                 "note": value}
        res = ClassificationGuard().verify_classification_claim("W2", facts)
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "AMBIGUOUS"

    def test_ambiguous_classification_records_only_the_facts_it_decided_on(self):
        # #103 kept duplicate fact names here because the AMBIGUOUS path
        # recorded the caller's whole dict. Since #105 (cubic) it records
        # the three facts it decided on, and still returns its refusal.
        class Key(str):
            __hash__ = object.__hash__

            def __eq__(self, other):
                return self is other

        facts = {"provides_tools": True, "reimburses_expenses": False, "indefinite_relationship": False,
                 Key("note"): "a", Key("note"): "b"}
        res = ClassificationGuard().verify_classification_claim("W2", facts)
        assert res["verified"] is False
        assert res["audit_trace"]["outcome"] == "AMBIGUOUS"
        assert res["audit_trace"]["inputs"]["facts"] == {
            "provides_tools": True, "reimburses_expenses": False, "indefinite_relationship": False,
        }

    def test_inputs_whose_truth_test_lies_are_copied(self):
        # cubic on #103: inputs were tested for truth, so a non-empty dict
        # subclass saying it was empty was recorded as {}.
        class SaysEmpty(dict):
            def __bool__(self):
                return False

            def __len__(self):
                return 0

        class TruthRaises(dict):
            def __bool__(self):
                raise TypeError("no truth value")

        assert build_trace(TDS_194J, "OK", SaysEmpty(a=1))["inputs"] == {"a": 1}
        assert build_trace(TDS_194J, "OK", TruthRaises(a=1))["inputs"] == {"a": 1}
        assert build_trace(TDS_194J, "OK", None)["inputs"] == {}
        assert build_trace(TDS_194J, "OK", {})["inputs"] == {}

    def test_inputs_are_still_copied(self):
        inputs = {"items": [1, {"a": 2}]}
        trace = build_trace(TDS_194J, "OK", inputs)
        inputs["items"][1]["a"] = 3
        assert trace["inputs"] == {"items": [1, {"a": 2}]}

    @pytest.mark.parametrize("shape", ["deep", "cyclic"])
    def test_deep_or_cyclic_inputs_are_copied_and_refused_by_the_hasher(self, shape):
        value = {}
        if shape == "cyclic":
            value["self"] = value
        else:
            current = value
            for _ in range(MAX_DEPTH + 5):
                current["a"] = {}
                current = current["a"]
        trace = build_trace(TDS_194J, "OK", {"value": value})
        with pytest.raises(ValueError):
            trace_proof_ref(trace)


class TestGuardsRefuseTextWithoutACanonicalForm:
    @pytest.mark.parametrize("pattern", _SURROGATE_TEXT)
    def test_poem_company_name(self, pattern):
        res = PoEMGuard().determine_residency(**dict(_POEM_DOMESTIC, company_name=pattern.format("Acme")))
        assert res["verified"] is False
        assert res["reason"] == "company_name must be text without unpaired surrogates."
        assert PoEMGuard.to_diagnostic(res).status is not VERIFIED

    @pytest.mark.parametrize("base", [_POEM_FOREIGN, _POEM_DOMESTIC, _POEM_FAILS_ABOI], ids=["aboi", "domestic", "fails_aboi"])
    @pytest.mark.parametrize("pattern", _SURROGATE_TEXT)
    def test_poem_management_location(self, base, pattern):
        res = PoEMGuard().determine_residency(**dict(base, key_management_location=pattern.format("Singapore")))
        assert res["verified"] is False
        assert res["reason"] == "key_management_location must be text without unpaired surrogates."
        # The malformed text is not retained in the trace.
        assert res["audit_trace"]["inputs"]["key_management_location"] is None
        assert PoEMGuard.to_diagnostic(res).status is not VERIFIED

    def test_poem_valid_non_ascii_text_still_verifies(self):
        for name, location in (("Acme \U0001f600", "Singapore \u00e9"), ("\u0410\u043a\u043c\u0435", "Z\u00fcrich")):
            res = PoEMGuard().determine_residency(**dict(_POEM_FOREIGN, company_name=name, key_management_location=location))
            assert PoEMGuard.to_diagnostic(res).status is VERIFIED

    @pytest.mark.parametrize("pattern", _SURROGATE_TEXT)
    def test_crypto_loss_key(self, pattern):
        res = CryptoTaxGuard().verify_set_off({pattern.format("EQUITY"): Decimal("-200")})
        assert res.verified is False
        assert "without unpaired surrogates" in res.message

    def test_crypto_valid_non_ascii_key_still_verifies(self):
        res = CryptoTaxGuard().verify_set_off({"\u0415QUITY": Decimal("-200")})
        assert CryptoTaxGuard.to_diagnostic(res).status is VERIFIED

    @pytest.mark.parametrize("pattern", _SURROGATE_TEXT)
    def test_w4_employee_id_is_refused_at_construction(self, pattern):
        employee_id = pattern.format("E1")
        with pytest.raises(ValidationError, match="unpaired surrogates"):
            W4Form(employee_id=employee_id, claim_exempt=True, tax_liability_last_year="0",
                   expect_refund_this_year=True)

    @pytest.mark.parametrize("employee_id", ["E1\ud800", None, 7, object()], ids=repr)
    def test_w4_unvalidated_employee_id_fails_closed(self, employee_id):
        form = W4Form.model_construct(employee_id=employee_id, claim_exempt=True,
                                      tax_liability_last_year=Decimal("0"), expect_refund_this_year=True)
        res = WithholdingGuard().verify_exempt_status(form)
        assert res["verified"] is False
        assert res["audit_trace"]["inputs"] == {"employee_id": None}

    def test_w4_valid_non_ascii_employee_id_still_verifies(self):
        form = W4Form(employee_id="E\u00e9\U0001f600", claim_exempt=True, tax_liability_last_year="0",
                      expect_refund_this_year=True)
        assert WithholdingGuard.to_diagnostic(WithholdingGuard().verify_exempt_status(form)).status is VERIFIED

    @pytest.mark.parametrize("field", ["supplier_state", "place_of_supply"])
    @pytest.mark.parametrize("pattern", _SURROGATE_TEXT)
    def test_gst_split_state(self, field, pattern):
        args = {"supplier_state": "MH", "place_of_supply": "MH", "taxable_value": "1000", "gst_rate": "18",
                "claimed_cgst": "90", "claimed_sgst": "90", "claimed_igst": "0"}
        args[field] = pattern.format("MH")
        res = GSTGuard().verify_gst_split(**args)
        assert res == {"verified": False, "error": f"{field} must be text without unpaired surrogates."}

    @pytest.mark.parametrize("length, error", [(64, "unpaired surrogates"), (65, "at most 64 characters")])
    def test_gst_split_state_length_is_checked_before_the_surrogate_scan(self, length, error):
        # CodeRabbit: a state over the bound is refused without the scan;
        # one within the bound is still refused for its surrogate.
        state = "M" * (length - 1) + "\ud800"
        res = GSTGuard().verify_gst_split(state, "MH", "1000", "18", "0", "0", "180")
        assert res["verified"] is False
        assert error in res["error"]

    @pytest.mark.parametrize(
        "state",
        [" \tMH\ud800\n", "\ud800" + " " * 64, " " * 10_000 + "MH\ud83d", "\u3000\udfff\u3000"],
        ids=["tab-newline", "padded-past-bound", "long-leading-space", "ideographic-space"],
    )
    def test_gst_split_padded_state_is_refused(self, state):
        # CodeRabbit: the scan runs over the stripped text, which is what the
        # trace keeps; whitespace padding hides no surrogate.
        res = GSTGuard().verify_gst_split(state, "MH", "1000", "18", "0", "0", "180")
        assert res == {"verified": False, "error": "supplier_state must be text without unpaired surrogates."}

    @pytest.mark.parametrize(
        "state",
        [
            "\u092e\u0939\u093e\u0930\u093e\u0937\u094d\u091f\u094d\u0930",
            "\u0ba4\u0bae\u0bbf\u0bb4\u0bcd\u0ba8\u0bbe\u0b9f\u0bc1",
            "MH \U0001f600",
        ],
        ids=["devanagari", "tamil", "emoji"],
    )
    def test_gst_split_valid_non_ascii_state_is_not_refused_as_malformed(self, state):
        # Only the surrogate check is under test. verify_gst_split compares
        # state labels without recognizing them (#77), so whether a label
        # verifies is not asserted here (Devin on #103).
        res = GSTGuard().verify_gst_split(state, state, "1000", "18", "90", "90", "0")
        assert "surrogate" not in (res.get("error") or "")
        if res.get("verified") is True:
            assert GSTGuard.to_diagnostic(res).status is VERIFIED
