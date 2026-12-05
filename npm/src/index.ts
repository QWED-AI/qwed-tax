export enum WorkerType {
    EMPLOYEE = "W2",
    CONTRACTOR = "1099"
}

// Closed claim vocabulary, the same as the Python ClassificationGuard. A
// claim is accepted only when, after removing spaces, hyphens and
// underscores, it equals one of these keys (#71).
const CLAIM_ALIASES: Record<string, WorkerType> = {
    W2: WorkerType.EMPLOYEE,
    EMPLOYEE: WorkerType.EMPLOYEE,
    "1099": WorkerType.CONTRACTOR,
    "1099NEC": WorkerType.CONTRACTOR,
    CONTRACTOR: WorkerType.CONTRACTOR,
    INDEPENDENTCONTRACTOR: WorkerType.CONTRACTOR,
};
const CLAIM_ALLOWED = /^[A-Za-z0-9 _-]+$/;
const CLAIM_SEPARATORS = /[ _-]+/g;
const ASCII_ONLY = /^[\x00-\x7F]*$/;
// Longer text cannot be a claim or an action; refusing it first bounds the work.
const MAX_TEXT_LENGTH = 256;
const UNREADABLE_INTENT = "The intent could not be read.";
const CHANGED_INTENT = "The intent changed while it was audited.";
type CheckName = "worker_classification" | "economic_nexus";
// The fields that make a check run even when the action chose the other one.
// `state` is not one: a hire intent may carry the worker's state.
const CHECK_TRIGGERS: Record<CheckName, readonly string[]> = {
    worker_classification: ["worker_type", "worker_facts"],
    economic_nexus: ["sales_data", "claimed_collects_tax", "tax_decision"],
};

const REQUIRED_FACTS = ["provides_tools", "reimburses_expenses", "indefinite_relationship"] as const;

// Every field the audit reads, and the fields it reads inside two of them.
// Their stored state is taken before the audit and compared after it.
const WATCHED_FIELDS = ["action", "worker_type", "worker_facts", "sales_data", "claimed_collects_tax", "tax_decision", "state"] as const;
const NESTED_FIELDS: Partial<Record<string, readonly string[]>> = {
    worker_facts: REQUIRED_FACTS,
    sales_data: ["amount", "transactions"],
};

type StoredField = { target: object; key: string; descriptor: PropertyDescriptor | undefined };

/**
 * The own descriptor of every watched field, as stored. Reading a
 * descriptor runs no getter, so this is the intent before any of its
 * fields is read. A nested field is taken when its parent is a data
 * property holding an object.
 */
function storedFields(record: Record<string, unknown>): StoredField[] {
    const stored: StoredField[] = [];
    for (const key of WATCHED_FIELDS) {
        const descriptor = Object.getOwnPropertyDescriptor(record, key);
        stored.push({ target: record, key, descriptor });
        const nested = NESTED_FIELDS[key];
        if (nested !== undefined && descriptor !== undefined && "value" in descriptor && isRecord(descriptor.value)) {
            for (const name of nested) {
                stored.push({ target: descriptor.value, key: name, descriptor: Object.getOwnPropertyDescriptor(descriptor.value, name) });
            }
        }
    }
    return stored;
}

/** Whether two descriptors store the same field: the same value, or the same accessors. */
function sameField(a: PropertyDescriptor | undefined, b: PropertyDescriptor | undefined): boolean {
    if (a === undefined || b === undefined) {
        return a === b;
    }
    if ("value" in a || "value" in b) {
        return "value" in a && "value" in b && Object.is(a.value, b.value);
    }
    return a.get === b.get && a.set === b.set;
}

const ACTION_ALIASES: Record<string, string> = {
    hire_worker: "hire",
    worker_classification: "hire",
    sales_tax_check: "economic_nexus",
    sales_tax_assessment: "economic_nexus",
};
const SUPPORTED_ACTIONS = ["economic_nexus", "hire"];

function hasOwn(obj: object, key: string): boolean {
    return Object.prototype.hasOwnProperty.call(obj, key);
}

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isAsciiSpace(code: number): boolean {
    // space, \t, \n, \v, \f, \r
    return code === 0x20 || (code >= 0x09 && code <= 0x0d);
}

/**
 * Trims ASCII whitespace only, in one pass from each end, so a long run of
 * whitespace inside the text costs linear time. The Python guard strips
 * Unicode whitespace too, so the SDK never accepts a claim it would refuse.
 */
function trimAsciiSpace(text: string): string {
    let start = 0;
    let end = text.length;
    while (start < end && isAsciiSpace(text.charCodeAt(start))) {
        start += 1;
    }
    while (end > start && isAsciiSpace(text.charCodeAt(end - 1))) {
        end -= 1;
    }
    return text.slice(start, end);
}

/** The WorkerType a claim names in the closed vocabulary, or null. */
export function canonicalWorkerType(claim: unknown): WorkerType | null {
    if (typeof claim !== "string" || claim.length > MAX_TEXT_LENGTH) {
        return null;
    }
    const trimmed = trimAsciiSpace(claim);
    if (!CLAIM_ALLOWED.test(trimmed)) {
        return null;
    }
    const key = trimmed.replace(CLAIM_SEPARATORS, "").toUpperCase();
    return hasOwn(CLAIM_ALIASES, key) ? CLAIM_ALIASES[key] : null;
}

function normalizeAction(action: unknown): string | null {
    if (typeof action !== "string" || action.length > MAX_TEXT_LENGTH || !ASCII_ONLY.test(action)) {
        return null;
    }
    const text = trimAsciiSpace(action).toLowerCase().replace(/ /g, "_");
    const normalized = hasOwn(ACTION_ALIASES, text) ? ACTION_ALIASES[text] : text;
    return SUPPORTED_ACTIONS.includes(normalized) ? normalized : null;
}

export class ClassificationGuard {
    /**
     * Deterministic IRS Common Law Test, the same rules as the Python guard.
     *
     * Returns EMPLOYEE for behavioural control together with financial
     * control or a permanent relationship, CONTRACTOR when no employee
     * indicator is present, and null otherwise: mixed facts are ambiguous
     * and need manual review (#71). A non-boolean fact also gives null.
     */
    static verifyWorkerStatus(behavioralControl: boolean, financialControl: boolean, relationshipPermanence: boolean): WorkerType | null {
        if (typeof behavioralControl !== "boolean" || typeof financialControl !== "boolean" || typeof relationshipPermanence !== "boolean") {
            return null;
        }
        if (behavioralControl && (financialControl || relationshipPermanence)) {
            return WorkerType.EMPLOYEE;
        }
        if (behavioralControl || financialControl || relationshipPermanence) {
            return null;
        }
        return WorkerType.CONTRACTOR;
    }
}

export class NexusGuard {
    private static thresholds: Record<string, { amount: number; transactions: number }> = {
        "NY": { amount: 500000, transactions: 100 },
        "CA": { amount: 500000, transactions: 0 },
        "TX": { amount: 500000, transactions: 0 },
        "FL": { amount: 100000, transactions: 0 }
    };

    /**
     * `transactions` may be left out only for a state without a
     * transaction-count prong; for NY a missing count fails closed (#71).
     */
    static checkNexus(state: string, ytdSales: number, transactions?: number, claimedCollectsTax?: unknown): { verified: boolean; error?: string } {
        if (typeof state !== 'string') {
            return {
                verified: false,
                error: "state must be a string."
            };
        }
        // Only ASCII is upper-cased: toUpperCase() folds the fl ligature
        // (U+FB02) into "FL", which read as Florida (#71), matching the
        // Python guard since 0.3.0.
        const stateCode = ASCII_ONLY.test(state) ? state.toUpperCase() : state;
        const t = hasOwn(this.thresholds, stateCode) ? this.thresholds[stateCode] : undefined;
        if (!t) {
            return {
                verified: false,
                error: `State ${stateCode} not in configured nexus threshold table. Cannot verify nexus liability — block pending rule configuration.`
            };
        }

        // NaN >= threshold is false, so non-finite sales would silently read
        // as below-threshold. Fail closed, matching the Python guard.
        if (typeof ytdSales !== 'number' || !Number.isFinite(ytdSales)) {
            return {
                verified: false,
                error: "ytd_sales must be a finite numeric value."
            };
        }
        if (transactions === undefined) {
            if (t.transactions > 0) {
                return {
                    verified: false,
                    error: `transactions is required for ${stateCode}, which has a transaction-count threshold.`
                };
            }
            transactions = 0;
        }
        if (typeof transactions !== 'number' || !Number.isFinite(transactions)) {
            return {
                verified: false,
                error: "transactions must be a finite numeric value."
            };
        }
        // Negative sales are malformed facts, not "below threshold" — reject
        // them explicitly, matching the other guards' non-negative pattern.
        if (ytdSales < 0) {
            return {
                verified: false,
                error: "ytd_sales must be a non-negative numeric value."
            };
        }
        if (transactions < 0) {
            return {
                verified: false,
                error: "transactions must be a non-negative numeric value."
            };
        }
        // A count of transactions is a whole number: 2.5 is a malformed fact,
        // not a count below the threshold (#76), matching the Python guard.
        if (!Number.isInteger(transactions)) {
            return {
                verified: false,
                error: "transactions must be a whole number."
            };
        }

        const hit = ytdSales >= t.amount || (t.transactions > 0 && transactions >= t.transactions);
        if (typeof claimedCollectsTax !== 'boolean') {
            return {
                verified: false,
                error: "Computed nexus liability only. Provide claimed_collects_tax as a boolean for deterministic verification."
            };
        }

        if (claimedCollectsTax !== hit) {
            return {
                verified: false,
                error: hit
                    ? `Nexus threshold exceeded in ${state}. Registration required.`
                    : `Nexus claim mismatch: ${state} is below its configured threshold, but tax collection was claimed.`
            };
        }
        return { verified: true };
    }
}

export interface AuditResult {
    allowed: boolean;
    blocks: string[];
    /** The checks that ran, the action's first: "worker_classification", "economic_nexus". */
    checks_run: string[];
}

export class TaxPreFlight {
    /**
     * Fails closed (#71): `allowed` is true only when every check that ran
     * passed.
     *
     * - The intent must be an object with an `action`: "hire" or
     *   "economic_nexus", or an alias the Python SDK accepts. A missing or
     *   other action blocks, as in Python.
     * - The action's check runs first. The other check also runs when its
     *   fields are present: classification for `worker_type` or
     *   `worker_facts`, nexus for `sales_data`, `claimed_collects_tax` or
     *   `tax_decision`. The Python SDK runs only the action's check.
     * - Only the intent's own properties count, and each field is read once.
     * - A field that cannot be read (a getter or proxy that throws) blocks.
     * - The intent must not change while it is audited: a getter that
     *   adds, removes or rewrites a field the audit reads blocks it.
     */
    static audit(intent: unknown): AuditResult {
        const refuse = (reason: string): AuditResult => ({ allowed: false, blocks: [reason], checks_run: [] });
        try {
            return TaxPreFlight.run(intent, refuse);
        } catch {
            return refuse(UNREADABLE_INTENT);
        }
    }

    private static run(intent: unknown, refuse: (reason: string) => AuditResult): AuditResult {
        if (!isRecord(intent)) {
            return refuse("Intent must be an object.");
        }
        const record = intent;
        // The stored state of the fields the audit reads, taken before any
        // of them is read, the action included, so no getter has run yet
        // (CodeRabbit on #107). It decides which other check runs, and it
        // is compared with the intent after the audit. If it cannot be
        // taken (a proxy trap), the intent blocks; the action's check still
        // runs, and it is the only one listed.
        let before: StoredField[] | null = null;
        try {
            before = storedFields(record);
        } catch {
            before = null;
        }
        const read = (key: string): { present: boolean; value: unknown } =>
            hasOwn(record, key) ? { present: true, value: record[key] } : { present: false, value: undefined };

        const action = read("action");
        const normalized = action.present ? normalizeAction(action.value) : null;
        if (normalized === null) {
            return refuse(`Missing or unsupported action. The TypeScript SDK verifies: ${SUPPORTED_ACTIONS.join(", ")}.`);
        }

        // The action chooses the first check, which runs first. Any other
        // check whose own fields are present runs after it, so a claim in
        // the intent is never ignored (#71): classification for
        // worker_type or worker_facts, nexus for sales_data,
        // claimed_collects_tax or tax_decision. checks_run lists the
        // checks that started. A field that cannot be read blocks the
        // intent; the other checks found still run and report their own
        // blocks.
        const first: CheckName = normalized === "hire" ? "worker_classification" : "economic_nexus";
        const checksRun: CheckName[] = [];
        const blocks: string[] = [];
        const unreadable = (): void => {
            if (!blocks.includes(UNREADABLE_INTENT)) {
                blocks.push(UNREADABLE_INTENT);
            }
        };
        const runCheck = (name: CheckName): void => {
            checksRun.push(name);
            try {
                const reason = name === "worker_classification"
                    ? TaxPreFlight.classificationBlock(read("worker_type"), read("worker_facts"))
                    : TaxPreFlight.nexusBlock(read);
                if (reason !== null) {
                    blocks.push(reason);
                }
            } catch {
                unreadable();
            }
        };
        // The other check runs when the intent stored one of its fields
        // before the audit, so a getter cannot remove that check's fields
        // before it is found (cubic, CodeRabbit on #107).
        const stored = before;
        const others = stored === null ? [] : (Object.keys(CHECK_TRIGGERS) as CheckName[]).filter(
            (name) => name !== first && CHECK_TRIGGERS[name].some(
                (key) => stored.some((field) => field.target === record && field.key === key && field.descriptor !== undefined),
            ),
        );
        runCheck(first);
        if (stored === null) {
            unreadable();
        }
        for (const name of others) {
            runCheck(name);
        }
        // A getter that added, removed or rewrote a watched field while the
        // audit ran (a claim the checks never saw, or a value changed after
        // it was checked) blocks the intent.
        if (stored !== null) {
            try {
                if (stored.some((field) => !sameField(field.descriptor, Object.getOwnPropertyDescriptor(field.target, field.key)))) {
                    blocks.push(CHANGED_INTENT);
                }
            } catch {
                unreadable();
            }
        }
        return { allowed: blocks.length === 0, blocks, checks_run: checksRun };
    }

    private static classificationBlock(
        workerType: { present: boolean; value: unknown },
        workerFacts: { present: boolean; value: unknown },
    ): string | null {
        const facts = workerFacts.value;
        if (!workerFacts.present || !isRecord(facts)) {
            return "worker_facts must be an object with boolean provides_tools, reimburses_expenses and indefinite_relationship.";
        }
        const values: boolean[] = [];
        for (const name of REQUIRED_FACTS) {
            const value = hasOwn(facts, name) ? facts[name] : undefined;
            if (typeof value !== "boolean") {
                return `worker_facts.${name} must be a boolean.`;
            }
            values.push(value);
        }
        const claimed = workerType.present ? canonicalWorkerType(workerType.value) : null;
        if (claimed === null) {
            return "worker_type must be one of W2 / W-2 / EMPLOYEE or 1099 / 1099-NEC / CONTRACTOR / INDEPENDENT CONTRACTOR.";
        }
        const derived = ClassificationGuard.verifyWorkerStatus(values[0], values[1], values[2]);
        if (derived === null) {
            return "Worker facts are ambiguous (mixed employee and contractor indicators). Manual review required.";
        }
        if (derived !== claimed) {
            return `Misclassification Risk: Logic says ${derived}, Intent says ${claimed}`;
        }
        return null;
    }

    private static nexusBlock(read: (key: string) => { present: boolean; value: unknown }): string | null {
        const salesData = read("sales_data");
        if (!salesData.present || !isRecord(salesData.value)) {
            return "sales_data must be an object with numeric amount and transactions fields.";
        }
        const sales = salesData.value;
        const amount = hasOwn(sales, "amount") ? sales.amount : undefined;
        if (!hasOwn(sales, "transactions")) {
            return "sales_data.transactions is required.";
        }
        const transactions = sales.transactions;
        if (transactions === undefined) {
            return "sales_data.transactions must be a finite numeric value.";
        }
        // tax_decision is the legacy claim: "no_tax" reads as
        // claimed_collects_tax false. When present it is read and checked
        // too, so it cannot carry a claim the audit does not verify.
        const structured = read("claimed_collects_tax");
        const legacy = read("tax_decision");
        if (legacy.present) {
            if (legacy.value !== "no_tax") {
                return 'tax_decision accepts only "no_tax"; pass claimed_collects_tax as a boolean instead.';
            }
            if (structured.present && structured.value === true) {
                return 'tax_decision "no_tax" contradicts claimed_collects_tax: true.';
            }
        }
        const claimedCollectsTax = structured.present
            ? structured.value
            : legacy.present ? false : undefined;
        const state = read("state");
        const check = NexusGuard.checkNexus(
            state.value as string,
            amount as number,
            transactions as number,
            claimedCollectsTax,
        );
        return check.verified ? null : check.error!;
    }
}
