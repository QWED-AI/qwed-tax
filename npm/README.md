<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/QWED-AI/qwed-tax/main/assets/qwed-lockup-white.svg">
  <img src="https://raw.githubusercontent.com/QWED-AI/qwed-tax/main/assets/qwed-lockup.svg" alt="QWED" height="56">
</picture>

# @qwed-ai/tax

**The TypeScript SDK of QWED-Tax: deterministic checks on AI-generated tax decisions.**

</div>

This package is the small TypeScript side of [QWED-Tax](https://github.com/QWED-AI/qwed-tax). It runs two checks in the browser or in Node: worker classification and US economic nexus.

The verification engine is the Python package [`qwed-tax`](https://pypi.org/project/qwed-tax/) (`pip install qwed-tax`). It has the other guards, the audit traces and the `proof_ref`s.

> 🔐 **Fail-closed contract.** `TaxPreFlight.audit` returns `allowed: true` only when the intent's action is supported and every check that ran passed. A missing, malformed, ambiguous or unsupported intent is blocked, not treated as verified. `checks_run` lists the checks that started; `allowed` and `blocks` give the outcome.

## Install

```bash
npm install @qwed-ai/tax
```

## Usage

```typescript
import { TaxPreFlight } from '@qwed-ai/tax';

const result = TaxPreFlight.audit({
  action: "hire",
  worker_type: "1099",
  worker_facts: { provides_tools: true, reimburses_expenses: true, indefinite_relationship: true } // implies Employee
});

if (!result.allowed) {
  console.log("Verification block: " + result.blocks.join(", "));
}
// -> Verification block: Misclassification Risk: Logic says W2, Intent says 1099
```

## API

### `TaxPreFlight.audit(intent)`

Returns `{ allowed: boolean, blocks: string[], checks_run: string[] }`. `checks_run` lists the checks that started, the action's first. It names checks only: `allowed` and `blocks` give the outcome. It is empty when the intent is refused before a check is chosen: not an object, no supported action, or an action that cannot be read.

**Which checks run**

- The intent must be an object; anything else (`null`, a string, an array) blocks.
- `action` is required, as in the Python SDK, and its check runs first. The supported actions are:
  - `"hire"` (also `"hire_worker"` and `"worker_classification"`): worker classification;
  - `"economic_nexus"` (also `"sales_tax_check"` and `"sales_tax_assessment"`): economic nexus.

  Case and surrounding ASCII whitespace are ignored, and a space reads as `_`. A missing action, any other action, or a non-text one blocks, so `{}` blocks.

  The other check also runs when its own fields are present, so no claim for either check is ignored:
  - classification when the intent has `worker_type` or `worker_facts`;
  - nexus when it has `sales_data`, `claimed_collects_tax` or `tax_decision` (not `state`, which a hire intent may carry for the worker).

  Every check that runs must pass. The Python SDK also runs the other checks whose claim fields are present ([#108](https://github.com/QWED-AI/qwed-tax/issues/108)), but it treats a field set to `None` or `""` as absent. Here a field set to `null`, `undefined` or `""` is present: its check runs and blocks, so the TypeScript SDK is stricter there.
- Only the intent's own properties count, and each field is read once. A field that cannot be read (a getter or proxy that throws) blocks the intent. The other check, when found, still runs and reports its own block. Which other check runs is decided from the fields the intent stores before any of them is read, the action included, so a getter cannot remove that check's fields first. A field whose stored state cannot be taken (a proxy trap that throws) blocks the intent as unreadable; if it is a field of the other check, that check runs too.
- The intent must not change while it is audited. Before any field is read, the audit takes the stored state (the own property descriptor) of every field it watches: `action`, `worker_type`, `worker_facts` and its three facts, `sales_data` and its `amount` and `transactions`, `claimed_collects_tax`, `tax_decision` and `state`. Taking a field runs no getter, and only the checks that run read their fields (`state` is read only by the nexus check). For a `worker_facts` or `sales_data` that a getter returns, the fields inside are taken as soon as it is returned. So are the fields of one that a proxy returns as another object (a wrapper or a copy of the stored record); each must hold what the stored record's field holds, and both are watched. When a field is read, its descriptor must still be the one taken: the same value and `writable` flag, or the same getter and setter, and the same `enumerable` and `configurable` flags. The value read must agree with it. So a getter that changes a field, or one of its flags, before it is read blocks the intent, even if the field is changed back later. A field added, removed or rewritten by the end of the audit blocks too. Either way the block is `The intent changed while it was audited.` A field read through a getter is read once; what that getter returns later is not checked. A `Proxy` runs its descriptor trap when a field is taken; a trap that changes the intent while it runs is outside this guarantee, so do not audit such a proxy.

**Worker classification** (`"worker_classification"` in `checks_run`)

- `worker_facts` must be an object with boolean `provides_tools`, `reimburses_expenses` and `indefinite_relationship`. A missing or non-boolean fact blocks; `"no"` and `1` are not booleans.
- The facts decide the worker type, by the same rules as the Python guard:
  - W2 when `provides_tools` (behavioural control) is true together with `reimburses_expenses` (financial control) or `indefinite_relationship`;
  - 1099 when none of the three indicators is present;
  - otherwise **ambiguous**, which blocks for manual review.
- `worker_type` is the claim. It must be one of `W2` / `W-2` / `EMPLOYEE` or `1099` / `1099-NEC` / `CONTRACTOR` / `INDEPENDENT CONTRACTOR`, at most 256 characters.
  - Case is ignored, and surrounding ASCII whitespace is trimmed. The Python guard also strips Unicode whitespace (a no-break space, for example), so the SDK is stricter: a claim it accepts is always one Python accepts.
  - Spaces, hyphens and underscores are dropped wherever they are, as in Python, so `-W2` is also W2.
  - Anything else blocks, including an empty or missing claim.
- A claim that differs from the facts blocks with `Misclassification Risk`.

**Economic nexus** (`"economic_nexus"` in `checks_run`)

- `sales_data` must be an object with a numeric `amount` and `transactions`. A missing `transactions` blocks.
- `claimed_collects_tax` must be a boolean. Without it, `tax_decision: "no_tax"` is read as `false`, and any other intent blocks as computed-only.
- `tax_decision`, when present, is read and checked even next to `claimed_collects_tax`. It must be exactly `"no_tax"`, and `"no_tax"` with `claimed_collects_tax: true` is a contradiction. Either blocks.
- The result comes from `NexusGuard.checkNexus` below.

### `ClassificationGuard.verifyWorkerStatus(behavioralControl, financialControl, relationshipPermanence)`

Returns `WorkerType.EMPLOYEE` (`"W2"`), `WorkerType.CONTRACTOR` (`"1099"`) or `null`:

- `"W2"`: behavioural control together with financial control or a permanent relationship;
- `"1099"`: no indicator at all;
- `null`: any other mix, or a non-boolean argument. Treat it as "manual review required".

`audit` takes the three facts from `worker_facts.provides_tools`, `reimburses_expenses` and `indefinite_relationship`.

### `canonicalWorkerType(claim)`

Returns the `WorkerType` a claim names in the vocabulary above, or `null`.

### `NexusGuard.checkNexus(state, ytdSales, transactions?, claimedCollectsTax?)`

Returns `{ verified: boolean, error?: string }`.

- **States:** the table has these four, and any other state fails closed. The values have known issues ([#89](https://github.com/QWED-AI/qwed-tax/issues/89)).
  - NY: $500,000 in sales or 100 transactions;
  - CA: $500,000;
  - TX: $500,000;
  - FL: $100,000.
- **State codes:** only ASCII codes are upper-cased, so `"ny"` is NY. Look-alikes such as the fl ligature (U+FB02) or full-width letters are not configured states.
- **Inputs:** sales and the transaction count must be finite and non-negative, and the count must be a whole number. `transactions` may be left out only for a state without a count threshold; for NY it fails closed.
- **Result:** `verified` is `true` only when `claimedCollectsTax` is a boolean equal to the computed liability. Without a boolean claim, the result is computed-only and not verified.

## Links

- [Repository and full README](https://github.com/QWED-AI/qwed-tax)
- [Changelog](https://github.com/QWED-AI/qwed-tax/blob/main/CHANGELOG.md)
- [Issues](https://github.com/QWED-AI/qwed-tax/issues)

## License

[Apache License 2.0](https://github.com/QWED-AI/qwed-tax/blob/main/LICENSE). Redistributions keep the attribution in `NOTICE`, which ships with this package. [TRADEMARKS.md](https://github.com/QWED-AI/qwed-tax/blob/main/TRADEMARKS.md) says how the QWED name and logo may be used.
