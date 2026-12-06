# Changelog

All notable changes to this project will be documented in this file.

## [0.4.0] - 2026-12-06

Minor release with behaviour changes. It closes a false VERIFIED result in `PayrollGuard.verify_fica_tax` ([GHSA-x4rh-4vcm-mgj7](https://github.com/QWED-AI/qwed-tax/security/advisories/GHSA-x4rh-4vcm-mgj7)), makes `TaxPreFlight` run every check whose claim fields an intent carries, whatever the action (#108), and makes the npm `TaxPreFlight.audit` fail closed (#71). Intents that were allowed on 0.3.0 can block on 0.4.0, so read "Upgrading from 0.3.0" first. The FICA fix has a GitHub security advisory; the other fixes were reported in public issues and reviewed in public pull requests.

### Upgrading from 0.3.0
- **`verify_fica_tax` inputs (GHSA-x4rh-4vcm-mgj7).** Pass `gross_ytd` as the year-to-date gross with this period included, so it is at least `current_gross`, and keep all three amounts non-negative. Other inputs return `verified=False`.
- **`TaxPreFlight` claims (#108).** Every check whose claim fields the intent carries now runs and must pass, whatever the action. Remove the fields of a check you do not mean to run, or make them verify. A field set to `None` or `""` does not select a check. The README lists the claim fields.
- **`TaxPreFlight` intent values.** Values must be text, numbers (`int`, `float`, `Decimal`), `True` / `False`, `None`, lists, tuples or dicts, and keys must be text. Convert bytes, dates, `numpy` numbers and other objects first: such an intent is refused. So is one nested more than 100 levels deep, holding more than 100,000 values, or with two keys of the same text in one dict.
- **`tax_decision`.** When present, it must be exactly `"no_tax"`, and must not contradict `claimed_collects_tax: True`.
- **npm `TaxPreFlight.audit` (#71).**
  - Pass `action`: `"hire"` or `"economic_nexus"`, or one of the Python SDK's aliases. A nexus intent that worked without it now blocks.
  - The three worker facts must be booleans, and `sales_data.transactions` is required.
  - A field that starts a check (`worker_type`, `worker_facts`, `sales_data`, `claimed_collects_tax`, `tax_decision`) runs that check even when it is `null`, `undefined` or `""`, and the check blocks. `state` starts no check: on a `hire` intent, `state: null` does not run the nexus check, and the checks that do run decide the result.
  - The result has a new `checks_run` list of the checks that started.
- **npm `ClassificationGuard.verifyWorkerStatus`** returns `null` for ambiguous facts or a non-boolean argument, where it returned `CONTRACTOR`. Treat `null` as "manual review required".
- **npm `NexusGuard.checkNexus`.** Pass `transactions` for a state with a count threshold (NY); it defaulted to 0.

### Security
- **`PayrollGuard.verify_fica_tax` certified a Social Security figure that skipped the wage base (GHSA-x4rh-4vcm-mgj7).** `gross_ytd` is the year-to-date gross with this period included. When it was below `current_gross`, the earlier year-to-date gross came out negative. The guard then skipped the wage base, or applied it to more than the wage base, and certified that figure: for one $500,000 payment it certified $31,000.00 with `gross_ytd=0` and $29,518.20 with `gross_ytd=200000`, where the tax is $10,918.20. A negative amount certified a negative tax. Such inputs now fail closed: `gross_ytd` must be at least `current_gross`, and all three amounts must be non-negative. The calculation was the same since 0.1.0. `TaxPreFlight`, `TaxVerifier` and the Gusto interceptor do not call it; it is reached by calling `PayrollGuard` directly.
- **`TaxPreFlight` ignored claims outside the intent's action (#108).** Up to 0.3.0 it ran only the action's checks. A claim the intent carried for another check was not read, and `checks_not_run` did not list it. For example:
  - an `economic_nexus` intent with `worker_type: "1099"` and employee facts was allowed;
  - a `pay_invoice` intent with a speculative loss set off against salary was allowed.

  These intents now block.
- **Values were read through the caller's own methods.** On 0.3.0 each of these was allowed:
  - a `sales_data` dict subclass whose `__getitem__` gave `"100"` over a stored `"600000"`, with `claimed_collects_tax: False`;
  - a `float` or `Decimal` subclass amount of 600000 whose `__str__` and comparisons gave 100, with `claimed_collects_tax: False`;
  - an `expense_category` stored as `"PERSONAL_CONSUMPTION"` whose own `strip()` and `upper()` gave `"OFFICE_SUPPLIES"`, which was given ITC;
  - a `hire` intent with `worker_type: "1099"` and employee facts, plus an object key that hashes as `"worker_type"` and later compares equal to it, so the lookup found its `"W2"`.

  The audit now reads one plain copy of the intent, and refuses a key that is not text (see Behaviour change).
- **npm `TaxPreFlight.audit` fails closed (#71).** Up to 0.3.0 it allowed:
  - `{}`, a string intent, an intent with only unrelated fields, and an unsupported `action` such as `"pay_invoice"`;
  - a worker claim with no facts, facts with no claim, and a missing or falsy claim;
  - worker facts given as strings, and mixed facts, which read as a contractor;
  - a nexus intent without `sales_data`, and a NY intent without its transaction count, which read as 0.

  `audit(null)` threw `TypeError`. All of these now block.
- **npm `NexusGuard.checkNexus`.** It upper-cases only ASCII state codes. The fl ligature (U+FB02) was verified as Florida; the Python guard has refused it since 0.3.0.

### Fixed
- **A set-off source that is not text raised.** `loss_head` or `offset_head` set to `False`, a number, a list or bytes passed every field check, then raised in `SpeculationGuard` (`False.lower()`) instead of returning a blocked result. With #108 this could happen on any action. Such a source is now refused, and a `str` subclass is read as its plain text.
- **A value whose own methods raise made the audit raise.** These places called the value's own methods, so the audit raised instead of returning a blocked result. Each one happened on 0.3.0 for the action's own checks, and with #108 on any action:
  - the field check (`value != ""`), for every required field;
  - `safe_text`, which echoes a refused input in a trace;
  - `parse_decimal_field`, for every amount;
  - the capital gains date and asset type messages, and the TDS service type message.

  The field check now reads only the value's type and length, as the claim check does. `safe_text` and `parse_decimal_field` never raise, and the three messages use `safe_text`. `safe_text` also shows a `str`, `int`, `float` or `Decimal` subclass as its plain value.

### Behaviour change
- **Claimed checks run whatever the action (#108).** The action's checks run first. Then every other check whose own claim fields are present runs, and must pass. The claim fields and the fields that do not start a check are listed in the README.
  - A field set to `None` or `""` does not select a check. Only its type and length are read, never its own `__eq__`, so an object that says it equals `""` is still a value. A selected check may still refuse `""` in a field it reads.
  - An intent that carried another check's fields and passed now blocks until those fields verify or are removed.
- **Inside an action.** A check whose claim field is present runs even when its other trigger fields are missing, and then blocks as incomplete. For example, `trade_tax` with a set-off claim plus `claimed_rate` blocks. Such a check used to be skipped and listed in `checks_not_run`.
- **`tax_decision`.** When present (not `None` or `""`), it is read and checked: it must be exactly `"no_tax"`, and `"no_tax"` with `claimed_collects_tax: True` is a contradiction. Either blocks.
- **`checks_not_run`.** When the audit stops before any check starts (missing fields, an unsupported round, no handler, or none of the action's checks), `checks_not_run` lists the action's checks and every claimed check of another action.
- **One snapshot.** The audit reads one plain copy of the intent. Dicts, lists and tuples, nested ones included, are rebuilt from their stored entries, and text keys (a `str` subclass included) become plain text. A `str`, `int`, `float` or `Decimal` subclass becomes its plain value, as `proof_ref` hashing reads it; `bool` and `None` stay as they are. Claim selection, the field gates and the handlers see the same values, whatever a subclass's own methods do, and a change the caller makes to its objects after the copy is taken is not seen.
  - The intent is refused when it holds a value of any other type (bytes, a `date`, a `numpy.int64`, an object), has a key that is not text, is nested more than 100 levels deep (a cyclic value included), holds more than 100,000 values, or has two keys of the same text in one dict. The bounds are the ones `proof_ref` hashing already uses. Such an object was read through its own methods, so it could raise, only claim `str` through `__class__`, or give two checks two different amounts. Convert such values to text or numbers first.
  - The copy runs none of the caller's code, so nothing on the same thread can change the intent while it is taken. A refused type's name is read from the type itself and copied into plain text, so neither a metaclass that defines `__name__` nor a name whose class leaves `str` out of its `mro()` runs any code. Do not change an intent from another thread while it is audited.
  - A `str` subclass is read as its stored text everywhere, as the guards have read text since #103. So an `investment_round` given as a `str` subclass holding exactly `"convertible_note"` is that round; 0.3.0 refused any `str` subclass there.
- **Advisories.** A blocked result carries no advisory, as 0.3.0 intends. With several checks in one run, `invoice_tds` could pass and give the deduction to make while another check blocked.
- **Composite results.** `report_view` admits the action's checks followed by the other checks the intent claimed, in a fixed order. It still refuses a composite with none of the action's checks, with a check repeated, or with checks in another order.

### Behaviour change (npm)
- **Actions.** `audit` requires `action`, as the Python SDK does. `"hire"` or `"economic_nexus"` chooses the first check, and the Python SDK's aliases are accepted. The other check also runs when its own fields are present, so no claim for either check is ignored: classification for `worker_type` or `worker_facts`, nexus for `sales_data`, `claimed_collects_tax` or `tax_decision` (not `state`, which a hire intent may carry). The Python SDK does the same (#108), but it treats a field set to `None` or `""` as absent; the TypeScript SDK runs that field's check for `null`, `undefined` or `""` too, and blocks. A missing or other action blocks: a nexus intent that used to work without `action` must now pass `action: "economic_nexus"`. A field that cannot be read (a throwing getter or proxy) blocks instead of throwing. The other check, when found, still runs and reports its own block. Which other check runs is decided from the fields the intent stores before any of them is read, the action included. A field whose stored state cannot be taken (a proxy trap) blocks the intent as unreadable, and if it belongs to the other check, that check runs too. When a field is read, its descriptor must still be the one taken before the audit (its value or accessors and its flags) and the value read must agree with it, the fields inside a `worker_facts` or `sales_data` returned by a getter, or returned by a proxy as another object, included; a field added, removed or rewritten by the end of the audit blocks too: `The intent changed while it was audited.` A `Proxy` whose descriptor trap changes the intent while it runs is outside this guarantee.
- **`checks_run`.** `audit` returns `checks_run`: the checks that started, the action's first, including one whose field cannot be read. It names checks only; `allowed` and `blocks` give the outcome. It is empty when the intent is refused before a check is chosen: not an object, no supported action, or an action that cannot be read.
- **Classification, as in Python.**
  - The three facts must be booleans.
  - Mixed facts are ambiguous and block.
  - The claim accepts the Python vocabulary (`W2` / `W-2` / `EMPLOYEE` or `1099` / `1099-NEC` / `CONTRACTOR` / `INDEPENDENT CONTRACTOR`; case ignored, spaces, hyphens and underscores dropped, at most 256 characters), and anything else blocks.
- **`verifyWorkerStatus`.** `ClassificationGuard.verifyWorkerStatus` returns `WorkerType | null`: `null` for ambiguous facts or a non-boolean argument, where it returned `CONTRACTOR`.
- **`canonicalWorkerType`.** New export: `canonicalWorkerType(claim)` returns the claim's `WorkerType` or `null`.
- **Transaction count.** `audit` requires `sales_data.transactions`. The `transactions` argument of `NexusGuard.checkNexus` may be left out only for a state without a count threshold; it defaulted to 0.
- **`tax_decision`.** `"no_tax"` still reads as `claimed_collects_tax: false`. When present, it is now read and checked even next to `claimed_collects_tax`. Any other value, or `"no_tax"` with `claimed_collects_tax: true`, blocks. Before, it was ignored whenever `claimed_collects_tax` was given.

### Documentation
- The README states the `verify_fica_tax` input contract, lists the claim fields that select a check in `TaxPreFlight` (#108), and describes the npm SDK as of 0.4.0. The npm README covers the action rules, `checks_run`, and the block for an intent that changes while it is audited.

### Known issues
These are not fixed in 0.4.0:
- #104: a VERIFIED result is not keyed. Do not admit one read from storage or from another service on its `proof_ref` alone.
- #72: the set-off guards verify some prohibited set-offs.
- #59, #74, #77, #86, #87, #88, #89, #90: statutory values and domain rules still to correct. `verify_fica_tax` still uses the 2025 wage base (#90).
- #67: wrong-typed fields can raise instead of blocking in some guards.

### Tests
- Python: 6854 passed (0.3.0: 3949).
- npm: 357 passed (0.3.0: 31).

## [0.3.0] - 2026-12-05

Minor release with behaviour changes. It changes what `VERIFIED` and `allowed` mean. The guards that used to verify a value they computed themselves now compare it with a caller's claim, and a VERIFIED result's `proof_ref` must resolve. A guard that takes no claim, such as `RelatedPartyGuard` for loan compliance, is VERIFIED when its own checks pass. `TaxPreFlight` allows an intent only when every check it ran is VERIFIED. Read "Upgrading from 0.2.x" before upgrading. Each fix was reported in a public issue and reviewed in a public pull request; there is no separate security advisory for this release.

### Upgrading from 0.2.x
- **Pass a claim (#75).** These methods take a claim and verify only an exact match:
  - `TDSGuard.calculate_deduction(claimed_deduction=)`;
  - `ValuationGuard.verify_conversion(claimed_price=, claimed_shares=)`;
  - `PoEMGuard.determine_residency(claimed_residency=)`;
  - `DTAAGuard.verify_foreign_tax_credit(claimed_credit=)`;
  - `ReciprocityGuard.verify_reciprocity()` and `determine_withholding_state()` (`claimed_withholding_state=`);
  - `InvestmentGuard.verify_classification(claimed_head=)`.

  Without a claim the result is `computed_only` with `verified=False`, and the computed value is still returned. `TDSGuard`, `ValuationGuard` and `PoEMGuard` map that result to UNVERIFIABLE in `to_diagnostic()`; DTAA, Reciprocity and Investment have no `to_diagnostic()`. Pass claimed amounts as plain decimal strings (`"5000.00"`), ints or `Decimal`; floats, `"5e3"` and `"5_000"` are rejected.
- **`TaxPreFlight` intents.**
  - `pay_invoice` needs `claimed_deduction`.
  - A convertible-note `corporate_action` needs `claimed_shares`, and `investment_round` must be exactly `"convertible_note"`; any other round blocks.
  - `audit_transaction()` returns `allowed=True` only for a VERIFIED composite whose proofs resolve (#60).
- **PoEM (#66).** For a foreign company that fails the ABOI test, pass `key_management_in_india: bool`. Free text other than `"India"` no longer decides where key management sits.
- **Closed vocabularies (#66).** ITC `expense_category`, related-party `borrower_role` and LRS `purpose` must be one of the listed values or their aliases. The ITC and related-party aliases are listed under Behaviour change, and the README lists every LRS purpose alias. Anything else fails closed. Send LRS purpose codes such as `business_travel`, not descriptions.
- **`TDSGuard.tds_rules` (#73).** Each rule's `threshold` key is gone. A rule now has `aggregate_threshold`, plus `single_threshold` for 194C; 194I rent has only `monthly_threshold`. Code that reads `["threshold"]` gets a `KeyError`.
- **`proof_ref` (#58).** Every `proof_ref` changes. It is now sha256 over the RFC 8785 canonical JSON of the audit trace. Check one with `resolve_proof_ref()` or `is_authoritative`. `TaxDiagnosticResult.from_dict()` raises for a VERIFIED dict that does not resolve.
- **Numeric range (#68, #69).** In the guards that check the range, a number with more than 1000 digits on either side of the decimal point fails closed instead of raising or expanding (see Behaviour change). `PoEMGuard` does not check it: it decides such inputs in exact arithmetic, failing closed when a step would round, and records them as given.

### Security
These false VERIFIED results are closed in this release. Each was reproduced on 0.2.1.
- **Computed values (#75, PR #95).**
  - Seven guards returned `verified=True` for a value they computed themselves, with no claim to compare. TDS, Valuation and PoEM mapped that to VERIFIED with a `proof_ref`.
  - In `TaxPreFlight`, a convertible note claiming `claimed_shares: "999999999"` was allowed.
- **Wrong computed values (PR #95).** Five computed values were wrong and still VERIFIED:
  - TDS exposure rounded below the threshold (`30000` + `1E-28`);
  - the PoEM ABOI ratio rounded to 50%;
  - PoEM read `" India "` as outside India;
  - Valuation accepted `Infinity`;
  - Reciprocity read the fl ligature (U+FB02) as FL.
- **PoEM city names (PR #96).** PoEM read a city name such as `"Mumbai"` as outside India and verified NON_RESIDENT.
- **ITC (PR #97, PR #100).**
  - ITC verified any category it did not know (a default allow).
  - `GIFTS_TO_EMPLOYEES` skipped the ₹50,000 ceiling.
  - A negative gift amount certified the full tax as credit, and a negative `tax_paid` was echoed back as eligible.
- **Form 1099 (PR #100).** `Form1099Guard` answered `filing_required: False` for a negative amount.
- **Related-party loans (PR #98).** Any role without "director" or "partner" was verified, such as `board member`, `shareholder` or a Cyrillic look-alike of `director`.
- **LRS (PR #99).** LRS verified `margin trading`, `betting`, `casino` and any other free text.
- **Payroll and Crypto (PR #101).** Payroll verified a one-cent discrepancy at `1E+28`. Crypto set-off skipped Section 115BBH for a lower-case `vda` key.
- **Domain limits (#76, PR #102).**
  - ITC verified any `tax_paid`, such as 1,000,000 on an `amount` of 100.
  - Crypto rounded the claim before comparing it.
  - GST split allowed 2 paise per leg and any rate.
  - Nexus (Python and npm) accepted a fractional transaction count.
- **Proofs (#58, PR #103).** A VERIFIED result with a made-up `proof_ref` was accepted, and a `proof_ref` moved onto another trace survived `from_dict()`.
- **Pre-flight admission (#60, PR #105).** `TaxPreFlight` admitted a check on `verified=True` alone. Several caller inputs could make a result VERIFIED on a value other than the one it recorded. The details are under Behaviour change.

### Added
- **TaxPreFlight composite diagnostic (#60).** `TaxPreFlight.audit_transaction_diagnostic(intent)` returns the pre-flight verdict as one `TaxDiagnosticResult`. Each guard result is converted with its guard's `to_diagnostic()`. A check that fails before its guard returns a result (capital-gains dates that cannot be read) gets a BLOCKED diagnostic. The status is the worst of theirs (BLOCKED, then UNVERIFIABLE, then VERIFIED), and an intent that runs no check is BLOCKED. The result is VERIFIED only when every check that ran is VERIFIED with a resolving `proof_ref`. Its audit trace records the action, each check's `proof_ref` and audit trace, `checks_not_run`, and the advisories (the TDS deduction to make), and its `proof_ref` is the hash of that trace. For capital gains the trace also records the asset type, the purchase and sale dates and the term derived from them, since the rate check sees only the term. `developer_fields` carries the report fields and each check's diagnostic under `checks`.
- **`NexusGuard.to_diagnostic()` and `RelatedPartyGuard.to_diagnostic()` (#60).** Both guards now attach an `audit_trace` to every result, under new rules `ECONOMIC_NEXUS`, `LOAN_SECTION_185`, `LOAN_SECTION_186` and `LOAN_COMPLIANT`. Amounts and rates are recorded in canonical text, so equal values give the same proof. A matched nexus claim and a compliant loan are VERIFIED. A computed-only nexus result, a state with no threshold and an unrecognised borrower role are UNVERIFIABLE. Other refusals are BLOCKED. Before a result becomes VERIFIED, `to_diagnostic()` runs the guard again on the inputs its trace records and requires the same trace.
- **`resolve_proof_ref(result)` and canonical hashing (#58).**
  - There is one hasher, `compute_proof_ref()` in `qwed_tax/diagnostics.py`: sha256 over the RFC 8785 canonical JSON that `qwed_tax/canonical.py` writes (ported from qwed-verification).
  - `1` and `1.0` hash the same.
  - These are refused: NaN, Infinity, unpaired surrogates, duplicate keys, cycles and nesting deeper than 100.
  - A VERIFIED result keeps the exact trace it was hashed from, and `is_authoritative` recomputes the hash.
- **`PoEMGuard.determine_residency(key_management_in_india=)` (#66).** This boolean fact decides where key management sits. The flag and the location text are bound into the trace.
- **GST split audit trace (#76).** `GSTGuard.verify_gst_split()` records rule `GST_SPLIT` with the normalised states, the exact and rounded amounts, and the claims.

### Behaviour change
- `TaxPreFlight.audit_transaction()` returns a view of the composite result. `allowed` is True only when the composite is VERIFIED, its `proof_ref` resolves, and so does each check's own. A check is therefore admitted only when its guard's `to_diagnostic()` gives VERIFIED with a resolving `proof_ref`, not on `verified=True` alone. For an allowed report, `action`, `checks_run`, `checks_not_run` and `advisories` are read from one copy of the hashed trace, checked against its `proof_ref`. The trace must record the `ALLOWED` outcome, and the checks must be a run of the action's own checks. The report adds `status`, `proof_ref` and `is_authoritative`. `advisories` now appears only on an allowed report: 0.2.1 also put the TDS advisory on a blocked `pay_invoice` report. A refused check with no error text is now reported as "<check> was not verified." instead of `None`.
- The `pay_invoice` advisory writes the deduction from the proven TDS trace in canonical form ("TDS Required: Deduct 5000 from payment.", not "5000.00"), so equal invoice amounts such as `"50000"`, `"50000.00"` and `"5E+4"` give the same advisory and the same proof. `TDSGuard` records `total_exposure` in canonical text too.
- `ClassificationGuard` records the three worker facts in every trace after they are read (VERIFIED, MISCLASSIFICATION, AMBIGUOUS and every invalid-claim trace), so those `proof_ref`s change. These traces used to record the caller's whole dict, or no facts. The facts are read once from the dict's own storage, not through a subclass's `get()` or `__getitem__`, and must be real booleans in a real dict. Objects that only claim `bool` through `__class__` were accepted as facts; they are now `INVALID_FACTS`. The claim is read once as its plain text. A `str` subclass whose `strip()` returned `"W2"` while it stored `"1099"` was matched as W2 and recorded as 1099; it is now refused like a plain `"1099"`. An object that only claims `str` is `INVALID_CLAIM` instead of raising. VERIFIED and MISCLASSIFICATION traces record the claim as the vocabulary reads it (`"W2"` or `"1099"`), so `"W-2"`, `"w2"` and `"EMPLOYEE"` give one proof; an unrecognised claim is recorded as written.
- `RelatedPartyGuard` reads `borrower_role` as its plain text, and `NexusGuard` reads `state`, `transaction_count` and `claimed_collects_tax` by their real type and plain value. A `str` subclass whose own iterator hid "director" from the Section 185 scan, while its `strip()` returned `"EMPLOYEE"`, was verified as a compliant loan; it is now a Section 185 violation. Objects that only claim `str`, `int` or `bool` through `__class__` are refused instead of raising in these fields. `lender_type` only appears in the message: plain text is read as before, and anything else reads as `"LENDER"` (0.2.1 raised `AttributeError` for a non-string).
- `TaxPreFlight` reads `action` as its plain text and checks the intent's real type, so an object that only claims to be a dict or a string is blocked instead of raising.
- `CapitalGainsGuard.determine_term()` raises `ValueError` for a sale date before the purchase date; it returned `STCG`, so a 20% equity claim on such dates was verified. In `TaxPreFlight` that intent is now blocked. A sale on the purchase day is still short-term.
- `TaxPreFlight`'s capital-gains check reads the asset type and dates once, as plain text, and passes the asset type folded as `determine_term()` folds it (stripped, lower case) to both the term and the rate check. A `str` subclass whose `strip()` and `lower()` named different assets was verified as equity held 745 days at the STCG rate; it now gets the result of its plain text. `"Equity"`, `"EQUITY"` and `" equity "` give one proof; `" equity "` reached the rate check with its spaces and was UNVERIFIABLE.
- `NexusGuard` upper-cases only ASCII state codes. `upper()` turned the fl ligature (U+FB02) into `"FL"` and a dotless i (U+0131) into `"I"`, so those were verified as Florida or Illinois; they are now `UNKNOWN_STATE`.
- `RelatedPartyGuard` refuses a negative interest or market rate as `INVALID_RATE_INPUT`; -5% against -10% was a compliant loan. Zero (including `"-0"`) is still a rate.
- **Claims (#75).**
  - The guards listed under "Upgrading" return `verified=True` only on an exact match.
  - `AddressGuard` never returns `verified=True`; a consistent ZIP prefix is reported as `heuristic_only`.
  - Valuation outputs are fixed-point text (`"25000"`, not `"2.500E+4"`). `shares_issued` is `None` when the share count does not terminate.
  - PoEM's ABOI test needs more than 50% of assets, of employees and of payroll outside India. Exactly 50% on any of them no longer passes; 0.2.1 accepted it.
  - DTAA rejects tax rates above 100%.
- **TDS (#73).** `TDSGuard` uses the FY 2025-26 table:
  - 194J: ₹50,000;
  - 194H: ₹20,000, at 2%;
  - 194C: either test, a single payment over ₹30,000 or an aggregate over ₹1,00,000.

  These are UNVERIFIABLE instead of a partial deduction: a first aggregate crossing with earlier payments (`CATCH_UP_REQUIRED`), and 194I rent. `pay_invoice` above the threshold is allowed when `claimed_deduction` equals the required deduction; it was always blocked before. A below-threshold invoice also needs a claim.
- **PoEM (#66).**
  - Only exactly `"India"` (any case, with surrounding ASCII whitespace) is read from `key_management_location`.
  - Where residency depends on the location, any other text without the flag fails closed.
  - These fail closed as conflicts: `key_management_in_india=False` with text that names India (`"Mumbai, India"`, `"I.N.D.I.A"`, `"IN"`, `"IND"`, `"356"`).
  - A non-bool flag or a non-text location also fails closed.
  - The conflict and type checks apply on every path, including domestic companies and companies that pass ABOI.
- **ITC (#66, #76).**
  - `expense_category` uses a closed vocabulary:
    - **Eligible:** office supplies, raw materials, professional services, software, advertising and office rent.
    - **Blocked under Section 17(5):** food and beverage, catering, restaurant service, club membership, health and life insurance, motor vehicle, and personal consumption.
    - **Gifts to employees:** eligible up to ₹50,000 and blocked above it.
    - **Anything else:** outcome `UNKNOWN_CATEGORY` (rule `ITC_UNKNOWN_CATEGORY`, UNVERIFIABLE). A category whose text contains "personal" is blocked as personal consumption first.
    - **Aliases:** case is ignored, `&` reads as "and", and a run of spaces, hyphens or underscores counts as one underscore, so `raw materials` and `Raw-Materials` are `RAW_MATERIALS`; `rawmaterials` is not recognised. These are accepted:
      - food and beverages, food beverage(s);
      - catering service(s), outdoor catering;
      - restaurant(s), restaurant services;
      - club memberships;
      - life insurance, read as health insurance;
      - motor vehicles;
      - gift(s) to employee(s), employee gift(s);
      - office supply;
      - raw material;
      - professional service;
      - software subscription(s);
      - advertisement(s).
  - The `unverified_category` flag is gone. Eligible-category results record `category_match: "eligible_category"` in the audit trace.
  - For an eligible or gift category, a negative `amount` or `tax_paid` is BLOCKED (rule `ITC_INVALID_AMOUNT`, outcome `NEGATIVE_AMOUNT`). The category is decided first, so an unknown category stays UNVERIFIABLE and a Section 17(5) category stays BLOCKED under its own rule.
  - A `tax_paid` above the exact 40% of `amount` is blocked under rule `ITC_TAX_ABOVE_MAXIMUM_RATE`, with one allowance for invoice rounding: a whole-paise `tax_paid` no greater than the larger of IGST and CGST + SGST, each rounded half up to the paisa, verifies (`400.00` on `999.99`). A sub-paise `tax_paid` above the exact 40% is blocked. `amount` is the taxable value, excluding GST.
- **Related party (#66).**
  - A role that mentions a director, partner, board or relative is a `SECTION_185_VIOLATION`.
  - Only these roles pass the Section 185 screen: employee, wholly owned subsidiary, third party and unrelated company. Case is ignored, and a run of spaces, hyphens or underscores counts as one underscore, so `third party` and `Third-Party` are `THIRD_PARTY`; `thirdparty` is not recognised. These aliases are accepted:
    - employees;
    - wholly owned subsidiaries, and wholly owned subsidiary company;
    - third parties;
    - unrelated party and unrelated parties, read as third party;
    - unrelated companies.
  - A plain `subsidiary`, any other role, and non-ASCII text that names none of the markers above are `UNKNOWN_BORROWER_ROLE` (UNVERIFIABLE). The marker check runs first, on NFKC-folded text, so a full-width DIRECTOR is a Section 185 violation.
  - The verified result includes the canonical `borrower_role`.
- **LRS (#66).**
  - Prohibited purposes are matched as whole words and phrases, with listed inflections and glued forms (`MARGINTRADING`). Format characters and full-width letters cannot hide them, and `EMBRACING` and `TERRACING` no longer match "racing".
  - The purpose must be a recognised code: education, medical treatment, travel, business travel, tour package, gift, donation, maintenance of relatives, emigration, employment, investment or property purchase, with listed aliases.
  - Other text is `UNKNOWN_PURPOSE`.
  - The limit sum is computed exactly.
- **Form 1099 (#66).** A negative or non-finite amount, or a non-`Decimal` amount set after construction, gives `filing_required: "UNVERIFIABLE"`. The string is truthy, so compare with `is True`.
- **Numeric intake (#68, #69).**
  - GST split, Speculation, TransferPricing, Nexus, Crypto, Deposit, Payroll and W-4 check the numeric range, as TDS, DTAA, ITC, related party and LRS already do (#95–#100). PoEM does not (see "Upgrading").
  - GST split, Speculation and TransferPricing no longer expand short inputs such as `1E+999999` into megabytes of text.
  - Decimal errors no longer escape public APIs; each guard fails closed instead.
  - Crypto, Deposit and FICA parse text inputs like `Decimal` ones.
  - W-4 bounds the liability before z3 sees it.
  - `verify_set_off` matches loss keys without regard to case, padding, format characters or compatibility forms.
- **Domain limits (#76).**
  - Crypto flat tax compares the claim exactly.
  - GST split has no tolerance: each leg is rounded half up to the paisa and must match. A `gst_rate` above 40 fails closed. `expected` is shown in paise (`"90.00"`).
  - Capital-gains rates are compared as numbers and accept one trailing `%`.
  - A fractional Nexus transaction count fails closed in Python and npm.
- **Proofs (#58).**
  - A VERIFIED result needs a non-empty audit trace whose hash is its `proof_ref`, in the constructor and in `from_dict()`.
  - `verified(..., evidence)` keeps the evidence as `developer_fields["audit_trace"]`.
  - Text with an unpaired surrogate is refused at the input in PoEM, Crypto set-off, `W4Form` and GST split.

### Documentation and packaging
- Links and contact addresses moved to qwedai.tech (#91). The PyPI and npm pages pick this up with this release.
- `NOTICE` and `TRADEMARKS.md` added, and `CONTRIBUTING.md` states the licensing terms (#92). The npm package ships `LICENSE` and `NOTICE` (#93).
- The README names the three reciprocity pairs `ReciprocityGuard` covers (#94). It also notes claims, proofs, the composite pre-flight result and the ITC category list, and its usage comments show the messages the guards print. It uses the current QWED logo (`assets/qwed-lockup.svg`, with a white version for dark mode), the same as qwed-verification. The logo and the links to `LICENSE`, `ROADMAP.md` and `CONTRIBUTING.md` are absolute URLs, so they work on PyPI and npm too, where relative paths do not resolve. The fail-closed contract note is now scoped to the Python `TaxPreFlight`.
- The npm package has its own README (`npm/README.md`), about the TypeScript SDK: install, usage, each function, and the #71 warning. `package.json` names the repository, homepage and issue tracker. Besides `package.json`, which npm always includes, the package now holds `dist/`, `LICENSE`, `NOTICE` and that README, and no longer `src/`, `test/` and `tsconfig.json`.
- PyPI metadata declares classifiers, including `Development Status :: 4 - Beta` (#85).
- `examples/demo_payroll.py`, `examples/demo_withholding.py` and `examples/demo_advanced.py` run again. They imported modules that no longer exist, or read result keys that are gone (same in 0.2.1).

### CI
- `release.yml` publishes to PyPI with `pypa/gh-action-pypi-publish` v1.14.2, which accepts metadata 2.5. A manual run publishes only from `main` (#82). It builds `main`, not the release tag (#84).

### Known issues
These are not fixed in 0.3.0:
- #104: a VERIFIED result is not keyed. Do not admit one read from storage or from another service on its `proof_ref` alone.
- #72: the set-off guards verify some prohibited set-offs.
- #59, #74, #77, #86, #87, #88, #89, #90: statutory values and domain rules still to correct.
- #67: wrong-typed fields can raise instead of blocking in some guards.
- #71: the npm SDK's `TaxPreFlight.audit` does not fail closed. It ignores `action` and returns `allowed: true` when none of its checks runs, `{}` included. A missing or falsy `worker_type` is not compared, an omitted transaction count counts as 0, and worker facts that show an employee indicator but meet neither employee rule read as a contractor (the Python guard reports them as ambiguous). It still returns `{allowed, blocks}`. The README and the npm README say so.
- npm `NexusGuard.checkNexus` upper-cases the state before the lookup, so the fl ligature (U+FB02) is verified as Florida. The Python guard refuses non-ASCII state codes since this release (#60); the npm SDK does not yet.

### Tests
- Python suite: 3949 passed (0.2.1: 312). npm suite: 31 passed (0.2.1: 25).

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
