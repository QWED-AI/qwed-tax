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

> ⚠️ **`TaxPreFlight.audit` does not fail closed yet ([#71](https://github.com/QWED-AI/qwed-tax/issues/71)).** It ignores `action` and runs only the checks whose fields are present: classification when `worker_facts` is truthy (`null` skips it), nexus when the intent has a `sales_data` key. An intent with neither, `{}` included, returns `allowed: true` with no check run. Treat `allowed: true` as "no check failed", not as a verification. The Python `TaxPreFlight` does fail closed.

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

Returns `{ allowed: boolean, blocks: string[] }`. `allowed` is `true` when no check added a block.

- **Classification** runs when `intent.worker_facts` is truthy. A missing or `null` `worker_facts` skips it.
  - It computes the worker type from the facts and compares `intent.worker_type` with it exactly. Only `"W2"` and `"1099"` are valid values; the Python SDK also accepts aliases such as `"W-2"` or `"CONTRACTOR"`.
  - A mismatch blocks.
  - A missing or falsy `worker_type` (`""`, `0`) is not compared, so it does not block ([#71](https://github.com/QWED-AI/qwed-tax/issues/71)).
- **Nexus** runs when `intent` has a `sales_data` key.
  - `sales_data` must be an object. A non-numeric `amount` or `transactions` blocks.
  - An omitted `transactions` counts as 0. In NY, an intent below $500,000 that leaves out its transaction count therefore passes the count test without being checked against it ([#71](https://github.com/QWED-AI/qwed-tax/issues/71)). Always pass the count.
  - `claimed_collects_tax` must be a boolean. Without it, `tax_decision: "no_tax"` is read as `false`, and any other intent blocks as computed-only.

### `ClassificationGuard.verifyWorkerStatus(behavioralControl, financialControl, relationshipPermanence)`

Returns `WorkerType.EMPLOYEE` (`"W2"`) when there is behavioural control together with financial control, or together with a permanent relationship. Otherwise it returns `WorkerType.CONTRACTOR` (`"1099"`).

There is no ambiguous result. Facts that show an employee indicator but meet neither rule (behavioural control alone, or financial control or a permanent relationship without behavioural control) read as a contractor ([#71](https://github.com/QWED-AI/qwed-tax/issues/71)); the Python guard reports them as ambiguous. `audit` takes the three facts from `worker_facts.provides_tools`, `reimburses_expenses` and `indefinite_relationship`.

### `NexusGuard.checkNexus(state, ytdSales, transactions = 0, claimedCollectsTax?)`

Returns `{ verified: boolean, error?: string }`.

- **States:** the table has these four, and any other state fails closed. The values have known issues ([#89](https://github.com/QWED-AI/qwed-tax/issues/89)).
  - NY: $500,000 in sales or 100 transactions;
  - CA: $500,000;
  - TX: $500,000;
  - FL: $100,000.
- **Inputs:** sales and the transaction count must be finite and non-negative, and the count must be a whole number.
- **Result:** `verified` is `true` only when `claimedCollectsTax` is a boolean equal to the computed liability. Without a boolean claim, the result is computed-only and not verified.
- **Known issue:** `state` is upper-cased before the lookup, so the fl ligature (U+FB02) reads as `"FL"`. The Python SDK refuses non-ASCII state codes since 0.3.0.

## Links

- [Repository and full README](https://github.com/QWED-AI/qwed-tax)
- [Changelog](https://github.com/QWED-AI/qwed-tax/blob/main/CHANGELOG.md)
- [Issues](https://github.com/QWED-AI/qwed-tax/issues)

## License

[Apache License 2.0](https://github.com/QWED-AI/qwed-tax/blob/main/LICENSE). Redistributions keep the attribution in `NOTICE`, which ships with this package. [TRADEMARKS.md](https://github.com/QWED-AI/qwed-tax/blob/main/TRADEMARKS.md) says how the QWED name and logo may be used.
