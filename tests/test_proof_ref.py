"""proof_ref is canonical and resolvable (#58).

- One hasher: sha256 over RFC 8785 canonical JSON (qwed_tax.canonical).
- VERIFIED needs a non-empty developer_fields["audit_trace"] that its
  proof_ref resolves against; a forged or transplanted proof_ref is refused
  at construction and by resolve_proof_ref.
"""

import json
import math
from decimal import Decimal

import pytest

from qwed_tax import TaxPreFlight, resolve_proof_ref
from qwed_tax.audit import TDS_194J, build_trace, trace_proof_ref
from qwed_tax.canonical import canonical_json
from qwed_tax.diagnostics import TaxDiagnosticResult, TaxDiagnosticStatus, compute_proof_ref
from qwed_tax.guards.capital_gains_guard import CapitalGainsGuard
from qwed_tax.guards.classification_guard import ClassificationGuard
from qwed_tax.guards.indirect_tax_guard import InputCreditGuard
from qwed_tax.guards.remittance_guard import RemittanceGuard
from qwed_tax.guards.speculation_guard import SpeculationGuard
from qwed_tax.guards.tds_guard import TDSGuard
from qwed_tax.guards.valuation_guard import ValuationGuard
from qwed_tax.jurisdictions.india.guards.gst_guard import GSTGuard

VERIFIED = TaxDiagnosticStatus.VERIFIED
TRACE_A = build_trace(TDS_194J, "DEDUCTION_REQUIRED", {"amount": "50000", "deduction": "5000"})
TRACE_B = build_trace(TDS_194J, "DEDUCTION_REQUIRED", {"amount": "50000", "deduction": "0"})


def _verified(trace=TRACE_A, **extra):
    return TaxDiagnosticResult.verified("Tax deduction verified.", {"audit_trace": trace, **extra}, trace)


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
            ("€\n", '"€\\n"'),
            ([1, "a", None], '[1,"a",null]'),
            ((1, 2), "[1,2]"),
        ],
    )
    def test_serialization(self, value, expected):
        assert canonical_json(value) == expected

    def test_keys_sort_by_utf16_code_units(self):
        # RFC 8785 section 3.2.3: U+1F600 (surrogates D83D DE00) sorts before
        # U+FB33, unlike code point order.
        keys = ["€", "\r", "דּ", "1", "\U0001f600", "\u0080", "ö"]
        text = canonical_json({k: 0 for k in keys})
        assert list(json.loads(text)) == ["\r", "1", "\u0080", "ö", "€", "\U0001f600", "דּ"]

    def test_no_whitespace_and_non_ascii_kept(self):
        assert canonical_json({"b": [1, 2], "a": "é"}) == '{"a":"é","b":[1,2]}'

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
        with pytest.raises(ValueError, match="cyclic or nested too deeply"):
            compute_proof_ref(evidence)

    def test_deeply_nested_evidence_is_refused(self):
        evidence = current = {}
        for _ in range(100_000):
            current["n"] = {}
            current = current["n"]
        with pytest.raises(ValueError, match="cyclic or nested too deeply"):
            compute_proof_ref(evidence)

    def test_trace_proof_ref_is_the_same_hasher(self):
        assert trace_proof_ref(TRACE_A) == compute_proof_ref(TRACE_A)
        with pytest.raises(ValueError):
            trace_proof_ref({"amount": float("nan")})

    def test_unicode_spellings_are_different_evidence(self):
        # RFC 8785 does not normalize strings: look-alike letters, NFC/NFD
        # forms and zero-width characters are different evidence.
        refs = {
            compute_proof_ref({"rule_id": rule})
            for rule in ("TDS_194J", "TDS_194Ј", "TDS​_194J", "TDS_194J́", "TDS_194Ｊ")
        }
        assert len(refs) == 5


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
        with pytest.raises(ValueError, match="JSON-serializable"):
            TaxDiagnosticResult.verified("ok", {}, {"amount": float("nan")})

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
            compute_proof_ref(TRACE_A).replace("sha256:", "sha256:​"),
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

        with pytest.raises(ValueError, match="does not resolve"):
            self._construct(EqualsAnything())

    def test_str_subclass_is_refused(self):
        class Ref(str):
            pass

        with pytest.raises(ValueError, match="does not resolve"):
            self._construct(Ref(compute_proof_ref(TRACE_A)))

    @pytest.mark.parametrize(
        "developer_fields",
        [{}, {"audit_trace": None}, {"audit_trace": {}}, {"audit_trace": [TRACE_A]}, {"audit_trace": "trace"}],
        ids=repr,
    )
    def test_verified_without_retained_evidence_is_refused(self, developer_fields):
        with pytest.raises(ValueError, match="retained as a non-empty"):
            self._construct(compute_proof_ref(TRACE_A), developer_fields)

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
