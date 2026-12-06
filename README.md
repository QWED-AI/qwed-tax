<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/QWED-AI/qwed-tax/main/assets/qwed-lockup-white.svg">
  <img src="https://raw.githubusercontent.com/QWED-AI/qwed-tax/main/assets/qwed-lockup.svg" alt="QWED" height="56">
</picture>

# 💸 QWED-Tax

**The Verification Gate for AI-Generated Tax Decisions**

> Tax software answers: *"What is the correct calculation?"*
>
> QWED-Tax answers: *"Should this AI-generated tax decision be allowed to execute?"*

QWED-Tax sits between AI agents and execution systems (Gusto, Avalara, Stripe) —
verifying that tax decisions are legally sound before they execute.
Not a calculator. Not a filing platform. A deterministic verification layer
powered by Z3 and Decimal math.

[![Verified by QWED](https://img.shields.io/badge/Verified_by-QWED-00C853?style=flat&logo=checkmarx)](https://github.com/QWED-AI/qwed-tax)
[![100% Deterministic](https://img.shields.io/badge/100%25_Deterministic-QWED-0066CC?style=flat&logo=checkmarx)](https://docs.qwedai.tech/docs/engines/overview#deterministic-first-philosophy)
[![QWED Security](https://img.shields.io/badge/GitHub_Marketplace-QWED_Security_%E2%9C%93-2ea44f?style=flat&logo=github&logoColor=white)](https://github.com/marketplace/qwed-security)
[![PyPI](https://img.shields.io/pypi/v/qwed-tax?color=blue&logo=pypi&logoColor=white)](https://pypi.org/project/qwed-tax/)
[![NPM](https://img.shields.io/npm/v/@qwed-ai/tax?color=red&logo=npm&logoColor=white)](https://www.npmjs.com/package/@qwed-ai/tax)
[![License](https://img.shields.io/badge/License-Apache%202.0-green.svg)](https://github.com/QWED-AI/qwed-tax/blob/main/LICENSE)

</div>

---

## ⚔️ Why QWED-Tax?
Unlike calculators (Avalara) or executors (Gusto), QWED is a **Verifier**. We sit *between* the AI and the Execution.

| Solution | What They Do | The Risk | QWED's Role |
| :--- | :--- | :--- | :--- |
| **Avalara / Stripe** | **Calculate** tax based on inputs. | Garbage In, Garbage Out. If AI sends wrong input, tax is wrong. | **The Filter:** We verify inputs *before* API calls. |
| **Gusto / Check** | **Execute** payments and filings. | They execute erroneous commands (e.g., paying a W-2 as 1099). | **The Shield:** We block illegal payments *before* execution. |
| **Blue J / ChatGPT** | **Research** tax law. | Hallucination (85% accuracy). | **The Proof:** We verify the math & logic deterministically. |

## 🚨 The Problem: Unverified AI Tax Decisions

AI agents are making payroll and tax decisions that execute unchecked —
misclassifying workers, miscalculating withholding, and filing incorrect returns.

QWED-Tax is the verification gate:

```text
AI-generated tax decision
        ↓
Deterministic verification (Allow / Block / Unverifiable)
        ↓
Execution system (Gusto, Avalara, Stripe)
```

> *"Death, Taxes, and Deterministic Verification."*

## 🏗️ Architecture: The "Swiss Cheese" Defense

```mermaid
graph TD
    A["🤖 AI Agent"] -->|"Intent"| B{"🛡️ QWED-Tax Pre-Flight"}
    
    subgraph "Deterministic Guards"
    C["Personal Tax<br/>(Payroll, 1099 vs W2)"]
    D["Trading Tax<br/>(F&O, Crypto, STCG)"]
    E["Corporate Tax<br/>(Sec 185 Loans, Valuations)"]
    end
    
    B --> C & D & E
    C & D & E -->|"Audit Result"| B
    
    B -- "✅ Verified" --> F["🚀 Fintech API (Avalara/Gusto)"]
    B -- "🛑 Blocked" --> G["🚫 Stop & Throw Error"]
    
    style B fill:#00C853,stroke:#333,stroke-width:2px,color:white
    style G fill:#ff4444,stroke:#333,stroke-width:2px,color:white
```

## 🧠 Procedural Accuracy (MSLR Aligned)
Unlike standard calculators, `qwed-tax` verifies the **procedure**, not just the result. This aligns with **Multi-Step Legal Reasoning (MSLR)** to prevent "Right Answer, Wrong Logic" errors.

*   **Step 1: Sanction Check** $\rightarrow$ Is this transaction legal? (e.g., `RelatedPartyGuard` blocks illegal loans *before* rate checks).
*   **Step 2: Limit Check** $\rightarrow$ Is it within quota? (e.g., `RemittanceGuard` checks LRS limit *before* TCS).
*   **Step 3: Calculation** $\rightarrow$ Apply math.

### 📊 Real World Failures We Blocked (From Audit Logs)
| Scenario | LLM Hallucinations | QWED Verdict |
| :--- | :--- | :--- |
| **Senior Citizen FD** | "Base 7% + 0.5% = 7.50000001%" (Float Error) | 🛑 **BLOCKED** (Exact 7.50%) |
| **Loss Set-Off** | "Set off Intraday Loss against Salary" | 🛑 **BLOCKED** (Illegal Inter-head adjustment) |
| **Crypto Tax** | "Deduct Bitcoin loss from Business Profit" | 🛑 **BLOCKED** (Sec 115BBH violation) |
| **Payroll** | "FICA Tax on $500k = $31,000" | 🛑 **BLOCKED** (Limit is $176k / ~$10k tax) |

## 💡 Verification Coverage
![QWED Security](https://img.shields.io/badge/QWED-Secured-blueviolet)

> **Deterministic Tax Verification Layer for AI Agents**
A verification layer for tax decisions supported by `z3-solver` and `python-decimal`. It verifies claims across multiple jurisdictions — it does not calculate, file, or execute.

| Feature | US (IRS) 🇺🇸 | India (CBDT / CBIC / FEMA) 🇮🇳 |
| :--- | :--- | :--- |
| **Engine** | `z3` (ABC Test), `decimal` | `z3` (Intraday Rules), `decimal` |
| **Key Guards** | Payroll, FICA Limit, W-2/1099 | Crypto (Sec 115BBH), GST RCM (7 notified services), CGST/SGST/IGST split |
| **Status** | 🟢 Verification Layer | 🟢 Verification Layer |

> **Note:** Guards verify specific deterministic rules. Full tax compliance (GSTR filing, GSTN integration, HSN/SAC classification) is explicitly out of scope. See [What QWED-Tax Is Not](#-what-qwed-tax-is-not).

## 🚫 What QWED-Tax Is Not

QWED-Tax verifies decisions. It does not originate them, file them, or maintain the data pipelines that compliance platforms require.

Explicitly out of scope:

- **GSTN portal integration** / live GSTIN status lookup — QWED validates GSTIN format and checksum, not registration status
- **GSTR-1 / GSTR-2B / GSTR-3B reconciliation** — filing workflows belong in a compliance platform
- **e-Invoicing / IRN generation** — execution-side operations, not verification
- **HSN/SAC classification** — corpus maintenance is a data-curation problem, not a verification problem
- **Tax filing or return preparation** — QWED verifies claims; it does not originate filings
- **Regulatory change tracking as a service** — notifications, circulars, per-state rate updates
- **Payroll processing or execution** — QWED verifies payroll math; it does not run payroll
- **Tax calculation as a standalone engine** — QWED verifies a claimed result against statutory rules; it does not compute taxes for filing

If a feature requires live data sync, classification-corpus maintenance, or filing workflows, it belongs in a compliance platform — not in QWED-Tax.

## 🛡️ The Guards

### 🇺🇸 United States (IRS)
1.  **PayrollGuard**: Verifies Gross-to-Net logic and enforces **2025 FICA Limit** ($176,100).
2.  **ClassificationGuard (IRS Common Law)**: Uses deterministic rules to verify W-2 vs 1099 status.
3.  **ReciprocityGuard**: Deterministically determines which state should withhold income tax from an employee's residence and work states, and verifies a `claimed_withholding_state` against it. It models eight states (CA, FL, MD, NJ, NY, PA, TX, VA) and covers same-state work among them plus the reciprocal pairs NJ–PA, MD–PA and VA–MD. It returns `verified=True` only when the claimed state matches; without a claim the result is `computed_only` (`verified=False`). Any other pair returns `verified=False`. A state outside those eight also returns `verified=False` from `verify_reciprocity`, and fails `Address` validation before a `WorkArrangement` reaches the guard. It doesn't check the amount an employer actually withholds.
4.  **NexusGuard**: Verifies **Economic Nexus** thresholds ($100k/$500k sales) to catch missing tax liabilities. The transaction count must be a whole number (`200.0` counts as 200); a fractional count fails closed, in Python and npm.

### 🇮🇳 India (CBDT / CBIC / FEMA)
1.  **CryptoTaxGuard**: Enforces **Section 115BBH** (No set-off of VDA losses). `verify_flat_tax_rate` rounds the expected 30% tax half up to the paisa and compares the claim exactly, without rounding it, so `300.004` does not match `300.00`.
2.  **InvestmentGuard**: Distinguishes **Intraday (Speculative)** from **Delivery (Capital Gains)** using strict rules, and verifies a `claimed_head` (`SPECULATIVE_BUSINESS`, `STCG` or `LTCG`) against it.
3.  **GSTGuard**:
    *   **Reverse Charge Mechanism (RCM)**: Verifies liability for notified services — GTA, Legal, Security, Director, Sponsorship, Renting of motor vehicle, and Import of service.
    *   **CGST/SGST/IGST split**: Verifies the tax breakup against the place of supply (intra-state vs inter-state). Each leg is rounded to the nearest paisa, half up, and the claim must match it exactly, with no tolerance; the policy is recorded in the `audit_trace`. `gst_rate` is in percent and is an input: it is not checked against the notified rate for the supply, but a rate above the statutory maximum of 40% fails closed.
4.  **RemittanceGuard (FEMA)**:
    *   **LRS Limit**: Enforces $250,000 annual limit per PAN.
    *   **Prohibited**: Blocks gambling, betting, lottery, racing, sweepstakes, margin trading and similar purposes (FEMA Schedule I and LRS), matched as whole words or phrases.
    *   **Purpose codes**: `verify_lrs_limit` verifies only a recognised purpose, written in plain ASCII. Case is ignored; leading and trailing whitespace, hyphens and underscores are dropped; and runs of them inside are read as one underscore (`Medical-Treatment` = `medical_treatment`). Run-together forms such as `medicaltreatment`, and any non-ASCII character (including a no-break space), make the purpose unrecognised. These aliases are accepted:
        *   `education`: `study`, `studies`, `study_abroad`, `studies_abroad`, `tuition`
        *   `medical_treatment`: `medical`, `medical_expenses`
        *   `travel`: `private_visit`, `tourism`
        *   `business_travel`: `business_trip`
        *   `tour_package`: `overseas_tour_package`
        *   `maintenance_of_relatives`: `family_maintenance`
        *   `investment`: `overseas_investment`, `equity_investment`, `debt_investment`, `mutual_funds`
        *   `property_purchase`: `purchase_of_property`, `immovable_property`
        *   `gift`, `donation`, `emigration`, `employment`: no aliases
    *   **Check order**: the first check that fails decides the result.
        1.  A malformed amount or usage (`INVALID_INPUT`), or a negative one (`NEGATIVE_AMOUNT`, `NEGATIVE_USAGE`): BLOCKED.
        2.  A purpose that names a prohibited one anywhere in the text (for example `lottery tickets` or `education and lottery`): `PROHIBITED`, BLOCKED.
        3.  Any other purpose that is not a recognised code, including a free-text description: `UNKNOWN_PURPOSE`, UNVERIFIABLE.
        4.  An amount or usage outside the supported numeric range: `OUT_OF_RANGE`, BLOCKED.
        5.  The annual limit, in exact arithmetic: `INEXACT` or `LIMIT_EXCEEDED` (BLOCKED), otherwise `WITHIN_LIMIT` (verified).
    *   **TCS**: Applies 20% Tax Collected at Source on generic investments/tours.
5.  **Accounts Payable Guards**:
    *   **InputCreditGuard**: Blocks ITC on the Section 17(5) categories: food and beverage, catering, restaurant service, club membership, health and life insurance, motor vehicles and personal consumption, and any category whose text contains "personal". `expense_category` is read from a closed list: office supplies, raw materials, professional services, software, advertising and office rent are eligible, gifts to employees are eligible up to ₹50,000, and any other category is `UNKNOWN_CATEGORY` (unverifiable), never allowed by default. `amount` is the taxable value, excluding GST, and `tax_paid` is capped at 40% of it, the statutory maximum GST rate. The one allowance is for invoice rounding: a `tax_paid` above the exact 40% verifies only if it is in whole paise and no more than the larger of IGST and CGST + SGST, each rounded to the paisa, half up (so `400.00` on `999.99` verifies). A sub-paise amount above the exact 40%, or any amount above that rounded cap, is blocked.
    *   **TDSGuard**: Verifies a `claimed_deduction` against the TDS due on contractor (194C), professional-fee (194J) and commission (194H) payments, using the FY 2025-26 rates and thresholds. 194C applies both its tests: a single payment above ₹30,000, or a yearly aggregate above ₹1,00,000. When an aggregate threshold is first crossed with earlier payments (a catch-up deduction is due), and for rent under 194I (a monthly test), the result is unverifiable rather than a partial deduction.

## 🔒 Zero-Data Leakage
Unlike cloud APIs (Avalara/Vertex), `qwed-tax` runs **100% Locally**.
*   **Privacy First:** Your payroll/trading data never leaves your server.
*   **No API Latency:** Checks are instant (microseconds).
*   **GDPR/DPDP Compliant:** Ideal for sensitive Fintech environments.

> 📖 **See [Determinism Guarantee](https://docs.qwedai.tech/docs/engines/overview#deterministic-first-philosophy)** for how QWED ensures 100% reproducible verification.

## 📦 Installation
```bash
pip install qwed-tax
```

## ⚡ Usage
```python
from decimal import Decimal
from qwed_tax import PayrollGuard, TaxVerifier

# 1. US FICA Check
pg = PayrollGuard()
result = pg.verify_fica_tax(
    gross_ytd=Decimal("180000"), current_gross=Decimal("5000"), claimed_ss_tax=Decimal("310.00")
)
print(result.message)
# -> "❌ FICA Error: Expected $68.20, Claimed $310.00. Limit logic failed? (Hit Limit this period. Taxable: $1100.00)"

# 2. India Crypto Check
in_tax = TaxVerifier(jurisdiction="INDIA")
res = in_tax.verify_india_crypto(losses={"VDA": Decimal("-5000")}, gains=None)
print(res.message)
# -> "⚠️ Section 115BBH Alert: Loss from VDA (Crypto/NFT) cannot be set off against any other income. It must lapse."
```

> ℹ️ `verify_fica_tax` reads `gross_ytd` as the year-to-date gross with this period included, so it must be at least `current_gross`. A `gross_ytd` below `current_gross`, or a negative amount, fails closed (`verified=False`).

## 🧾 Accounts Payable Verification
`qwed-tax` verifies tax decisions in the Procure-to-Pay cycle for AI Agents:
*   **Validation:** Checks GSTIN/VAT ID formats.
*   **Verification:** Blocks Input Tax Credit (ITC) on Section 17(5) categories (food, motor vehicles, gifts to employees above ₹50,000) and on personal consumption.
*   **Withholding:** Verifies TDS/Retention amounts before commercial payment.

## 🌐 TypeScript SDK
Run verification checks proactively in the browser/frontend.

```bash
npm install @qwed-ai/tax
```

```typescript
import { TaxPreFlight } from '@qwed-ai/tax';

const result = TaxPreFlight.audit({
  action: "hire",
  worker_type: "1099",
  worker_facts: { provides_tools: true, reimburses_expenses: true, indefinite_relationship: true } // implies Employee
});

if (!result.allowed) {
   alert(" Verification Block: " + result.blocks.join(", "));
}
```

> ⚠️ **`@qwed-ai/tax` 0.3.0 and earlier do not fail closed ([#71](https://github.com/QWED-AI/qwed-tax/issues/71)).** In those versions `TaxPreFlight.audit` ignores `action` and runs only the checks whose fields are present: classification when `worker_facts` is truthy (`null` skips it), nexus when the intent has a `sales_data` key. An intent with neither, `{}` included, returns `allowed: true` with no check run. Treat `allowed: true` from those versions as "no check failed", not as a verification. Upgrade to 0.4.0, which fails closed (see "Upgrading from 0.3.0" in the [CHANGELOG](https://github.com/QWED-AI/qwed-tax/blob/main/CHANGELOG.md)).

> 🔐 **Fail-Closed Contract:** the Python `TaxPreFlight` is strict by design. Missing, ambiguous, or unsupported intent payloads are blocked (`allowed = false`) rather than treated as a successful verification. From 0.4.0, the TypeScript `TaxPreFlight.audit` is too: it verifies the `hire` and `economic_nexus` actions (and the Python SDK's aliases for them), blocks a missing or unsupported action, also runs the other check when its fields are present, and lists what ran in `checks_run`. The [npm README](https://github.com/QWED-AI/qwed-tax/blob/main/npm/README.md) describes it.

## ⚡ Usage (Frontend)
```python
from qwed_tax.verifier import TaxPreFlight

preflight = TaxPreFlight()
report = preflight.audit_transaction({
    "action": "hire",
    "worker_type": "1099",
    "worker_facts": {
        "provides_tools": True,
        "reimburses_expenses": True,
        "indefinite_relationship": True
    }, # Employee traits
})

if not report["allowed"]:
    print(f"🛑 BLOCKED: {report['blocks']}")
```

> ℹ️ A claim is considered verified only when a supported `action` is provided and at least one deterministic check is actually executed.

> ℹ️ `audit_transaction_diagnostic(intent)` gives the same verdict as one `TaxDiagnosticResult` ([#60](https://github.com/QWED-AI/qwed-tax/issues/60)), and `audit_transaction()` returns a view of it. Each guard result is converted with its guard's `to_diagnostic()`, and the status is the worst of theirs. The result is VERIFIED only when every check that ran is VERIFIED with a `proof_ref` that resolves. Its `proof_ref` covers the action, each check's `proof_ref` and audit trace (for capital gains, also the asset type and dates read), `checks_not_run`, and the advisories, such as the TDS deduction to make; the checks listed in `checks_not_run` were not verified. `report["allowed"]` is True only for such a result, with the action, checks and advisories read from its hashed trace, and the report also carries `status`, `proof_ref` and `is_authoritative`.

> ℹ️ A claim field the intent carries is never ignored ([#108](https://github.com/QWED-AI/qwed-tax/issues/108)), whatever the action. The action's checks come first. Any other check whose own claim fields are present is selected too and must pass: it goes through the same field checks, and the intent blocks if that check cannot run or does not verify. So a `worker_type` on an `economic_nexus` intent is checked, and so is a set-off claim on a `pay_invoice` intent. The claim fields are `worker_type` / `worker_facts` (classification), `sales_data` / `claimed_collects_tax` / `tax_decision` (nexus), `loss_head` / `offset_head` / `loss_amount` (set-off), `asset_type` / `claimed_rate` (capital gains), `lender_type` / `borrower_role` (loans), `investment_round` / `cap_price` / `next_round_price` / `claimed_shares` / `claimed_price` (valuation), `remittance_amount_usd` / `fy_usage` (remittance), `expense_category` / `tax_paid` (expense ITC) and `service_type` / `ytd_payment` / `claimed_deduction` (invoice TDS). No check reads a field outside these lists and the shared fields below, so `TaxPreFlight` does not verify other claims, such as payroll or withholding figures; check those with their own guards, such as `PayrollGuard`. These fields do not start a check on their own: `amount`, `state`, `dates`, `purpose`, `discount`, `interest_rate`, `market_rate` and `investment_amount`. A field set to `None` or `""` does not select a check, and field names are matched exactly. Once a check is selected, it may still refuse `""` in a field it reads: a required field set to `None` or `""` is missing, and an optional one such as `claimed_price` is checked when it is `""`. `checks_run` lists the checks that started, the action's first, then the others. When the audit stops before any check starts, `checks_not_run` lists the action's checks and every claimed check of another action. A `tax_decision` must be exactly `"no_tax"` and must not contradict `claimed_collects_tax: True`. The audit reads one plain copy of the intent: dicts, lists and tuples, nested ones included, are rebuilt from their stored entries, text keys become plain text, and a `str`, `int`, `float` or `Decimal` subclass becomes its plain value, so a subclass cannot make the checks read values other than those stored. Values must be text, numbers (`int`, `float`, `Decimal`), `True` / `False`, `None`, lists, tuples or dicts: an intent holding any other type (bytes, a `date`, a `numpy.int64`, an object) is refused, so convert such values first. An intent with a key that is not text, nested more than 100 levels deep, holding more than 100,000 values, or with two keys of the same text in one dict is refused too. The audit takes its copy without running the caller's code, so nothing on the same thread can change the intent during it; do not change an intent from another thread while it is audited. The set-off check refuses a `loss_head` or `offset_head` that is not text.

> ℹ️ `TDSGuard`, `ValuationGuard`, `PoEMGuard`, `DTAAGuard`, `ReciprocityGuard` and `InvestmentGuard` return `verified=True` only when a claimed value matches the value they compute exactly. Without a claim they return `computed_only=True` with `verified=False`; for TDS, Valuation and PoEM, `to_diagnostic()` maps that to `UNVERIFIABLE`. `AddressGuard` has no claim to compare and never returns `verified=True`: a matching ZIP prefix is reported as `heuristic_only`. In `TaxPreFlight`, `pay_invoice` requires `claimed_deduction` and a `corporate_action` convertible-note check requires `claimed_shares`. Pass claimed amounts as plain decimal strings (`"5000.00"`), ints or `Decimal`; floats and forms such as `"5e3"` or `"5_000"` are rejected.

> ℹ️ A VERIFIED `TaxDiagnosticResult` keeps the evidence it rests on in `developer_fields["audit_trace"]`, and its `proof_ref` is sha256 over the RFC 8785 canonical JSON of that trace. `resolve_proof_ref(result)` takes a result or its `to_dict()` output and recomputes it: a `proof_ref` copied onto another trace, or a trace edited afterwards, does not resolve, and `TaxDiagnosticResult.from_dict` refuses it. Only the trace is covered, so read proven values from it. The hash is not keyed: it shows the trace is unchanged, not who produced it, so do not admit a VERIFIED result read from storage or another service on its `proof_ref` alone. Issuer authentication is tracked in [#104](https://github.com/QWED-AI/qwed-tax/issues/104).

> ℹ️ Python: `worker_type` must be one of `W2` / `W-2` / `EMPLOYEE` or `1099` / `1099-NEC` / `CONTRACTOR` / `INDEPENDENT CONTRACTOR` (any case). Other text is rejected, not interpreted. All three `worker_facts` must be booleans. From 0.4.0, the TypeScript SDK uses the same vocabulary and requires the same boolean facts. It is stricter on padding: it trims only ASCII whitespace and refuses a claim over 256 characters, so a claim the TypeScript SDK accepts is always one Python accepts. In 0.3.0 and earlier it compares only the literals `W2` and `1099`, and skips the check when the claim or the facts are missing ([#71](https://github.com/QWED-AI/qwed-tax/issues/71)).

## 📂 Examples
Check the `examples/` directory for runnable scripts:
- `examples/demo_payroll.py`: US FICA & Payroll verification.
- `examples/demo_advanced.py`: Complex Investment & Trading checks.

## 🗺️ Roadmap
Expanding verification guard coverage to more jurisdictions and tax rules.
Check out our **[Detailed Roadmap](https://github.com/QWED-AI/qwed-tax/blob/main/ROADMAP.md)** for 2026 plans including:
- 🇬🇧 UK (HMRC) & 🇨🇦 Canada (CRA) Verification Guards
- Transfer Pricing & BEPS Verification Guards
- ERP Verification Connectors — verify tax decisions before they enter SAP/Oracle

## 📦 Related Packages

| Package | Description |
|---------|-------------|
| [qwed-verification](https://github.com/QWED-AI/qwed-verification) | Core verification engine |
| [qwed-finance](https://github.com/QWED-AI/qwed-finance) | Banking & derivatives verification |
| [qwed-mcp](https://github.com/QWED-AI/qwed-mcp) | Claude Desktop integration |

---

## 🤝 Contributing
We welcome contributions from Tax Experts and Developers!
See **[CONTRIBUTING.md](https://github.com/QWED-AI/qwed-tax/blob/main/CONTRIBUTING.md)** for guidelines.

## 📄 License
Apache 2.0

Redistributions keep the attribution in [NOTICE](https://github.com/QWED-AI/qwed-tax/blob/main/NOTICE), and [TRADEMARKS.md](https://github.com/QWED-AI/qwed-tax/blob/main/TRADEMARKS.md) says how the QWED name and logo may be used.

---

<div align="center">
  <a href="https://snyk.io"><img src="https://img.shields.io/badge/Security-Snyk-4C4A73?style=for-the-badge&logo=snyk&logoColor=white" alt="Secured by Snyk" /></a>
</div>
