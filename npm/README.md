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

> 🔐 **Fail-closed contract.** `TaxPreFlight.audit` returns `allowed: true` only when at least one check ran and none of them blocked. A missing, malformed, ambiguous or unsupported intent is blocked, not treated as verified. `checks_run` lists the checks that ran.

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

Returns `{ allowed: boolean, blocks: string[], checks_run: string[] }`.

**Which checks run**

- The intent must be an object; anything else (`null`, a string, an array) blocks.
- With an `action`, only that action's check runs. The supported actions are:
  - `"hire"` (also `"hire_worker"` and `"worker_classification"`): worker classification;
  - `"economic_nexus"` (also `"sales_tax_check"` and `"sales_tax_assessment"`): economic nexus.

  Case and surrounding spaces are ignored, and a space reads as `_`. Any other action, or a non-text one, blocks.
- Without an `action`, worker classification runs when `worker_type` or `worker_facts` is present. Economic nexus runs when `state`, `sales_data`, `claimed_collects_tax` or `tax_decision` is present.
- An intent that runs no check, `{}` included, blocks.
- Only the intent's own properties count, and each field is read once.

**Worker classification** (`checks_run: ["worker_classification"]`)

- `worker_facts` must be an object with boolean `provides_tools`, `reimburses_expenses` and `indefinite_relationship`. A missing or non-boolean fact blocks; `"no"` and `1` are not booleans.
- The facts decide the worker type, by the same rules as the Python guard:
  - W2 when `provides_tools` (behavioural control) is true together with `reimburses_expenses` (financial control) or `indefinite_relationship`;
  - 1099 when none of the three indicators is present;
  - otherwise **ambiguous**, which blocks for manual review.
- `worker_type` is the claim. It must be one of `W2` / `W-2` / `EMPLOYEE` or `1099` / `1099-NEC` / `CONTRACTOR` / `INDEPENDENT CONTRACTOR`. Case is ignored, and spaces, hyphens and underscores between the parts are dropped. Anything else blocks, including an empty or missing claim.
- A claim that differs from the facts blocks with `Misclassification Risk`.

**Economic nexus** (`checks_run: ["economic_nexus"]`)

- `sales_data` must be an object with a numeric `amount` and `transactions`. A missing `transactions` blocks.
- `claimed_collects_tax` must be a boolean. Without it, `tax_decision: "no_tax"` is read as `false`, and any other intent blocks as computed-only.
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
