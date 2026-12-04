# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Added
- **TaxPreFlight composite diagnostic (#60).** `TaxPreFlight.audit_transaction_diagnostic(intent)` returns the pre-flight verdict as one `TaxDiagnosticResult`. Each guard result is converted with its guard's `to_diagnostic()`. A check that fails before its guard returns a result (capital-gains dates that cannot be read) gets a BLOCKED diagnostic. The status is the worst of theirs (BLOCKED, then UNVERIFIABLE, then VERIFIED), and an intent that runs no check is BLOCKED. The result is VERIFIED only when every check that ran is VERIFIED with a resolving `proof_ref`. Its audit trace records the action, each check's `proof_ref` and audit trace, `checks_not_run`, and the advisories (the TDS deduction to make), and its `proof_ref` is the hash of that trace. For capital gains the trace also records the asset type, the purchase and sale dates and the term derived from them, since the rate check sees only the term. `developer_fields` carries the report fields and each check's diagnostic under `checks`.
- **`NexusGuard.to_diagnostic()` and `RelatedPartyGuard.to_diagnostic()` (#60).** Both guards now attach an `audit_trace` to every result, under new rules `ECONOMIC_NEXUS`, `LOAN_SECTION_185`, `LOAN_SECTION_186` and `LOAN_COMPLIANT`. Amounts and rates are recorded in canonical text, so equal values give the same proof. A matched nexus claim and a compliant loan are VERIFIED. A computed-only nexus result, a state with no threshold and an unrecognised borrower role are UNVERIFIABLE. Other refusals are BLOCKED. Before a result becomes VERIFIED, `to_diagnostic()` runs the guard again on the inputs its trace records and requires the same trace.

### Behaviour change
- `TaxPreFlight.audit_transaction()` returns a view of the composite result. `allowed` is True only when the composite is VERIFIED, its `proof_ref` resolves, and so does each check's own. A check is therefore admitted only when its guard's `to_diagnostic()` gives VERIFIED with a resolving `proof_ref`, not on `verified=True` alone. For an allowed report, `action`, `checks_run`, `checks_not_run` and `advisories` are read from one copy of the hashed trace, checked against its `proof_ref`. The trace must record the `ALLOWED` outcome, and the checks must be a run of the action's own checks. The report keeps its keys and adds `status`, `proof_ref` and `is_authoritative`. A refused check with no error text is now reported as "<check> was not verified." instead of `None`.
- The `pay_invoice` advisory writes the deduction from the proven TDS trace in canonical form ("TDS Required: Deduct 5000 from payment.", not "5000.00"), so equal invoice amounts such as `"50000"`, `"50000.00"` and `"5E+4"` give the same advisory and the same proof. `TDSGuard` now records `total_exposure` in canonical text too, so its `proof_ref` changes for amounts spelled with trailing zeros.
- `ClassificationGuard` records the three worker facts in every trace after they are read (VERIFIED, MISCLASSIFICATION, AMBIGUOUS and every invalid-claim trace), so those `proof_ref`s change. These traces used to record the caller's whole dict, or no facts. The facts are read once from the dict's own storage, not through a subclass's `get()` or `__getitem__`, and must be real booleans in a real dict. Objects that only claim `bool` through `__class__` were accepted as facts; they are now `INVALID_FACTS`. The claim is read once as its plain text. A `str` subclass whose `strip()` returned `"W2"` while it stored `"1099"` was matched as W2 and recorded as 1099; it is now refused like a plain `"1099"`. An object that only claims `str` is `INVALID_CLAIM` instead of raising. VERIFIED and MISCLASSIFICATION traces record the claim as the vocabulary reads it (`"W2"` or `"1099"`), so `"W-2"`, `"w2"` and `"EMPLOYEE"` give one proof; an unrecognised claim is recorded as written.
- `RelatedPartyGuard` reads `borrower_role` as its plain text, and `NexusGuard` reads `state`, `transaction_count` and `claimed_collects_tax` by their real type and plain value. A `str` subclass whose own iterator hid "director" from the Section 185 scan, while its `strip()` returned `"EMPLOYEE"`, was verified as a compliant loan; it is now a Section 185 violation. Objects that only claim `str`, `int` or `bool` through `__class__` are refused instead of raising in these fields. `lender_type` only appears in the message: plain text is read as before, and anything else reads as `"LENDER"`, as a non-string did on main.
- `TaxPreFlight` reads `action` as its plain text and checks the intent's real type, so an object that only claims to be a dict or a string is blocked instead of raising.
- `CapitalGainsGuard.determine_term()` raises `ValueError` for a sale date before the purchase date; it returned `STCG`, so a 20% equity claim on such dates was verified. In `TaxPreFlight` that intent is now blocked. A sale on the purchase day is still short-term.
- `TaxPreFlight`'s capital-gains check reads the asset type and dates once, as plain text, and passes the asset type folded as `determine_term()` folds it (stripped, lower case) to both the term and the rate check. A `str` subclass whose `strip()` and `lower()` named different assets was verified as equity held 745 days at the STCG rate; it now gets the result of its plain text. `"Equity"`, `"EQUITY"` and `" equity "` give one proof; `" equity "` reached the rate check with its spaces and was UNVERIFIABLE.
- `NexusGuard` upper-cases only ASCII state codes. `upper()` turned the fl ligature (U+FB02) into `"FL"` and a dotless i (U+0131) into `"I"`, so those were verified as Florida or Illinois; they are now `UNKNOWN_STATE`.
- `RelatedPartyGuard` refuses a negative interest or market rate as `INVALID_RATE_INPUT`; -5% against -10% was a compliant loan. Zero (including `"-0"`) is still a rate.

## [0.2.1] - 2026-10-10

Security patch release. Upgrading is recommended for all users of `NexusGuard` (Python and npm) and `ClassificationGuard`. A security advisory will be published alongside this release.

### Security
- **NexusGuard: structured claim required (#57, #62).** `check_nexus_liability` no longer interprets the free-text `llm_decision`. A verified result requires `claimed_collects_tax` as a boolean and is compared against the computed nexus liability. Without it, the result is `computed_only` (not verified). Negative or non-finite sales and transaction counts fail closed. `TaxPreFlight` action `economic_nexus` now requires `claimed_collects_tax`.
- **npm `NexusGuard` / `TaxPreFlight` (#63, #65).** The npm SDK enforces the same boolean `claimed_collects_tax` claim, fails closed on states that are not in its threshold table, and validates sales data (non-object, non-finite and negative values fail closed). The transaction-count prong only applies to states that have one.
- **ClassificationGuard: closed claim vocabulary and strict facts.** The worker-classification claim is mapped through a fixed set of values instead of substring matching: `W2` / `W-2` / `EMPLOYEE`, and `1099` / `1099-NEC` / `CONTRACTOR` / `INDEPENDENT CONTRACTOR` (any case; spaces, hyphens and underscores ignored). Any other text fails closed with `INVALID_CLAIM`. `provides_tools`, `reimburses_expenses` and `indefinite_relationship` must all be present booleans; otherwise the result fails closed with `INVALID_FACTS`. This applies to the Python `verify_classification_claim` and `TaxPreFlight` action `hire`. The npm SDK is unchanged and still compares `worker_type` exactly (`"W2"` / `"1099"`).

### Behaviour change
- Nexus callers that relied on `llm_decision` strings must pass `claimed_collects_tax: bool`.
- Classification claims outside the values above (for example `"1099 contractor"` or `"non-employee"`) are now rejected instead of being interpreted. Pass the canonical value (`"W2"` or `"1099"`). Worker facts must be real booleans, not strings such as `"no"`.

### CI
- The npm SDK test suite now runs on every push and pull request, alongside pytest (#80).

### Tests
- Regression tests for the nexus structured claim (Python and npm) and for the classification claim vocabulary and fact typing. Python suite: 312 passed; npm suite: 25 passed.

## [0.2.0] - 2026-06-22
### Added
- **TaxDiagnosticResult** — 3-layer structured diagnostic model (agent message / developer fields / proof ref) with tri-state status (VERIFIED / UNVERIFIABLE / BLOCKED). Closes #39.
- **`to_diagnostic()` on all 12 guards** — every guard now converts its legacy dict return into a `TaxDiagnosticResult` with cryptographic `proof_ref`. Closes #47.
- **Audit trace** — `build_trace()` + `RuleRef` entries for all 12 guards, covering IRS, CBDT, CBIC, FEMA, and OECD statutory references.
- **15 new RuleRef constants** in `audit.py` — CG (112A, 111A, 50AA), Speculation (43(5), 73), Inter-head (71, 74), VDA (115BBH), PoEM (6(3), CBDT 6/2017), FEMA (LRS, Schedule I, 206CR), IRS (Common Law, Pub 505), SAFE conversion.
- **`trace_proof_ref()`** — deterministic SHA-256 hash over audit trace, binds VERIFIED verdicts to specific evidence.
- **`TaxAdvisoryCheck`** — non-proof-bearing advisory metadata model with `advisory_only=True` invariant.

### Fixed
- **#16** — Fail-closed on unknown/unmodeled tax rules across all guards. Unknown services, states, asset types, and source strings now return `verified=False` instead of silently passing.
- **#17, #18** — Classification guard fail-closed on ambiguous facts + claim comparison. Mixed employee/contractor indicators no longer default to contractor.
- **#19, #40** — Middleware success label narrowed + ReciprocityGuard Z3 removed. `ARITHMETIC_VERIFIED` is a pre-conformance status, not a verification pass. Z3 solver replaced with deterministic lookup.
- **#20, #21, #22** — Input strictness: exact paise comparison (no tolerance), edge-case validation (negative amounts, zero values, discount=1), `extra="forbid"` on all 8 Pydantic input models.
- **#34, #31** — README repositioned as verification layer, not tax platform. "Production Ready" claims removed, non-goals section added, comparison table promoted to top.

### Changed
- **CryptoTaxGuard** — `TaxResult` pydantic model now includes optional `audit_trace` field.
- **PoEMGuard** — `_unverifiable()` helper now emits `audit_trace` with `INPUT_VALIDATION_FAILED` outcome.
- **`TaxDiagnosticResult.__post_init__`** — hardened with `isinstance` type checks for `status`, `agent_message`, and `developer_fields`.
- **`TaxDiagnosticResult.from_dict`** — validates `status` type (str → enum) and `developer_fields` type before construction.
- **`to_diagnostic()` fail-closed** — all 12 guards raise `ValueError` when `verified=True` but `audit_trace is None`.
- **BLOCKED vs UNVERIFIABLE** — `to_diagnostic()` now differentiates based on `audit_trace["outcome"]`: insufficient evidence/unknown rule → UNVERIFIABLE, claim wrong/invalid input → BLOCKED.

### Tests
- 270 tests (up from 83 in v0.1.0).
- 50 new tests for `to_diagnostic()` conversions covering VERIFIED, BLOCKED, UNVERIFIABLE, fail-closed, and serialization round-trip paths.
- 32 tests for `TaxDiagnosticResult` model, factory methods, `TaxAdvisoryCheck`, and `from_dict`/`to_dict`.

## [0.1.0] - 2026-01-30
### Added
- Initial release of `qwed-tax` verification engine.
- **US Jurisdiction:** PayrollGuard (FICA), ClassificationGuard (1099 vs W2).
- **India Jurisdiction:** CryptoTaxGuard (Sec 115BBH), RemittanceGuard (LRS).
- `examples/` directory with demo scripts.
- GitHub Marketplace integration support.
